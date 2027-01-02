// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * nav.js — the phone shell's rules for the system Back, the screen staying
 * on, and lists that recover by themselves (pure; tests/js/m_nav.test.mjs).
 *
 * The system Back (Android's, Safari's edge swipe): opening Now Playing or
 * Settings from another view puts ONE entry in the browser's history
 * ({sbView: the view it came from, sbViewTok: this page load's token}), so
 * Back returns to that view instead of leaving the page.  A switch back to
 * the view the entry came from (its tab) goes back over the entry instead of
 * adding one; every other switch only changes the address's #view.  The
 * view entry carries its own mark only: the Library's ({sbLib}) copied onto
 * it would make the Library take it for its own entry (and go back over it
 * when it leaves a group — to the view before), the action sheet's
 * ({sbSheet}) would close a sheet that is not open.
 */

/** The views that open on top of another (their entry: Back returns). */
export const PUSH_VIEWS = Object.freeze(new Set(['nowplaying', 'settings']));

/** What switching from view ``prev`` to ``next`` does to the history.
 *  ``state``: the current entry's; ``token``: this page load's; ``push``:
 *  false for a switch the history itself made (Back / Forward, an address
 *  typed) — the entry is already there.
 *  → ``{op: 'push', state}`` (a new entry), ``{op: 'back'}`` (go back over
 *  the view's entry — it leads to ``next``) or ``{op: 'replace'}`` (the
 *  current entry takes the new #view, its state kept). */
export function viewStep({ prev = null, next, state = null, token = '', push = true } = {}) {
  if (!push || !prev || prev === next) return { op: 'replace' };
  const ours = !!(state && typeof state === 'object' && state.sbView && token && state.sbViewTok === token);
  if (ours && state.sbView === next) return { op: 'back' };
  if (PUSH_VIEWS.has(next)) return { op: 'push', state: { sbView: prev, sbViewTok: token } };
  return { op: 'replace' };
}

/** A page loaded on a view's entry (a reload on Now Playing / Settings opened
 *  from another view): the entry an earlier load put in — ``state.sbView``
 *  with another token — is taken as this load's, so the way back over it
 *  works as before the reload (its tab goes back over it, not one Back more).
 *  → the state to put on the entry, or null (not such an entry; a sheet's
 *  entry left over — app.js takes that one out). */
export function adoptViewEntry(state, hash, token) {
  if (!state || typeof state !== 'object' || !state.sbView || state.sbSheet || !token) return null;
  if (!PUSH_VIEWS.has(hash) || state.sbViewTok === token) return null;
  return { ...state, sbViewTok: token };
}

// ── Keep the screen on ─────────────────────────────────────────────────────
// Settings › Playback: while music plays, the screen stays on only while Now
// Playing shows (default), always, or never.  Kept per browser.
export const KEEP_SCREEN_KEY = 'sb_m_keep_screen';
export const KEEP_SCREEN_CHOICES = Object.freeze(['np', 'always', 'never']);

/** A kept choice, or the default ('np') for anything else. */
export function keepScreenChoice(v) {
  return KEEP_SCREEN_CHOICES.includes(v) ? v : 'np';
}

/** Is the screen to stay on now (while music plays), with view ``view``
 *  shown?  (Player.setWakePolicy asks this.) */
export function keepScreenOn(choice, view) {
  const c = keepScreenChoice(choice);
  return c === 'always' || (c === 'np' && view === 'nowplaying');
}

// ── Lists that recover ─────────────────────────────────────────────────────
/** A Try again key pressed: it goes with the error it stands in, so the
 *  focus it held moves first to ``steady()`` — a key that stays (the Back
 *  key, the chip shown) — instead of dropping to the page.  Returns whether
 *  it held the focus (the next Try again of the same list takes it back). */
export function retryFocus(key, steady, { doc = globalThis.document } = {}) {
  if (!key || !doc || doc.activeElement !== key) return false;
  let to = null;
  try { to = steady(); } catch (_) { to = null; }
  try { if (to && to.focus) to.focus({ preventScroll: true }); } catch (_) { /* not focusable */ }
  return true;
}

/** A failed load tries again by itself — once per event — when the
 *  connection comes back (``online``), the page is shown again
 *  (``visibilitychange`` → visible) or its view is (``viewactive`` on
 *  ``root``), and only while ``showing()`` says its error is on screen.
 *  ``retry()`` may return a promise; no second try starts while one runs.
 *  Returns a function that stops listening. */
export function autoRetry(root, showing, retry, { win = globalThis.window, doc = globalThis.document } = {}) {
  let busy = false;
  const go = () => {
    if (busy) return;
    let on = false;
    try { on = !!showing(); } catch (_) { on = false; }
    if (!on) return;
    busy = true;
    let p;
    try { p = retry(); } catch (_) { p = null; }
    Promise.resolve(p).catch(() => {}).finally(() => { busy = false; });
  };
  const onVis = () => { if (doc && doc.visibilityState === 'visible') go(); };
  if (win && win.addEventListener) win.addEventListener('online', go);
  if (doc && doc.addEventListener) doc.addEventListener('visibilitychange', onVis);
  if (root && root.addEventListener) root.addEventListener('viewactive', go);
  return () => {
    if (win && win.removeEventListener) win.removeEventListener('online', go);
    if (doc && doc.removeEventListener) doc.removeEventListener('visibilitychange', onVis);
    if (root && root.removeEventListener) root.removeEventListener('viewactive', go);
  };
}
