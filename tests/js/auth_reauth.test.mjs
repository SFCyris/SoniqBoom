// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// auth.js ``[auth-reauth:begin]`` (_promptReauth), run as is with stubs.
//
// A 401 from an early request while nobody has signed in on the page yet
// (the boot still waits on the STATE.ready it made) must not replace that
// promise — the boot would then wait forever after the sign-in — and must not
// show the card again (which takes the focus from the field being typed in).
// After a sign-in, a 401 (a session ending mid-use) shows the card and makes
// a new STATE.ready as before.
//
// Run: node --test tests/js/auth_reauth.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const SRC = readFileSync(process.env.SB_AUTH_JS || resolve(dirname(fileURLToPath(import.meta.url)),
  '../../soniqboom/frontend/js/auth.js'), 'utf8');
const region = (name) => {
  const m = SRC.match(new RegExp(`// \\[${name}:begin\\][^\\n]*\\n([\\s\\S]*?)// \\[${name}:end\\]`));
  if (!m) throw new Error(`${name} region not found`);
  return m[1];
};

// One page: its STATE as auth.js makes it at load, the boot awaiting STATE.ready.
function page({ signedInOnce = false } = {}) {
  const calls = { show: 0, status: 0 };
  const STATE = { user: signedInOnce ? { name: 'a' } : null, _readyResolve: null };
  STATE.ready = new Promise(res => { STATE._readyResolve = res; });
  if (signedInOnce) STATE._readyResolve = null;          // (the boot's sign-in answered it)
  const env = {
    STATE,
    _signedInOnce: signedInOnce,
    _syncUserChip: () => {},
    _show: () => { calls.show++; },
    _showUnavailable: () => {},
    fetch: async () => { calls.status++; return { status: 200, json: async () => ({}) }; },
    document: { activeElement: null, contains: () => false },
  };
  const make = new Function('env', `
    let { STATE, _signedInOnce, _syncUserChip, _show, _showUnavailable, fetch, document } = env;
    let _reauthInFlight = null;
    ${region('auth-reauth')}
    return { _promptReauth, signIn: (u) => { STATE._readyResolve?.(u); STATE._readyResolve = null; } };
  `);
  return { ...make(env), STATE, calls, bootReady: STATE.ready };
}

const tick = () => new Promise(r => setTimeout(r, 0));

test('an early 401 before any sign-in keeps the promise the boot awaits', async () => {
  const p = page();
  let booted = null;
  p.bootReady.then(u => { booted = u; });
  const reauth = p._promptReauth();
  assert.equal(p.STATE.ready, p.bootReady, 'STATE.ready must stay the boot\'s promise');
  assert.equal(p._promptReauth(), reauth, 'concurrent 401s share one wait');
  p.signIn({ name: 'demo' });                            // the card's sign-in (or setup)
  assert.deepEqual(await reauth, { name: 'demo' });
  await tick();
  assert.deepEqual(booted, { name: 'demo' }, 'the boot goes on after the sign-in');
});

test('an early 401 before any sign-in neither shows the card again nor re-reads the status', async () => {
  const p = page();
  p._promptReauth();
  await tick();
  assert.equal(p.calls.show, 0);
  assert.equal(p.calls.status, 0);
});

test('after a sign-in, a 401 shows the card and makes a new STATE.ready', async () => {
  const p = page({ signedInOnce: true });
  const before = p.STATE.ready;
  const reauth = p._promptReauth();
  await tick(); await tick();
  assert.notEqual(p.STATE.ready, before);
  assert.equal(p.calls.show, 1);
  assert.equal(p.calls.status, 1);
  p.signIn({ name: 'a' });
  assert.deepEqual(await reauth, { name: 'a' });
});
