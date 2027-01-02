// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The A–Z rail's target row in a group list (library.js region
// ``[az-target:begin]``, run as is), from the rows' keys (view_scope.js
// listInitial): letters-first lists (the server's Artists / Albums / …: A–Z,
// other scripts, the '#' names, a label row last) and lists sorted with the
// '#' names first (Folders, a name's albums) — there a letter with no row
// goes to the next letter, never back to the top.
// Run: node --test tests/js/az_rail_target.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { listInitial } from '../../soniqboom/frontend/js/view_scope.js';

const HERE = dirname(fileURLToPath(import.meta.url));
const SRC = readFileSync(resolve(HERE, '../../soniqboom/frontend/js/library.js'), 'utf8');
const m = SRC.match(/\/\/ \[az-target:begin\][^\n]*\n([\s\S]*?)\/\/ \[az-target:end\]/);
const _letterTarget = new Function(`${m[1]}; return _letterTarget;`)();
const LABEL = '\u0000';

// letters first: Abba, Band, Zed, 日本, !cyke, 1999, [No Artist]
const LF = ['Abba', 'Band', 'Zed', '日本', '!cyke', '1999'].map(listInitial).concat([LABEL]);
// '#' first (Folders: "♪ Tracks in this folder", then by lower()): ♪, 1999, Abba, Cello, Zed
const HF = ['♪ Tracks', '1999', 'Abba', 'Cello', 'Zed'].map(listInitial);

test('the keys of the fixtures', () => {
  assert.deepEqual(LF, ['A', 'B', 'Z', '', '#', '#', LABEL]);
  assert.deepEqual(HF, ['#', '#', 'A', 'C', 'Z']);
});

test('letters-first: a letter, the next letter, past Z the other names, # its rows', () => {
  assert.equal(_letterTarget(LF, 'A'), 0);
  assert.equal(_letterTarget(LF, 'C'), 2);              // (no C: Zed)
  assert.equal(_letterTarget(LF, '#'), 4);
  assert.equal(_letterTarget(['A', 'B', '#'], 'X'), 2); // (past the last letter: the '#' rows)
  assert.equal(_letterTarget(['A', 'B', LABEL], '#'), 2);   // (no '#' rows: the label row)
  assert.equal(_letterTarget(['A', 'B'], 'X'), -1);     // (nothing after: the caller goes to the end)
});

test('# names first (Folders): a letter with no row goes forward, never to the top', () => {
  assert.equal(_letterTarget(HF, 'B'), 3);              // Cello — not row 0 (the review's case)
  assert.equal(_letterTarget(HF, 'A'), 2);
  assert.equal(_letterTarget(HF, '#'), 0);
  assert.equal(_letterTarget(HF, 'Y'), 4);
});

test('_jumpToLetter uses it for the group rows', () => {
  assert.match(SRC, /const target = _letterTarget\(keys, ch\);\s*_groupVL\.scrollToIndex\(target >= 0 \? target : g\.items\.length - 1\);/);
});
