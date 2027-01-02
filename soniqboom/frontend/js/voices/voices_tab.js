// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * voices/voices_tab.js — the Track Info panel's Voices tab: one row per voice
 * of the tune that is playing — its name, its oscilloscope, Mute and Solo.
 * The audio and the scope data: voices/mixer.js.
 *
 * The tab shows for a C64 SID, a libgme chiptune, an AdLib / OPL tune and a
 * tracker module libopenmpt plays (mute, solo and scopes — each family's note
 * says how it mutes; a module of more than 16 channels gets compact rows).  It works
 * on the playing tune; for another tune it says to play it.
 *
 * Scopes are a now-playing visualization: registered with the viz engine
 * (viz/engine.js, group ``nowPlaying``) — drawn only while the tab shows, the
 * page is visible and the switches are on; with them off the scopes are
 * hidden (Mute and Solo stay); with reduced motion they freeze on one frame.
 * The scope data is fetched only while they draw.
 *
 * Stems (export_audio.js, api/export_audio.py): each row downloads that
 * voice alone as FLAC; the save row under the head the full mix and every
 * voice in one ZIP with the tune's source file — a tracker module's every
 * channel ("Channel stems") or every instrument heard ("Instrument stems").
 * One export at a time from the tab; its line (text, then the bar and its
 * one key: Cancel, Download again, Try again or Play) stays in view while
 * the list scrolls.  It follows the export, not the panel: shown on another
 * tune it says whose it is (the keys wait), and with the panel closed the
 * export goes on in a notice with Cancel (export_audio.followInToast).
 * A tracker module of two or more instruments the patterns play also lists
 * them under the line ("Download single instruments", collapsed): each one
 * alone as FLAC.  A quick export (its stems cached on the server) never
 * flashes: the line's words (any phase), the engaged look and the first
 * announcement wait QUIET_MS; the files under way by then, the first
 * announcement says their number too, and "Half done." waits for an export
 * that runs ≥ 5 s.  A tracker's words say "channels" (its rows are channels).
 * With the server's switch on (export_audio.exportOptions().logic) the save
 * row also has "Logic Pro project (ZIP)" and, for a tracker module, "MIDI
 * file" — the same line, one export at a time.
 */
import { Player } from '../player.js';
import { registerViz, vizGroupEnabled, prefersReducedMotion } from '../viz/engine.js';
import { createVoiceMixer, allMask, audibleMask, noVoices, voiceBit, hasVoice } from './mixer.js';
import { voicesKind, voicesOffered, readVoices, warmVoices, setWarmGuard, tuneKey, sameTune } from './warm.js';
import { TRACKER_FORMAT_NAMES, CHIP_FORMAT_NAMES } from '../utils.js';
import { startExport, lineView, startAnnouncement, filesAnnouncement, startFilesAnnouncement, followInToast,
         endToast, exportState, exportFileUrl, kindLabel, halfDue, QUIET_MS,
         exportOptions, logicOffered, logicTracks } from '../export_audio.js';

const POLL_MS = 3000;
const POLL_MAX = 60;                 // ~3 minutes of "Reading the voices…" at most
const SCOPE_MS = 26;                 // the time a scope shows
const STILL_STEP_MS = 400;           // reduced motion: how often the still frame looks for its data
const STILL_MAX_MS = 900000;         // … and for how long, the page visible (then what is in stays)
const MANY_VOICES = 16;              // more: compact rows, two columns where there is room
const DONE_KEEP_MS = 14 * 60 * 1000;      // a done line (the server keeps the file 15 min)
const CANCEL_KEEP_MS = 4000;
const BUSY_TITLE = 'Another export is being made — wait for it or cancel it';
export const SAVE_ICON = '<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true" focusable="false">'
  + '<path d="M8 2.5v7.5M4.5 6.5 8 10l3.5-3.5M3 13.5h10" fill="none" stroke="currentColor" '
  + 'stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/></svg>';

export const mixer = createVoiceMixer({ player: Player });

export { voicesKind };

const _FAMILY_NOTE = {
  gme: 'Console chip (libgme): Mute and Solo play the tune again with those voices switched off inside the emulation.',
  adlib: 'AdLib / OPL (AdPlug, Nuked OPL3): Mute and Solo play the tune again without those FM channels in the mix.',
  tracker: 'Tracker module (libopenmpt): Mute and Solo play the module again with those channels muted inside libopenmpt, picked up where it plays, with the saved render’s settings — with every channel on it is the same render as normal playback. Channel names are the module’s where it has them.',
  sid: 'C64 SID (sidplayfp): Mute and Solo play the tune again with those voices switched off; the SID’s filter and mixer act on the voices left. The muted render picks up where the tune plays and lines up with the saved one, unless the server’s sidplayfp can’t fix the C64’s power-on delay: then it can sit a few milliseconds from it. A tune for two or three SID chips has three voices per chip.',
};

