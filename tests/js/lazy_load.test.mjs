// lazy_load.js: a failed lazy module load is tried again (under a new URL),
// asked-for loads have a retry budget, background (quiet) loads never use it.
import test from 'node:test';
import assert from 'node:assert/strict';
import { lazyModule, retryUrl, LAZY_RETRIES } from '../../soniqboom/frontend/js/lazy_load.js';

function fakeImporter(plan) {
  const urls = [];
  const importer = (url) => {
    urls.push(url);
    const ok = plan.shift();
    return ok ? Promise.resolve({ X: `mod#${urls.length}` }) : Promise.reject(new TypeError('fetch failed'));
  };
  return { urls, importer };
}

test('loaded once and shared; a success is kept', async () => {
  const { urls, importer } = fakeImporter([true]);
  const before = [];
  const load = lazyModule('./x.js', { pick: (m) => m.X, importer, before: () => before.push(1) });
  const [a, b] = await Promise.all([load(), load()]);
  assert.equal(a, 'mod#1'); assert.equal(b, 'mod#1');
  assert.equal(await load(), 'mod#1');
  assert.deepEqual(urls, ['./x.js']);
  assert.equal(before.length, 1);
});

test('a failed load is retried under a URL of its own, with onFail told', async () => {
  const { urls, importer } = fakeImporter([false, true]);
  const told = [];
  const load = lazyModule('./x.js', { pick: (m) => m.X, importer,
    onFail: (e, info) => told.push(info) });
  await assert.rejects(load());
  assert.deepEqual(told, [{ quiet: false, exhausted: false }]);
  assert.equal(await load(), 'mod#2');
  assert.equal(urls[0], './x.js');
  assert.match(urls[1], /\/x\.js\?try=1$/);
});

test('asked-for retries stop after the budget; exhausted is reported', async () => {
  const { urls, importer } = fakeImporter(Array(10).fill(false));
  const told = [];
  const load = lazyModule('./x.js', { importer, onFail: (e, info) => told.push(info.exhausted) });
  for (let i = 0; i < LAZY_RETRIES + 3; i++) await assert.rejects(load());
  assert.equal(urls.length, 1 + LAZY_RETRIES);                 // no fetch once spent
  assert.equal(told.at(-1), true);
  assert.equal(told[0], false);
});

test('quiet loads retry at most once per gap and never use the asked-for budget', async () => {
  let t = 0;
  const { urls, importer } = fakeImporter([false, false, false, true]);
  const load = lazyModule('./x.js', { pick: (m) => m.X, importer, quietGapMs: 30000, now: () => t });
  await assert.rejects(load({ quiet: true }));                 // attempt 1 fails at t=0
  t = 1000;
  for (let i = 0; i < 20; i++) await assert.rejects(load({ quiet: true }));   // within the gap: no fetch
  assert.equal(urls.length, 1);
  t = 31000;
  await assert.rejects(load({ quiet: true }));                 // attempt 2 (quiet)
  t = 70000;
  await assert.rejects(load({ quiet: true }));                 // attempt 3 (quiet)
  assert.equal(urls.length, 3);
  assert.equal(await load(), 'mod#4');                         // the asked-for budget is intact
});

test('retryUrl keeps the resolved URL and adds the try counter', () => {
  const u = new URL(retryUrl('./admin.js', 2));
  assert.equal(u.searchParams.get('try'), '2');
  assert.match(u.pathname, /\/admin\.js$/);
});
