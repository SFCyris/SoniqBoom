// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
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

// ── WSL (Windows): a folder on a Windows drive, the Windows Music offer ──────

const ROW = slice('function renderDirRow(', 'async function scanDir(');
const SUGGEST = slice('function _renderDirSuggestion(', '// ── FTP Connection Pools');

function rowHarness() {
  const rows = [];
  const el = () => ({
    className: '', dataset: {}, innerHTML: '', classList: { add() {} },
    querySelector: () => ({ addEventListener() {} }),
  });
  const env = {
    document: { createElement: el, activeElement: null },
    window: { __sbConfig: {} },
    esc: (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;'),
    openAliasDialog() {}, reconnectShare() {}, scanDir() {}, removeShare() {}, removeDir() {},
  };
  const renderDirRow = new Function(...Object.keys(env), `${ROW}\nreturn renderDirRow;`)(
    ...Object.values(env));
  return (d) => {
    renderDirRow({ appendChild: (r) => rows.push(r) }, d);
    return rows.at(-1).innerHTML;
  };
}

test('a folder on a Windows drive says it is checked every N min, never "retried"', () => {
  const render = rowHarness();
  const html = render({ path: '/mnt/c/Users/Ana/Music', track_count: 3,
    watch: { state: 'polled', reason: 'Windows drive', polling: true, poll_interval_s: 300 } });
  assert.match(html, /<span class="admin-dir-note" title="On a Windows drive: changes are found by a check every 5 min\.">Windows drive \u2014 checked every 5 min<\/span>/);
  assert.doesNotMatch(html, /retried|Not watched|admin-dir-why/);
  // a stretched interval (20 × a long rescan)
  assert.match(render({ path: '/mnt/d/M', watch: { state: 'polled', poll_interval_s: 1800 } }),
    /checked every 30 min/);
});

test('the other watch states are as before', () => {
  const render = rowHarness();
  const retry = render({ path: '/m', watch: { state: 'retrying', reason: 'inotify watch limit reached',
    polling: true, poll_interval_s: 900 } });
  assert.match(retry, />Not watched — rescanned every 15 min</);
  assert.match(retry, /<span class="admin-dir-why">inotify watch limit reached\. Watching is retried automatically\.<\/span>/);
  assert.doesNotMatch(retry, /Windows drive/);
  const watching = render({ path: '/m', watch: { state: 'watching', polling: false, poll_interval_s: null } });
  assert.doesNotMatch(watching, /admin-dir-note/);
});

function suggestHarness() {
  const code = { tag: 'code', textContent: '' };
  const span = { dataset: {}, children: ['Your music is mounted at ', code, ' in this container.'],
    replaceChildren(...c) { this.children = c; } };
  const btn = { textContent: 'Add', onclick: null };
  const box = { hidden: true,
    querySelector: (sel) => (sel === 'span' ? span : sel === 'button' ? btn
      : sel === 'code' ? span.children.find((c) => c && c.tag === 'code') : null) };
  const env = {
    document: { getElementById: (id) => (id === 'admin-dir-suggest' ? box : { value: '' }),
      createElement: (tag) => ({ tag, textContent: '' }) },
    _addLocalDir() {},
  };
  const fn = new Function(...Object.keys(env), `${SUGGEST}\nreturn _renderDirSuggestion;`)(
    ...Object.values(env));
  const text = () => span.children.map((c) => (typeof c === 'string' ? c : c.textContent)).join('');
  return { fn, box, btn, text };
}

test('the container offer reads as before; a Windows install names the Windows Music folder', () => {
  let h = suggestHarness();
  h.fn('/music');
  assert.equal(h.text(), 'Your music is mounted at /music in this container.');
  assert.equal(h.btn.textContent, 'Add /music');
  assert.equal(h.box.hidden, false);
  h = suggestHarness();
  h.fn('/mnt/c/Users/Ana/Music', 'windows');
  h.fn('/mnt/c/Users/Ana/Music', 'windows');                  // (a reload: not doubled)
  assert.equal(h.text(), 'Your Windows Music folder: /mnt/c/Users/Ana/Music');
  assert.equal(h.btn.textContent, 'Add /mnt/c/Users/Ana/Music');
  h.fn(null);
  assert.equal(h.box.hidden, true);
  // The page's own sentence (index.html) is unchanged.
  assert.match(HTML, /<span>Your music is mounted at <code><\/code> in this container\.<\/span>/);
  assert.match(SRC, /const \{ dirs, removing = \[\], suggest = null, suggest_kind = null,\s+windows_paths: winPaths = false \} = await dirsRes\.json\(\);\s+_dirWinPaths = !!winPaths;/);
  assert.match(SRC, /_renderDirSuggestion\(suggest, suggest_kind\);/);
});

test('Browse… sends a folder typed the Windows way only when the server reads them', () => {
  const start = SRC.indexOf("document.getElementById('btn-admin-browse-dir')?.addEventListener");
  const handlerSrc = SRC.slice(start, SRC.indexOf('\n});\n', start) + 4);
  const winTyped = SRC.match(/const _WIN_TYPED = (\/.*\/);\n/)[1];
  const run = (typed, winPaths) => {
    const sent = [];
    let handler = null;
    const els = {
      'btn-admin-browse-dir': { addEventListener: (_, f) => { handler = f; } },
      'admin-dir-browse': { hidden: true },
      'admin-add-path': { value: typed },
    };
    const env = {
      document: { getElementById: (id) => els[id] },
      _closeDirBrowser() {}, _browseDir: (p) => sent.push(p),
      _dirWinPaths: winPaths, _WIN_TYPED: new Function(`return ${winTyped};`)(),
    };
    new Function(...Object.keys(env), handlerSrc)(...Object.values(env));
    handler();
    return sent[0];
  };
  for (const t of ['C:\\Music', 'c:/Music', '"C:\\Users\\Ana\\Music"', 'D:', '\\\\nas\\music']) {
    assert.equal(run(t, true), t, t);
    assert.equal(run(t, false), '', t);                        // (not a WSL server: as before)
  }
  for (const t of ['Music', 'C:Music', '']) assert.equal(run(t, true), '', t);
  assert.equal(run('/home/x', false), '/home/x');
  assert.equal(run('~/Music', true), '~/Music');
});
