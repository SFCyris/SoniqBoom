// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * voices/discover.js — the ways to Track Info › Voices (Mute / Solo) on the
 * desktop besides its tab: the player bar's per-voice meter as a button, the
 * X key (app.js) and a hint the first time a tune with voices plays.
 *
 * "Has voices" is the Voices tab's own test (warm.js voicesKind) less what the
 * server has said it can't mix (voicesOffered): the meter is a button exactly
 * then; the hint waits for the server's yes (voicesConfirmed).
 */
import { voicesOffered, voicesConfirmed } from './warm.js';

export const VOICES_BTN_LABEL = 'Voices — mute or solo (X)';
export const VOICES_HINT_KEY = 'sb_voices_hint_v1';
export const VOICES_HINT_TEXT = 'This tune has voices you can mute, solo or download: click its meter or press X.';
export const VOICES_NONE_TEXT = 'Voices: play a SID, console-chip, AdLib or tracker tune to mute or solo its voices.';

/** The meter is the Voices button: the playing tune has voices (and the
 *  server hasn't said it can't mix them — warm.js voicesOffered), the meter
 *  shows and it sits in the player bar (over Track Info's cover it is a
 *  picture, not a key). */
export function voicesButtonOn(track, { hidden = false, inModal = false } = {}) {
  return !!track && !hidden && !inModal && voicesOffered(track);
}

/** Make ``el`` (the #vu-meters strip) the Voices button, or a plain meter. */
export function syncVoicesButton(el, track) {
  if (!el) return false;
  const on = voicesButtonOn(track, { hidden: !!el.hidden, inModal: el.classList.contains('in-modal') });
  if (on === el.classList.contains('vu-voices-btn')) return on;
  el.classList.toggle('vu-voices-btn', on);
  if (on) {
    el.setAttribute('role', 'button');
    el.setAttribute('tabindex', '0');
    el.setAttribute('aria-label', VOICES_BTN_LABEL);
    el.setAttribute('title', VOICES_BTN_LABEL);
  } else {
    for (const a of ['role', 'tabindex', 'aria-label', 'title']) el.removeAttribute(a);
  }
  return on;
}

/** True once per browser: the first time a tune with voices plays — the
 *  server having said it mixes them (warm.js voicesConfirmed) — (the flag
 *  is set as it says yes).  No storage: no hint (never one on every play). */
export function takeVoicesHint(track, storage) {
  if (!voicesConfirmed(track)) return false;
  try {
    if (storage.getItem(VOICES_HINT_KEY)) return false;
    storage.setItem(VOICES_HINT_KEY, '1');
    return true;
  } catch (_) { return false; }
}
