// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Settings redesign W3: rows (label, first sentence, "More"), Log's Show /
// Filter / Copy, Renderers' status summary, cache sizes with Apply and a
// confirm when lowered, the unsaved-changes bar on Discogs / IGDB /
// Watchtower / the remote cache, Users' "Add user" at the top and Sign-in
// folded, About's Updates, the rail badges, and Services read once on open.
// Run: node --test tests/js/settings_w3.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const FE = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend');
const read = (p) => readFileSync(resolve(FE, p), 'utf8');
const { splitHelp, setHelpOpen } = await import(resolve(FE, 'js/settings_rows.js'));
const { filterLogLines, lineLevel, copyText } = await import(resolve(FE, 'js/settings_log.js'));
const { rendererProblems, rendererSummary, cacheLowering, RENDERER_NAMES } =
  await import(resolve(FE, 'js/settings_status.js'));
const HTML = read('index.html');
const AD = read('js/admin.js');
const UN = read('js/update_notice.js');
const SSO = read('js/sso_settings.js');
const CSS = read('css/app.css');
const pane = (id) => {
  const a = HTML.indexOf(`id="tab-${id}"`);
  return HTML.slice(a, HTML.indexOf('<!-- Page:', a) > 0 ? HTML.indexOf('<!-- Page:', a) : HTML.indexOf('</template>', a));
};

// ── Rows ────────────────────────────────────────────────────────────────

test('splitHelp: the first sentence, then the rest; words unchanged', () => {
  assert.deepEqual(splitHelp('Lower uses less data. Music files above it are converted.'),
    { first: 'Lower uses less data.', rest: 'Music files above it are converted.' });
  // (no sentence end inside a number, a file name or "e.g.")
  assert.deepEqual(splitHelp('0.0 (bright) to 1.0 (dark). Default 0.5.'),
    { first: '0.0 (bright) to 1.0 (dark).', rest: 'Default 0.5.' });
  assert.deepEqual(splitHelp('Fall back to folder.jpg / cover.jpg as album art'),
    { first: 'Fall back to folder.jpg / cover.jpg as album art', rest: '' });
  assert.equal(splitHelp('Shows "Create account" on the sign-in page. New accounts are Read-only.').first,
    'Shows "Create account" on the sign-in page.');
  // a closing quote stays with its sentence
  assert.deepEqual(splitHelp('It says “Off.” Then it stops.'), { first: 'It says “Off.”', rest: 'Then it stops.' });
  // whitespace runs fold to one space; nothing else changes
  const t = 'One  two.\n   Three four. Five.';
  const s = splitHelp(t);
  assert.equal(`${s.first} ${s.rest}`, t.replace(/\s+/g, ' '));
});

test('setHelpOpen: aria-expanded, hidden, More / Less, its label', () => {
  const rest = { hidden: true };
  const attrs = { 'aria-controls': 'r1', 'aria-expanded': 'false' };
  const btn = {
    dataset: { what: 'Streaming quality' },
    textContent: 'More',
    ownerDocument: { getElementById: (id) => (id === 'r1' ? rest : null) },
    getAttribute: (k) => attrs[k] ?? null,
    setAttribute: (k, v) => { attrs[k] = String(v); },
  };
  setHelpOpen(btn);                         // toggle → open
  assert.equal(rest.hidden, false);
  assert.equal(attrs['aria-expanded'], 'true');
  assert.equal(btn.textContent, 'Less');
  assert.equal(attrs['aria-label'], 'Less about Streaming quality');
  setHelpOpen(btn);                         // toggle → closed
  assert.equal(rest.hidden, true);
  assert.equal(attrs['aria-expanded'], 'false');
  assert.equal(btn.textContent, 'More');
  setHelpOpen(btn, false);                  // explicit: stays closed
  assert.equal(rest.hidden, true);
});

