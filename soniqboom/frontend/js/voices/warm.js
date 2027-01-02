// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * voices/warm.js — the voice mixer's read-ahead.  A SID, libgme, AdLib or
 * tracker tune's Mute / Solo mixes come from a run of the tune the server
 * starts when its voices are read (api/voices.py: sidmix, gmemix, oplvoices
 * --serve, trackmix), and the run has to get to where the tune plays first
 * (~22x real time for one SID chip, ~9x for three, ~20x for a VGM, ~45x for a
 * ProTracker module with the Amiga resampler).  So the voices are read ahead,
 * quietly, when such a tune starts playing on this page — and when the Track
 * Info panel shows the playing tune on any tab (voices/voices_tab.js) — and
 * the run is past the playhead when a voice is muted, however late Track
 * Info is opened.
 *
 * Loaded with the page (app.js imports it): Track Info and its Voices tab
 * load only when the panel first opens, and a read-ahead living there left
 * every tune started before that without its run.
 */
import { Player } from '../player.js';
import { voicesKind } from '../ti_tabs.js';
import { TRACKER_FORMAT_NAMES, CHIP_FORMAT_NAMES } from '../utils.js';

export const WARM_AFTER_MS = 1500;     // (after the play has reached the server: it reads the voices of a tune it plays)
const WARM_TRIES = 4;                  // (not-playing yet: asked again, WARM_AFTER_MS apart)

// What the Voices tab offers (voicesKind) is one of Track Info's tab rules: ../ti_tabs.js.
export { voicesKind };

// The server's word on a tune (its answer to a read of its voices): true —
// it mixes it; false — not (an old MED module, a module past the length
// cap, a vanished online file, …); absent — not asked yet / not playing.
const offers = new Map();
const OFFERS_MAX = 64;
function noteOffer(t, res) {
  if (!t || !res) return;
  const r = res.reason || '';
  // ("skipped" — a meter pass that found nothing — expires on the server, and
  // a pending read is no answer: only "unsupported" takes the entry points away)
  const waiting = res.pending && !(Array.isArray(res.voices) && res.voices.length);
  const ok = (r === 'not-playing' || r === 'skipped' || waiting) ? undefined : r !== 'unsupported';
  if (ok === undefined) return;
  const key = tuneKey(t);
  if (offers.get(key) === ok) return;
  offers.delete(key);
  offers.set(key, ok);
  while (offers.size > OFFERS_MAX) offers.delete(offers.keys().next().value);
  try { globalThis.dispatchEvent?.(new CustomEvent('sb:voices-offer', { detail: { key, ok } })); } catch (_) {}
}
/** The Voices entry points (the meter's key, X) for ``track``: it has voices
 *  (``voicesKind``) and the server hasn't said it can't mix them. */
export function voicesOffered(track) {
  return !!voicesKind(track) && offers.get(tuneKey(track)) !== false;
}
/** A tracker module the Voices tab mixes (its family 'tracker', as the tab
 *  tells it before the voices are read): a MIDI file is made of those. */
export function trackerOffered(track) {
  const f = String((track && track.format) || '').trim();
  return voicesOffered(track) && TRACKER_FORMAT_NAMES.has(f) && !CHIP_FORMAT_NAMES.has(f);
}
/** The server has said it mixes ``track``'s voices. */
export function voicesConfirmed(track) {
  return !!voicesKind(track) && offers.get(tuneKey(track)) === true;
}

export const tuneKey = (t) => t ? `${t.id}:${Number.isInteger(t.subsong) ? t.subsong : ''}` : '';
export const sameTune = (a, b) => !!a && !!b && a.id === b.id
  && (Number.isInteger(a.subsong) ? a.subsong : null) === (Number.isInteger(b.subsong) ? b.subsong : null);

/** ``GET …/voices`` of tune ``t``: the reply, or null.  ``warm``: a read
 *  ahead (``warm=1``: the server starts the tune's mix run and nothing else —
 *  no per-voice meter pass, api/voices.py voices_info). */
export async function readVoices(t, warm = false) {
  try {
    const p = [];
    if (Number.isInteger(t.subsong)) p.push(`subsong=${t.subsong}`);
    if (warm) p.push('warm=1');
    const q = p.length ? `?${p.join('&')}` : '';
    const r = await fetch(`/api/tracks/${encodeURIComponent(t.id)}/voices${q}`, { credentials: 'include' });
    const res = r.ok ? await r.json() : null;
    noteOffer(t, res);
    return res;
  } catch (_) { return null; }
}

let warmKey = '';
let busy = () => false;

/** ``fn()`` true: no read ahead now (the Voices tab shows and reads the
 *  voices itself). */
export function setWarmGuard(fn) { busy = typeof fn === 'function' ? fn : () => false; }

/** Read the voices of the playing tune ``t`` ahead, once per play. */
export async function warmVoices(t, tries = 0) {
  if (!t || busy() || !sameTune(t, Player.currentTrack)) return;
  if (voicesKind(t) !== 'mixer') return;
  const key = tuneKey(t);
  if (key === warmKey && !tries) return;
  warmKey = key;
  const res = await readVoices(t, true);
  // The server doesn't know the play yet (a tune of an online collection
  // still downloading): asked again a few times, and on a later redraw.
  if (!res || res.reason === 'not-playing') {
    if (warmKey !== key) return;
    warmKey = '';
    if (tries < WARM_TRIES) setTimeout(() => { if (sameTune(t, Player.currentTrack)) warmVoices(t, tries + 1); }, WARM_AFTER_MS);
  }
}

Player.on('trackchange', () => {
  warmKey = '';                        // (a tune played again is read ahead again: its run may be gone)
  setTimeout(() => warmVoices(Player.currentTrack), WARM_AFTER_MS);
});
