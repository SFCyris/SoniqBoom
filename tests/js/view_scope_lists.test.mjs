// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The library-wide View switch's helpers in soniqboom/frontend/js/view_scope.js:
// the per-account pref, the ``scope=`` a browse list is asked with, and the
// search counts line.
// Run: node --test tests/js/view_scope_lists.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const FE = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend');
const V = await import(resolve(FE, 'js/view_scope.js'));

test('the View pref: saved scope, else Everything', () => {
  assert.equal(V.VIEW_PREF, 'view_scope');
  assert.equal(V.readViewScope({ view_scope: 'mine' }), 'mine');
  assert.equal(V.readViewScope({ view_scope: 'online' }), 'online');
  assert.equal(V.readViewScope({ view_scope: 'all' }), 'all');
  assert.equal(V.readViewScope({ view_scope: null }), 'all');
  assert.equal(V.readViewScope({ view_scope: 'bogus' }), 'all');
  assert.equal(V.readViewScope({ home_scope: 'mine' }), 'all');   // (Home's own pref)
  assert.equal(V.readViewScope(null), 'all');
});

test('listScopeParam: null for Everything and anything unknown', () => {
  assert.equal(V.listScopeParam('mine'), 'mine');
  assert.equal(V.listScopeParam('online'), 'online');
  assert.equal(V.listScopeParam('all'), null);
  assert.equal(V.listScopeParam(undefined), null);
  assert.equal(V.listScopeParam('x'), null);
});

test('scopedUrl adds, replaces and removes scope=', () => {
  assert.equal(V.scopedUrl('/api/library/albums', 'mine'), '/api/library/albums?scope=mine');
  assert.equal(V.scopedUrl('/api/library/albums?sort=added', 'online'),
    '/api/library/albums?sort=added&scope=online');
  assert.equal(V.scopedUrl('/api/library/albums?scope=mine&sort=added', 'online'),
    '/api/library/albums?scope=online&sort=added');
  assert.equal(V.scopedUrl('/api/library/albums?scope=mine&sort=added', 'all'),
    '/api/library/albums?sort=added');
  assert.equal(V.scopedUrl('/api/library/albums', 'all'), '/api/library/albums');
  assert.equal(V.scopedUrl('/api/library/albums?scope=mine', 'all'), '/api/library/albums');
  assert.equal(V.scopedUrl('/api/library/albums?artist=A%20B', 'mine'),
    '/api/library/albums?artist=A+B&scope=mine');
  assert.equal(V.scopedUrl('http://h:1/api/library/genres?names=0#x', 'mine'),
    'http://h:1/api/library/genres?names=0&scope=mine#x');
  assert.equal(V.scopedUrl('', 'mine'), '?scope=mine');
});

test('countsLine: both parts, one part, none; numbers grouped', () => {
  assert.equal(V.countsLine({ mine: 12, online: 31 }), '12 in my music \u00b7 31 online');
  assert.equal(V.countsLine({ mine: 1, online: 1 }), '1 in my music \u00b7 1 online');
  assert.equal(V.countsLine({ mine: 0, online: 4 }), '4 online');
  assert.equal(V.countsLine({ mine: 1234, online: 0 }), '1,234 in my music');
  assert.equal(V.countsLine({ mine: 0, online: 0 }), '');
  assert.equal(V.countsLine({}), '');
  assert.equal(V.countsLine(), '');
  assert.equal(V.countsLine({ mine: '7', online: null }), '7 in my music');
});

test('the Home helpers are unchanged by the additions', () => {
  assert.deepEqual([...V.SCOPES], ['mine', 'online', 'all']);
  assert.equal(V.withScope('chip:sid', 'mine'), 'source:local,share chip:sid');
  assert.equal(V.scopeQuery('online'), 'source:collection');
});

test('countsLine takes null', () => {
  assert.equal(V.countsLine(null), '');
});

test('listInitial matches the server order: letters (folded), other scripts, then #', () => {
  assert.equal(V.listInitial('Ångström'), 'A');
  assert.equal(V.listInitial('abba'), 'A');
  assert.equal(V.listInitial('  zed'), 'Z');
  assert.equal(V.listInitial('Łódź'), 'L');
  assert.equal(V.listInitial('Øresund'), 'O');
  assert.equal(V.listInitial('Émile'), 'E');
  assert.equal(V.listInitial('日本'), '');
  assert.equal(V.listInitial('Ωmega'), '');
  assert.equal(V.listInitial('1999'), '#');
  assert.equal(V.listInitial('!cyke'), '#');
  assert.equal(V.listInitial('$4753'), '#');
  assert.equal(V.listInitial(''), '#');
  assert.equal(V.listInitial(null), '#');
});