// The save keys' tooltips and the note under them, built from parts: with
// ``source`` false (no source file in the ZIPs) its part — and a tracker's
// samples, which come from it — is left out whole.
const _ZIP_WHAT = {
  all: 'The full mix and every voice that is heard, alone (FLAC)',
  channels: 'The full mix and every channel that is heard, alone (FLAC)',
  instruments: 'The full mix and every instrument (or sample) that is heard, alone (FLAC)',
};
function _zipTitle(kind, source) {
  const withs = !source ? '' : kind === 'all' ? ', with the source file' : ', with the source file and the samples (WAV)';
  return `${_ZIP_WHAT[kind]}${withs}, in one ZIP`;
}
function _saveNote(tracker, source) {
  if (!tracker) return `FLAC files of the full mix and of each voice that is heard, alone${source ? ', with the tune’s source file' : ''}.`;
  return 'FLAC files of the full mix and of each channel or instrument (sample) that is heard, alone.'
    + (source ? ' With the module’s source file and its samples as WAV files.' : '');
}
// The Logic Pro project's sentence in the note, per family (a tracker
// module's audio tracks: per channel, or per channel and instrument — this
// browser's setting).
// (``source`` false — no source file in the ZIPs: none mentioned)
function _logicNote(family, tracks, source) {
  const src = source ? ' and the source file' : '';
  if (family === 'tracker') {
    return `The Logic Pro project has an audio track per channel${tracks === 'instrument' ? ' and instrument' : ''}`
      + ` with a region per note, the notes as MIDI tracks, a Sampler instrument file for each${source ? ', the MIDI file' : ' and the MIDI file'}${src}.`;
  }
  return `The Logic Pro project has an audio track per ${family === 'adlib' ? 'channel' : 'voice'}${src}.`;
}
const _LOGIC_TITLE = 'A Logic Pro project of this tune, in one ZIP';
const _MIDI_TITLE = 'The notes of every channel and instrument as a MIDI file';
const _NOT_PLAYING = 'Play this tune to mute, solo, watch and download its voices.';
let _noteSeq = 0;

// A tracker module's rows are its channels: the tab's words say so ("Voice
// mixing", the feature's name, stays).
const _channelWords = (t) => String(t || '').replace(/\bvoices\b/g, 'channels').replace(/\b1 voice\b/g, '1 channel');
const _isTrackerTune = (t) => {
  const f = String((t && t.format) || '').trim();
  return !!voicesKind(t) && TRACKER_FORMAT_NAMES.has(f) && !CHIP_FORMAT_NAMES.has(f);
};

