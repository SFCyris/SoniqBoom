// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The phone's VOICES sheet (Now Playing's VOICES key): Mute and Solo each
// voice of the SID, console-chip, AdLib or tracker tune that plays — the
// desktop's Voices tab, as keys on a sheet.  The server renders the tune
// again with the muted voices off (api/voices.py); voices/mixer.js plays that
// render in place of the reference, from the same position.
//
//   * The sheet reads the playing tune's voices (voices/warm.js readVoices);
//     a run the server is still starting answers "pending": read again every
//     POLL_MS, POLL_MAX times at most, while the sheet is open.
//   * Mute / Solo / All voices set the voices heard (mixer.setAudible of
//     audibleMask): the choice stays while the same tune plays (closing the
//     sheet keeps it) and goes with the tune (the mixer detaches itself on a
//     track change).
//   * engaged(): a voice muted or soloed — the VOICES key's lamp.
//
// The pure part (toggleVoice, sheetModel, statusText) is tested in
// tests/js/m_voices_sheet.test.mjs.

import { Player } from '../player.js';
import { createVoiceMixer, audibleMask, allMask, noVoices, voiceBit, hasVoice } from '../voices/mixer.js';
import { voicesOffered, readVoices, tuneKey, sameTune } from '../voices/warm.js';

export const POLL_MS = 3000;
export const POLL_MAX = 60;              // (~3 minutes of "Reading the voices…" at most)

// [m-voices-model:begin] — tests/js/m_voices_sheet.test.mjs runs this region as is
/** A Mute or Solo key pressed: the new ``{muted, soloed}`` (``kind``:
 *  'mute' | 'solo' | 'all'), for ``n`` voices (masks: Number up to 32
 *  voices, BigInt beyond — voices/mixer.js). */
export function toggleVoice(n, state, kind, v) {
  const empty = noVoices(n);
  const fix = (m) => (typeof m === typeof empty ? m : empty);
  let muted = fix(state && state.muted), soloed = fix(state && state.soloed);
  if (kind === 'all') return { muted: empty, soloed: empty };
  if (!Number.isInteger(v) || v < 0 || v >= n) return { muted, soloed };
  if (kind === 'mute') muted ^= voiceBit(n, v);
  else if (kind === 'solo') soloed ^= voiceBit(n, v);
  if (typeof muted === 'number') { muted >>>= 0; soloed >>>= 0; }
  return { muted, soloed };
}

/** What the sheet draws for ``n`` voices: each voice's keys and whether it
 *  is heard, the mask the mixer gets, and ``engaged`` (any key down). */
export function sheetModel(n, muted, soloed) {
  const heard = audibleMask(n, muted, soloed);
  const rows = [];
  for (let v = 0; v < n; v++) {
    rows.push({ v, muted: hasVoice(muted, v), soloed: hasVoice(soloed, v), heard: hasVoice(heard, v) });
  }
  const engaged = n > 0 && heard !== allMask(n);
  return { heard, rows, engaged };
}

/** The status line: the mixer's state in words.  ``tracker``: "channels". */
export function statusText({ state, engaged, playing, n, tracker = false }) {
  const unit = tracker ? (n === 1 ? 'channel' : 'channels') : (n === 1 ? 'voice' : 'voices');
  if (state === 'error') return `The mix could not be played \u2014 all ${tracker ? 'channels' : 'voices'} are heard.`;
  if (engaged && state === 'preparing') return playing ? 'Preparing the mix\u2026' : 'Muted voices play when the tune plays';
  if (engaged && state === 'on') return `Playing with ${tracker ? 'channels' : 'voices'} muted`;
  return `${n} ${unit}`;
}

/** The words for a read that gave no voices. */
export function noVoicesText(res) {
  if (!res) return 'The voices could not be read.';
  if (res.reason === 'not-playing') return 'Play the tune to mute or solo its voices.';
  if (res.reason === 'skipped') return 'Voice mixing is not available for this tune.';
  return 'Voice mixing is not available on this server for this tune.';
}
// [m-voices-model:end]

