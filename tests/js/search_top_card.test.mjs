// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The search's Top result card (library.js region ``[search-top:begin]``,
// run as is) against the reply's ``top`` (P6 — PLAN §P6 / §5): a track
// {kind, id, title, artist, platform, year, why} or a game {kind, name,
// count}; anything else (null, absent, unknown kind, no title) is no card.
// Run: node --test tests/js/search_top_card.test.mjs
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
const { _validTop, searchTopModel } = new Function(`${region('search-top')}; return { _validTop, searchTopModel };`)();

test('a confident track: "Original · Rob Hubbard · C64 · 1985"', () => {
  const m = searchTopModel({ kind: 'track', id: 't1', title: 'Monty on the Run', artist: 'Rob Hubbard',
                             platform: 'C64', year: 1985, why: ['original', 'composer'] });
  assert.deepEqual(m, { kind: 'track', title: 'Monty on the Run', sub: 'Original \u00b7 Rob Hubbard \u00b7 C64 \u00b7 1985',
                        play: 'Play Monty on the Run', all: 'Show all versions' });
});

test('each part only when known; "Original" only when the reply says so', () => {
  assert.equal(searchTopModel({ kind: 'track', id: 1, title: 'X', artist: 'A', why: [] }).sub, 'A');
  assert.equal(searchTopModel({ kind: 'track', id: 1, title: 'X', year: 0, platform: '' }).sub, '');
  assert.equal(searchTopModel({ kind: 'track', id: 1, title: 'X', why: ['original'] }).sub, 'Original');
});

test('a game: its name and "Game · 12 tunes"', () => {
  assert.deepEqual(searchTopModel({ kind: 'game', name: 'Last Ninja', count: 12 }),
    { kind: 'game', title: 'Last Ninja', sub: 'Game \u00b7 12 tunes', play: 'Play Last Ninja', all: 'Show the game' });
  assert.equal(searchTopModel({ kind: 'game', name: 'Uridium', count: 1 }).sub, 'Game \u00b7 1 tune');
});

test('no card: null, absent, unknown kind, a track without id or title, a game without name', () => {
  for (const t of [null, undefined, 0, 'x', {}, { kind: 'album', name: 'x' }, { kind: 'track', title: 'X' },
                   { kind: 'track', id: 1, title: '  ' }, { kind: 'game', count: 3 }]) {
    assert.equal(searchTopModel(t), null, JSON.stringify(t));
    assert.equal(_validTop(t), null);
  }
});

test('wiring: the head ctx carries top; the card goes first in the panel; ▶ and "Show all" are handled', () => {
  assert.match(SRC, /top: _validTop\(head\.top\), topRow: null/);
  assert.match(SRC, /const html = _searchTopHtml\(ctx\) \+ searchNamesHtml\(names, composers\);/);
  assert.match(SRC, /if \(ctx\.top\) _showSearchNames\(ctx, null\);/);
  assert.match(SRC, /if \(tb\) \{ _onSearchTop\(ctx, tb\.dataset\.top\); return; \}/);
});

test('D17: the card only on the full results page — the 8-row preview (search.js) never reads ``top``', () => {
  const PREVIEW = readFileSync(resolve(HERE, '../../soniqboom/frontend/js/search.js'), 'utf8');
  assert.doesNotMatch(PREVIEW, /\.top\b|\['top'\]|scp-best|searchTopModel/);
});
