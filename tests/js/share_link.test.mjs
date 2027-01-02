// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// share_link.js on the phone page (/m): it asks ui-config for the sharing
// switch as soon as it loads, so the first track sheet already offers
// "Share…" (the desktop reads the switch from app.js's ui-config instead and
// sends no request of its own).
// Run: node --test tests/js/share_link.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import * as nodeModule from 'node:module';

const HOOKS = typeof nodeModule.registerHooks === 'function';
const skip = HOOKS ? false : 'needs node:module registerHooks (Node 22.15 or later)';
const STUBS = {
  './auth.js': 'export const Auth = { user: { role: "edit" } };',
  './utils.js': 'export const Toast = { ok() {}, error() {}, info() {} };',
};
if (HOOKS) nodeModule.registerHooks({
  resolve(specifier, context, next) {
    if (context.parentURL && context.parentURL.includes('/share_link.js') && specifier in STUBS) {
      return { url: 'data:text/javascript,' + encodeURIComponent(STUBS[specifier]), shortCircuit: true };
    }
    return next(specifier, context);
  },
});

const SRC = new URL('../../soniqboom/frontend/js/share_link.js', import.meta.url).href;

async function load(pathname, sharing, tag) {
  const calls = [];
  globalThis.window = {};
  globalThis.location = { pathname };
  globalThis.document = { dispatchEvent() {}, addEventListener() {} };
  globalThis.fetch = async (url) => { calls.push(url); return { ok: true, json: async () => ({ sharing }) }; };
  const m = await import(`${SRC}?${tag}`);
  await new Promise((r) => setTimeout(r, 10));
  return { m, calls };
}

test('the phone asks at load: the first sheet already knows sharing is on', { skip }, async () => {
  const { m, calls } = await load('/m', true, 'phone-on');
  assert.deepEqual(calls, ['/api/ui-config']);
  assert.equal(m.sharingOn(), true);
  assert.equal(m.canShare(), true);
});

test('the phone with sharing off: no Share…', { skip }, async () => {
  const { m } = await load('/m/', false, 'phone-off');
  assert.equal(m.canShare(), false);
});

test('the desktop sends no request of its own (app.js has the switch)', { skip }, async () => {
  const { m, calls } = await load('/', true, 'desktop');
  globalThis.window.__sbConfig = { sharing: true };
  assert.deepEqual(calls, []);
  assert.equal(m.sharingOn(), true);
});