// ── the page's mixer and the sheet ─────────────────────────────────────────
let _mixer = null;
function mixer() {
  if (!_mixer) {
    _mixer = createVoiceMixer({ player: Player });
    _mixer.onChange(() => {
      // (the tune went: its keys go with it)
      if (!_mixer.track) { _state = null; _stateKey = ''; }
      _emit();
    });
  }
  return _mixer;
}
let _paintOpen = null;        // (the open sheet's repaint; Player has no off())
let _playHooked = false;
let _state = null;            // {muted, soloed} of the tune the mixer has (_stateKey)
let _stateKey = '';
const _listeners = new Set();
function _emit() { for (const fn of _listeners) { try { fn(); } catch (_) { /* a listener's own */ } } }

/** The VOICES key's state changes (a key pressed, the tune went, the mix
 *  started). */
export function onVoicesChange(fn) { _listeners.add(fn); return () => _listeners.delete(fn); }

/** Whether the VOICES key shows for ``track`` (the Voices tab's rule). */
export function voicesKeyShown(track) { return !!track && voicesOffered(track); }

/** A voice of the playing tune is muted or soloed. */
export function voicesEngaged() {
  const m = _mixer;
  if (!m || !m.track || !m.voices || !_state) return false;
  if (!sameTune(m.track, Player.currentTrack)) return false;
  return sheetModel(m.voices, _state.muted, _state.soloed).engaged;
}

/** (tests / verification) the page's mixer. */
export function voicesMixer() { return mixer(); }

/**
 * Open the sheet for the playing tune.  ``showSheet``: the page's sheet
 * (app.js — it takes a ``body`` of keys and an ``onHide``).
 */
