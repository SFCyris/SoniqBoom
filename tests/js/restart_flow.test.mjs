// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The restart overlay's wait for the restarted server (soniqboom/frontend/js/
// restart.js, ``[restart-core:begin]``), run on a fake clock against a fake
// /api/health timeline: the old run keeps answering for a while after the
// restart's reply, so an answer counts only with a new ``started``, after the
// server was seen down, or (an upgrade) with the new version; no give-up of
// its own; the old run answering 30 s means it didn't restart.
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const SRC = readFileSync(resolve(dirname(fileURLToPath(import.meta.url)),
  '../../soniqboom/frontend/js/restart.js'), 'utf8');
const m = SRC.match(/\/\/ \[restart-core:begin\][^\n]*\n([\s\S]*?)\/\/ \[restart-core:end\]/);
if (!m) throw new Error('restart-core region not found');
const core = new Function(`${m[1]}\nreturn { _pollUntilHealthy, _progressPct, _stillAfter };`)();

// A fake server: ``timeline`` is [[untilMs, answer], …] — answer 'refused',
// 'hang' (no answer: the probe's 5 s timer fires and aborts it), 'garbage' (a
// 200 whose body isn't JSON), 503, or { started, version } (a 200).  The
// clock moves only by sleeps (and a hang).
function fakeEnv(timeline) {
  let now = 0;
  const probes = [];
  let timers = [];
  const env = {
    now: () => now,
    sleep: async (ms) => { now += ms; },
    setTimer: (fn, ms) => { const t = { fn, at: now + ms }; timers.push(t); return t; },
    clearTimer: (t) => { timers = timers.filter((x) => x !== t); },
    fetch: async (url, opts) => {
      assert.equal(url, '/api/health');
      assert.equal(opts.cache, 'no-store');
      const a = (timeline.find(([until]) => now < until) || timeline[timeline.length - 1])[1];
      probes.push([now, a]);
      if (a === 'refused') throw new TypeError('Failed to fetch');
      if (a === 'hang') {
        const due = timers.filter((t) => t.at <= now + 60000).sort((x, y) => x.at - y.at)[0];
        assert.ok(due, 'a probe without a timeout would hang for ever');
        now = due.at;
        due.fn();
        assert.equal(opts.signal?.aborted, true);
        throw Object.assign(new Error('aborted'), { name: 'AbortError' });
      }
      if (a === 'garbage') return { ok: true, status: 200, json: async () => { throw new SyntaxError('bad'); } };
      if (typeof a === 'number') return { ok: false, status: a, json: async () => ({}) };
      return { ok: true, status: 200, json: async () => ({ status: 'ok', ...a }) };
    },
  };
  return { env, probes, at: () => now };
}

const OLD = { started: 1000.5, version: '2.5.0' };
const NEW = { started: 2000.25, version: '2.5.0' };
const HIDDEN = { started: null, version: null };     // (an anonymous LAN caller)

test('the old run answering at the first probe is not "back" (the early close)', async () => {
  // the old run answers 3 s (drain), then 26 s nothing, then the new run
  const f = fakeEnv([[3000, OLD], [29000, 'refused'], [Infinity, NEW]]);
  const out = await core._pollUntilHealthy({ since: OLD.started }, f.env);
  assert.equal(out, 'back');
  assert.ok(f.at() >= 29000, `resolved at ${f.at()} ms, before the new run answered`);
  assert.equal(f.probes.at(-1)[1], NEW);
});

test('without ``since`` (no reply): an answer counts only after the server was seen down', async () => {
  const f = fakeEnv([[3000, OLD], [5000, 503], [20000, 'refused'], [Infinity, NEW]]);
  const out = await core._pollUntilHealthy({}, f.env);
  assert.equal(out, 'back');
  assert.ok(f.at() >= 20000, `resolved at ${f.at()} ms`);
});

test('a new ``started`` is "back" without a down phase', async () => {
  const f = fakeEnv([[2000, OLD], [Infinity, NEW]]);
  const out = await core._pollUntilHealthy({ since: OLD.started }, f.env);
  assert.equal(out, 'back');
  assert.ok(f.at() >= 2000 && f.at() < 3000, `resolved at ${f.at()} ms`);
});

test('a caller that is not shown ``started`` falls back to the down phase', async () => {
  const f = fakeEnv([[4000, HIDDEN], [9000, 'refused'], [Infinity, HIDDEN]]);
  const out = await core._pollUntilHealthy({ since: OLD.started }, f.env);
  assert.equal(out, 'back');
  assert.ok(f.at() >= 9000);
});

test('a start slower than 60 s neither gives up nor reloads (no timeout of its own)', async () => {
  const f = fakeEnv([[1000, OLD], [200000, 'refused'], [Infinity, NEW]]);
  const out = await core._pollUntilHealthy({ since: OLD.started }, f.env);
  assert.equal(out, 'back');
  assert.ok(f.at() >= 200000);
  // past 3 min the probes slow to one every 2 s
  const late = f.probes.filter(([t]) => t > 182000).map(([t]) => t);
  for (let i = 1; i < late.length; i++) assert.equal(late[i] - late[i - 1], 2000);
});

