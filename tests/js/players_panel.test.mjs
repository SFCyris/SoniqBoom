// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Settings › About › Players: the words for each state of the server's check
// (update_notice.js playersView, GET /api/admin/update → ``players``).
// Run: node --test tests/js/players_panel.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const SRC = readFileSync(resolve(dirname(fileURLToPath(import.meta.url)),
  '../../soniqboom/frontend/js/update_notice.js'), 'utf8');
const a = SRC.indexOf('const _WIN_FINISH');
const d = SRC.indexOf('const _finishDo');
const b = SRC.indexOf('const _names = ');
const c = SRC.indexOf("const PLAYERS_KEY = ");
assert.ok(a >= 0 && d >= 0 && b > a && c > b);
const view = new Function(`${SRC.slice(a, SRC.indexOf('\n', a))}
${SRC.slice(d, SRC.indexOf('\n', d))}
${SRC.slice(b, c).replace('export function', 'function')}
return playersView;`)();

const base = { state: 'done', current: null, updated: [], failed: [], manual: [], pending: [], auto: true };
const sun = { key: 'sunvoxrender', label: 'SunVox', have: '' };

test('while it works', () => {
  assert.match(view({ ...base, state: 'waiting' }).status, /shortly after the start/);
  assert.equal(view({ ...base, state: 'checking' }).busy, true);
  const v = view({ ...base, state: 'updating', current: sun });
  assert.match(v.status, /^Updating sunvoxrender \(SunVox\)…/);
  assert.equal(v.busy, true);
  assert.equal(v.hint, '');
});

test('nothing to do, and what was done', () => {
  const v = view(base);
  assert.deepEqual([v.status, v.rows, v.hint, v.button, v.busy],
    ['All players are up to date.', [], '', 'Check players', false]);
  assert.equal(view({ ...base, updated: [sun] }).status, 'Updated: sunvoxrender (SunVox).');
});

test('a failed build says why and can be tried again', () => {
  const v = view({ ...base, failed: [{ ...sun, error: 'checksum mismatch', install: true }] });
  assert.equal(v.status, '1 player needs attention:');
  assert.deepEqual(v.rows, ['sunvoxrender (SunVox): not updated — checksum mismatch']);
  assert.equal(v.button, 'Try again');
  assert.match(v.hint, /install\.sh/);
  assert.match(view({ ...base, failed: [{ ...sun, error: 'x', install: true }] }, true).hint, /Repair/);
});

test('what needs install.sh is named with both versions', () => {
  const v = view({ ...base, updated: [sun],
    manual: [{ key: 'openmpt123', label: 'tracker modules', have: '0.8.0', want: '0.8.10' },
      { key: 'sc68', label: 'Atari ST .sc68', have: '', want: '2.2.1' }] });
  assert.equal(v.status, 'Updated: sunvoxrender (SunVox). 2 players need attention:');
  assert.deepEqual(v.rows, ['openmpt123 (tracker modules): 0.8.0 — this version of SoniqBoom uses 0.8.10',
    'sc68 (Atari ST .sc68): not installed — this version of SoniqBoom uses 2.2.1']);
  assert.match(v.hint, /run bash install\.sh/);
});

test('switched off, it offers to update', () => {
  const v = view({ ...base, auto: false, pending: [sun, { ...sun, key: 'mlrender', have: 'older' }] });
  assert.equal(v.button, 'Update players now');
  assert.deepEqual(v.rows, ['sunvoxrender (SunVox): not installed', 'mlrender (SunVox): an older version']);
});

test('what install.sh would not help with does not point there', () => {
  const v = view({ ...base, failed: [{ ...sun, error: 'offline mode is on', install: false }] });
  assert.equal(v.hint, '');
  assert.equal(v.button, 'Try again');
});

test('an interrupted or failed check never says all is up to date', () => {
  assert.match(view({ ...base, state: 'stopped' }).status, /interrupted/);
  assert.match(view({ ...base, state: 'error', error: 'disk full' }).status, /couldn't be checked: disk full/);
  assert.equal(view({ ...base, manual: [{ key: 'zxtune123', label: 'x', have: "doesn't start", want: '' }] }).rows[0],
    "zxtune123 (x): doesn't start");
});

test('one notice per set of players left over, none for what admins need not do', () => {
  const src = SRC.slice(c, SRC.indexOf('function _renderPlayers('));
  const kept = {}; const shown = [];
  const toast = new Function('_ls', 'Toast', `${src}\nreturn _toastPlayers;`)(
    (k, v) => (v === undefined ? kept[k] : (kept[k] = v)), { error: (m) => shown.push(m) });
  toast({ players: { ...base, failed: [{ ...sun, error: 'offline mode is on', install: false }] } });
  toast({ players: { ...base, state: 'updating', manual: [sun] } });
  toast(null);
  assert.equal(shown.length, 0);
  const left = { players: { ...base, manual: [{ key: 'uade123', label: 'Amiga', have: '3.0', want: '3.05' }] } };
  toast(left); toast(left);
  assert.deepEqual(shown, ['Players that need attention: uade123. See Settings \u203a About.']);
  toast({ players: { ...base, failed: [{ ...sun, error: 'checksum mismatch', install: true }] } });
  assert.equal(shown.length, 2);
});