export function openVoicesSheet({ showSheet, track = Player.currentTrack } = {}) {
  if (typeof showSheet !== 'function' || !track) return;
  const mx = mixer();
  const doc = document;
  const body = doc.createElement('div');
  body.className = 'm-voices';
  const status = doc.createElement('p');
  status.className = 'm-voices-status';
  status.setAttribute('role', 'status');
  status.setAttribute('aria-live', 'polite');
  const list = doc.createElement('div');
  list.className = 'm-voices-list';
  list.setAttribute('role', 'group');
  const reset = doc.createElement('button');
  reset.type = 'button';
  reset.className = 'm-key m-voices-all';
  reset.textContent = 'All voices';
  reset.hidden = true;                   // (shown once a voice is muted or soloed)
  body.append(status, list, reset);

  let open = true, pollTimer = null, polls = 0, gen = 0, info = null, keys = [], drawn = false;
  // (a key about to be hidden while it has the focus: the focus to Done, not
  // lost behind the sheet)
  const keepFocus = (el) => {
    if (el && doc.activeElement === el) doc.getElementById('m-sheet-cancel')?.focus?.();
  };
  const tracker = () => !!(info && info.family === 'tracker');

  function paint() {
    if (!info || !open) return;
    const n = info.voices.length;
    const st = _state || { muted: noVoices(n), soloed: noVoices(n) };
    const model = sheetModel(n, st.muted, st.soloed);
    model.rows.forEach((r) => {
      const k = keys[r.v];
      if (!k) return;
      k.m.setAttribute('aria-pressed', r.muted ? 'true' : 'false');
      k.s.setAttribute('aria-pressed', r.soloed ? 'true' : 'false');
      k.row.classList.toggle('m-voice-off', !r.heard);
    });
    const resetOn = hasAny(st.muted) || hasAny(st.soloed);
    if (!resetOn) keepFocus(reset);
    reset.hidden = !resetOn;
    status.textContent = statusText({ state: mx.state, engaged: model.engaged, playing: Player.playing,
                                      n, tracker: tracker() });
  }
  const hasAny = (m) => (typeof m === 'bigint' ? m !== 0n : !!m);

  function press(kind, v) {
    if (!info) return;
    const n = info.voices.length;
    _state = toggleVoice(n, _state, kind, v);
    _stateKey = tuneKey(mx.track);
    mx.setAudible(sheetModel(n, _state.muted, _state.soloed).heard);
    paint();
    _emit();
  }

  function drawRows() {
    list.textContent = '';
    keys = [];
    const n = info.voices.length;
    list.setAttribute('aria-label', tracker() ? 'Channels' : 'Voices');
    reset.textContent = tracker() ? 'All channels' : 'All voices';
    list.classList.toggle('m-voices-many', n > 8);
    info.voices.forEach((name, v) => {
      const row = doc.createElement('div');
      row.className = 'm-voice';
      row.dataset.voice = String(v);
      const num = doc.createElement('span');
      num.className = 'm-voice-n';
      num.textContent = String(v + 1);
      num.setAttribute('aria-hidden', 'true');
      const nm = doc.createElement('span');
      nm.className = 'm-voice-name';
      nm.textContent = name;
      const m = doc.createElement('button');
      m.type = 'button';
      m.className = 'm-key m-voice-key m-voice-m';
      m.textContent = 'Mute';
      m.setAttribute('aria-label', `Mute ${name}`);
      m.setAttribute('aria-pressed', 'false');
      const s = doc.createElement('button');
      s.type = 'button';
      s.className = 'm-key m-voice-key m-voice-s';
      s.textContent = 'Solo';
      s.setAttribute('aria-label', `Solo ${name}`);
      s.setAttribute('aria-pressed', 'false');
      m.addEventListener('click', () => press('mute', v));
      s.addEventListener('click', () => press('solo', v));
      row.append(num, nm, m, s);
      list.appendChild(row);
      keys.push({ row, m, s });
    });
    paint();
    // (the rows came while the sheet's Done had the focus from its opening:
    // to the first voice's Mute)
    const was = drawn;
    drawn = true;
    if (!was) {
      const a = doc.activeElement;
      if (!a || a === doc.body || a.id === 'm-sheet-cancel') keys[0]?.m?.focus?.();
    }
  }

  function message(text) {
    if (list.contains(doc.activeElement)) keepFocus(doc.activeElement);
    keepFocus(reset);
    info = null;
    keys = [];
    list.textContent = '';
    reset.hidden = true;
    status.textContent = text;
  }

  async function load() {
    clearTimeout(pollTimer); pollTimer = null;
    const my = ++gen;
    const t = Player.currentTrack;
    if (!open) return;
    if (!t || !sameTune(t, track)) { message('Play the tune to mute or solo its voices.'); return; }
    // (the tune's voices already read: its rows as they were)
    if (mx.track && sameTune(mx.track, t) && mx.info && mx.voices) {
      info = mx.info;
      if (_stateKey !== tuneKey(t)) { _state = null; _stateKey = tuneKey(t); }
      drawRows();
      return;
    }
    status.textContent = 'Reading the voices\u2026';
    const res = await readVoices(t);
    if (my !== gen || !open) return;
    if (res && res.pending) {
      if (++polls > POLL_MAX) { message('The voices are not ready yet \u2014 try again later.'); return; }
      pollTimer = setTimeout(load, POLL_MS);
      return;
    }
    if (!res || !Array.isArray(res.voices) || !res.voices.length || !res.mute) { message(noVoicesText(res)); return; }
    if (!sameTune(t, Player.currentTrack)) { message('Play the tune to mute or solo its voices.'); return; }
    _state = { muted: noVoices(res.voices.length), soloed: noVoices(res.voices.length) };
    _stateKey = tuneKey(t);
    mx.attach(Player.currentTrack, res);
    info = res;
    drawRows();
  }

  const offMix = mx.onChange(() => {
    if (!open) return;
    if (info && (!mx.track || !sameTune(mx.track, track))) { message('Play the tune to mute or solo its voices.'); return; }
    paint();
  });
  _paintOpen = paint;                    // (play / pause: "Preparing the mix…" or not)
  if (!_playHooked) { _playHooked = true; Player.on('statechange', () => _paintOpen?.()); }
  reset.addEventListener('click', () => {
    press('all');                        // (hides this key: the focus to the first Mute)
    keys[0]?.m?.focus?.();
  });

  const title = [track.title, track.format].filter(Boolean).join(' \u00b7 ') || 'Voices';
  showSheet({
    title: `Voices \u2014 ${title}`,
    body,
    cancel: 'Done',
    onHide: () => {
      open = false;
      gen++;
      clearTimeout(pollTimer); pollTimer = null;
      offMix?.();
      if (_paintOpen === paint) _paintOpen = null;
    },
  });
  load();
}
