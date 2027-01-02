// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The one list of Subsonic apps (soniqboom/frontend/js/subsonic_clients.js):
// exactly one tested (Amperfy, 2026-10-30), the rest "reported compatible",
// names only, and the text the Services hint uses.
// Run: node --test tests/js/subsonic_clients.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { SUBSONIC_CLIENTS, clientsWithStatus, clientsByPlatform, clientsLine, PLATFORM_LABELS }
  from '../../soniqboom/frontend/js/subsonic_clients.js';

test('exactly one tested client: Amperfy on iOS, 2026-10-30', () => {
  const tested = clientsWithStatus('tested');
  assert.equal(tested.length, 1);
  assert.deepEqual({ ...tested[0], platforms: [...tested[0].platforms] },
                   { name: 'Amperfy', platforms: ['ios'], status: 'tested', tested_on: '2026-10-30' });
});

test('the reported ones, in order; every entry well formed; no store links', () => {
  assert.deepEqual(clientsWithStatus('reported').map((c) => c.name),
    ['DSub', 'Substreamer', 'play:Sub', 'Symfonium', 'Tempo', 'Feishin', 'Sublime Music']);
  for (const c of SUBSONIC_CLIENTS) {
    assert.ok(['tested', 'reported'].includes(c.status));
    assert.ok(c.platforms.length && c.platforms.every((p) => p in PLATFORM_LABELS), c.name);
    assert.ok(!JSON.stringify(c).includes('http'), c.name);
    assert.ok(Object.isFrozen(c) && Object.isFrozen(c.platforms));
  }
  assert.ok(Object.isFrozen(SUBSONIC_CLIENTS));
});

test('per platform: tested first; only platforms that have apps', () => {
  const groups = clientsByPlatform();
  assert.deepEqual(groups.map((g) => g.platform), ['ios', 'android', 'desktop']);
  assert.deepEqual(groups[0].clients.map((c) => c.name), ['Amperfy', 'Substreamer', 'play:Sub']);
  assert.deepEqual(groups[1].clients.map((c) => c.name), ['DSub', 'Substreamer', 'Symfonium', 'Tempo']);
  assert.deepEqual(clientsByPlatform([{ name: 'X', platforms: ['desktop'], status: 'reported' }])
    .map((g) => g.platform), ['desktop']);
});

test('the hint line names every app, tested first', () => {
  assert.equal(clientsLine(),
    'Amperfy, DSub, Substreamer, play:Sub, Symfonium, Tempo, Feishin, Sublime Music');
});
