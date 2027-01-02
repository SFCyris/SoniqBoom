// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Modules loaded on first use (Settings, Track Info, the visualizer, Stations).
//
// lazyModule(spec, opts) → load({ quiet }): a promise of the module's export
// (``opts.pick``), loaded once and shared by every caller.  A load that FAILED
// (a network drop, the server restarting) is not kept:
//
// * the next asked-for load (``quiet`` false — a click, a key) tries again, up
//   to ``retries`` times per page; after that the failure stays (a reload is
//   the cure: one of the module's own imports failed, or the server moved on
//   to a new version under this page);
// * a load nobody asked for (``quiet`` — the visualizer on idle and on play)
//   tries again at most once per ``quietGapMs`` and never uses up the asked-for
//   tries, so a short outage can't leave the module dead for the page.
//
// A retry uses a URL of its own (retryUrl): Chromium and WebKit keep a failed
// module import for the life of the page and never fetch that URL again
// (Firefox does).  ``onFail(err, { quiet, exhausted })`` runs for every failed
// call; ``exhausted``: no asked-for try is left.
//
// Relative specs resolve against THIS module (frontend/js/), as the import
// map's keys do.

export const LAZY_RETRIES = 3;

// The import map's content-hashed URL of ``spec`` (``?v=<hash>``) with a try
// counter added; the plain resolved URL where import.meta.resolve is missing.
// (sw.js caches a ``try`` URL under its URL without it.)
export function retryUrl(spec, n) {
  let u;
  try { u = new URL(import.meta.resolve(spec)); } catch { u = new URL(spec, import.meta.url); }
  u.searchParams.set('try', String(n));
  return u.href;
}

export function lazyModule(spec, {
  pick = (m) => m, before = null, onFail = null,
  retries = LAZY_RETRIES, quietGapMs = 30000,
  importer = (url) => import(url), now = () => Date.now(),
} = {}) {
  let p = null, failed = false, failedAt = 0, attempts = 0, retried = 0;
  const start = () => {
    before?.();
    const url = attempts ? retryUrl(spec, attempts) : spec;
    attempts++;
    failed = false;
    const mine = p = Promise.resolve().then(() => importer(url)).then(pick);
    mine.catch(() => { if (p === mine) { failed = true; failedAt = now(); } });
    return mine;
  };
  return ({ quiet = false } = {}) => {
    if (!p) start();
    else if (failed) {
      if (!quiet && retried < retries) { retried++; start(); }
      else if (quiet && now() - failedAt >= quietGapMs) start();
    }
    return p.catch((err) => {
      onFail?.(err, { quiet, exhausted: retried >= retries });
      throw err;
    });
  };
}
