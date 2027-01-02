// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * startup_intro.js — whether the startup logo plays (app.js's intro) and what
 * ends it early (pure — tests/js/intro_dismiss.test.mjs).
 *
 * The logo plays when the server's setting says so (ui-config
 * ``display_startup_logo``, Settings › Library options) and the system does not ask for
 * reduced motion — and not on a server's first start (ui-config
 * ``first_run``: an administrator of a server with no music folder yet gets
 * the first start's steps on Home at once — first_run.js).
 * While it plays, any key, pointer press or wheel ends it at
 * once.  The key that ends it does nothing else (Space does not start a song
 * behind the logo); the logo takes no pointer input (``pointer-events: none``),
 * so a click or scroll also does what it does on the page.
 */

/** ``cfg``: the ui-config answer (null: not known — no logo). */
export function introWanted(cfg, win = globalThis) {
  if (!cfg || !cfg.display_startup_logo || cfg.first_run === true) return false;
  try {
    if (win && typeof win.matchMedia === 'function'
        && win.matchMedia('(prefers-reduced-motion: reduce)').matches) return false;
  } catch (_) { /* no media queries: as set */ }
  return true;
}

export const INTRO_DISMISS_EVENTS = Object.freeze(['keydown', 'pointerdown', 'wheel']);

/**
 * The first key, pointer press or wheel on ``target`` (the window, in the
 * capture phase) calls ``onDismiss`` once; that key goes no further
 * (``preventDefault`` + ``stopImmediatePropagation``), presses and wheels pass
 * on (passive: scrolling is never held up).  Returns ``disarm()``: stops
 * listening (the logo ended by itself); calling it again does nothing.
 */
export function armIntroDismiss(target, onDismiss) {
  let done = false;
  const optsFor = (t) => (t === 'keydown' ? { capture: true } : { capture: true, passive: true });
  const disarm = () => {
    if (done) return;
    done = true;
    for (const t of INTRO_DISMISS_EVENTS) target.removeEventListener(t, handler, optsFor(t));
  };
  function handler(e) {
    if (done) return;
    if (e && e.type === 'keydown') {
      try { e.preventDefault(); e.stopImmediatePropagation(); } catch (_) { /* not a DOM event */ }
    }
    disarm();
    onDismiss();
  }
  for (const t of INTRO_DISMISS_EVENTS) target.addEventListener(t, handler, optsFor(t));
  return disarm;
}
