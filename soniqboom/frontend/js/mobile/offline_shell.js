// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * offline_shell.js — the phone page without the server.
 *
 * registerPhoneWorker(): the phone page registers the site's service worker
 * (/sw.js, scope /; the desktop page registers the same one) on a secure
 * context only — https or localhost; a plain-http LAN address has none.  The
 * worker keeps this page and the hashed files it loaded (CACHE_PAGE, sent again
 * to a worker that takes over), never an /api answer.  A new worker takes over
 * only while nothing plays and the device is online: else it waits for the
 * next start of the page.
 *
 * OfflineBanner: a start that can't reach the server shows the page with a
 * "Can't reach SoniqBoom" banner and a Retry key instead of the sign-in card
 * (js/mobile/app.js).
 */

// [m-offline:begin] pure — tests/js/m_offline_shell.test.mjs runs this region as is
// The hashed files this page loaded (its resource timing entries): this
// origin's /assets/js and /assets/css URLs with a ?v= hash, each once.
export function loadedAssetUrls(entries, origin) {
  const out = new Set();
  for (const e of entries || []) {
    const name = e && typeof e.name === 'string' ? e.name : '';
    let u;
    try { u = new URL(name, origin); } catch (_) { continue; }
    if (u.origin === origin && /^\/assets\/(?:js|css)\//.test(u.pathname) && u.searchParams.has('v')) out.add(u.href);
  }
  return [...out];
}
// Whether a newly installed worker may take over now: only an UPDATE (a worker
// already controls the page — the first one takes over by itself), only while
// nothing plays, and not while the device is offline.
export function takeUpdateNow({ controlled, busy, offline = false }) {
  return !!controlled && !busy && !offline;
}
// True while any media element is in use — playing, buffering, or paused part
// way through (the desktop page's rule, app.js _audioBusy).  Errs busy.
export function mediaBusy(doc) {
  try {
    return [...doc.querySelectorAll('audio, video')].some((a) =>
      (a.currentSrc || a.src) && !a.ended && (!a.paused || a.currentTime > 0 || a.readyState >= 2));
  } catch (_) { return true; }
}
// The pause before automatic try ``n`` (0, 1, …) to reach the server again:
// 5 s, then longer, at most 30 s.
export function retryDelayMs(n) {
  return Math.min(30000, Math.round(5000 * Math.pow(1.5, Math.max(0, n))));
}
// [m-offline:end]

/** Register the worker (a secure context only).  ``busy()``: something plays
 *  that no media element in the page shows (the radio's own players). */
export function registerPhoneWorker({ win = window, busy = () => false } = {}) {
  const nav = win.navigator;
  if (!win.isSecureContext || !nav || !('serviceWorker' in nav)) return false;
  const sw = nav.serviceWorker;
  const isBusy = () => { try { return mediaBusy(win.document) || !!busy(); } catch (_) { return true; } };
  const take = (worker) => {
    if (worker && takeUpdateNow({ controlled: !!sw.controller, busy: isBusy(), offline: nav.onLine === false })) {
      worker.postMessage({ type: 'SKIP_WAITING' });
    }
  };
  // The files this page loaded, to keep: to the active worker, and again to
  // one that takes over (a new version's cache starts without them).
  const name = (worker) => {
    if (!worker) return;
    const urls = loadedAssetUrls(win.performance.getEntriesByType('resource'), win.location.origin);
    worker.postMessage({ type: 'CACHE_PAGE', urls });
  };
  const watch = (worker) => {
    if (!worker) return;
    if (worker.state === 'installed') { take(worker); return; }
    worker.addEventListener('statechange', () => { if (worker.state === 'installed') take(worker); });
  };
  const start = () => {
    sw.register('/sw.js', { scope: '/' }).then((reg) => {
      // (a fresh deploy is found on this start, not a day later)
      try { const u = reg.update(); if (u && typeof u.catch === 'function') u.catch(() => {}); } catch (_) { /* offline */ }
      if (reg.waiting) take(reg.waiting);
      if (reg.installing) watch(reg.installing);
      reg.addEventListener('updatefound', () => watch(reg.installing));
      sw.ready.then((r) => name(r && r.active)).catch(() => {});
      sw.addEventListener('controllerchange', () => name(sw.controller));
    }).catch(() => { /* no service worker in this browser: the page works without */ });
  };
  // (after the page's own loads: they are named then)
  if (win.document.readyState === 'complete') start();
  else win.addEventListener('load', start, { once: true });
  return true;
}

// ── The banner ──────────────────────────────────────────────────────────────
// Its text is the live region (announced once when it appears); the Retry key
// sits outside it and is never disabled (a press during a try does nothing),
// so focus stays on it.
let _el = null, _text = null, _key = null;
let _waiters = [];
let _timer = null;
let _tries = 0;
const _TEXT = 'Can\u2019t reach SoniqBoom';

function _go() {
  clearTimeout(_timer); _timer = null;
  const ws = _waiters; _waiters = [];
  for (const w of ws) w();
}

function _ensure(doc) {
  if (_el) return _el;
  _el = doc.createElement('div');
  _el.id = 'm-offline';
  _el.className = 'm-offline';
  _el.hidden = true;
  _text = doc.createElement('span');
  _text.className = 'm-offline-text';
  _text.setAttribute('role', 'alert');
  _key = doc.createElement('button');
  _key.type = 'button';
  _key.className = 'm-key m-offline-retry';
  _key.textContent = 'Retry';
  _key.addEventListener('click', () => { if (_waiters.length) _go(); });
  _el.appendChild(_text);
  _el.appendChild(_key);
  doc.body.appendChild(_el);
  const win = doc.defaultView;
  if (win) win.addEventListener('online', () => { if (_waiters.length) _go(); });
  doc.addEventListener('visibilitychange', () => {
    if (doc.visibilityState === 'visible' && _waiters.length) _go();
  });
  return _el;
}

export const OfflineBanner = {
  /** Show the banner (the page behind it inert) and resolve at the next try:
   *  Retry pressed, the device back online, the page shown again, or the
   *  next automatic try (retryDelayMs). */
  wait(doc = document) {
    const el = _ensure(doc);
    const app = doc.getElementById('m-app');
    if (app) app.inert = true;
    _key.textContent = 'Retry';
    el.hidden = false;
    // (the text after the region shows: a live region that appears filled isn't always read)
    if (_text.textContent !== _TEXT) setTimeout(() => { if (!el.hidden) _text.textContent = _TEXT; }, 0);
    return new Promise((res) => {
      _waiters.push(() => { _key.textContent = 'Trying\u2026'; res(); });
      clearTimeout(_timer);
      _timer = setTimeout(_go, retryDelayMs(_tries++));
    });
  },
  /** The server answered: the banner goes, the page is usable. */
  hide(doc = document) {
    clearTimeout(_timer); _timer = null; _tries = 0; _waiters = [];
    const app = doc.getElementById('m-app');
    if (app) app.inert = false;
    if (_el) { _el.hidden = true; _text.textContent = ''; }
  },
};
