// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The words of an empty list (library.js region ``[empty-copy:begin]``, run
// as is): an empty library says so once — heading, one line, the admin's
// add-folder key — with "No music yet? Scene radio plays now ▶" under it
// unless the server is offline; a non-admin gets its own line and no key; an
// empty group list in a library with music says "No albums yet" (no key);
// a filter that matches nothing says so; the stray "Try adjusting your filter
// or search." only on an empty track list of a library with music.  Source
// checks: renderTracks and both group renders paint the copy (the
// KNOWN-ISSUES "text depends on the view before it" fix).
// Run: node --test tests/js/empty_library_copy.test.mjs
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
const { emptyCopy, EMPTY_RADIO_TEXT } = new Function(`${region('empty-copy')}; return { emptyCopy, EMPTY_RADIO_TEXT };`)();

test('an empty library, admin: one heading, one line, the key, Scene radio', () => {
  assert.deepEqual(emptyCopy({ libraryEmpty: true, admin: true }),
    { heading: 'Your library is empty', line: 'Add a music folder to get started.', cta: true, radio: true });
});

test('an empty library, another account: its own line, no add-folder key', () => {
  const c = emptyCopy({ libraryEmpty: true, admin: false });
  assert.equal(c.heading, 'No music for your account yet');
  assert.match(c.line, /An admin adds the music folders/);
  assert.equal(c.cta, false);
  assert.equal(c.radio, true);
});

test('offline mode: no Scene radio key (no internet radio)', () => {
  assert.equal(emptyCopy({ libraryEmpty: true, admin: true, offline: true }).radio, false);
  assert.equal(emptyCopy({ libraryEmpty: true, admin: false, offline: true }).radio, false);
  assert.equal(EMPTY_RADIO_TEXT, 'No music yet? Scene radio plays now \u25b6');
});

test('the stray "Try adjusting…" line never shows for an empty library', () => {
  for (const admin of [true, false]) for (const list of [null, 'albums']) {
    const c = emptyCopy({ libraryEmpty: true, admin, list });
    assert.doesNotMatch(c.line, /Try adjusting/, `${admin} ${list}`);
  }
});

test('group lists: the library-empty words while empty, else their own (no key)', () => {
  assert.equal(emptyCopy({ libraryEmpty: true, admin: true, list: 'albums' }).heading, 'Your library is empty');
  assert.deepEqual(emptyCopy({ libraryEmpty: false, admin: true, list: 'albums' }),
    { heading: 'No albums yet', line: '', cta: false, radio: false });
  assert.equal(emptyCopy({ list: 'artists' }).heading, 'No artists yet');
  assert.equal(emptyCopy({ list: 'entries' }).heading, 'Nothing here yet');     // (Discover & co)
  assert.deepEqual(emptyCopy({ list: 'genres', filtered: true }),
    { heading: 'No matches', line: 'Try another filter.', cta: false, radio: false });
});

test('an empty track list of a library with music keeps the neutral words', () => {
  assert.deepEqual(emptyCopy({ libraryEmpty: false, admin: true }),
    { heading: 'No tracks found', line: 'Try adjusting your filter or search.', cta: false, radio: false });
  assert.deepEqual(emptyCopy(), emptyCopy({ libraryEmpty: false }));
});

test('wiring: renderTracks and both group renders paint the copy; the key fires sb:play-scene-radio', () => {
  const rt = SRC.slice(SRC.indexOf('async function renderTracks('), SRC.indexOf('async function renderTracks(') + 4000);
  assert.match(rt, /_paintEmptyCopy\(emptyCopy\(\{ libraryEmpty: _showAddFolderCta, admin: _emptyAdmin\(\),/);
  for (const fn of ['function _renderGroupRows(', 'function _renderAlbumGrid(']) {
    const body = SRC.slice(SRC.indexOf(fn), SRC.indexOf(fn) + 900);
    assert.match(body, /_clearViewMessage\(\);\s*if \(!items\.length\) _paintGroupEmpty\(\);/, fn);
  }
  assert.match(SRC, /window\.dispatchEvent\(new CustomEvent\('sb:play-scene-radio'/);
  assert.match(SRC, /function _offlineMode\(\) \{ return window\.__sbConfig\?\.offline === true; \}/);
});
