// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The update notices (soniqboom/frontend/js/update_notice.js) on a server the
// Windows installer manages (GET /api/admin/update → ``windows: true``): what
// install.sh does there is the Start-menu entry "Finish update (Repair)".
// Without the key every text is as before.  Run on the shipped functions,
// outside a browser.
// Run: node --test tests/js/update_notice_windows.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const SRC = readFileSync(resolve(dirname(fileURLToPath(import.meta.url)),
  '../../soniqboom/frontend/js/update_notice.js'), 'utf8');
const slice = (from, to) => {
  const a = SRC.indexOf(from), b = SRC.indexOf(to, a + from.length);
  assert.ok(a >= 0 && b > a, `${from} … ${to} not found`);
  return SRC.slice(a, b);
};
const WORDS = slice("// What finishes it where the server can't", 'function _toastResult(');
const TOAST = slice('function _toastResult(', '// What the last upgrade');
const UPGRADE = slice('async function _upgrade()', 'async function _watchtower()');

const WIN = 'Start menu \u203a SoniqBoom \u203a Finish update (Repair)';

function words(st) {
  return new Function(`${WORDS}\nreturn _finishWords;`)()(st);
}

test('the three texts, as before without the key and with windows: false', () => {
  for (const st of [{}, { windows: false }, null]) {
    const w = words(st);
    assert.equal(w.toast, ' Run bash install.sh in the SoniqBoom folder to finish it.');
    assert.equal(w.pending('2.6.0'), 'Run bash install.sh in the SoniqBoom folder to finish the upgrade to 2.6.0.');
    assert.equal(w.confirm, ' This release also needs bash install.sh to be run afterwards '
      + '(new system packages or players).');
  }
});

test('a Windows install names the Start-menu entry', () => {
  const w = words({ windows: true });
  assert.equal(w.toast, ` Open ${WIN} to finish it.`);
  assert.equal(w.pending('2.6.0'), `Open ${WIN} to finish the upgrade to 2.6.0.`);
  assert.equal(w.confirm, ` This release also needs ${WIN} afterwards (new system packages or players).`);
  for (const t of [w.toast, w.pending('x'), w.confirm]) assert.doesNotMatch(t, /install\.sh/);
});

test('a server that updates its players itself asks for nothing, on any system', () => {
  for (const windows of [false, true]) {
    const w = words({ windows, players: { auto: true } });
    for (const t of [w.toast, w.confirm]) {
      assert.match(t, /players/);
      assert.doesNotMatch(t, /install\.sh|Repair/);
    }
    // (what it couldn't do is still named)
    assert.match(w.pending('2.6.0'), windows ? /Repair/ : /install\.sh/);
  }
  assert.match(words({ players: { state: 'none' } }).toast, /install\.sh/);
});

function toastHarness() {
  const shown = [];
  const env = {
    Toast: { ok: (m) => shown.push(['ok', m]), error: (m) => shown.push(['err', m]) },
    _ls: () => null, RESULT_KEY: 'k', _resultText: () => 'failed',
  };
  const fn = new Function(...Object.keys(env), `${WORDS}\n${TOAST}\nreturn _toastResult;`)(
    ...Object.values(env));
  return { fn, shown };
}

test('the result toast after an upgrade that needs install.sh', () => {
  const r = { status: 'ok', to: '2.6.0', finished: 1, needs_install: true };
  let h = toastHarness();
  h.fn({ result: r });
  assert.deepEqual(h.shown, [['ok', 'SoniqBoom was upgraded to 2.6.0. Run bash install.sh in the SoniqBoom folder to finish it.']]);
  h = toastHarness();
  h.fn({ result: r, windows: true });
  assert.deepEqual(h.shown, [['ok', `SoniqBoom was upgraded to 2.6.0. Open ${WIN} to finish it.`]]);
  h = toastHarness();
  h.fn({ result: { ...r, needs_install: false }, windows: true });
  assert.deepEqual(h.shown, [['ok', 'SoniqBoom was upgraded to 2.6.0.']]);
});

async function confirmText(st) {
  let asked = null;
  const env = {
    _state: st,
    _api: async (p) => (p === '/preflight' ? { needs_install: true } : {}),
    window: { __sbConfirm: async (m) => { asked = m; return false; } },
    _msg() {}, $: () => null,
  };
  const fn = new Function(...Object.keys(env), `${WORDS}\n${UPGRADE}\nreturn _upgrade;`)(
    ...Object.values(env));
  await fn();
  return asked;
}

test('the Upgrade question names what finishes it', async () => {
  const st = { version: '2.5.2', latest: { version: '2.6.0' } };
  assert.match(await confirmText(st), /This release also needs bash install\.sh to be run afterwards \(new system packages or players\)\.$/);
  const win = await confirmText({ ...st, windows: true });
  assert.ok(win.endsWith(` This release also needs ${WIN} afterwards (new system packages or players).`), win);
});

test('the pending line in Settings › About uses the same words', () => {
  assert.match(SRC, /_msg\(_finishWords\(st\)\.pending\(st\.result\.to\), 'info'\);/);
  assert.doesNotMatch(SRC.replace(WORDS, ''), /bash install\.sh/);   // (no other copy of the text)
});
