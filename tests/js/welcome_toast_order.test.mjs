// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The welcome guide and the "Resume the queue from …?" offer (D9): the offer
// waits until the page's opening is over — the startup logo gone and the
// first-run guide closed (Player.setOfferGate, app.js) — and a non-admin's
// guide has no "Add your music" key (welcome_lead.js).
// Run: node --test tests/js/welcome_toast_order.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { resolve, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { makePlayer, makeServer } from './player_queue_harness.mjs';

const FE = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend');
const read = (f) => readFileSync(resolve(FE, f), 'utf8');
const { welcomeLead } = await import(resolve(FE, 'js/welcome_lead.js'));

function signedIn(t) {
  globalThis.window = { __sbAuth: { user: { id: 'u' } }, addEventListener() {} };
  t.after(() => { delete globalThis.window; });
}
// A server whose saved queue came from another device (an offer is due).
function withOffer(srv) {
  const base = srv.fetch;
  srv.fetch = async (url, opts = {}) => {
    if (url === '/api/me/play-queue') {
      return { ok: true, status: 200, json: async () => ({ ids: ['t00002', 't00003'], current_index: 1,
                                                          position: 0, changed: 5e9, changed_by: 'DSub' }) };
    }
    return base(url, opts);
  };
  return srv;
}
const tick = () => new Promise((r) => setTimeout(r, 0));
const offers = (p) => p.env.toasts.filter((x) => x[0] === 'action');

test('the offer waits for the gate (logo + guide), then shows', async (t) => {
  signedIn(t);
  const p = makePlayer({ server: withOffer(makeServer(10)) });
  let open;
  p.setOfferGate(() => new Promise((r) => { open = r; }));
  const done = p._offerServerQueue();
  for (let i = 0; i < 5; i++) await tick();
  assert.equal(offers(p).length, 0, 'no toast while the guide is open');
  assert.equal(p.env.events.filter((e) => e[0] === 'queueoffer').length, 0, 'no Queue-panel row either');
  open();
  await done;
  assert.equal(offers(p).length, 1);
  assert.equal(offers(p)[0][1], 'Resume the queue from DSub?');
});

test('something started while the guide was open: no offer after it closes', async (t) => {
  signedIn(t);
  const p = makePlayer({ server: withOffer(makeServer(10)) });
  let open;
  p.setOfferGate(() => new Promise((r) => { open = r; }));
  const done = p._offerServerQueue();
  for (let i = 0; i < 5; i++) await tick();
  p.playTrackDirect({ id: 't00005' });
  open();
  await done;
  assert.equal(offers(p).length, 0);
});

test('the other device played on while the guide was open: the offer is the queue as it is now', async (t) => {
  signedIn(t);
  const srv = makeServer(10);
  const base = srv.fetch;
  let saved = { ids: ['t00002', 't00003'], current_index: 0, position: 0, changed: 5e9, changed_by: 'DSub' };
  srv.fetch = async (url, opts = {}) => (url === '/api/me/play-queue'
    ? { ok: true, status: 200, json: async () => ({ ...saved }) } : base(url, opts));
  const p = makePlayer({ server: srv });
  let open;
  p.setOfferGate(() => new Promise((r) => { open = r; }));
  const done = p._offerServerQueue();
  for (let i = 0; i < 5; i++) await tick();
  saved = { ids: ['t00002', 't00003', 't00004'], current_index: 2, position: 61000, changed: 5e9 + 120, changed_by: 'Amperfy' };
  open();
  await done;
  assert.equal(offers(p).length, 1);
  assert.equal(offers(p)[0][1], 'Resume the queue from Amperfy?', 'who saved it last');
  // … and nothing left to offer by then (the queue was cleared there): no toast
  const srv2 = makeServer(10);
  const base2 = srv2.fetch;
  let saved2 = { ids: ['t00002'], current_index: 0, position: 0, changed: 5e9, changed_by: 'DSub' };
  srv2.fetch = async (url, opts = {}) => (url === '/api/me/play-queue'
    ? { ok: true, status: 200, json: async () => ({ ...saved2 }) } : base2(url, opts));
  const p2 = makePlayer({ server: srv2 });
  let open2;
  p2.setOfferGate(() => new Promise((r) => { open2 = r; }));
  const done2 = p2._offerServerQueue();
  for (let i = 0; i < 5; i++) await tick();
  saved2 = { ids: [], current_index: 0, position: 0, changed: 5e9 + 5, changed_by: 'DSub' };
  open2();
  await done2;
  assert.equal(offers(p2).length, 0);
});

