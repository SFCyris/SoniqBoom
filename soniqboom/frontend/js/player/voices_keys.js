// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * player/voices_keys.js — the player bar's labelled key group for the views a
 * tune with voices has (UX8 P10, review item 5, decision D20): VOICES · PIANO
 * for a C64 SID tune, VOICES · PATTERN for a tracker module, VOICES alone for
 * the other chip / AdLib tunes; nothing for a tune without voices.  It takes
 * the place of the once-per-browser meter hint.
 *
 *   VOICES   Track Info › Voices (mute / solo)      app.js _openVoices
 *   PIANO    Track Info › Piano                      (``piano`` predicate)
 *   PATTERN  Track Info › Info at its pattern grid   (``pattern`` predicate)
 *
 * A key is "engaged" (.on, aria-pressed; the amber lamp in Retro) while its
 * view is open on the playing tune.  The group sits left of the transport
 * keys; where a row of keys doesn't fit there it stacks them, and where that
 * doesn't fit either it hides (the meter and X still open Voices).
 *
 * The first such tune an account plays opens its view once (Piano for a SID,
 * else Voices) — account prefs ``voices_open_self`` (default on) and
 * ``voices_opened`` — with the notice "Opened … for this tune" and the key
 * "Don't open by itself".  app.js wires all of this; this file is the pure
 * part (tests/js/pb_voices_keys.test.mjs) and the key group's painting.
 */

export const KEY_LABELS = Object.freeze({ voices: 'Voices', piano: 'Piano', pattern: 'Pattern' });
export const KEY_TITLES = Object.freeze({
  voices: 'Voices — mute or solo each voice (X)',
  piano: 'Piano — the notes on a keyboard',
  pattern: 'Pattern — the module\u2019s pattern grid',
});
export const DONT_OPEN_LABEL = 'Don\u2019t open by itself';

/** The keys for ``track``: [] (no voices), ['voices'], ['voices', 'piano']
 *  or ['voices', 'pattern'].  ``preds``: { voices(t), piano(t), pattern(t) }
 *  — app.js passes voices/warm.js voicesOffered, ti_tabs.js pianoOffered and
 *  home_model.js patternOffered.  A station has none. */
export function barKeys(track, preds = {}) {
  if (!track || track.station || typeof preds.voices !== 'function' || !preds.voices(track)) return [];
  const keys = ['voices'];
  if (typeof preds.piano === 'function' && preds.piano(track)) keys.push('piano');
  else if (typeof preds.pattern === 'function' && preds.pattern(track)) keys.push('pattern');
  return keys;
}

/** Which key's view is open: '' or 'voices' | 'piano' | 'pattern'.
 *  ``s``: { open (Track Info is open), shownId (the track it shows),
 *  trackId (the playing one), tab (its tab), patterns (its pattern grid is
 *  shown) }. */
export function engagedKey(s = {}) {
  if (!s.open || !s.trackId || s.shownId !== s.trackId) return '';
  if (s.tab === 'voices') return 'voices';
  if (s.tab === 'piano') return 'piano';
  if (s.tab === 'info' && s.patterns) return 'pattern';
  return '';
}

/** The account's prefs say the first tune with voices opens its view:
 *  ``voices_open_self`` not false and ``voices_opened`` not true.  No prefs
 *  (not read): no. */
export function openOnceDue(prefs) {
  return !!prefs && typeof prefs === 'object' && prefs.voices_open_self !== false && prefs.voices_opened !== true;
}

/** The view the first tune opens: Piano for a SID (``preds.piano``), else
 *  Voices. */
export function openOnceTab(track, preds = {}) {
  return (typeof preds.piano === 'function' && preds.piano(track)) ? 'piano' : 'voices';
}

/** The notice after the view opened by itself. */
export function openOnceText(tab) {
  return `Opened ${KEY_LABELS[tab] || KEY_LABELS.voices} for this tune`;
}

/** How the group sits in ``room`` px: 'row' when its row width fits,
 *  'stack' (one key over the other) when that fits, else 'none'. */
export function fitMode(room, rowW, stackW) {
  if (!(room > 0)) return 'none';
  if (rowW > 0 && rowW <= room) return 'row';
  if (stackW > 0 && stackW <= room) return 'stack';
  return 'none';
}

/** Paint the group into ``host`` (#pb-voices-keys): one <button> per key in
 *  ``keys`` (rebuilt only when the set changes), ``engaged`` lit.  ``onKey``
 *  (key) runs on a click.  Hidden when ``keys`` is empty.  → true when shown. */
export function paintKeys(host, keys, engaged, onKey, doc = (typeof document !== 'undefined' ? document : null)) {
  if (!host) return false;
  const want = Array.isArray(keys) ? keys.filter((k) => k in KEY_LABELS) : [];
  const sig = want.join(',');
  if (host.dataset.keys !== sig) {
    host.dataset.keys = sig;
    while (host.firstChild) host.removeChild(host.firstChild);
    for (const k of want) {
      if (!doc) break;
      const b = doc.createElement('button');
      b.type = 'button';
      b.className = 'pb-vk';
      b.dataset.key = k;
      b.textContent = KEY_LABELS[k];
      b.title = KEY_TITLES[k];
      b.setAttribute('aria-pressed', 'false');
      b.addEventListener('click', () => { try { onKey?.(k); } catch (_) { /* the view's own */ } });
      host.appendChild(b);
    }
  }
  for (const b of Array.from(host.children || [])) {
    const on = !!engaged && b.dataset.key === engaged;
    b.classList.toggle('on', on);
    b.setAttribute('aria-pressed', on ? 'true' : 'false');
  }
  host.hidden = !want.length;
  return want.length > 0;
}