test('no ⓘ tooltips are left: every help text is a visible .setting-desc after its label', () => {
  for (const [name, src] of [['index.html', HTML], ['sso_settings.js', SSO], ['admin.js', AD]]) {
    assert.doesNotMatch(src, /class="setting-info"/, name);
    assert.doesNotMatch(src, /data-tip=/, name);
  }
  assert.doesNotMatch(AD, /_wireSettingTips|_placeSettingTip/);
  assert.match(AD, /mountRowHelp\(adminPanel\);/);
  const descs = [...HTML.matchAll(/<p class="setting-desc"[^>]*>/g)];
  assert.ok(descs.length >= 60, `${descs.length} help texts`);
  // the row layout's class must not be Stations' .st-row
  assert.match(CSS, /\.admin-setting\.set-row \{/);
  assert.doesNotMatch(read('js/settings_rows.js'), /'st-row'/);
});

// ── Log ─────────────────────────────────────────────────────────────────

const LOG = [
  '2026-12-12 02:14:46 INFO  soniqboom — ready',
  '2026-12-12 02:14:47 WARNING soniqboom — ffmpeg is missing libvorbis',
  '2026-12-12 02:14:48 ERROR soniqboom.api — boom',
  'Traceback (most recent call last):',
  '  File "x.py", line 1',
  '2026-12-12 02:14:49 INFO  soniqboom.api.users — user signed in',
];

test('Log: Show narrows by level; a traceback stays with its line', () => {
  assert.equal(lineLevel(LOG[1]), 'WARNING');
  assert.equal(lineLevel(LOG[3]), null);
  assert.deepEqual(filterLogLines(LOG, { show: 'all' }), LOG);
  assert.deepEqual(filterLogLines(LOG, { show: 'warnings' }), LOG.slice(1, 5));
  assert.deepEqual(filterLogLines(LOG, { show: 'errors' }), LOG.slice(2, 5));
});

test('Log: an HTTP access line counts by its status (5xx an error, 4xx a warning)', () => {
  const acc = [
    '2026-12-12 02:15:00 INFO  uvicorn.access — 127.0.0.1:5000 - "GET /api/x HTTP/1.1" 200',
    '2026-12-12 02:15:01 INFO  uvicorn.access — 127.0.0.1:5000 - "GET /api/y HTTP/1.1" 404',
    '2026-12-12 02:15:02 INFO  uvicorn.access — 127.0.0.1:5000 - "POST /api/z HTTP/1.1" 502',
    '2026-12-12 02:15:03 INFO  soniqboom — "quoted" 500 is just words here',
    // (uvicorn's own format, in a log run.sh writes)
    'INFO:     127.0.0.1:51770 - "GET /api/tracks/x HTTP/1.1" 404 Not Found',
    'INFO:     127.0.0.1:51771 - "GET /api/y HTTP/1.1" 500 Internal Server Error',
    'INFO:     127.0.0.1:51772 - "GET /api/z HTTP/1.1" 200 OK',
  ];
  assert.equal(lineLevel(acc[4]), 'INFO');
  assert.deepEqual(filterLogLines(acc, { show: 'errors' }), [acc[2], acc[5]]);
  assert.deepEqual(filterLogLines(acc, { show: 'warnings' }), [acc[1], acc[2], acc[4], acc[5]]);
});

test('Log: Filter matches text in an entry, case-insensitive, with the level', () => {
  assert.deepEqual(filterLogLines(LOG, { text: 'SIGNED' }), [LOG[5]]);
  assert.deepEqual(filterLogLines(LOG, { text: 'x.py' }), LOG.slice(2, 5));
  assert.deepEqual(filterLogLines(LOG, { show: 'errors', text: 'signed' }), []);
  assert.deepEqual(filterLogLines(LOG, { text: '   ' }), LOG);
});

test('Log: Copy uses the select-and-copy fallback on plain http, synchronously', async () => {
  const calls = [];
  const ta = {
    value: '', style: {}, setAttribute() {}, focus() { calls.push('focus'); },
    select() { calls.push('select'); }, setSelectionRange() {}, remove() { calls.push('remove'); },
  };
  const doc = {
    body: { appendChild: () => calls.push('append') },
    activeElement: null,
    createElement: () => ta,
    execCommand: (c) => { calls.push(`exec:${c}`); return true; },
  };
  const was = globalThis.isSecureContext;
  globalThis.isSecureContext = false;
  try {
    const p = copyText('line 1\nline 2', doc);
    // (copied before the promise resolves: still inside the click)
    assert.deepEqual(calls, ['append', 'focus', 'select', 'exec:copy', 'remove']);
    assert.equal(ta.value, 'line 1\nline 2');
    assert.equal(await p, true);
  } finally { globalThis.isSecureContext = was; }
});

test('Log page: Show, Filter and Copy are there and wired', () => {
  const log = pane('log');
  assert.match(log, /<select id="log-show">[\s\S]*value="all"[^>]*>All<[\s\S]*value="warnings">Warnings and errors<[\s\S]*value="errors">Errors</);
  assert.match(log, /<input id="log-filter" type="search"/);
  assert.match(log, /<button id="btn-copy-logs" type="button"/);
  assert.match(AD, /getElementById\('btn-copy-logs'\)\?\.addEventListener\('click', \(\) => \{[\s\S]{0,200}copyText\(/);
  assert.match(AD, /getElementById\('log-filter'\)\?\.addEventListener\('input'/);
});

// ── Renderers ───────────────────────────────────────────────────────────

test('Renderers: problems and the summary line', () => {
  const ok = { installed: true, runs: true, version: '1' };
  const data = Object.fromEntries(RENDERER_NAMES.map((n) => [n, ok]));
  assert.deepEqual(rendererProblems(data), []);
  assert.equal(rendererSummary(24, 0), '24 engines: 24 ready.');
  data.ffmpeg = { installed: true, runs: true, fully_capable: false, missing: ['libvorbis'] };
  data.gme = { installed: false, path: null };
  data.sc68 = { installed: true, runs: false, path: '/x/sc68' };
  const p = rendererProblems(data);
  // (gme: an optional engine that is not installed — no problem, W4)
  assert.deepEqual(p.map(([n]) => n), ['ffmpeg', 'sc68']);
  assert.match(p[0][1], /missing: libvorbis/);
  assert.match(p[1][1], /fails to run/);
  assert.equal(rendererSummary(24, 1), '24 engines: 23 ready, 1 needs attention.');
  assert.equal(rendererSummary(24, 3), '24 engines: 21 ready, 3 need attention.');
  assert.equal(RENDERER_NAMES.length, 24);
  // every engine has its row in the grid
  for (const n of RENDERER_NAMES) assert.match(HTML, new RegExp(`id="renderer-icon-${n}"`), n);
});

test('Renderers page: summary on top, every engine and the paths folded', () => {
  const r = pane('renderers');
  assert.ok(r.indexOf('id="renderer-summary"') < r.indexOf('id="renderer-grid"'));
  assert.match(r, /<details id="renderer-all" class="settings-fold">\s*<summary>Show all engines<\/summary>\s*<div class="renderer-grid" id="renderer-grid">/);
  assert.match(r, /<details class="admin-section settings-fold settings-advanced" id="renderer-advanced">/);
  const adv = r.slice(r.indexOf('id="renderer-advanced"'));
  assert.match(adv, /id="setting-path-uade123"/);
  assert.match(adv, /id="btn-save-renderer-paths"/);
  assert.match(AD, /_setRailBadge\('renderers', 'attention', problems\.length \? 'needs attention' : null\)/);
});

// ── Cache sizes ─────────────────────────────────────────────────────────

test('cache sizes: lowering asks and names what goes; raising never asks', () => {
  const MB = 1024 * 1024;
  assert.equal(cacheLowering(4096 * MB, 8192 * MB, 3000 * MB), null);      // raising
  assert.equal(cacheLowering(4096 * MB, 4096 * MB, 3000 * MB), null);      // same
  assert.deepEqual(cacheLowering(4096 * MB, 1024 * MB, 3000 * MB), { freed: 1976 * MB });
  assert.deepEqual(cacheLowering(4096 * MB, 1024 * MB, 500 * MB), { freed: 0 });
  assert.deepEqual(cacheLowering(4096 * MB, 1024 * MB, null), { freed: null });
  // both sizes go through the confirm, with the amount
  const conv = AD.slice(AD.indexOf('async function _applyConvCacheSize()'), AD.indexOf('async function _applyRemoteCacheSize()'));
  assert.match(conv, /_confirmCacheLower\('conversion cache'/);
  const rc = AD.slice(AD.indexOf('async function _applyRemoteCacheSize()'));
  assert.match(rc.slice(0, 1500), /_confirmCacheLower\('remote cache'/);
  assert.match(rc.slice(0, 1500), /_putSettings\(\{ remote_cache_max_mb: raw \}\)/);
  assert.match(AD, /okLabel: freed > 0 \? `Lower and free \$\{_fmtBytes\(freed\)\}`/);
});

test('Storage: both sizes have Apply; the remote size is no instant row', () => {
  const st = pane('storage');
  assert.match(st, /id="setting-conv-cache-mb"[\s\S]{0,200}<button id="btn-conv-cache-apply"[^>]*>Apply</);
  assert.match(st, /id="setting-remote-cache-mb"[\s\S]{0,200}<button id="btn-remote-cache-apply"[^>]*>Apply</);
  const rows = AD.slice(AD.indexOf('const _SYSTEM_ROWS = {'));
  assert.doesNotMatch(rows.slice(0, rows.indexOf('\n};')), /setting-remote-cache-mb/);
  assert.match(AD, /_forms\.fill\('remotecache', \(\) => \{/);
  assert.match(AD, /getElementById\('btn-remote-cache-apply'\)\?\.addEventListener\('click', \(\) => _saveForm\('remotecache'\)\)/);
});

test('Backup: what a backup holds and what it does not', () => {
  const st = pane('storage');
  const has = st.match(/id="backup-contents">([\s\S]*?)<\/p>/)[1];
  for (const w of ['tracks', 'waveforms', 'ratings', 'plays', 'playlists', 'history',
    'list of music folders', 'radio favourites', 'account names']) assert.ok(has.includes(w), w);
  const not = st.match(/id="backup-not-contents">([\s\S]*?)<\/p>/)[1];
  for (const w of ['passwords or roles', 'network shares', 'sign-in details', 'cache']) assert.ok(not.includes(w), w);
});

// ── Unsaved forms ───────────────────────────────────────────────────────

test('Discogs, IGDB, Watchtower and the remote cache have the unsaved-changes bar', () => {
  const specs = AD.slice(AD.indexOf('const _FORM_SPECS = {'));
  for (const [key, field, btn] of [['discogs', 'setting-discogs-token', 'btn-discogs-save'],
    ['igdb', 'setting-igdb-client-secret', 'btn-igdb-save'],
    ['watchtower', 'setting-watchtower-url', 'btn-watchtower-save'],
    ['remotecache', 'setting-remote-cache-mb', 'btn-remote-cache-apply']]) {
    assert.match(specs, new RegExp(`${key}: \\{[^}]*'${field}'`), key);
    assert.match(AD, new RegExp(`getElementById\\('${btn}'\\)\\?\\.addEventListener\\('click', \\(\\) => _saveForm\\('${key}'\\)\\)`), btn);
  }
  // the save functions say whether the server took the values
  assert.match(AD, /async function _saveDiscogs\(\) \{[\s\S]*?ok = true;[\s\S]*?return ok;/);
  assert.match(AD, /async function _saveIgdb\(\) \{[\s\S]*?ok = true;[\s\S]*?return ok;/);
  assert.match(UN, /export async function saveWatchtower\(\) \{[\s\S]*?return true;[\s\S]*?return false;/);
  // Watchtower's address is refilled only through the guard (never over a typed one)
  assert.match(UN, /if \(wtUrl\) _fillHook\(\(\) => \{ wtUrl\.value = st\.watchtower\?\.url \|\| ''; \}\);/);
  assert.match(AD, /m\.setWatchtowerFill\(\(fn\) => _forms\.fill\('watchtower', fn\)\)/);
  // a form inside a fold opens it when shown
  assert.match(AD, /_openFolds\(spec\.barAfter\?\.\(\)\);/);
});

// ── Users ───────────────────────────────────────────────────────────────

test('Users: "Add user" at the top; Sign-in folded and opened by its links', () => {
  const u = pane('users');
  assert.ok(u.indexOf('id="btn-users-add"') < u.indexOf('id="users-list"'));
  assert.match(u, /<button type="button" id="btn-users-add" class="btn-secondary" aria-expanded="false" aria-controls="users-new-form">Add user<\/button>/);
  assert.match(u, /<form id="users-new-form"[^>]*hidden>/);
  assert.match(u, /<details class="admin-section settings-fold" id="sso-section">/);
  assert.doesNotMatch(u, /id="sso-section"[^>]*\bopen\b/);
  // an anchor inside a fold opens it (sign-in, public-address)
  const ga = AD.slice(AD.indexOf('function _goAnchor('));
  assert.match(ga.slice(0, 1500), /_openFolds\(el\)/);
  assert.match(CSS, /\.users-new-form\[hidden\] \{ display: none; \}/);
});

// ── About, badges, Services ─────────────────────────────────────────────

test('About: Version, Updates, Restart; the update badge', () => {
  const a = pane('about');
  const v = a.indexOf('<h3>Version</h3>'); const up = a.indexOf('<h3>Updates</h3>'); const r = a.indexOf('<h3>Restart</h3>');
  assert.ok(v > 0 && v < up && up < r, 'Version, then Updates, then Restart');
  assert.match(UN, /export function updateOffered\(st = _state\) \{\s*return !!\(st && st\.available && st\.latest && st\.skipped !== st\.latest\.version\);/);
  assert.match(UN, /new CustomEvent\('sb:update-state', \{ detail: \{ offered: updateOffered\(st\) \} \}\)/);
  assert.equal((UN.match(/^\s+_state = /gm) || []).length, 1, 'the state is kept only through _setState');
  assert.match(AD, /_setRailBadge\('about', 'update', offered \? 'update available' : null\)/);
  assert.match(AD, /document\.addEventListener\('sb:update-state'/);
  assert.match(CSS, /\.settings-rail-badge\[data-kind="attention"\]/);
});

test('Services is read once when Settings opens on it', () => {
  const op = AD.slice(AD.indexOf('async function open(opts) {'), AD.indexOf('function _resolveTarget('));
  assert.match(op, /if \(target !== 'services'\) loadServices\(\);/);
  assert.ok(op.indexOf("const target = pageOf(") < op.indexOf("if (target !== 'services') loadServices();"));
  assert.match(AD, /services: \(\) => \{?[^\n]*loadServices\(/);
});

test('folds: a <summary> is in the focus trap; a skipped update clears the badge before About is drawn', () => {
  assert.match(read('js/utils.js'), /'details > summary, '/);
  const sk = UN.slice(UN.indexOf('async function _skip('));
  assert.match(sk.slice(0, 400), /if \(\$\('about-update'\)\) _render\(st\);\s*else _setState\(st\);/);
  // the renderer badge check is not a second probe when Settings opens on Renderers
  assert.match(AD, /if \(target !== 'renderers'\) _checkRendererBadge\(\);/);
});

test('no title-only explanations left on the Settings buttons W3 names', () => {
  for (const id of ['btn-scan-pause', 'btn-scan-stop', 'md-songdb-reset', 'md-demozoo-reset',
    'btn-hvsc-download-now', 'btn-rescan-sids', 'btn-hvsc-cleanup']) {
    const tag = HTML.match(new RegExp(`<button id="${id}"[^>]*>`))[0];
    assert.doesNotMatch(tag, /\btitle=/, id);
    const ref = tag.match(/aria-describedby="([\w-]+)"/);
    assert.ok(ref, `${id}: aria-describedby`);
    assert.match(HTML, new RegExp(`<p class="admin-hint" id="${ref[1]}">`), `${id}: visible help`);
  }
});
