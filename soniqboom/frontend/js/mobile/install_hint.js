// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// "Add SoniqBoom to your Home Screen" — said once on the phone page.
//
// The page counts its opens in a browser tab (``sb_m_install_hint``:
// ``{opens, done}`` in localStorage).  From the third open, when it is not
// already running as an installed app (display-mode standalone, or iOS's
// ``navigator.standalone``), one notice says how to add it:
//   * a browser that offered to install it (Chromium's
//     ``beforeinstallprompt``, held by watchInstallPrompt from the page's
//     start): an Install key, which asks the browser's own question;
//   * iPhone / iPad: "Share › Add to Home Screen" (Safari has no prompt);
//   * any other: the browser's menu.
// Shown once: the notice marks it done as it comes, whatever is pressed (a
// dismissed notice never comes back).  Running as an app marks it done too.
//
// The pure part (readHintState, noteOpen, hintDue, hintKind, hintText) is
// tested in tests/js/m_install_hint.test.mjs.

export const INSTALL_HINT_KEY = 'sb_m_install_hint';
/** The open on which the notice may come (the first two: none). */
export const INSTALL_HINT_OPENS = 3;

/** The stored state, cleaned: ``{opens, done}``. */
export function readHintState(raw) {
  let j = null;
  try { j = typeof raw === 'string' ? JSON.parse(raw) : raw; } catch (_) { j = null; }
  const opens = j && Number.isInteger(j.opens) && j.opens > 0 ? j.opens : 0;
  return { opens, done: !!(j && j.done === true) };
}

/** The state after one more open (a new object; done stays done). */
export function noteOpen(state) {
  const s = readHintState(state);
  return { opens: Math.min(s.opens + 1, 1000), done: s.done };
}

/** Whether the notice is due now: not done, not running as an app, and the
 *  page opened at least INSTALL_HINT_OPENS times. */
export function hintDue(state, { standalone = false } = {}) {
  const s = readHintState(state);
  return !s.done && !standalone && s.opens >= INSTALL_HINT_OPENS;
}

/** Which notice: 'prompt' (the browser offered to install), 'ios', 'menu'. */
export function hintKind({ hasPrompt = false, ios = false } = {}) {
  if (hasPrompt) return 'prompt';
  if (ios) return 'ios';
  return 'menu';
}

/** The notice's text and its key's word for ``kind``. */
export function hintText(kind) {
  if (kind === 'prompt') {
    return { text: 'Install SoniqBoom as an app: it opens full screen, from your Home Screen.', key: 'Install' };
  }
  if (kind === 'ios') {
    return { text: 'Add SoniqBoom to your Home Screen: tap Share, then \u201cAdd to Home Screen\u201d. It opens full screen, like an app.', key: 'OK' };
  }
  return { text: 'Add SoniqBoom to your Home Screen from the browser\u2019s menu (\u201cInstall\u201d or \u201cAdd to Home screen\u201d): it opens full screen, like an app.', key: 'OK' };
}

/** Whether the page runs as an installed app. */
export function isStandalone(win = globalThis) {
  try {
    if (win.matchMedia && win.matchMedia('(display-mode: standalone)').matches) return true;
    if (win.matchMedia && win.matchMedia('(display-mode: fullscreen)').matches) return true;
  } catch (_) { /* no media queries */ }
  return !!(win.navigator && win.navigator.standalone === true);
}

/** Whether it is an iPhone or iPad (an iPad says "Macintosh", with touch). */
export function isIos(nav = globalThis.navigator) {
  if (!nav) return false;
  const ua = String(nav.userAgent || '');
  if (/iPhone|iPad|iPod/.test(ua)) return true;
  return /Macintosh/.test(ua) && Number(nav.maxTouchPoints) > 1;
}

let _deferred = null;
/** Hold the browser's install offer (call at the page's start). */
export function watchInstallPrompt(win = globalThis) {
  try {
    win.addEventListener('beforeinstallprompt', (e) => {
      e.preventDefault();                // (no mini-infobar: the notice asks, once)
      _deferred = e;
    });
    win.addEventListener('appinstalled', () => { _deferred = null; _save(win, { opens: INSTALL_HINT_OPENS, done: true }); });
  } catch (_) { /* no events */ }
}

function _load(win) {
  try { return readHintState(win.localStorage.getItem(INSTALL_HINT_KEY)); } catch (_) { return null; }
}
function _save(win, s) {
  try { win.localStorage.setItem(INSTALL_HINT_KEY, JSON.stringify(s)); return true; } catch (_) { return false; }
}

/**
 * Count this open and show the notice when it is due (``toast``: utils.js
 * Toast).  Returns the kind shown, or null.  Storage off: never shown (it
 * could not be shown only once).
 */
export function maybeShowInstallHint({ toast, win = globalThis } = {}) {
  const was = _load(win);
  if (!was || was.done) return null;     // (said once already: nothing more to count)
  const standalone = isStandalone(win);
  if (standalone) {                      // (installed: nothing to say, ever)
    if (!was.done) _save(win, { opens: was.opens, done: true });
    return null;
  }
  const s = noteOpen(was);
  if (!hintDue(s, { standalone })) { _save(win, s); return null; }
  if (!_save(win, { opens: s.opens, done: true })) return null;
  const kind = hintKind({ hasPrompt: !!_deferred, ios: isIos(win.navigator) });
  const { text, key } = hintText(kind);
  if (!toast || typeof toast.action !== 'function') return null;
  toast.action(text, key, () => {
    if (kind !== 'prompt' || !_deferred) return;
    const e = _deferred;
    _deferred = null;
    try { e.prompt(); } catch (_) { /* the browser said no */ }
  }, 20000, { className: 'm-install-hint' });
  return kind;
}