test('the old run answering 30 s is "not-restarted"', async () => {
  const f = fakeEnv([[Infinity, OLD]]);
  const out = await core._pollUntilHealthy({ since: OLD.started }, f.env);
  assert.equal(out, 'not-restarted');
  assert.ok(f.at() >= 30000 && f.at() < 32000, `gave up at ${f.at()} ms`);
});

test('a 15 s drain (the source restart waiting out a merge) is not "not-restarted"', async () => {
  const f = fakeEnv([[15500, OLD], [16000, 503], [40000, 'refused'], [Infinity, NEW]]);
  assert.equal(await core._pollUntilHealthy({ since: OLD.started }, f.env), 'back');
  assert.ok(f.at() >= 40000);
});

test('the upgrade: the new run counts, an explicit timeout still ends the wait', async () => {
  const up = { started: NEW.started, version: '2.6.0' };
  const f = fakeEnv([[3000, OLD], [Infinity, up]]);
  assert.equal(await core._pollUntilHealthy({ requireDown: true, version: '2.6.0',
                                              timeoutMs: 15 * 60 * 1000 }, f.env), 'back');
  assert.ok(f.at() >= 3000);
  const g = fakeEnv([[Infinity, 'refused']]);
  assert.equal(await core._pollUntilHealthy({ version: '2.6.0', timeoutMs: 60000 }, g.env), 'timeout');
  assert.ok(g.at() >= 60000 && g.at() < 62000);
});

test('the phases told to the overlay: stopping while the old run answers, then starting', async () => {
  const f = fakeEnv([[2000, OLD], [6000, 'refused'], [Infinity, NEW]]);
  const seen = [];
  await core._pollUntilHealthy({ since: OLD.started, onState: (s) => seen.push(s.phase) }, f.env);
  const runs = seen.filter((p, i) => p !== seen[i - 1]);
  assert.deepEqual(runs, ['stopping', 'starting', 'back']);
});

test('the bar: the start against the last one, capped at 95 %; none without an estimate', () => {
  assert.equal(core._progressPct(5000, null), null);
  assert.equal(core._progressPct(0, 26000), 0);
  assert.ok(Math.abs(core._progressPct(14000, 26000) - 50) < 0.01);   // (26 s + 2 s to load the code)
  assert.equal(core._progressPct(60000, 26000), 95);
  assert.equal(core._stillAfter(null), 180000);
  assert.equal(core._stillAfter(26000), 84000);          // 3 × 28 s
  assert.equal(core._stillAfter(1000), 30000);           // (no sooner than 30 s)
  assert.equal(core._stillAfter(120000), 180000);        // (no later than 3 min)
});

test('a probe with no answer (5 s) is not "down": the old run answering next is not "back"', async () => {
  // the upgrade (no ``since``): a stall while the old run drains, then it answers again
  const f = fakeEnv([[1000, OLD], [2000, 'hang'], [9000, OLD], [30000, 'refused'], [Infinity, NEW]]);
  assert.equal(await core._pollUntilHealthy({ version: '2.5.0', timeoutMs: 15 * 60 * 1000 }, f.env), 'back');
  assert.ok(f.at() >= 30000, `resolved at ${f.at()} ms`);
  // with ``since``: stall, then a 200 whose body didn't arrive whole
  const g = fakeEnv([[1000, OLD], [2000, 'hang'], [9000, 'garbage'], [12000, OLD], [20000, 'refused'], [Infinity, NEW]]);
  assert.equal(await core._pollUntilHealthy({ since: OLD.started }, g.env), 'back');
  assert.ok(g.at() >= 20000, `resolved at ${g.at()} ms`);
});

test('no ``since`` (the reply was lost): the first answer is the old run; one never stopping is "not-restarted"', async () => {
  const f = fakeEnv([[Infinity, OLD]]);
  assert.equal(await core._pollUntilHealthy({}, f.env), 'not-restarted');
  assert.ok(f.at() >= 30000 && f.at() < 32000);
  const g = fakeEnv([[4000, OLD], [9000, 'refused'], [Infinity, NEW]]);
  assert.equal(await core._pollUntilHealthy({}, g.env), 'back');
  assert.ok(g.at() >= 9000);
});

test('the upgrade to the version already running does not close at the old run\'s first answer', async () => {
  const f = fakeEnv([[5000, OLD], [12000, 'refused'], [Infinity, NEW]]);
  assert.equal(await core._pollUntilHealthy({ version: OLD.version, timeoutMs: 15 * 60 * 1000 }, f.env), 'back');
  assert.ok(f.at() >= 12000, `resolved at ${f.at()} ms`);
});

test('with a timeout of its own (the upgrade) the old run answering long is not a verdict', async () => {
  const f = fakeEnv([[Infinity, OLD]]);
  assert.equal(await core._pollUntilHealthy({ version: '2.6.0', timeoutMs: 120000 }, f.env), 'timeout');
  assert.ok(f.at() >= 120000);
});

test('the phase goes back to "stopping" when the old run answers after a refused probe', async () => {
  const f = fakeEnv([[2000, OLD], [3000, 503], [5000, OLD], [9000, 'refused'], [Infinity, NEW]]);
  const seen = [];
  await core._pollUntilHealthy({ since: OLD.started, onState: (s) => seen.push(s.phase) }, f.env);
  const runs = seen.filter((p, i) => p !== seen[i - 1]);
  assert.deepEqual(runs, ['stopping', 'starting', 'stopping', 'starting', 'back']);
});
