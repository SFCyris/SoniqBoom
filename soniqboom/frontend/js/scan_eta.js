// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
/**
 * scan_eta.js — the scan's rate and time left (pure: no DOM; tests in
 * tests/js/scan_eta.test.mjs).  Fed the ``processed`` counts the scan
 * progress already carries (Settings' status poll, the header badge's
 * ``scan_progress`` frames).
 *
 * The rate is an EWMA over time (``TAU_MS``) of the files per second
 * between two samples.  A jump (the unchanged files a root skips are
 * counted at once) is no rate: a sample more than ``JUMP`` times off the
 * rate is left out, and two in a row in the same direction start the rate
 * again (the scan moved to slower or faster files).  A rate (re)started from
 * one interval counts only once the next one agrees with it (the first may
 * be a jump: with frames far apart nothing else would tell); nothing is
 * shown until it has then run ``STABLE_MS`` (10 s).  A pause, a stop or a
 * new scan (``processed`` going back) starts it again.
 */

export const TAU_MS = 20000;
export const STABLE_MS = 10000;
export const JUMP = 10;

export function createScanRate({ tau = TAU_MS, stableMs = STABLE_MS, jump = JUMP } = {}) {
  let last = null;        // {n, t}: the last sample counted from
  let rate = 0;           // files / s (0: none yet)
  let since = null;       // when the rate was confirmed (null: not yet)
  let off = 0;            // samples in a row left out (+ above, - below)

  function reset() { last = null; rate = 0; since = null; off = 0; }

  /** A progress sample: ``processed`` at ``now`` (ms).  ``hold``: the scan
   *  is paused / stopping / not extracting — the next sample starts afresh. */
  function sample(processed, now, hold = false) {
    const n = Number(processed) || 0;
    if (hold) { last = null; rate = 0; since = null; off = 0; return; }
    if (!last || n < last.n) { last = { n, t: now }; rate = 0; since = null; off = 0; return; }
    const dt = now - last.t;
    if (dt < 250) return;                       // (too close to tell; kept for the next)
    const inst = ((n - last.n) * 1000) / dt;
    last = { n, t: now };
    if (rate <= 0) {
      if (inst > 0) { rate = inst; since = null; }
      return;
    }
    const dir = inst > rate * jump ? 1 : inst * jump < rate ? -1 : 0;
    if (dir !== 0) {
      off = (Math.sign(off) === dir) ? off + dir : dir;
      if (Math.abs(off) >= 2) { rate = Math.max(inst, 0); since = null; off = 0; }
      return;
    }
    off = 0;
    if (since === null) since = now;            // (the seed agreed: confirmed)
    const w = 1 - Math.exp(-dt / tau);
    rate += w * (inst - rate);
  }

  /** files / s, or 0 until stable at ``now``. */
  function stableRate(now) {
    return rate > 0 && since !== null && now - since >= stableMs ? rate : 0;
  }

  /** Seconds left for ``total`` at ``now``, or null until stable. */
  function eta(processed, total, now) {
    const r = stableRate(now);
    const left = (Number(total) || 0) - (Number(processed) || 0);
    if (!r || left <= 0) return null;
    return left / r;
  }

  return { sample, reset, stableRate, eta, get rate() { return rate; } };
}

/** "38 files/s" (one decimal under 10). */
export function formatRate(r) {
  if (!(r > 0)) return '';
  const v = r < 10 ? (Math.round(r * 10) / 10) : Math.round(r);
  return `${v.toLocaleString('en-US')} files/s`;
}

/** "about 1 h 10 min left", "about 5 min left", "less than a minute left". */
export function formatEta(secs) {
  if (secs == null || !isFinite(secs) || secs < 0) return '';
  if (secs < 60) return 'less than a minute left';
  const mins = Math.round(secs / 60);
  if (mins < 60) return `about ${mins} min left`;
  if (mins >= 48 * 60) return `about ${Math.round(mins / 1440)} days left`;
  const h = Math.floor(mins / 60), m = mins % 60;
  return m ? `about ${h} h ${m} min left` : `about ${h} h left`;
}

/**
 * The progress line: "Scanning 42% — 113,400 / 270,000 · 38 files/s ·
 * about 1 h 10 min left" (rate and time left only once ``tracker`` is
 * stable); "Paused at …", "Stopping… …" without them.  ``s``: a scan
 * status / ``scan_progress`` frame.
 */
export function scanLine(s, tracker, now) {
  const pct = s.pct || 0;
  const count = `${(s.processed || 0).toLocaleString('en-US')} / ${(s.total || 0).toLocaleString('en-US')}`;
  if (s.stopping) return `Stopping… ${pct}% — ${count}`;
  if (s.paused) return `Paused at ${pct}% — ${count}`;
  let line = `Scanning ${pct}% — ${count}`;
  if (tracker) {
    const r = tracker.stableRate(now);
    const left = r ? formatEta(tracker.eta(s.processed, s.total, now)) : '';
    if (r) line += ` · ${formatRate(r)}`;
    if (left) line += ` · ${left}`;
  }
  return line;
}

/** Feed ``tracker`` one status / frame (held while paused or stopping). */
export function feedScan(tracker, s, now) {
  if (!s || !s.running) { tracker.reset(); return; }
  tracker.sample(s.processed, now, !!(s.paused || s.stopping) || !s.total);
}
