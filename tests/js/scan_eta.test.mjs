// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The scan's rate and time left (soniqboom/frontend/js/scan_eta.js): Settings'
// progress line and the header badge's tooltip — "Scanning 42% — 113,400 /
// 270,000 · 38 files/s · about 1 h 10 min left", shown only once the smoothed
// rate is stable, never thrown by the unchanged files a root skips at once.
// Run: node --test tests/js/scan_eta.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { createScanRate, formatEta, formatRate, scanLine, feedScan, STABLE_MS }
  from '../../soniqboom/frontend/js/scan_eta.js';

// Samples every ``step`` ms at ``rate`` files/s from (n0, t0); returns the last (n, t).
function run(tr, { n0 = 0, t0 = 0, rate, secs, step = 2500 }) {
  let n = n0, t = t0;
  for (let k = 0; k <= (secs * 1000) / step; k++) {
    tr.sample(Math.round(n), t);
    n += (rate * step) / 1000;
    t += step;
  }
  return { n: Math.round(n - (rate * step) / 1000), t: t - step };
}

test('formats the time left', () => {
  assert.equal(formatEta(null), '');
  assert.equal(formatEta(59), 'less than a minute left');
  assert.equal(formatEta(300), 'about 5 min left');
  assert.equal(formatEta(4200), 'about 1 h 10 min left');
  assert.equal(formatEta(7200), 'about 2 h left');
  assert.equal(formatEta(3 * 86400), 'about 3 days left');
});

test('formats the rate', () => {
  assert.equal(formatRate(0), '');
  assert.equal(formatRate(38.2), '38 files/s');
  assert.equal(formatRate(4.25), '4.3 files/s');
  assert.equal(formatRate(1234.4), '1,234 files/s');
});

test('the line reads as in the brief, and paused / stopping without a rate', () => {
  const stub = { stableRate: () => 38, eta: () => 4200 };
  const s = { running: true, pct: 42, processed: 113400, total: 270000 };
  assert.equal(scanLine(s, stub, 0),
    'Scanning 42% — 113,400 / 270,000 · 38 files/s · about 1 h 10 min left');
  assert.equal(scanLine({ ...s, paused: true }, stub, 0), 'Paused at 42% — 113,400 / 270,000');
  assert.equal(scanLine({ ...s, stopping: true }, stub, 0), 'Stopping… 42% — 113,400 / 270,000');
  const unstable = { stableRate: () => 0, eta: () => null };
  assert.equal(scanLine(s, unstable, 0), 'Scanning 42% — 113,400 / 270,000');
});

test('nothing is shown until the rate has run 10 s, then a steady rate and its ETA', () => {
  const tr = createScanRate();
  let last = run(tr, { rate: 38, secs: 7.5 });
  assert.equal(tr.stableRate(last.t), 0, 'not stable before 10 s');
  assert.equal(tr.eta(last.n, 270000, last.t), null);
  last = run(tr, { n0: last.n + 95, t0: last.t + 2500, rate: 38, secs: 20 });
  const r = tr.stableRate(last.t);
  assert.ok(Math.abs(r - 38) < 1, `rate ${r}`);
  const eta = tr.eta(113400, 270000, last.t);
  assert.ok(Math.abs(eta - 156600 / 38) < 156600 / 38 * 0.03, `eta ${eta}`);
  assert.equal(formatEta(eta), 'about 1 h 9 min left');
});

test('the unchanged files counted at once (a jump) do not make the rate', () => {
  // first delta is the jump: seeds high, the next two steady samples start it again
  const tr = createScanRate();
  tr.sample(0, 0);
  tr.sample(200000, 2500);
  const last = run(tr, { n0: 200000 + 95, t0: 5000, rate: 38, secs: 30 });
  const r = tr.stableRate(last.t);
  assert.ok(r > 30 && r < 46, `rate after a first jump ${r}`);
  // a jump in the middle (the next root's skipped files) is left out
  tr.sample(last.n + 50000, last.t + 2500);
  const after = run(tr, { n0: last.n + 50000 + 95, t0: last.t + 5000, rate: 38, secs: 5 });
  const r2 = tr.stableRate(after.t);
  assert.ok(r2 > 30 && r2 < 46, `rate after a middle jump ${r2}`);
});

test('a real change of pace starts the rate again', () => {
  const tr = createScanRate();
  const last = run(tr, { rate: 400, secs: 30 });
  assert.ok(Math.abs(tr.stableRate(last.t) - 400) < 10);
  const slow = run(tr, { n0: last.n + 75, t0: last.t + 2500, rate: 30, secs: 5 });
  // restarted at 30 files/s — and not shown again until stable
  assert.ok(Math.abs(tr.rate - 30) < 3, `rate ${tr.rate}`);
  assert.equal(tr.stableRate(slow.t), 0);
  const later = run(tr, { n0: slow.n + 75, t0: slow.t + 2500, rate: 30, secs: 12 });
  assert.ok(Math.abs(tr.stableRate(later.t) - 30) < 3);
});

test('a pause, a stop or a new scan starts it again (the paused time is no rate)', () => {
  const tr = createScanRate();
  let last = run(tr, { rate: 50, secs: 30 });
  assert.ok(tr.stableRate(last.t) > 0);
  const s = { running: true, paused: true, processed: last.n, total: 99999 };
  feedScan(tr, s, last.t + 1000);
  assert.equal(tr.stableRate(last.t + 1000), 0);
  // resumed 10 min later: the gap isn't 0 files/s
  feedScan(tr, { ...s, paused: false }, last.t + 600000);
  last = run(tr, { n0: last.n + 125, t0: last.t + 602500, rate: 50, secs: STABLE_MS / 1000 + 5 });
  assert.ok(Math.abs(tr.stableRate(last.t) - 50) < 2, `rate ${tr.stableRate(last.t)}`);
  feedScan(tr, { running: true, stopping: true, processed: last.n, total: 99999 }, last.t + 2500);
  assert.equal(tr.stableRate(last.t + 2500), 0);
  feedScan(tr, null, last.t + 5000);
  tr.sample(10, last.t + 7500);          // a new scan: processed back to 10
  assert.equal(tr.rate, 0);
});

test('frames far apart (a slow share: one per 100 files) never show the jump as the rate', () => {
  const tr = createScanRate();
  tr.sample(0, 0);
  tr.sample(100000, 50000);                  // the skipped files, counted at once
  assert.equal(tr.stableRate(50000), 0, 'an unconfirmed first interval is no rate');
  tr.sample(100100, 100000);                 // 2 files/s: an outlier, left out
  assert.equal(tr.stableRate(100000), 0);
  tr.sample(100200, 150000);                 // second outlier: restarts at 2 files/s
  tr.sample(100300, 200000);                 // agrees: confirmed
  assert.equal(tr.stableRate(200000), 0);
  tr.sample(100400, 250000);
  assert.ok(Math.abs(tr.stableRate(250000) - 2) < 0.1, `rate ${tr.stableRate(250000)}`);
});
