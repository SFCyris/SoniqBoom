// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// sw.js and content-hashed stylesheets (E8): install precaches the hashed URL
// the served shell names for each precached file — modules from its import
// map, stylesheets from their links — and a newly cached version of a module
// or a stylesheet replaces the older ones.  The REAL _shellModuleUrls, cut
// from sw.js.
// Run: node --test tests/js/sw_hashed_css.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { resolve, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

const SW = readFileSync(resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend/sw.js'), 'utf8');
const cut = (start) => {
  const at = SW.indexOf(start);
  assert.ok(at >= 0, start);
  const end = SW.indexOf('\n}\n', at);
  return SW.slice(at, end + 2);
};
const PRECACHE = /const SHELL_PRECACHE = (\[[\s\S]*?\]);/.exec(SW)[1];

function shellUrls(html, { status = 200, redirected = false } = {}) {
  const put = [];
  const fetch = async () => ({ status, redirected, clone() { return this; }, text: async () => html });
  const cache = { put: async (k) => { put.push(k); }, delete: async () => {} };
  const fn = new Function('fetch', 'Request', `const SHELL_PRECACHE = ${PRECACHE}; ${cut('async function _shellModuleUrls(cache) {')}; return _shellModuleUrls;`)(
    fetch, function Request(u) { this.url = u; });
  return fn(cache).then((urls) => ({ urls, put }));
}

test('install precaches the hashed stylesheet and module URLs the shell names', async () => {
  const html = '<head><script type="importmap">{"imports":{"/assets/js/player.js":"/assets/js/player.js?v=aaaa11112222"}}</script>'
    + '<link rel="stylesheet" href="/assets/css/app.css?v=bbbb33334444">'
    + "<link rel='stylesheet' href='/assets/css/other.css?v=cccc'></head>";
  const { urls, put } = await shellUrls(html);
  assert.ok(urls.includes('/assets/css/app.css?v=bbbb33334444'), 'the hashed app.css');
  assert.ok(!urls.includes('/assets/css/app.css'), 'not the bare one');
  assert.ok(urls.includes('/assets/js/player.js?v=aaaa11112222'));
  assert.ok(urls.includes('/assets/js/library.js'), 'not in the map: the bare path');
  assert.ok(!urls.includes('/'), '/ is cached from the answer itself');
  assert.deepEqual(put, ['/']);
});

test('an older shell (hand-set ?v=N on the stylesheet) still maps; no shell: bare paths', async () => {
  const { urls } = await shellUrls('<link rel="stylesheet" href="/assets/css/app.css?v=160">');
  assert.ok(urls.includes('/assets/css/app.css?v=160'));
  const { urls: none } = await shellUrls('', { status: 503 });
  assert.ok(none.includes('/assets/css/app.css') && none.includes('/assets/js/player.js'));
});

test('a newly cached stylesheet version drops the older ones; the cache version moved', () => {
  // (only a copy the server marks the file's current hash: sw_fallback.test.mjs runs it)
  assert.match(SW, /const hashed = versioned && \/\^\\\/assets\\\/\(js\|css\)\\\/\/\.test\(path\);/);
  assert.match(SW, /await cache\.put\(key, copy\);\s*if \(hashed\) await _dropOtherVersions\(cache, url\);/);
  assert.match(SW, /urls\.filter\(\(u\) => u\.includes\('\?v='\)\)\s*\.map\(\(u\) => _dropOtherVersions\(cache, new URL\(u, self\.location\.origin\)\)\)/);
  const v = Number(/const SHELL_VERSION = 'v(\d+)';/.exec(SW)[1]);
  assert.ok(v >= 338, 'SHELL_VERSION bumped for the new cache keys');
});
