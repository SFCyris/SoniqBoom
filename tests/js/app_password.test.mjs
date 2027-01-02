// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The app-password helper (soniqboom/frontend/js/app_password.js): the same
// rule as admin.js _randomSubsonicPassword, and PUT /api/me/subsonic-password
// with the login password, never throwing.
// Run: node --test tests/js/app_password.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { generateAppPassword, setAppPassword } from '../../soniqboom/frontend/js/app_password.js';

const ADMIN = readFileSync(new URL('../../soniqboom/frontend/js/admin.js', import.meta.url), 'utf8');

test('generateAppPassword: 24 characters of the unambiguous alphabet, as admin.js', () => {
  const abc = /const abc = '([^']+)';/.exec(ADMIN.slice(ADMIN.indexOf('function _randomSubsonicPassword')))[1];
  for (let i = 0; i < 50; i++) {
    const pw = generateAppPassword();
    assert.equal(pw.length, 24);
    assert.ok([...pw].every((c) => abc.includes(c)), pw);
  }
  assert.equal(generateAppPassword(8).length, 8);
  assert.notEqual(generateAppPassword(), generateAppPassword());
  // rejection sampling: bytes at or past the limit are skipped (unbiased)
  const limit = 256 - (256 % abc.length);
  let calls = 0;
  const pw = generateAppPassword(4, (n) => { calls++; return calls === 1
    ? Uint8Array.from([255, limit, 0, 1, ...new Array(n - 4).fill(255)])
    : Uint8Array.from(new Array(n).fill(2)); });
  assert.equal(pw, abc[0] + abc[1] + abc[2] + abc[2]);
});

test('setAppPassword: the request, and each answer', async () => {
  let seen = null;
  const ok = await setAppPassword('NEWpw23456789abcdefghjk', 'login-pw', { fetchImpl: async (url, init) => {
    seen = { url, init };
    return { ok: true, status: 200, json: async () => ({ user: { username: 'lis', subsonic_password: true } }) };
  } });
  assert.equal(seen.url, '/api/me/subsonic-password');
  assert.equal(seen.init.method, 'PUT');
  assert.equal(seen.init.credentials, 'same-origin');
  assert.deepEqual(JSON.parse(seen.init.body), { password: 'NEWpw23456789abcdefghjk', current_password: 'login-pw' });
  assert.deepEqual(ok, { ok: true, status: 200, user: { username: 'lis', subsonic_password: true }, error: null });
  const refused = await setAppPassword('x', '', { fetchImpl: async () => (
    { ok: false, status: 403, json: async () => ({ detail: 'Enter your current password.' }) }) });
  assert.deepEqual(refused, { ok: false, status: 403, user: null, error: 'Enter your current password.' });
  const odd = await setAppPassword('x', 'y', { fetchImpl: async () => (
    { ok: false, status: 502, json: async () => { throw new Error('html'); } }) });
  assert.deepEqual(odd, { ok: false, status: 502, user: null, error: 'Could not save (502).' });
  const down = await setAppPassword('x', 'y', { fetchImpl: async () => { throw new TypeError('net'); } });
  assert.equal(down.ok, false);
  assert.equal(down.status, 0);
});
