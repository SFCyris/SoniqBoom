// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The idle preload of the lazily loaded panels (soniqboom/frontend/js/
// lazy_panels.js, ``[preload-core:begin]``): its module list is exactly the
// static import closure of admin.js, trackinfo.js and stations.js minus
// app.js's, and the warm-up fetches (never imports) one module at a time,
// waits while the page is busy, and stops at the first failure.
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve, relative } from 'node:path';

const JS = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend/js');
const SRC = readFileSync(resolve(JS, 'lazy_panels.js'), 'utf8');
const m = SRC.match(/\/\/ \[preload-core:begin\][^\n]*\n([\s\S]*?)\/\/ \[preload-core:end\]/);
if (!m) throw new Error('preload-core region not found');
const core = new Function(`${m[1]}\nreturn { PRELOAD_LATER, warmModules, preloadAllowed };`)();

// Static imports / re-exports with a relative .js specifier (as the graph the
// browser loads before running a module).
const STATIC = /(?:^|[;\n}])\s*(?:import|export)\s+(?:[^'";]*?\sfrom\s+)?["'](\.{1,2}\/[^"']+\.js)["']/g;
function closure(roots, exclude = new Set()) {
  const seen = new Set();
  const stack = [...roots];
  while (stack.length) {
    const f = stack.pop();
    if (seen.has(f) || exclude.has(f) || !existsSync(f)) continue;
    seen.add(f);
    for (const mm of readFileSync(f, 'utf8').matchAll(STATIC)) stack.push(resolve(dirname(f), mm[1]));
  }
  return seen;
}

test('the list is the lazy panels\' static closure minus the boot\'s', () => {
  const eager = closure([resolve(JS, 'app.js')]);
  const want = new Set();
  for (const root of ['admin.js', 'trackinfo.js', 'stations.js']) {
    for (const f of closure([resolve(JS, root)], eager)) want.add(relative(JS, f));
  }
  assert.deepEqual([...core.PRELOAD_LATER].sort(), [...want].sort());
  assert.equal(new Set(core.PRELOAD_LATER).size, core.PRELOAD_LATER.length, 'no duplicates');
  for (const rel of core.PRELOAD_LATER) assert.ok(!eager.has(resolve(JS, rel)), `${rel} is in the boot graph`);
});

test('the lazy roots are still what app.js / lazy_panels.js load on first use', () => {
  const app = readFileSync(resolve(JS, 'app.js'), 'utf8');
  assert.match(app, /lazyModule\('\.\/admin\.js'/);
  assert.match(app, /lazyModule\('\.\/trackinfo\.js'/);
  assert.match(SRC, /lazyModule\('\.\/stations\.js'/);
});

function env({ fail = new Set(), busyFor = 0 } = {}) {
  const calls = [], slept = [];
  let busyLeft = busyFor;
  return {
    calls, slept,
    fetch: async (url, opts) => {
      calls.push([url, opts]);
      if (fail.has(url)) return { ok: false, status: 503, arrayBuffer: async () => new ArrayBuffer(0) };
      let read = false;
      const res = { ok: true, status: 200, arrayBuffer: async () => { read = true; return new ArrayBuffer(8); } };
      calls[calls.length - 1].push(() => read);
      return res;
    },
    busy: () => busyLeft-- > 0,
    sleep: async (ms) => { slept.push(ms); },
  };
}

test('warms every module in order, low priority, bodies read through', async () => {
  const e = env();
  const urls = ['/assets/js/a.js?v=1', '/assets/js/b.js?v=2', '/assets/js/c.js?v=3'];
  assert.equal(await core.warmModules(urls, e), 3);
  assert.deepEqual(e.calls.map((c) => c[0]), urls);
  for (const [, opts, read] of e.calls) {
    assert.equal(opts.priority, 'low');
    assert.equal(opts.credentials, 'same-origin');
    assert.equal(read(), true);
  }
});

test('stops at the first failure (an error answer or no answer)', async () => {
  const urls = ['/a.js', '/b.js', '/c.js'];
  const e = env({ fail: new Set(['/b.js']) });
  assert.equal(await core.warmModules(urls, e), 1);
  assert.deepEqual(e.calls.map((c) => c[0]), ['/a.js', '/b.js']);
  const e2 = env();
  e2.fetch = async (url) => { e2.calls.push([url]); throw new TypeError('Failed to fetch'); };
  assert.equal(await core.warmModules(urls, e2), 0);
  assert.equal(e2.calls.length, 1);
});

test('waits while busy (audio buffering), gives up after 2 min of it', async () => {
  const e = env({ busyFor: 3 });
  assert.equal(await core.warmModules(['/a.js'], e), 1);
  assert.deepEqual(e.slept, [1000, 1000, 1000]);
  const e2 = env({ busyFor: Infinity });
  assert.equal(await core.warmModules(['/a.js'], e2), 0);
  assert.equal(e2.calls.length, 0);
  assert.equal(e2.slept.length, 120);
});

test('Data Saver and 2G skip it', () => {
  assert.equal(core.preloadAllowed(undefined), true);
  assert.equal(core.preloadAllowed({ effectiveType: '4g' }), true);
  assert.equal(core.preloadAllowed({ effectiveType: '3g' }), true);
  assert.equal(core.preloadAllowed({ saveData: true, effectiveType: '4g' }), false);
  assert.equal(core.preloadAllowed({ effectiveType: '2g' }), false);
  assert.equal(core.preloadAllowed({ effectiveType: 'slow-2g' }), false);
});

test('the warm-up only fetches: no import(), no modulepreload in its code', () => {
  // (the whole idle-preload section: the core and preloadLater around it)
  const section = SRC.slice(SRC.indexOf('// ── Idle preload'));
  assert.ok(section.includes('export function preloadLater'));
  assert.doesNotMatch(section.replace(/^\s*\/\/.*$/gm, ''), /\bimport\s*\(|modulepreload/);
  // the URLs are the import map's (import.meta.resolve), or nothing is warmed
  assert.match(section, /import\.meta\.resolve\(`\.\/\$\{rel\}`\)/);
  assert.match(section, /typeof import\.meta\.resolve !== 'function'/);
});

test('waiting while busy is 2 min in all, not per module', async () => {
  let busy = 0;
  const e = env();
  e.busy = () => (busy++ % 2 === 0);          // busy before every module
  e.sleep = async () => {};
  const urls = Array.from({ length: 300 }, (_, i) => `/m${i}.js`);
  const n = await core.warmModules(urls, e);
  assert.equal(n, 120);
});
