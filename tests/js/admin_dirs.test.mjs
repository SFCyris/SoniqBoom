// SPDX-FileCopyrightText: 2026 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Settings → Library → Music Folders (soniqboom/frontend/js/admin.js), run
// outside a browser on the shipped functions: a refused folder (or Undo) shows
// the server's reason, not "Network error."; Enter in the path field adds; the
// add controls come before the list (index.html).
// Run: node --test tests/js/admin_dirs.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const FE = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend');
const SRC = readFileSync(resolve(FE, 'js/admin.js'), 'utf8');
const HTML = readFileSync(resolve(FE, 'index.html'), 'utf8');
const slice = (from, to) => {
  const a = SRC.indexOf(from), b = SRC.indexOf(to, a + from.length);
  assert.ok(a >= 0 && b > a, `${from} … ${to} not found`);
  return SRC.slice(a, b);
};

// The shipped code: api() + _apiErrText, undoRemoval, _addLocalDir.
const CODE = slice('async function api(', '// ── Stats')
  + slice('async function undoRemoval(', '/** Turn ``row``')
  + slice('async function _addLocalDir(', "document.getElementById('btn-admin-add-dir').addEventListener");

function harness(fetchImpl) {
  const els = {
    'admin-add-path': { value: '' }, 'admin-add-alias': { value: '' },
    'admin-scan-zips': { checked: true }, 'btn-admin-add-dir': { disabled: false },
  };
  const msgs = [], calls = [];
  const env = {
    document: { getElementById: (id) => els[id] || null, dispatchEvent: () => {} },
    fetch: async (url, opts) => { calls.push([url, opts]); return fetchImpl(url, opts); },
    showMsg: (id, text, type) => msgs.push([id, text, type]),
    loadDirs: async () => {}, loadStats: async () => {}, pollScanDone: () => {},
    pollRemovals: () => { calls.push(['poll']); }, _closeDirBrowser: () => {},
    CustomEvent: class { constructor(t) { this.type = t; } },
  };
  const fn = new Function(...Object.keys(env),
    `${CODE}\nreturn { _addLocalDir, undoRemoval };`)(...Object.values(env));
  return { ...fn, els, msgs, calls };
}

const answer = (status, body) => async () => new Response(JSON.stringify(body), {
  status, headers: { 'Content-Type': 'application/json' } });

test('a refused folder shows the server’s reason, and Add is usable again', async () => {
  const h = harness(answer(400, { detail: 'Directory not found: /musci' }));
  h.els['admin-add-path'].value = '/musci';
  await h._addLocalDir();
  assert.deepEqual(h.msgs.at(-1), ['admin-dir-msg', 'Directory not found: /musci', 'err']);
  assert.equal(h.els['btn-admin-add-dir'].disabled, false);
  assert.equal(h.els['admin-add-path'].value, '/musci');          // (kept to correct)
});

test('only a request that never reached the server says "Network error."', async () => {
  const h = harness(async () => { throw new TypeError('Failed to fetch'); });
  h.els['admin-add-path'].value = '/music';
  await h._addLocalDir();
  assert.deepEqual(h.msgs.at(-1), ['admin-dir-msg', 'Network error.', 'err']);
});

test('an added folder clears the fields and says so', async () => {
  const h = harness(answer(200, { dirs: [] }));
  h.els['admin-add-path'].value = '/music';
  await h._addLocalDir();
  assert.deepEqual(h.msgs.at(-1), ['admin-dir-msg', 'Folder added: /music', 'ok']);
  assert.equal(h.els['admin-add-path'].value, '');
  const [url, opts] = h.calls[0];
  assert.equal(url, '/api/admin/dirs');
  assert.deepEqual(JSON.parse(opts.body), { path: '/music', scan_zips: true, alias: '' });
});

test('an empty path or an add already under way sends nothing', async () => {
  const h = harness(answer(200, {}));
  await h._addLocalDir();
  h.els['admin-add-path'].value = '/music';
  h.els['btn-admin-add-dir'].disabled = true;
  await h._addLocalDir();
  assert.equal(h.calls.length, 0);
});

test('Undo too late shows why, and the row follows the server', async () => {
  const h = harness(answer(409, { detail: 'Too late to undo: it is being removed.' }));
  const btn = { disabled: false };
  await h.undoRemoval('/music', btn);
  assert.deepEqual(h.msgs.at(-1), ['admin-dir-msg', 'Too late to undo: it is being removed.', 'err']);
  assert.ok(h.calls.some((c) => c[0] === 'poll'));
  assert.equal(btn.disabled, false);
});

test('Enter in the path or alias field adds the folder', () => {
  const wire = SRC.slice(SRC.indexOf("for (const id of ['admin-add-path', 'admin-add-alias'])"));
  assert.match(wire.slice(0, 400), /e\.key !== 'Enter' \|\| e\.isComposing[\s\S]*_addLocalDir\(\)/);
});

test('the add controls and Browse… come before the folder list', () => {
  const sec = HTML.slice(HTML.indexOf('<h3>Folders</h3>'), HTML.indexOf('admin-ftp-pool-section'));
  const at = (s) => { const i = sec.indexOf(s); assert.ok(i >= 0, s); return i; };
  assert.ok(at('id="admin-add-path"') < at('id="admin-dir-list"'));
  assert.ok(at('id="btn-admin-browse-dir"') < at('id="admin-dir-list"'));
  assert.ok(at('id="admin-dir-msg"') < at('id="admin-dir-list"'));
});

test('no dead "if (!res.ok)" after api() in the folder code', () => {
  const dirs = slice('async function loadDirs(', '// ── Remote Freshness section')
    + slice('async function pollRemovals(', '/** Turn ``row``') + CODE;
  assert.doesNotMatch(dirs, /if \(!res\.ok\)/);
  assert.doesNotMatch(SRC, /Settings → Online collections/);
});