export function mountVoicesTab({ overlay, tabBtn, pane, tabInfo }) {
  if (!overlay || !tabBtn || !pane) return null;
  pane.setAttribute('role', 'tabpanel');
  pane.setAttribute('aria-labelledby', tabBtn.id);
  pane.tabIndex = 0;
  const noteId = `ti-voices-save-note-${++_noteSeq}`;
  const instListId = `ti-voices-inst-list-${_noteSeq}`;
  pane.innerHTML = `
    <div class="ti-voices">
      <div class="ti-voices-head">
        <span class="ti-voices-status" aria-live="polite"></span>
        <button type="button" class="ti-voices-reset" hidden>All voices</button>
        <button type="button" class="ti-voices-play" hidden>Play</button>
      </div>
      <div class="ti-voices-save" role="group" aria-label="Save stems" hidden>
        <button type="button" class="ti-voices-zip" aria-describedby="${noteId}">Download all stems (ZIP)</button>
        <button type="button" class="ti-voices-zip ti-voices-zip-inst" aria-describedby="${noteId}"
                hidden>Instrument stems (ZIP)</button>
        <button type="button" class="ti-voices-zip ti-voices-zip-logic" aria-describedby="${noteId}"
                hidden>Logic Pro project (ZIP)</button>
        <button type="button" class="ti-voices-zip ti-voices-zip-midi" aria-describedby="${noteId}"
                hidden>MIDI file</button>
      </div>
      <p class="ti-voices-save-note" id="${noteId}" hidden></p>
      <div class="ti-voices-export" hidden>
        <p class="ti-voices-export-text"><span class="ti-voices-export-words"></span><span
           class="ti-voices-export-count" aria-hidden="true"></span></p>
        <div class="ti-voices-export-row">
          <progress class="ti-voices-export-bar" max="1" value="0" aria-label="Saving stems"></progress>
          <button type="button" class="ti-voices-export-cancel ti-voices-export-key">Cancel</button>
          <a class="ti-voices-export-again ti-voices-export-key" href="#" download hidden>Download again</a>
          <button type="button" class="ti-voices-export-retry ti-voices-export-key" hidden>Try again</button>
          <button type="button" class="ti-voices-export-play ti-voices-export-key" hidden>Play</button>
        </div>
      </div>
      <div class="ti-voices-inst" hidden>
        <button type="button" class="ti-voices-inst-toggle" aria-expanded="false" aria-controls="${instListId}"><span
          class="ti-voices-inst-chev" aria-hidden="true">▸</span> Download single instruments<span
          class="ti-voices-inst-k" aria-hidden="true"></span></button>
        <ul id="${instListId}" class="ti-voices-inst-list" aria-label="Instruments" hidden></ul>
      </div>
      <div class="ti-voices-list" role="group" aria-label="Voices"></div>
      <p class="ti-voices-note"></p>
    </div>`;
  const statusEl = pane.querySelector('.ti-voices-status');
  const resetBtn = pane.querySelector('.ti-voices-reset');
  const playBtn = pane.querySelector('.ti-voices-play');
  const listEl = pane.querySelector('.ti-voices-list');
  const noteEl = pane.querySelector('.ti-voices-note');
  const saveRow = pane.querySelector('.ti-voices-save');
  const saveNote = pane.querySelector('.ti-voices-save-note');
  const zipBtn = pane.querySelector('.ti-voices-zip');
  const instBtn = pane.querySelector('.ti-voices-zip-inst');
  const logicBtn = pane.querySelector('.ti-voices-zip-logic');
  const midiBtn = pane.querySelector('.ti-voices-zip-midi');
  const expEl = pane.querySelector('.ti-voices-export');
  const expBar = pane.querySelector('.ti-voices-export-bar');
  const expWords = pane.querySelector('.ti-voices-export-words');
  const expCount = pane.querySelector('.ti-voices-export-count');
  const expRow = pane.querySelector('.ti-voices-export-row');
  const expCancel = pane.querySelector('.ti-voices-export-cancel');
  const expAgain = pane.querySelector('.ti-voices-export-again');
  const expRetry = pane.querySelector('.ti-voices-export-retry');
  const expPlay = pane.querySelector('.ti-voices-export-play');
  const instWrap = pane.querySelector('.ti-voices-inst');
  const instToggle = pane.querySelector('.ti-voices-inst-toggle');
  const instChev = pane.querySelector('.ti-voices-inst-chev');
  const instK = pane.querySelector('.ti-voices-inst-k');
  const instList = pane.querySelector('.ti-voices-inst-list');

  let shownTrack = null;          // the track the panel displays
  let active = false;             // the Voices tab is the current one
  let infoKey = '', info = null, pollTimer = null, rows = [], polls = 0, pollKey = '';
  // The latest read of the voices wins: one started before it (a panel
  // redraw, a track change and a tab click can land together) is dropped
  // when its answer comes — never a second attach of the mixer.
  let loadGen = 0;
  let muted = 0, soloed = 0;
  const peaks = [];
  let buf = null;

  const playing = () => Player.currentTrack;
  const keyOf = tuneKey;

  // (a tracker's: "channels" — told by the voices read, else by its format)
  const trackerNow = () => (info ? info.family === 'tracker' : _isTrackerTune(shownTrack));
  const words = (t) => (trackerNow() ? _channelWords(t) : String(t || ''));
  function setStatus(t) { statusEl.textContent = words(t); }

  // (the tab follows ti_tabs.js's rule, less a tune the server said it can't mix)
  function syncTab() {
    // (the tab the user is reading stays — it says why nothing is offered —
    // even when the server's "unsupported" came in since)
    const kind = voicesOffered(shownTrack) || (active && voicesKind(shownTrack));
    tabBtn.hidden = !kind;
    if (!kind && active && tabInfo) tabInfo.click();
  }

  async function loadInfo() {
    clearTimeout(pollTimer); pollTimer = null;
    const my = ++loadGen;
    const t = shownTrack;
    if (!active || !t) return;
    if (!sameTune(t, playing())) {
      render(null, _NOT_PLAYING);
      return;
    }
    const key = keyOf(t);
    if (key !== pollKey) { pollKey = key; polls = 0; }      // (the "not ready" count is per tune)
    if (mixer.track && keyOf(mixer.track) === key && mixer.info && infoKey === key) {
      // (a redraw of the panel: rows already up for this tune stay — the
      // scopes keep drawing, Mute / Solo keep their state)
      if (info === mixer.info && rows.length) { paintButtons(); paintState(); showScopes(); focusAsked(); }
      else render(mixer.info, '');
      // …and the voices are read again, quietly: they can have changed — a
      // catalogue SID's chip count is stored once its first play's read of
      // the file lands, after a read of the voices made as it started (3
      // voices for a 3SID tune).  Other voices: rows for them.
      const res = await readVoices(t);
      if (my !== loadGen || shownTrack !== t || !active) return;
      if (!res || res.pending || !res.mute || !res.voices || !res.voices.length) return;
      if (!mixer.info || keyOf(mixer.track) !== key || !sameTune(t, playing())) return;
      if (sameNames(res.voices, mixer.info.voices)) return;
      muted = soloed = noVoices(res.voices.length);
      mixer.attach(playing(), res);
      render(res, '');
      return;
    }
    setStatus('Reading the voices…');
    const res = await readVoices(t);
    if (my !== loadGen || shownTrack !== t || !active) return;
    if (!res) { render(null, 'The voices could not be read.'); return; }
    if (res.pending) {
      if (++polls > POLL_MAX) { render(null, 'The voices are not ready yet — open this tab again later.'); return; }
      setStatus('Reading the voices…');
      pollTimer = setTimeout(loadInfo, POLL_MS);
      return;
    }
    if (!res.voices || !res.voices.length || !res.mute) {
      const why = res.reason === 'not-playing' ? _NOT_PLAYING
        : res.reason === 'skipped' ? 'Voice mixing is not available for this tune.'
        : 'Voice mixing is not available on this server for this tune.';
      render(null, why);
      return;
    }
    if (!sameTune(t, playing())) { render(null, _NOT_PLAYING); return; }
    infoKey = key;
    muted = soloed = noVoices(res.voices.length);
    mixer.attach(playing(), res);
    render(res, '');
  }

  const sameNames = (a, b) => !!a && !!b && a.length === b.length && a.every((x, i) => x === b[i]);

  function render(inf, message) {
    info = inf;
    listEl.textContent = '';
    rows = [];
    resetBtn.textContent = words('All voices');
    listEl.setAttribute('aria-label', trackerNow() ? 'Channels' : 'Voices');
    resetBtn.hidden = true;
    resetBtn.style.visibility = '';
    // (not playing: a key that plays it — the tune shown, its subsong)
    playBtn.hidden = !!inf || message !== _NOT_PLAYING || !shownTrack;
    paintSave(inf);
    noteEl.textContent = inf ? (_FAMILY_NOTE[inf.family] || '') + ' The saved render is never changed.' : '';
    listEl.classList.toggle('ti-voices-many', !!inf && inf.voices.length > MANY_VOICES);
    if (!inf) { setStatus(message); paintExport(); showScopes(); return; }
    const n = inf.voices.length;
    if (typeof muted !== typeof noVoices(n)) muted = soloed = noVoices(n);   // (Number ≤ 32 voices, BigInt beyond)
    const frag = document.createDocumentFragment();
    inf.voices.forEach((name, v) => {
      const row = document.createElement('div');
      row.className = 'ti-voice';
      row.dataset.voice = String(v);
      row.innerHTML = `
        <span class="ti-voice-n">${v + 1}</span>
        <span class="ti-voice-name"></span>
        <canvas class="ti-voice-scope" aria-hidden="true"></canvas>
        <button type="button" class="ti-voice-btn ti-voice-m" aria-pressed="false">M</button>
        <button type="button" class="ti-voice-btn ti-voice-s" aria-pressed="false">S</button>
        <button type="button" class="ti-voice-btn ti-voice-save">${SAVE_ICON}</button>`;
      const nameEl = row.querySelector('.ti-voice-name');
      nameEl.textContent = name;
      nameEl.title = name;                           // (cut short in a narrow panel: whole here)
      // (a name that is only the row's number: in a narrow panel the number
      // shows instead — trackinfo-styles.css)
      if (name === `Channel ${v + 1}` || name === `Voice ${v + 1}`) row.dataset.generic = '';
      const m = row.querySelector('.ti-voice-m');
      const s = row.querySelector('.ti-voice-s');
      const sv = row.querySelector('.ti-voice-save');
      m.title = `Mute ${name}`; m.setAttribute('aria-label', `Mute ${name}`);
      s.title = `Solo ${name}`; s.setAttribute('aria-label', `Solo ${name}`);
      sv.title = `Download ${name} alone (FLAC)`; sv.setAttribute('aria-label', `Download ${name} alone (FLAC)`);
      m.addEventListener('click', () => { muted ^= voiceBit(n, v); apply(); });
      s.addEventListener('click', () => { soloed ^= voiceBit(n, v); apply(); });
      sv.addEventListener('click', () => saveFromTab('stem', v, sv));
      frag.appendChild(row);
      rows.push({ row, m, s, sv, svTitle: sv.title, canvas: row.querySelector('.ti-voice-scope') });
      peaks[v] = 0.05;
    });
    listEl.appendChild(frag);
    paintExport();
    paintButtons();
    paintState();
    showScopes();
    focusAsked();
    focusSoon();
  }

  // The player bar's meter opened the tab from a voice's column (app.js
  // _openVoices): that voice's Mute key takes focus once its row is up.
  function focusAsked() {
    const v = pane.dataset.focusVoice;
    if (v === undefined) return;
    delete pane.dataset.focusVoice;
    const r = rows[Number(v)];
    if (r) r.m.focus();
  }

  function apply() {
    mixer.setAudible(audibleMask(rows.length, muted, soloed));
    paintButtons();
  }

  // The rows in view: their scopes are rendered first (a tracker module's,
  // api/voices.py) — on every new set of rows, a scroll and a resize.
  function syncFocus() {
    if (!rows.length || typeof pane.getBoundingClientRect !== 'function') return;
    const pr = pane.getBoundingClientRect();
    let lo = -1, hi = -1;
    rows.forEach(({ row }, v) => {
      if (typeof row.getBoundingClientRect !== 'function') return;
      const r = row.getBoundingClientRect();
      if (r.bottom > pr.top && r.top < pr.bottom && r.height > 0) { if (lo < 0) lo = v; hi = v; }
    });
    if (lo >= 0) mixer.setScopeFocus(lo, hi);
  }
  let focusTimer = null;
  const focusSoon = () => { if (!focusTimer) focusTimer = setTimeout(() => { focusTimer = null; syncFocus(); }, 120); };
  pane.addEventListener('scroll', focusSoon, { passive: true });

  // ── a tune's mixer, warmed (voices/warm.js): the panel showing the playing
  // tune on another tab reads its voices ahead too; not while this tab
  // shows (it reads them itself).
  setWarmGuard(() => active);
  const warm = (t) => warmVoices(t);

  function paintButtons() {
    const heard = audibleMask(rows.length, muted, soloed);
    rows.forEach(({ row, m, s }, v) => {
      m.setAttribute('aria-pressed', hasVoice(muted, v) ? 'true' : 'false');
      s.setAttribute('aria-pressed', hasVoice(soloed, v) ? 'true' : 'false');
      row.classList.toggle('ti-voice-off', !hasVoice(heard, v));
    });
    // ("All voices" keeps its place while it isn't needed: the status beside it
    //  then never re-wraps on Mute, so the save row under the head stays put — U1)
    resetBtn.hidden = false;
    resetBtn.style.visibility = muted || soloed ? '' : 'hidden';
  }

  function paintState() {
    if (!info) return;
    const st = mixer.state;
    setStatus(st === 'preparing' && mixer.audible !== allMask(rows.length)
      ? (Player.playing ? 'Preparing the mix…' : 'Muted voices play when the tune plays')
      : st === 'error' ? 'The mix could not be played — all voices are heard.'
      : st === 'on' ? 'Playing with voices muted'
      : `${rows.length} ${rows.length === 1 ? 'voice' : 'voices'}`);
  }

  resetBtn.addEventListener('click', () => {
    const had = document.activeElement === resetBtn;
    muted = soloed = noVoices(rows.length); apply();
    // (the key goes invisible: focus goes to the first voice's Mute, not to <body>)
    if (had && rows[0]) rows[0].m.focus();
  });

  // ── stems ────────────────────────────────────────────────────────────────
  // One export at a time from the tab: ``job`` (export_audio.js's words: kind,
  // family, title, voiceName, startedAt, st, end) plus the tune, its voice,
  // the handle and what was announced.  It follows the export, not the panel.
  let job = null, expHideTimer = null, expTick = null, padObs = null;

  // The save row: one ZIP key (two for a tracker module of more than one
  // instrument), the note under it saying what the ZIP holds; with the
  // server's switch on, the Logic Pro project's key (and a tracker module's
  // MIDI file) and a sentence on it in the note.
  let opts = null;
  function paintSave(inf) {
    saveRow.hidden = saveNote.hidden = !inf;
    if (!inf) { instWrap.hidden = true; return; }
    const tracker = inf.family === 'tracker';
    // (``source: false`` — no source file in the ZIPs: none mentioned)
    const source = inf.source !== false;
    zipBtn.textContent = tracker ? 'Channel stems (ZIP)' : 'Download all stems (ZIP)';
    zipBtn.dataset.title = _zipTitle(tracker ? 'channels' : 'all', source);
    instBtn.hidden = !(tracker && Number(inf.instruments) > 1);
    instBtn.dataset.title = _zipTitle('instruments', source);
    const logic = logicOffered(shownTrack, opts);
    const had = document.activeElement;
    logicBtn.hidden = !logic;
    midiBtn.hidden = !(logic && tracker);
    // (a key gone with focus on it — the switch turned off: focus to the stems key)
    if ((had === logicBtn && logicBtn.hidden) || (had === midiBtn && midiBtn.hidden)) {
      try { zipBtn.focus({ preventScroll: true }); } catch (_) { /* gone */ }
    }
    logicBtn.dataset.title = _LOGIC_TITLE;
    midiBtn.dataset.title = _MIDI_TITLE;
    saveNote.textContent = _saveNote(tracker, source) + (logic ? ` ${_logicNote(inf.family, logicTracks(), source)}` : '');
    paintInstruments(tracker && Array.isArray(inf.instrument_list) ? inf.instrument_list : []);
    if (!opts) readOpts();
  }
  // (the options read once — again after a change: export_audio.exportOptionsChanged;
  // the keys stay as they are until the new ones are in, and only the latest
  // read counts)
  let optsAsked = 0, optsGen = 0;
  function readOpts(fresh = false) {
    if (optsAsked && !fresh) return;
    const my = ++optsGen;
    optsAsked = my;
    exportOptions().then((o) => {
      if (my !== optsGen) return;
      optsAsked = 0;
      if (!o) return;
      opts = o;
      if (info) { paintSave(info); paintExport(); }
    });
  }
  globalThis.addEventListener?.('sb:export-options', () => readOpts(true));
  // (this browser's Logic Pro setting: the note says which tracks)
  globalThis.addEventListener?.('sb:logic-tracks', () => { if (info) paintSave(info); });

  // ── one instrument alone: the list under the line (N3) ──────────────────
  // ``instRows``: {li, b, n, label, title} per instrument the patterns play,
  // in module order; the list is one Tab stop (``instAt``: the key in it).
  let instRows = [], instAt = 0, instOpen = false, instSig = '';
  function paintInstruments(list) {
    const sig = list.map((x) => `${x.n}:${x.name}`).join('\n');
    instWrap.hidden = list.length < 2;
    if (sig === instSig) return;                  // (the same module: the list as it was)
    instSig = sig;
    instList.textContent = '';
    instRows = [];
    instAt = 0;
    instK.textContent = list.length ? ` (${list.length})` : '';
    const frag = document.createDocumentFragment();
    list.forEach((x, i) => {
      const nn = String(x.nn || String(x.n).padStart(2, '0'));
      const name = String(x.name || '');
      const label = `${nn} ${name}`;
      const li = document.createElement('li');
      li.className = 'ti-inst';
      li.innerHTML = `<span class="ti-inst-n"></span><span class="ti-inst-name"></span><button type="button"
        class="ti-voice-btn ti-voice-save ti-inst-save">${SAVE_ICON}</button>`;
      li.querySelector('.ti-inst-n').textContent = nn;
      const nm = li.querySelector('.ti-inst-name');
      nm.textContent = name;
      nm.title = name;
      const b = li.querySelector('.ti-inst-save');
      const title = `Download ${label} alone (FLAC)`;
      b.title = title; b.setAttribute('aria-label', title);
      b.tabIndex = i === 0 ? 0 : -1;
      b.addEventListener('click', () => { instAt = i; rove(); saveFromTab('instrument', x.n, b, label); });
      frag.appendChild(li);
      instRows.push({ li, b, n: x.n, label, title });
    });
    instList.appendChild(frag);
    paintExport();
  }
  function rove() { instRows.forEach(({ b }, i) => { b.tabIndex = i === instAt ? 0 : -1; }); }
  instToggle.addEventListener('click', () => {
    instOpen = !instOpen;
    instToggle.setAttribute('aria-expanded', instOpen ? 'true' : 'false');
    instChev.textContent = instOpen ? '▾' : '▸';
    instList.hidden = !instOpen;
  });
  instList.addEventListener('keydown', (e) => {
    const k = e.key;
    if (!instRows.length || !['ArrowUp', 'ArrowDown', 'Home', 'End'].includes(k)) return;
    e.preventDefault();
    e.stopPropagation();                          // (Track Info's own keys: not these)
    const last = instRows.length - 1;
    instAt = k === 'Home' ? 0 : k === 'End' ? last
      : Math.max(0, Math.min(last, instAt + (k === 'ArrowDown' ? 1 : -1)));
    rove();
    instRows[instAt].b.focus();
  });

  const running = () => !!job && !job.end;
  const jobShown = () => !!job && !!shownTrack && keyOf(job.track) === keyOf(shownTrack);
  // (the line in view — under its own tune or, naming it, another)
  const lineSeen = () => active && !overlay.classList.contains('hidden') && !!job && !expEl.hidden;

  // The keys: all wait while an export runs; the one that started it looks
  // engaged — only while the panel shows that export's tune.
  function paintExport() {
    const busy = running();
    const mine = busy && jobShown();
    const key = (el, isMine, title) => {
      el.disabled = busy;
      el.toggleAttribute('data-busy', mine && isMine && !job.quiet);
      el.title = busy && !(mine && isMine) ? BUSY_TITLE : title;
    };
    key(zipBtn, job?.kind === 'stems', zipBtn.dataset.title || '');
    key(instBtn, job?.kind === 'instruments', instBtn.dataset.title || '');
    key(logicBtn, job?.kind === 'logic', logicBtn.dataset.title || '');
    key(midiBtn, job?.kind === 'midi', midiBtn.dataset.title || '');
    rows.forEach(({ sv, svTitle }, v) => key(sv, job?.kind === 'stem' && job.voice === v, svTitle));
    instRows.forEach(({ b, n, title }) => key(b, job?.kind === 'instrument' && job.instrument === n, title));
    paintLine();
  }

  function paintLine() {
    clearInterval(expTick); expTick = null;
    if (!job) { expEl.hidden = true; syncPad(); return; }
    const v = quietView(lineView(job, { same: jobShown() }));
    expEl.hidden = false;
    expEl.classList.toggle('ti-voices-export-error', !!v.error);
    if (expWords.textContent !== v.text) expWords.textContent = v.text;
    expCount.textContent = v.count || '';
    expBar.hidden = v.bar === 'none';
    if (v.bar === 'indeterminate') expBar.removeAttribute('value');
    else if (v.bar !== 'none') expBar.value = v.bar;
    expBar.setAttribute('aria-label', `${job.kind === 'stem' || job.kind === 'instrument' ? `“${job.voiceName}”` : kindLabel(job)} of ${job.title}`);
    expCancel.hidden = v.key !== 'cancel';
    expAgain.hidden = v.key !== 'again';
    expRetry.hidden = v.key !== 'retry';
    expPlay.hidden = v.key !== 'play';
    if (v.key === 'again' && job.end?.id) expAgain.href = exportFileUrl(job.end.id);
    expRow.hidden = expBar.hidden && !v.key;
    if (v.count) expTick = setInterval(() => { if (job) expCount.textContent = quietView(lineView(job, { same: jobShown() })).count || ''; }, 1000);
    syncPad();
  }

  // (the first QUIET_MS of an export (export_audio.QUIET_MS — N7): no words,
  // whatever its phase, and a bar that tells nothing yet — the line and its
  // Cancel are there, the words come if it takes longer)
  function quietView(v) {
    if (job?.quiet && !job.end) return { ...v, text: '', count: '', bar: 'indeterminate' };
    return v;
  }

  // (the line sticks to the top of the list as it scrolls: a key focused
  // by Tab is never under it)
  function syncPad() {
    if (!pane.style) return;
    const h = expEl.hidden ? 0 : Math.ceil(expEl.getBoundingClientRect?.().height || 0);
    pane.style.scrollPaddingTop = h ? `${h + 8}px` : '';
  }
  // (after the frame: a change made while sizes are delivered is a loop to WebKit)
  if (typeof ResizeObserver === 'function') {
    padObs = new ResizeObserver(() => requestAnimationFrame(syncPad));
    padObs.observe(expEl);
  }
  // (not every engine keeps scroll-padding when Tab scrolls a key into view:
  // a key that lands under the line is scrolled down below it)
  function clearOfLine(el) {
    if (!el || el === pane || expEl.hidden || expEl.contains(el) || !el.getBoundingClientRect) return;
    const line = expEl.getBoundingClientRect(), box = el.getBoundingClientRect();
    if (box.bottom <= line.top || box.top >= line.bottom + 8) return;
    // (a key above the line — the head, the save keys — is at the very top)
    if (expEl.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_PRECEDING) pane.scrollTop = 0;
    else pane.scrollTop -= line.bottom + 8 - box.top;
  }
  pane.addEventListener('focusin', (e) => {
    clearOfLine(e.target);
    requestAnimationFrame(() => { if (document.activeElement === e.target) clearOfLine(e.target); });
  });

  function clearLine() {
    clearTimeout(expHideTimer); expHideTimer = null;
    job = null;
    paintExport();
  }

  // Start ``kind`` ('stem' with ``voice``, 'stems', 'instruments',
  // 'instrument' with the module's number in ``voice`` and its ``label``
  // "03 Bass") of the tune shown; ``from``: the key pressed (focus moves on
  // to Cancel).
  function saveFromTab(kind, voice, from, label = '') {
    const t = shownTrack;
    if (running() || !t || !info || !sameTune(t, playing())) return;
    begin({ kind, voice: kind === 'stem' ? voice : null, instrument: kind === 'instrument' ? voice : null,
            family: info.family, track: t, title: t.title || 'this tune',
            voiceName: kind === 'stem' ? (info.voices[voice] || `Voice ${voice + 1}`)
              : kind === 'instrument' ? label : '' }, from);
  }

  function begin(spec, from) {
    clearTimeout(expHideTimer); expHideTimer = null;
    const my = { ...spec, startedAt: Date.now(), st: null, end: null, handle: null,
                 inToast: false, saidFiles: false, saidHalf: false, quiet: true };
    job = my;
    const hadFocus = !!from && document.activeElement === from;
    paintExport();
    if (hadFocus) expCancel.focus({ preventScroll: true });     // (the key pressed is waiting now)
    // (a quick one — its stems kept on the server — says only its end)
    my.quietTimer = setTimeout(() => {
      my.quiet = false;
      if (my.end || my.inToast) return;
      // (the files already under way: the first two announcements in one)
      const files = my.st?.phase === 'files' && !my.st.waiting;
      if (files) my.saidFiles = true;
      if (!overlay.classList.contains('hidden')) {
        window.Toast?.announce?.(files ? startFilesAnnouncement(my, my.st) : startAnnouncement(my));
      }
      if (job === my) paintExport();
      if (my.st) onState(my, my.st);
    }, QUIET_MS);
    my.handle = startExport(my.track, { kind: my.kind, voice: my.voice, instrument: my.instrument });
    my.handle.listen((st) => onState(my, st));
    if (overlay.classList.contains('hidden')) toToast(my);       // (a Try again from a notice)
    my.handle.done.then((st) => onEnd(my, st));
  }

  function onState(my, st) {
    my.st = st;
    if (my.inToast || my.quiet) { if (job === my) paintLine(); return; }
    if (st.phase === 'files' && !my.saidFiles) {
      my.saidFiles = true;
      window.Toast?.announce?.(filesAnnouncement(st));
    }
    if (!my.saidHalf && halfDue(my, st)) {
      my.saidHalf = true;
      window.Toast?.announce?.('Half done.');
    }
    if (job === my) paintLine();
  }

  const replay = (my) => () => { try { Player.playTrack?.(my.track); } catch (_) { /* the player's */ } };
  const retry = (my) => () => {
    if (running()) return;
    begin({ kind: my.kind, voice: my.voice, instrument: my.instrument, family: my.family, track: my.track,
            title: my.title, voiceName: my.voiceName }, expRetry);
  };

  // The panel closed while it runs: on in a notice with Cancel (its end
  // says itself there); the line, the panel shown again on the tune, mirrors it.
  function toToast(my) {
    if (my.inToast || my.end) return;
    my.inToast = true;
    followInToast(my.handle, my, { onRetry: retry(my), onPlay: replay(my) });
  }

  function onEnd(my, st) {
    // (its own flag: a notice that follows it has set ``end`` already)
    if (my.ended) return;
    my.ended = true;
    clearTimeout(my.quietTimer);
    my.quiet = false;
    my.end = st.state === 'cancelled' ? { state: 'cancelled' } : st;
    if (job !== my) return;                       // (a newer one took the line)
    const seen = lineSeen();
    paintExport();
    if (!my.inToast) {
      if (seen) window.Toast?.announce?.(lineView(my).text);
      else if (st.state !== 'cancelled') endToast(my, st, { onRetry: retry(my), onPlay: replay(my) });
    }
    // (focus left on nothing, the gone Cancel or a key now waiting: on to
    // the line's way on — or back to the key that started it)
    const ae = document.activeElement;
    if (seen && (!ae || ae === document.body || ae === expCancel || ae.disabled)) {
      const to = !expAgain.hidden ? expAgain : !expRetry.hidden ? expRetry : !expPlay.hidden ? expPlay
        : my.kind === 'stem' ? rows[my.voice]?.sv : my.kind === 'instruments' ? instBtn
        : my.kind === 'logic' ? logicBtn : my.kind === 'midi' ? midiBtn
        : my.kind === 'instrument' ? instRows.find((r) => r.n === my.instrument)?.b : zipBtn;
      try { to?.focus({ preventScroll: true }); } catch (_) { /* gone */ }
    }
    clearTimeout(expHideTimer);
    if (st.state === 'done') expHideTimer = setTimeout(() => { if (job === my) clearLine(); }, DONE_KEEP_MS);
    else if (st.state === 'cancelled') expHideTimer = setTimeout(() => { if (job === my) clearLine(); }, CANCEL_KEEP_MS);
  }

  // A done line shown again (the tab, the panel): is its file still kept?
  async function checkKept() {
    const my = job;
    if (!my || my.end?.state !== 'done' || !my.end.id) return;
    const st = await exportState(my.end.id);
    if (st === null && job === my) { my.end = { state: 'gone' }; paintLine(); }
  }

  zipBtn.addEventListener('click', () => saveFromTab('stems', null, zipBtn));
  instBtn.addEventListener('click', () => saveFromTab('instruments', null, instBtn));
  logicBtn.addEventListener('click', () => saveFromTab('logic', null, logicBtn));
  midiBtn.addEventListener('click', () => saveFromTab('midi', null, midiBtn));
  expCancel.addEventListener('click', () => { if (running()) job.handle?.cancel(); });
  expRetry.addEventListener('click', () => { if (job?.end) retry(job)(); });
  expPlay.addEventListener('click', () => { if (job) replay(job)(); });
  playBtn.addEventListener('click', () => {
    const t = shownTrack;
    if (t) { try { Player.playTrack?.(t); } catch (_) { /* the player's */ } }
  });
  mixer.onChange(() => {
    // A new track (the mixer detached): the rows were for the old tune — off
    // they come (their Mute / Solo would do nothing).  The read of the new
    // tune is the player's track change's (below); never one from here — a
    // read started by a change of the mixer, whose read attaches the mixer,
    // is a loop.
    if (!mixer.track && info) {
      info = null; infoKey = '';
      if (active) render(null, 'Reading the voices…');
      return;
    }
    paintState();
  });

  // ── scopes ───────────────────────────────────────────────────────────────
  const scopesOn = () => vizGroupEnabled('nowPlaying');
  function syncScopeVisibility() { listEl.classList.toggle('ti-voices-noscope', !scopesOn()); }

  // The samples a scope frame reads: two windows (the trigger looks in the first).
  const scopeWin = () => Math.max(64, Math.round((info.scope_rate || 22050) * SCOPE_MS / 1000));

  // One frame of every voice's scope; true when there was data to draw.
  function drawScopes() {
    if (!info || !rows.length) return false;
    const win = scopeWin();
    const need = win * 2;
    if (!buf || buf.length !== need) buf = new Float32Array(need);
    const style = getComputedStyle(listEl);
    const ink = style.getPropertyValue('--ti-scope-ink').trim() || '#6ff7e9';
    const dim = style.getPropertyValue('--ti-scope-dim').trim() || 'rgba(255,255,255,0.15)';
    let any = false;
    rows.forEach(({ canvas }, v) => {
      const dpr = window.devicePixelRatio || 1;
      const w = Math.max(1, Math.round(canvas.clientWidth * dpr));
      const h = Math.max(1, Math.round(canvas.clientHeight * dpr));
      if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
      const c = canvas.getContext('2d');
      c.clearRect(0, 0, w, h);
      c.fillStyle = dim;
      c.fillRect(0, Math.floor(h / 2), w, Math.max(1, Math.round(dpr)));
      if (!mixer.scopeWindow(v, need, buf)) return;
      any = true;
      // Trigger: the first rising zero crossing in the first half.
      let t0 = 0;
      for (let i = 1; i < win; i++) { if (buf[i - 1] < 0 && buf[i] >= 0) { t0 = i; break; } }
      let pk = 0;
      for (let i = t0; i < t0 + win; i++) { const a = Math.abs(buf[i]); if (a > pk) pk = a; }
      // Auto-gain, slow to shrink so quiet passages don't jump.
      peaks[v] = Math.max(pk, peaks[v] * 0.97, 0.002);
      const g = 0.45 * h / peaks[v];
      c.strokeStyle = ink;
      c.lineWidth = Math.max(1, dpr * 1.2);
      c.beginPath();
      for (let i = 0; i < win; i++) {
        const x = (i / (win - 1)) * w;
        const y = h / 2 - buf[t0 + i] * g;
        if (i) c.lineTo(x, y); else c.moveTo(x, y);
      }
      c.stroke();
    });
    return any;
  }

  // Reduced motion: one still frame of these rows, filled in as the voices'
  // data comes — drawn at once (the centre lines, and the voices whose data
  // is in), again each time more voices are in (a 3SID tune's nine renders
  // wait for background slots one after another: on a small server that can
  // take minutes), the last time once every voice is in; then nothing.  A
  // panel redraw that keeps the rows keeps the frame; the tab shown again,
  // the window resized or the look changed draw a new one.  Gives up after
  // STILL_MAX_MS of waiting on a visible page, with a last frame of what is in.
  let stillTimer = null, stillRows = null, stillDone = false;
  function stillFrame() {
    if (!active || !scopesOn() || !info) {
      clearTimeout(stillTimer); stillTimer = null;
      mixer.wantScopes(false);
      return;
    }
    if (stillRows === rows && (stillDone || stillTimer)) return;     // (drawn, or on its way)
    clearTimeout(stillTimer);
    stillRows = rows; stillDone = false;
    mixer.wantScopes(true);
    let drawnOnce = false, best = 0, waited = 0;
    const step = () => {
      stillTimer = null;
      if (stillRows !== rows) return;                               // (new rows: their own frame)
      if (!info) { mixer.wantScopes(false); return; }
      if (!active || !prefersReducedMotion()) { mixer.wantScopes(active && scopesOn()); return; }
      mixer.wantScopes(true);                                       // (a freeze meanwhile turned them off)
      const st = mixer.scopeReady(scopeWin() * 2);
      const have = st === 'none' ? 0 : voicesIn();
      if (!drawnOnce || st === 'full' || have > best) {
        drawScopes(); drawnOnce = true; best = Math.max(best, have);
      }
      if (typeof document === 'undefined' || !document.hidden) waited += STILL_STEP_MS;
      if (st === 'full' || waited > STILL_MAX_MS) {
        if (st !== 'full') drawScopes();                            // (the last of what is in)
        stillDone = true; mixer.wantScopes(false); return;
      }
      stillTimer = setTimeout(step, STILL_STEP_MS);
    };
    step();
  }
  // How many voices have a sound in the samples a frame draws now (a voice
  // whose render hasn't reached them reads silent).
  function voicesIn() {
    const need = scopeWin() * 2;
    if (!buf || buf.length !== need) buf = new Float32Array(need);
    let k = 0;
    for (let v = 0; v < rows.length; v++) {
      if (!mixer.scopeWindow(v, need, buf)) continue;
      for (let i = 0; i < need; i++) if (buf[i] > 1e-4 || buf[i] < -1e-4) { k++; break; }
    }
    return k;
  }
  // A new still frame: the tab shown again, the window resized, the look changed.
  function freshStill() {
    if (!active || !prefersReducedMotion() || !info) return;
    stillRows = null;
    stillFrame();
  }
  let resizeTimer = null;
  window.addEventListener('resize', () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(() => { freshStill(); syncFocus(); }, 300); });
  if (typeof MutationObserver === 'function' && typeof document !== 'undefined' && document.documentElement) {
    new MutationObserver(freshStill).observe(document.documentElement,
      { attributes: true, attributeFilter: ['data-theme', 'data-ui-style'] });
  }

  const scopes = registerViz({
    host: listEl, group: 'nowPlaying', fps: 30, hideWhenOff: false,
    draw: () => {
      if (!active || !scopesOn()) return;
      mixer.wantScopes(true);
      drawScopes();
    },
    freeze: () => {
      // Switches off: the scopes hide (Mute / Solo stay); reduced motion: still.
      syncScopeVisibility();
      mixer.wantScopes(false);
      if (active && prefersReducedMotion()) stillFrame();
    },
  });
  function showScopes() {
    syncScopeVisibility();
    scopes.refresh();
    if (active && prefersReducedMotion()) stillFrame();
  }
  window.addEventListener('sb:viz-settings', showScopes);

  // ── the panel's events ───────────────────────────────────────────────────
  overlay.addEventListener('trackinfo:render', (e) => {
    const t = e?.detail?.track || null;
    const moved = !!shownTrack && !!t && keyOf(shownTrack) !== keyOf(t);
    shownTrack = t;
    if (moved && job?.end) clearLine();           // (an ended line goes when the panel moves on)
    else if (job) { paintExport(); checkKept(); }
    syncTab();
    if (active) loadInfo();
    else warm(t);
  });
  overlay.addEventListener('trackinfo:tab', (e) => {
    active = e?.detail?.tab === 'voices';
    if (!active) { mixer.wantScopes(false); clearTimeout(pollTimer); }
    else { polls = 0; stillRows = null; loadInfo(); focusSoon(); checkKept(); }  // (shown again: a new still frame)
    showScopes();
  });
  overlay.addEventListener('trackinfo:close', () => {
    active = false;
    if (running()) toToast(job);
    else if (job?.end && job.end.state !== 'done') clearLine();   // (an error stays while the panel is open)
    delete pane.dataset.focusVoice;
    mixer.wantScopes(false);
    clearTimeout(pollTimer);
    showScopes();
  });
  Player.on('trackchange', () => {
    // (the read-ahead of a tune that starts: voices/warm.js)
    if (active) setTimeout(loadInfo, 0);
  });
  Player.on('statechange', () => paintState());

  return { mixer, refresh: loadInfo };
}