test('a gate that fails still lets the offer show; no gate: at once', async (t) => {
  signedIn(t);
  const p = makePlayer({ server: withOffer(makeServer(10)) });
  p.setOfferGate(() => Promise.reject(new Error('x')));
  await p._offerServerQueue();
  assert.equal(offers(p).length, 1);
  const q = makePlayer({ server: withOffer(makeServer(10)) });
  await q._offerServerQueue();
  assert.equal(offers(q).length, 1, 'the phone / multi-room page: no gate');
});

test('app.js: the gate opens once the logo is over and the first-run guide is closed', () => {
  const app = read('js/app.js');
  assert.match(app, /Player\.setOfferGate\?\.\(\(\) => _bootGuide\);/);
  const close = app.slice(app.indexOf('function _closeWelcome() {'), app.indexOf('function _maybeShowFirstRunWelcome(cfg = null)'));
  assert.match(close, /document\.dispatchEvent\(new CustomEvent\('sb:welcome-closed'\)\);/);
  const maybe = app.slice(app.indexOf('function _maybeShowFirstRunWelcome(cfg = null) {'));
  const body = maybe.slice(0, maybe.indexOf('\n}\n'));
  // (not while the page opened at a Settings address: app.js _bootSettingsLink)
  assert.match(body, /if \(!seen && !_bootSettingsLink\) _openWelcome\(\);/);
  assert.match(body, /document\.addEventListener\('sb:welcome-closed', \(\) => _bootGuideDone\(\), \{ once: true \}\);/);
  assert.match(body, /\} else \{\s*_bootGuideDone\(\);/);
  // (a server's first start replaces the guide — and still opens the gate)
  assert.match(body, /if \(cfg && cfg\.first_run === true\) \{ _bootGuideDone\(\); _homeForFirstRun\(\); return; \}/);
  // every way the logo ends (no logo, its end, an early input) goes through it
  const intro = app.slice(app.indexOf('// ── Startup intro animation'), app.indexOf('// ── Init ──'));
  assert.match(intro, /if \(_bootSettingsLink \|\| !introWanted\(cfg, window\)\) \{ _maybeShowFirstRunWelcome\(cfg\); return; \}/);
  assert.match(intro, /overlay\.remove\(\);[\s\S]{0,200}setTimeout\(_maybeShowFirstRunWelcome, 0\);/);
});

test('a non-admin\'s guide: no add key, and an empty library says who adds music', () => {
  assert.deepEqual(welcomeLead(0, { canAdd: false }),
    { lead: 'dismiss', add: null, dismiss: 'Explore on my own', ask: 'Ask an administrator to add a music folder.' });
  // (the count not known yet: no line — the guide is painted again once it is)
  assert.deepEqual(welcomeLead(null, { canAdd: false }), { lead: 'dismiss', add: null, dismiss: 'Explore on my own', ask: null });
  assert.equal(welcomeLead(undefined, { canAdd: false }).ask, null);
  assert.deepEqual(welcomeLead(12, { canAdd: false }), { lead: 'dismiss', add: null, dismiss: 'Start listening', ask: null });
  // an administrator: as before
  assert.deepEqual(welcomeLead(0, { canAdd: true }), { lead: 'add', add: 'Add your music', dismiss: 'Explore on my own' });
  const app = read('js/app.js');
  assert.match(app, /welcomeLead\(tracks, \{ canAdd: Auth\.isAdmin \}\)/);
  assert.match(app, /add\.hidden = !w\.add;/);
  assert.match(read('index.html'), /<p id="welcome-ask-admin" class="welcome-ask" hidden>Ask an administrator to add a music folder\.<\/p>/);
});
