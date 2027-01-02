// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// "Open on: Home / The last view" (js/open_on.js): which view a page load
// lands on, for home / last × a saved view present / absent / unknown.
// Run: node --test tests/js/open_on.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import {
  landing, isHome, readOpenOn, writeOpenOn, normOpenOn, HOME_VIEW, OPEN_ON_KEY,
  homeNoticeDue, markHomeNoticeShown, HOME_NOTICE_KEY,
} from '../../soniqboom/frontend/js/open_on.js';

const SIDEBAR = new Set(['all', 'folders', 'albums', 'galaxy', 'history', 'most-played']);
const known = (s) => SIDEBAR.has(s.view);
const albums = { section: 'library', view: 'albums' };
const gone = { section: 'library', view: 'no-such-view' };

test('landing: home × present / absent / unknown → Home', () => {
  assert.deepEqual(landing('home', albums, { known }), HOME_VIEW);
  assert.deepEqual(landing('home', null, { known }), HOME_VIEW);
  assert.deepEqual(landing('home', gone, { known }), HOME_VIEW);
  // anything that isn't "last" is the default
  assert.deepEqual(landing(undefined, albums, { known }), HOME_VIEW);
  assert.deepEqual(landing('LAST', albums, { known }), HOME_VIEW);
});

test('landing: last × present → the saved view; absent / unknown → Home', () => {
  assert.equal(landing('last', albums, { known }), albums);
  assert.deepEqual(landing('last', null, { known }), HOME_VIEW);
  assert.deepEqual(landing('last', undefined, { known }), HOME_VIEW);
  assert.deepEqual(landing('last', {}, { known }), HOME_VIEW);
  assert.deepEqual(landing('last', gone, { known }), HOME_VIEW);
  // a "known" check that throws is an unknown view
  assert.deepEqual(landing('last', albums, { known: () => { throw new Error('x'); } }), HOME_VIEW);
  // without a check any named view is taken
  assert.equal(landing('last', gone), gone);
  // the saved view may be Home itself
  assert.ok(isHome(landing('last', { section: 'library', view: 'home' })));
});

test('landing: the phone passes chips and its own Home', () => {
  const chips = new Set(['home', 'artists', 'albums', 'folders', 'playlists']);
  const k = (c) => chips.has(c);
  assert.equal(landing('home', 'albums', { known: k, home: 'home' }), 'home');
  assert.equal(landing('last', 'albums', { known: k, home: 'home' }), 'albums');
  assert.equal(landing('last', '', { known: k, home: 'home' }), 'home');
  assert.equal(landing('last', null, { known: k, home: 'home' }), 'home');
  assert.equal(landing('last', 'removed-chip', { known: k, home: 'home' }), 'home');
  assert.ok(isHome('home'));
  assert.ok(!isHome('albums'));
});

test('readOpenOn / writeOpenOn: sb_open_on, home by default', () => {
  const m = new Map();
  const st = { getItem: (k) => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)) };
  assert.equal(readOpenOn(st), 'home');
  assert.equal(writeOpenOn('last', st), 'last');
  assert.equal(m.get(OPEN_ON_KEY), 'last');
  assert.equal(readOpenOn(st), 'last');
  assert.equal(writeOpenOn('nonsense', st), 'home');
  assert.equal(readOpenOn(st), 'home');
  m.set(OPEN_ON_KEY, 'garbage');
  assert.equal(readOpenOn(st), 'home');
  // storage that throws (private mode): the default, no exception
  const bad = { getItem() { throw new Error('denied'); }, setItem() { throw new Error('denied'); } };
  assert.equal(readOpenOn(bad), 'home');
  assert.equal(writeOpenOn('last', bad), 'last');
  assert.equal(normOpenOn('last'), 'last');
  assert.equal(normOpenOn(null), 'home');
});

test('D9: the "new Home" notice is due once per browser, for a saved non-Home landing with no Open-on choice', () => {
  const mk = (o = {}) => { const m = new Map(Object.entries(o)); return { getItem: (k) => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), m }; };
  assert.equal(HOME_NOTICE_KEY, 'sb_home_notice');
  // desktop: the {section, view} record; phone: the kept chip
  assert.equal(homeNoticeDue(albums, mk()), true);
  assert.equal(homeNoticeDue('albums', mk()), true);
  assert.equal(homeNoticeDue(null, mk()), false);                         // a new browser: nothing changed for it
  assert.equal(homeNoticeDue(HOME_VIEW, mk()), false);
  assert.equal(homeNoticeDue('home', mk()), false);
  assert.equal(homeNoticeDue(albums, mk({ sb_open_on: 'home' })), false);  // a choice was made
  assert.equal(homeNoticeDue(albums, mk({ sb_open_on: 'last' })), false);
  const s = mk();
  markHomeNoticeShown(s);
  assert.equal(s.m.get('sb_home_notice'), '1');
  assert.equal(homeNoticeDue(albums, s), false);                           // shown once: never again (either shell)
  assert.equal(homeNoticeDue(albums, { getItem() { throw new Error('off'); } }), false);
  markHomeNoticeShown({ setItem() { throw new Error('full'); } });         // (never throws)
});
