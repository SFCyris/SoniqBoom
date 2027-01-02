// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * export_audio.js — "Save audio" and stems (api/export_audio.py).
 *
 * A rendered tune (SID, trackers, Amiga, AdLib, chip formats, …) is saved as
 * heard: the server's reference render of it, as FLAC, at the stereo width
 * this browser plays it with.  Stems (the Voices tab): one voice alone, or
 * the full mix and every voice — a tracker module's every channel, or every
 * instrument heard — in one ZIP with the tune's source file(s).  The server
 * makes the file in the background; this module starts it, follows its
 * progress (the reference render first — no fraction can be told for it —
 * then the files), lets it be cancelled, and hands the finished file to the
 * browser's downloads.  The texts every view shows (the Voices tab's line, a
 * progress notice) are made here: ``lineView`` / ``toastView`` /
 * ``doneText``; a progress notice (``followInToast``) has one key, Cancel,
 * and no × (closing it never cancels, nor lets the file come unannounced).
 *
 * Also: one instrument of a tracker module alone (``kind`` 'instrument'), a
 * tune's FLAC with its source files in one ZIP (``saveAudioWithSource``,
 * 'source' — for the accounts ``exportOptions().source`` allows), several
 * tunes' FLACs in one ZIP (``saveTunes``, 'tunes': POST /api/exports), and a
 * Logic Pro project ('logic', ``saveLogicProject``: a ZIP — its audio tracks
 * per channel, or per channel and instrument, as this browser's setting says)
 * or a tracker module's MIDI file ('midi', ``saveMidi``) — offered while the
 * server's switch (``exportOptions().logic``) is on.
 */
import { Player } from './player.js';

const POLL_MS = 700;
// (the first polls come sooner: an export the server makes at once — its
// stems kept from an earlier one — ends before the views' QUIET_MS)
const POLL_SOON = [120, 200];
export const DONE_TOAST_MS = 20000;      // the done notice ("Download again")
const ERROR_TOAST_MS = 15000;
const LARGE_BYTES = 2e9;                 // an estimate past this is said (an upper bound)
// A notice's words change only for a phase still current this long after it
// began (a quick export never reads out two phases in a row) — the Voices
// tab's line waits as long before its first words.
export const QUIET_MS = 400;
// "Half done." only for an export that has run this long (a quick one says
// its start and its end, no more).
export const HALF_AFTER = { ms: 5000 };

/** May "Half done." be said of ``job`` at state ``st``: half the files made,
 *  running ≥ HALF_AFTER, and not the end. */
export function halfDue(job, st, now = Date.now()) {
  return !!st && st.state !== 'done' && st.phase === 'files' && (Number(st.progress) || 0) >= 0.5
    && now - (job.startedAt ?? now) >= HALF_AFTER.ms;
}

/** Can ``t`` be saved this way: a library tune the server renders. */
export function canSaveAudio(t) {
  return !!(t && t.id && !t.stationId && !t.radio && Player.isRenderedTrack?.(t));
}

function _query(t, kind, voice, instrument) {
  const p = new URLSearchParams({ kind });
  if (kind === 'logic') p.set('tracks', logicTracks());
  if (Number.isInteger(t.subsong)) p.set('subsong', String(t.subsong));
  if (Number.isInteger(voice)) p.set('voice', String(voice));
  if (Number.isInteger(instrument)) p.set('instrument', String(instrument));
  const w = _width();
  if (w !== null) p.set('width', String(w));
  return p.toString();
}

function _width() {
  const w = Number(Player.stereoWidth);
  return Number.isFinite(w) ? Math.round(w) : null;
}

// A Logic Pro project's audio tracks (a tracker module's): one per channel
// ('channel', the default) or per channel and instrument ('instrument') —
// this browser's setting (Settings › Playback), sent as ``tracks=``.
export const LOGIC_TRACKS_KEY = 'sb_logic_tracks';
export function logicTracks() {
  let v = null;
  try { v = globalThis.localStorage?.getItem(LOGIC_TRACKS_KEY); } catch (_) { /* storage blocked */ }
  return v === 'instrument' ? 'instrument' : 'channel';
}
/** Keep this browser's setting (``sb:logic-tracks`` on the page: the Voices
 *  tab's note repaints). */
export function setLogicTracks(v) {
  try { globalThis.localStorage?.setItem(LOGIC_TRACKS_KEY, v === 'instrument' ? 'instrument' : 'channel'); } catch (_) { /* storage blocked */ }
  try { globalThis.dispatchEvent?.(new CustomEvent('sb:logic-tracks')); } catch (_) { /* no events */ }
}

// ── what this account is offered (GET /api/exports/options) ──────────────
let _options = null;
/** ``{source, source_for, tunes_max, logic}``: may this account save a tune's
 *  source ("Audio and source"), for which tunes ('all' | 'no-voices': those
 *  without a Voices tab), how many tunes go in one ZIP, and are Logic Pro
 *  projects and MIDI files offered (the server's switch).  Read once; a
 *  failed read is read again next time (null meanwhile);
 *  ``exportOptionsChanged`` has them read again. */
export function exportOptions() {
  if (!_options) {
    _options = fetch('/api/exports/options', { credentials: 'include' })
      .then((r) => (r.ok ? r.json() : null))
      .catch(() => null)
      .then((o) => { if (!o) _options = null; return o; });
  }
  return _options;
}

/** The options changed — the server's switch turned, or an export refused
 *  because it is off: read them again next time, and the views that offer
 *  the keys read them again (``sb:export-options`` on the page). */
export function exportOptionsChanged() {
  _options = null;
  try { globalThis.dispatchEvent?.(new CustomEvent('sb:export-options')); } catch (_) { /* no events */ }
}

/** Is "Logic Pro project (ZIP)" offered for ``t``: the server's switch on
 *  (``options``, as ``exportOptions`` read them) and a tune it renders. */
export function logicOffered(t, options) {
  return !!(options && options.logic === true && canSaveAudio(t));
}

// The game MIDI formats (a track's ``format``) whose songs the server writes
// as a Standard MIDI File — MIDI in another container (api/export_audio.py
// GM_FORMATS).
const GM_FORMATS = new Set(['XMIDI', 'HMI MIDI', 'HMP MIDI', 'GMF MIDI', 'DMX MUS']);
// ... and those whose instrument numbers are General MIDI's (an XMIDI or GMF
// song's are often its game's own: api/export_daw.py _GM_PROGRAMS).
const GM_PROGRAM_FORMATS = new Set(['HMI MIDI', 'HMP MIDI', 'DMX MUS']);

/** Is ``t`` a game MIDI song the server writes as a General MIDI file
 *  (``options.gm``: its midirender does)? */
export function gmOffered(t, options) {
  return logicOffered(t, options) && options.gm === true && GM_FORMATS.has(String(t?.format || ''));
}

/** Is "MIDI file" offered for ``t``: as ``logicOffered``, for a tracker
 *  module the Voices tab mixes (``isTracker(t)`` — voices/warm.js
 *  ``trackerOffered``) — and for a game MIDI song (``gmOffered``). */
export function midiOffered(t, options, isTracker) {
  return (logicOffered(t, options) && !!(isTracker && isTracker(t))) || gmOffered(t, options);
}

/** The menu entry's words: "General MIDI file" for a game MIDI song whose
 *  instrument numbers are General MIDI's (DMX MUS, HMI, HMP). */
export function midiLabel(t, options) {
  return gmOffered(t, options) && GM_PROGRAM_FORMATS.has(String(t?.format || ''))
    ? 'General MIDI file' : 'MIDI file';
}

/** Is "Audio and source (ZIP)" offered for ``t``, given the ``options`` read
 *  (``exportOptions``) and ``voicesOffered`` (voices/warm.js: does the tune
 *  have a Voices tab, whose stems ZIPs hold its source already). */
export function sourceOffered(t, options, voicesOffered = null) {
  if (!options || !options.source || !canSaveAudio(t)) return false;
  return options.source_for === 'all' || !(voicesOffered && voicesOffered(t));
}

// A track's ``defect`` that means it can't be played: undecodable ("corrupt"),
// refused twice by its renderer ("unplayable"), a package of no tunes
// ("empty") — the server's rule (``export_audio._tune_kind``).
const _CANT_PLAY = new Set(['corrupt', 'empty', 'unplayable']);

/** The tunes of ``tracks`` that can be saved, as this page tells — a rendered
 *  library tune, not offline, not one that can't be played; each (id,
 *  subsong) once.  (The server tells for itself: this is for the labels and
 *  the cap.) */
export function savableTunes(tracks) {
  const seen = new Set(), out = [];
  for (const t of tracks || []) {
    if (!canSaveAudio(t) || t.offline || _CANT_PLAY.has(t.defect)) continue;
    const k = _tuneKey(t);
    if (seen.has(k)) continue;
    seen.add(k);
    out.push(t);
  }
  return out;
}

/** The browser saves the finished export (its name: the server's). */
export function downloadExport(id) {
  const a = document.createElement('a');
  a.href = exportFileUrl(id);
  a.download = '';
  a.rel = 'noopener';
  a.style.display = 'none';
  document.body.appendChild(a);
  a.click();
  a.remove();
}

export const exportFileUrl = (id) => `/api/exports/${encodeURIComponent(id)}/file`;

/** The export's state on the server: null when it is no longer kept,
 *  undefined when that couldn't be told (the server unreachable). */
export async function exportState(id) {
  try {
    const r = await fetch(`/api/exports/${encodeURIComponent(id)}`, { credentials: 'include' });
    if (r.status === 404) return null;
    return r.ok ? await r.json() : undefined;
  } catch (_) {
    return undefined;
  }
}

// ── errors ────────────────────────────────────────────────────────────────
export const NETWORK_ERROR = 'the server could not be reached.';
export const GONE_ERROR = 'the server no longer has this export — try again.';
// Polls that fail for this long in a row: the export is lost to this page (a
// Wi-Fi handover is waited out; well under the server's 150 s abandon time).
export const POLL_GIVE_UP = { ms: 60000 };
// … and for this long: the views say "Waiting for the server…" (Cancel stays).
export const POLL_WAIT = { ms: 10000 };

/** The words of a refused request: the server's ``detail``, else a sentence
 *  of our own (never a bare "Internal Server Error"). */
function _refusal(status, detail) {
  if (status >= 500 && (!detail || detail === 'Internal Server Error')) {
    return `the server failed (error ${status}).`;
  }
  if (typeof detail === 'string' && detail) return detail;
  return `the server refused it (error ${status}).`;
}

/** The way out of a failed export: 'play' (the stems need the tune to play
 *  again, with its current settings), 'retry' (it can go another time) or
 *  null (it can't be made for this tune). */
export function recoveryOf(st) {
  if (!st || st.state !== 'error') return null;
  const e = String(st.error || '');
  const s = Number(st.status) || 0;
  if (/play this tune first|play the tune again/i.test(e)) return 'play';
  if (st.network || s === 429 || s >= 500) return 'retry';
  if (/left the cache|still being read|try again/i.test(e)) return 'retry';
  if (/the renders failed/i.test(e)) return 'retry';     // (several tunes, none saved)
  return null;
}

/**
 * Start an export of tune ``t`` — ``kind`` 'audio' | 'source' | 'stem' (with
 * ``voice``) | 'stems' | 'instruments' | 'instrument' (with ``instrument``,
 * the module's number) | 'logic' | 'midi' — or of several tunes (``kind`` 'tunes', ``tunes``
 * the rows to send: [{id, subsong}], ``t`` unused) — and follow it.  Returns a handle:
 * ``listen(fn)`` (``fn(state)`` for every state read — ``phase`` "render" /
 * "files", ``progress`` of the files, ``files_done`` / ``files_total`` …;
 * answers an unlisten), ``state`` (the last one read), ``id``, ``cancel()``
 * and ``done``, which resolves with the export's last state ({state: 'done'
 * | 'error' | 'cancelled', …}; an error carries ``status`` / ``network``);
 * on 'done' the file has been handed to the browser.  ``onProgress(fraction,
 * state, st)``: one listener given at the start.
 */
export function startExport(t, { kind = 'audio', voice = null, instrument = null, tunes = null,
                                  onProgress = null, download = true } = {}) {
  let id = null, stopped = false, timer = null, wake = null, last = null;
  const listeners = new Set();
  if (onProgress) listeners.add((st) => onProgress(st.progress || 0, st.state, st));
  const emit = (st) => {
    last = st;
    for (const fn of [...listeners]) { try { fn(st); } catch (_) { /* a view's error: not the export's */ } }
  };
  const done = (async () => {
    let r, body;
    try {
      r = kind === 'tunes'
        ? await fetch('/api/exports', {
          method: 'POST', credentials: 'include', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ tunes, width: _width() }) })
        : await fetch(`/api/tracks/${encodeURIComponent(t.id)}/export?${_query(t, kind, voice, instrument)}`,
          { method: 'POST', credentials: 'include' });
      body = await r.json().catch(() => ({}));
    } catch (_) {
      return stopped ? { state: 'cancelled' } : { state: 'error', error: NETWORK_ERROR, network: true };
    }
    if (r.status !== 202) {
      // (Logic Pro / MIDI turned off on the server since the keys were shown:
      // the views drop them)
      if (r.status === 403 && (kind === 'logic' || kind === 'midi')) exportOptionsChanged();
      return stopped ? { state: 'cancelled' }
        : { state: 'error', error: _refusal(r.status, body?.detail), status: r.status };
    }
    id = body.id;
    if (stopped) { _delete(id); return { state: 'cancelled' }; }
    let st = body, missedSince = null, polls = 0;
    for (;;) {
      // (``waiting``: the polls have missed for POLL_WAIT — the state is the last one read)
      emit(missedSince !== null && Date.now() - missedSince >= POLL_WAIT.ms ? { ...st, waiting: true } : st);
      if (!['queued', 'rendering'].includes(st.state)) break;
      const wait = polls < POLL_SOON.length ? POLL_SOON[polls] : POLL_MS;
      polls++;
      await new Promise((res) => { wake = res; timer = setTimeout(res, wait); });
      if (stopped) return { state: 'cancelled' };
      let q = null;
      try {
        q = await fetch(`/api/exports/${encodeURIComponent(id)}`, { credentials: 'include' });
        if (q.ok) st = await q.json();
      } catch (_) { q = null; }
      // (cancelled while that poll was out: its answer counts for nothing)
      if (stopped) return { state: 'cancelled' };
      if (q && q.ok) { missedSince = null; continue; }
      if (q && (q.status === 401 || q.status === 403)) {
        return { state: 'error', error: 'you are no longer signed in.', status: q.status };
      }
      if (q && q.status === 404) {
        // (not a cancel of ours: the server restarted, or stopped it)
        return { state: 'error', error: GONE_ERROR, status: 404 };
      }
      // (a missed poll: the next one — until the server stays away)
      missedSince ??= Date.now();
      if (Date.now() - missedSince >= POLL_GIVE_UP.ms) {
        return q ? { state: 'error', error: _refusal(q.status, null), status: q.status }
          : { state: 'error', error: NETWORK_ERROR, network: true };
      }
    }
    if (stopped) return { state: 'cancelled' };
    if (st.state === 'done' && download) downloadExport(id);
    return st;
  })();
  return {
    get id() { return id; },
    get state() { return last; },
    listen(fn) { listeners.add(fn); return () => listeners.delete(fn); },
    cancel() {
      if (stopped) return;
      stopped = true;
      clearTimeout(timer);
      if (wake) wake();
      if (id) _delete(id);
    },
    done,
  };
}

function _delete(id) {
  fetch(`/api/exports/${encodeURIComponent(id)}`, { method: 'DELETE', credentials: 'include' }).catch(() => {});
}

// ── the words ─────────────────────────────────────────────────────────────
// A ``job`` (what the views know of an export): ``kind`` ('audio' | 'source'
// | 'stem' | 'stems' | 'instruments' | 'instrument' | 'tunes' | 'logic' |
// 'midi'), ``family`` (the voices' — 'tracker' names its ZIP "Channel stems";
// a Logic Pro project's comes with its state when the view can't tell), ``title``,
// ``voiceName`` (a stem; an instrument's "03 Bass"), ``count`` (tunes: the
// savable ones sent), ``startedAt``,
// ``st`` (the last state read, null before the first) and ``end`` (the last
// state once it ended; {state: 'gone'}: no longer kept on the server).

/** "1.2 MB": decimal units, as the downloads list shows them. */
export function fmtSize(n) {
  n = Number(n) || 0;
  if (n < 1e6) return `${Math.max(1, Math.round(n / 1e3))} KB`;
  if (n < 1e9) return `${(n / 1e6).toFixed(1)} MB`;
  return `${(n / 1e9).toFixed(1)} GB`;
}

/** "All stems" (SID, console chips, AdLib), "Channel stems" (a tracker
 *  module), "Instrument stems", "Logic Pro project" or "MIDI file". */
export function kindLabel(job) {
  if (job.kind === 'logic') return 'Logic Pro project';
  if (job.kind === 'midi') return 'MIDI file';
  if (job.kind === 'instruments') return 'Instrument stems';
  return job.family === 'tracker' ? 'Channel stems' : 'All stems';
}

// (one voice, or one instrument: a FLAC named for it)
const _one = (job) => job.kind === 'stem' || job.kind === 'instrument';
// (a Logic Pro project or a MIDI file: one thing, its name capitalised)
const _daw = (job) => job.kind === 'logic' || job.kind === 'midi';
const _what = (job) => (_one(job) ? `“${job.voiceName}”` : kindLabel(job).toLowerCase());
const _n = (n, one, many) => `${n} ${n === 1 ? one : many}`;
const _and = (xs) => (xs.length < 2 ? xs.join('') : `${xs.slice(0, -1).join(', ')} and ${xs[xs.length - 1]}`);

/** The first of an export's (at most four) announcements. */
export function startAnnouncement(job) {
  if (job.kind === 'tunes') return `${_tunesWords(job)}.`;
  if (job.kind === 'source') return `Saving “${job.title}” with its source.`;
  if (_daw(job)) return `Saving “${job.title}” as a ${kindLabel(job)}.`;
  return `Saving ${_what(job)} of “${job.title}”.`;
}

// "Saving 3 tunes as FLAC (1 of the selection can’t be saved this way)":
// k the tunes the server took, m the rows it left out at the start.
function _tunesWords(job) {
  const st = job.st;
  const k = st ? Number(st.files_total) || 0 : Number(job.count) || 0;
  const m = Number(job.leftAtStart) || 0;
  return `Saving ${_n(k, 'tune', 'tunes')} as FLAC`
    + (m ? ` (${m} of the selection can’t be saved this way)` : '');
}

/** The second: the reference render is in, the files are made. */
export function filesAnnouncement(st) {
  if (st?.kind === 'midi') return 'Rendered — writing the notes.';
  const n = Number(st?.files_total) || 0;
  return `Rendered — making ${_n(n, 'file', 'files')}.`;
}

/** The first two in one (the files already under way when the first is
 *  said): "Saving channel stems of “T” — 5 files." */
export function startFilesAnnouncement(job, st) {
  if (job.kind === 'midi') return startAnnouncement(job);         // (one file: no number)
  const n = Number(st?.files_total) || 0;
  return `${startAnnouncement(job).slice(0, -1)} — ${_n(n, 'file', 'files')}.`;
}

/** "Not saved: the render left the cache…" — a server's sentence after a
 *  prefix starts lower-case, as the client's own do. */
const _lc = (e) => String(e).replace(/^(?!Logic Pro)[A-Z](?![A-Z])/, (c) => c.toLowerCase());

/** What a finished export sent to the downloads. */
export function doneText(job, st) {
  const name = String(st?.filename || '');
  const size = fmtSize(st?.size);
  const w = Number(st?.width);
  const width = Number.isFinite(w) && Math.round(w) !== 100 ? ` At stereo width ${Math.round(w)} %.` : '';
  // (a MIDI file, a Logic Pro project: no stereo width — the project holds the render at 100 %)
  if (job.kind === 'midi') return `Sent to your downloads: “${name}” (${size}).`;
  if (job.kind === 'audio' || _one(job)) return `Sent to your downloads: “${name}” (${size}).${width}`;
  const base = name.replace(/\.zip$/i, '');
  if (job.kind === 'logic') return `Sent to your downloads: “${base}” (${size}) — ${_logicWhat(job, st)}`;
  if (job.kind === 'source') {
    const n = Number(st?.source_files) || 0;
    const k = Number(st?.source_missing) || 0;
    if (!st?.source) {
      return `Sent to your downloads: “${base}” (${size}) — the FLAC; the source couldn’t be read, so it isn’t included.${width}`;
    }
    return `Sent to your downloads: “${base}” (${size}) — the FLAC and ${_n(n, 'source file', 'source files')}`
      + (k ? `; ${k} couldn’t be read and aren’t included.` : '.') + width;
  }
  if (job.kind === 'tunes') {
    const k = Number(st?.saved) || 0;
    const m = Number(st?.skipped) || 0;
    return `Sent to your downloads: “${base}” (${size}) — ${_n(k, 'tune', 'tunes')} as FLAC.`
      + (m ? ` ${m} couldn’t be saved; About these files.txt lists ${m === 1 ? 'it' : 'them'}.` : '');
  }
  const n = Number(st?.stems) || 0;
  const noun = job.kind === 'instruments' ? ['instrument', 'instruments']
    : job.family === 'tracker' ? ['channel', 'channels'] : ['voice', 'voices'];
  const k = Number(st?.skipped) || 0;
  // (every voice silent: the full mix alone — no "0 voices")
  const parts = n || !k || job.kind !== 'stems' ? ['the full mix', _n(n, ...noun)] : ['the full mix'];
  if (st?.source) parts.push(Number(st.source_files) > 1 ? 'the source files' : 'the source file');
  // (a tracker module's samples as WAV files, in Samples/)
  const wavs = Number(st?.samples) || 0;
  if (wavs > 0) parts.push(_n(wavs, 'sample', 'samples'));
  let s = `Sent to your downloads: “${base}” (${size}) — ${_and(parts)}.`;
  if (job.kind === 'instruments' && k > 0) {
    s += k === 1 ? ' 1 instrument that is never heard was left out.'
      : ` ${k} instruments that are never heard were left out.`;
  }
  // (a channel / voice silent all through the tune: no file — About these files.txt names it)
  if (job.kind === 'stems' && k > 0) {
    s += k === 1 ? ` 1 silent ${noun[0]} was left out.` : ` ${k} silent ${noun[1]} were left out.`;
  }
  if (st?.source_missing) s += ' The source file couldn’t be read, so it isn’t included.';
  return s + width;
}

// A Logic Pro export's contents: "a Logic Pro project of 3 audio tracks, the
// full mix and the source file." — for a tune with notes "two Logic Pro
// projects (Notes of 4 audio and 16 MIDI tracks; Instruments, …), …" (+ the
// silent voices left out, a source that couldn't be read)
function _logicWhat(job, st) {
  // (``project_midi_tracks``: the first project's own — none where the tune
  // has more MIDI tracks than a project holds: they are in the Instruments
  // projects, ``midi_tracks`` their total)
  const a = Number(st?.audio_tracks) || 0;
  const m = Number(st?.project_midi_tracks ?? st?.midi_tracks) || 0;
  // (the notes layout: the .mid is in the ZIP — also when the project is too
  // big for its MIDI tracks: ``midi_tracks`` 0, ``notes`` > 0)
  const notes = st?.layout === 'notes' || Number(st?.notes) > 0;
  const tracks = m ? `${a} audio and ${_n(m, 'MIDI track', 'MIDI tracks')}`
    : _n(a, 'audio track', 'audio tracks');
  // (a tune with notes: the project of its voices and the project of its notes)
  // The projects: one of the tune's tracks — "Notes" where its audio is cut
  // at the notes — and (``instruments_loaded``) one or more of the MIDI
  // tracks alone, a Sampler with its own instrument on each.
  const loaded = Number(st?.instruments_loaded) > 0;
  const n = Number(st?.projects) || 1;
  // (``notes_project``: the first is "… - Notes.logicx")
  const cut = st?.notes_project === true;
  const count = ['', 'a', 'two', 'three', 'four', 'five'][n] || String(n);
  const inst = n > 2 ? `${n - 1} Instruments projects, with the MIDI tracks’ instruments loaded`
    : 'Instruments, with the MIDI tracks’ instruments loaded';
  const parts = [loaded
    ? `${count} Logic Pro projects (${cut ? 'Notes' : 'one'} of ${tracks}; ${inst})`
    : `a Logic Pro project of ${tracks}`];
  // (a tune with voices: its full mix beside the project — 00 Full mix.wav; a
  // mix-only project's one track is that mix)
  if (st?.layout === 'notes' || st?.layout === 'stems') parts.push('the full mix');
  if (notes) parts.push('the MIDI file');
  if (st?.source) parts.push(Number(st.source_files) > 1 ? 'the source files' : 'the source file');
  let s = `${_and(parts)}.`;
  const k = Number(st?.skipped) || 0;
  if (k > 0) {
    // (a tracker's and an AdLib tune's are channels, a SID's or console chip's voices)
    // (``unit``: the server's word for a track of this tune's family)
    const fam = job.family || st?.family;
    const chan = st?.unit ? st.unit === 'channel' : fam === 'tracker' || fam === 'adlib';
    const noun = chan ? ['channel', 'channels'] : ['voice', 'voices'];
    s += k === 1 ? ` 1 silent ${noun[0]} was left out.` : ` ${k} silent ${noun[1]} were left out.`;
  }
  if (st?.source_missing) s += ' The source file couldn’t be read, so it isn’t included.';
  return s;
}

const _secs = (job, now) => ` ${Math.max(0, Math.floor((now - (job.startedAt ?? now)) / 1000))} s`;

/**
 * The Voices tab's line for ``job``: ``{ text, count, bar, key, error }`` —
 * ``count`` an elapsed counter beside the text, ``bar`` 'none' |
 * 'indeterminate' | a fraction, ``key`` 'cancel' | 'again' | 'retry' |
 * 'play' | null.  ``same``: the panel shows the export's tune (else the line
 * names it).
 */
export function lineView(job, { same = true, now = Date.now() } = {}) {
  const end = job.end;
  if (end) {
    if (end.state === 'done') return { text: doneText(job, end), count: '', bar: 'none', key: 'again', error: false };
    if (end.state === 'gone') {
      return { text: 'This file is no longer kept — save it again.', count: '', bar: 'none', key: null, error: false };
    }
    if (end.state === 'error') {
      return { text: `Not saved: ${_lc(end.error || 'the export failed.')}`, count: '', bar: 'none',
               key: recoveryOf(end), error: true };
    }
    return { text: 'Cancelled — nothing was saved.', count: '', bar: 'none', key: null, error: false };
  }
  const st = job.st;
  if (!st) return { text: 'Starting…', count: '', bar: 'indeterminate', key: 'cancel', error: false };
  if (st.waiting) return { text: 'Waiting for the server…', count: '', bar: 'indeterminate', key: 'cancel', error: false };
  if (st.phase !== 'files') {
    return { text: `Rendering “${job.title}” first…`, count: _secs(job, now), bar: 'indeterminate',
             key: 'cancel', error: false };
  }
  const label = _one(job) ? `“${job.voiceName}”` : kindLabel(job);
  const who = same ? label : `${label} of “${job.title}”`;
  let text = _one(job) ? `${who}: making the FLAC…`
    : job.kind === 'midi' ? `${who}: writing the notes…`
    : `${who}: ${Number(st.files_done) || 0} of ${Number(st.files_total) || 0} files`;
  if (!_one(job) && Number(st.estimate_bytes) > LARGE_BYTES) {
    text += ` This one is large (up to ${(st.estimate_bytes / 1e9).toFixed(1)} GB).`;
  }
  return { text, count: '', bar: Math.max(0, Math.min(1, Number(st.progress) || 0)), key: 'cancel', error: false };
}

/** A progress notice's words: ``text`` (read out when it changes — at most
 *  three times) and ``count`` (shown, never read out: an aria-hidden span). */
export function toastView(job, now = Date.now()) {
  const st = job.st;
  if (job.kind === 'tunes') {
    // (the words stay; how far it is never read out)
    const d = Number(st?.files_done) || 0, k = Number(st?.files_total) || 0, cur = st?.current_title;
    return { text: _tunesWords(job), count: st?.waiting ? ' — waiting for the server…'
      : st && cur ? ` — ${d} of ${k} done, now “${cur}”` : '' };
  }
  if (!st) {
    return { text: job.kind === 'audio' ? `Saving “${job.title}”…`
      : job.kind === 'source' ? `Saving “${job.title}” with its source…`
      : `${startAnnouncement(job).slice(0, -1)}…`, count: '' };
  }
  if (st.waiting) return { text: `${_noticeSubject(job)}: waiting for the server…`, count: '' };
  if (st.phase !== 'files') return { text: `Rendering “${job.title}” first…`, count: _secs(job, now) };
  if (job.kind === 'audio') return { text: `Saving “${job.title}” as FLAC…`, count: '' };
  if (job.kind === 'source') return { text: `Saving “${job.title}” with its source…`, count: '' };
  if (_one(job)) return { text: `“${job.voiceName}” of “${job.title}”: making the FLAC…`, count: '' };
  if (job.kind === 'midi') return { text: `MIDI file of “${job.title}”: writing the notes…`, count: '' };
  // (a Logic export whose tracks aren't counted as files — a tune with one, a MIDI song)
  if (job.kind === 'logic' && (Number(st.files_total) || 0) < 2) {
    return { text: `${kindLabel(job)} of “${job.title}”: making the project…`, count: '' };
  }
  // (the words stay the same through the files phase: the count changes beside them)
  return { text: `${kindLabel(job)} of “${job.title}”: making ${Number(st.files_total) || 0} files…`,
           count: ` ${Number(st.files_done) || 0} done` };
}

/** A progress notice's bar: 'indeterminate' while starting, waiting for the
 *  server or rendering — and in the files phase until something is made (a
 *  bar at 0 looks dead) — else the fraction done (several tunes: the tunes
 *  done of all, as the words count), never below ``prev`` (the fraction
 *  shown before: the bar never goes back). */
export function toastBar(job, prev = 0) {
  const st = job.st;
  if (!st || st.waiting || st.phase !== 'files') return 'indeterminate';
  const f = Math.max(Number(prev) || 0, Math.min(1, Number(st.progress) || 0));
  return f > 0 ? f : 'indeterminate';
}

// (a notice's subject while the server is away)
function _noticeSubject(job) {
  if (_one(job)) return `“${job.voiceName}” of “${job.title}”`;
  if (job.kind === 'audio' || job.kind === 'source') return `“${job.title}”`;
  return `${kindLabel(job)} of “${job.title}”`;
}

function _subject(job) {
  if (job.kind === 'audio' || job.kind === 'source') return `“${job.title}” was`;
  if (job.kind === 'tunes') return 'The ZIP was';
  if (_one(job)) return `“${job.voiceName}” of “${job.title}” was`;
  if (_daw(job)) return `The ${kindLabel(job)} of “${job.title}” was`;
  return `The ${kindLabel(job).toLowerCase()} of “${job.title}” were`;
}

/** The notice an export ends with when no line shows it: done — Download
 *  again; failed — Try again / Play where there is a way out; cancelled. */
export function endToast(job, st, { onRetry = null, onPlay = null } = {}) {
  const Toast = window.Toast;
  if (!Toast) return null;
  if (st.state === 'done') {
    const id = st.id;
    return Toast.action?.(doneText(job, st), 'Download again', () => downloadExport(id), DONE_TOAST_MS,
      { kind: 'ok' });
  }
  if (st.state === 'error') {
    const rec = recoveryOf(st);
    // (Save audio of an online collection's tune not fetched yet)
    const err = String(st.error || 'the export failed.');
    const msg = (job.kind === 'audio' || job.kind === 'source') && st.status === 409
      ? `“${job.title}” isn’t on this server yet — play it once, then save it.`
      // (several tunes: the server's sentence as it is — "None of these tunes …")
      : job.kind === 'tunes' && /^[A-Z]/.test(err) ? err
      : `${_subject(job)} not saved: ${_lc(err)}`;
    const fn = rec === 'play' ? onPlay : rec === 'retry' ? onRetry : null;
    if (fn && Toast.action) return Toast.action(msg, rec === 'play' ? 'Play' : 'Try again', fn, ERROR_TOAST_MS, { kind: 'error' });
    return Toast.error?.(msg);
  }
  if (st.state === 'cancelled') {
    return Toast.info?.(job.kind === 'audio' || job.kind === 'source' ? `Cancelled — “${job.title}” was not saved.`
      : job.kind === 'tunes' ? 'Cancelled — the ZIP was not saved.'
      : 'Cancelled — nothing was saved.');
  }
  return null;
}

/**
 * Follow the export ``handle`` (of ``job``) in a progress notice: its words
 * as ``toastView`` says (the changing count never read out), one key —
 * Cancel (several tunes: and Hide, which only removes the notice) — no ×,
 * never pushed out by other notices; at its end the ``endToast``
 * (``onEnd(state, endNotice)`` after it).  Answers the notice.
 */
export function followInToast(handle, job, { onRetry = null, onPlay = null, onEnd = null } = {}) {
  const Toast = window.Toast;
  // ``stable``: the words shown; ``next``: new words waiting out QUIET_MS
  // (``ripe`` once they have — still the words then: they're shown)
  let stable = toastView(job).text, count = null, next = null;
  const el = Toast?.action?.(stable, 'Cancel', () => handle.cancel(), 0,
    { closable: false, kind: 'progress', hide: job.kind === 'tunes' }) || null;
  const span = el?.firstChild || null;
  const addCount = () => {
    count = document.createElement('span');
    count.setAttribute('aria-hidden', 'true');
    span.appendChild(count);
  };
  if (span) addCount();
  // The bar, on a line of its own under the words: added once, with the
  // notice (an addition to its live region later would be read out), then
  // only its attributes and its fill's width change — neither is read out
  // (a live region reads additions and text).  A progressbar a screen reader
  // can find, its value only when there is one.
  let bar = null, fill = null, shown = 0;
  if (span && typeof el.appendChild === 'function') {
    bar = document.createElement('div');
    bar.className = 'sb-toast-bar';
    bar.setAttribute('role', 'progressbar');
    bar.setAttribute('aria-label', 'Progress');
    bar.setAttribute('aria-valuemin', '0');
    bar.setAttribute('aria-valuemax', '100');
    fill = document.createElement('div');
    fill.className = 'sb-toast-bar-fill';
    bar.appendChild(fill);
    el.classList.add('sb-toast-has-bar');      // (the words, the keys, then the bar's own line)
    el.appendChild(bar);
  }
  const paintBar = () => {
    if (!bar) return;
    const b = toastBar(job, shown);
    const ind = b === 'indeterminate';
    bar.classList.toggle('sb-toast-bar-indeterminate', ind);
    if (ind) { bar.removeAttribute('aria-valuenow'); return; }
    shown = b;
    const pct = String(Math.round(b * 100));
    if (bar.getAttribute('aria-valuenow') !== pct) bar.setAttribute('aria-valuenow', pct);
    fill.style.width = `${(b * 100).toFixed(1)}%`;
  };
  const paint = () => {
    paintBar();
    if (!span) return;
    const v = toastView(job);
    if (v.text === stable) {
      if (next) { clearTimeout(next.timer); next = null; }
    } else {
      // (new words only — the same ones aren't read out twice — and only
      // for a phase still current QUIET_MS after it began)
      if (!next || next.text !== v.text) {
        if (next) clearTimeout(next.timer);
        const mine = { text: v.text, ripe: false, timer: null };
        mine.timer = setTimeout(() => { mine.ripe = true; if (next === mine) paint(); }, QUIET_MS);
        next = mine;
      }
      if (next.ripe) {
        next = null;
        stable = v.text;
        span.textContent = v.text;
        addCount();
      }
    }
    // (the count goes with the words it belongs to)
    const c = v.text === stable ? v.count : '';
    if (count.textContent !== c) count.textContent = c;
  };
  paint();
  let half = false;
  const unlisten = handle.listen((st) => {
    job.st = st;
    paint();
    // (several tunes: the count is never read out — "Half done." once)
    if (job.kind === 'tunes' && !half && halfDue(job, st)) {
      half = true;
      Toast?.announce?.('Half done.');
    }
  });
  const tick = setInterval(paint, 1000);
  handle.done.then((st) => {
    clearInterval(tick);
    if (next) { clearTimeout(next.timer); next = null; }
    unlisten();
    if (el) Toast.dismiss?.(el);
    job.end = st;
    const after = endToast(job, st, { onRetry, onPlay });
    try { onEnd?.(st, after); } catch (_) { /* the caller's */ }
  });
  return el;
}

// ── Save audio ────────────────────────────────────────────────────────────
const _saving = new Map();        // tune → its Save audio under way (one each)
const _saved = new Map();         // tune → its finished one, while its done notice is up

const _tuneKey = (t) => `${t.id}|${Number.isInteger(t.subsong) ? t.subsong : ''}`;

/** Save tune ``t`` as heard (FLAC), its progress in a notice with Cancel. */
export function saveAudio(t) {
  const key = _tuneKey(t);
  if (_saving.has(key)) return _saving.get(key);      // (a second click: the same one)
  const job = { kind: 'audio', title: t.title || 'this tune', startedAt: Date.now(), st: null, end: null };
  const width = Math.round(Number(Player.stereoWidth));
  // A second click while the done notice is still up (the same width): the
  // same file again — a render setting can't have changed in that time.
  const prev = _saved.get(key);
  if (prev && prev.width === width && prev.toast?.isConnected && !prev.toast._sbLeaving) {
    downloadExport(prev.st.id);
    return null;
  }
  _saved.delete(key);
  const handle = startExport(t, { kind: 'audio' });
  _saving.set(key, handle);
  followInToast(handle, job, {
    onRetry: () => saveAudio(t),
    onPlay: () => Player.playTrack?.(t),
    onEnd: (st, toast) => {
      _saving.delete(key);
      if (st.state === 'done' && toast) _saved.set(key, { st, width, toast });
    },
  });
  return handle;
}

/** Save tune ``t``'s FLAC with its source files, in one ZIP ("Audio and
 *  source"), its progress in a notice with Cancel. */
export function saveAudioWithSource(t) {
  const key = `src|${_tuneKey(t)}`;
  if (_saving.has(key)) return _saving.get(key);
  const job = { kind: 'source', title: t.title || 'this tune', startedAt: Date.now(), st: null, end: null };
  const handle = startExport(t, { kind: 'source' });
  _saving.set(key, handle);
  followInToast(handle, job, {
    onRetry: () => saveAudioWithSource(t),
    onPlay: () => Player.playTrack?.(t),
    onEnd: () => { _saving.delete(key); },
  });
  return handle;
}

/** Save tune ``t`` as a Logic Pro project (ZIP) — ``kind`` 'logic' — or,
 *  a tracker module, its MIDI file ('midi'): its progress in a notice with
 *  Cancel; a second click while it runs: the same one. */
function _saveDaw(t, kind) {
  const key = `${kind}|${_tuneKey(t)}`;
  if (_saving.has(key)) return _saving.get(key);
  const job = { kind, family: null, title: t.title || 'this tune', startedAt: Date.now(), st: null, end: null };
  const handle = startExport(t, { kind });
  // (the project's family — its words: channels or voices — comes with its state)
  handle.listen((st) => { if (st && st.family !== undefined) job.family = st.family; });
  _saving.set(key, handle);
  followInToast(handle, job, {
    onRetry: () => _saveDaw(t, kind),
    onPlay: () => Player.playTrack?.(t),
    onEnd: () => { _saving.delete(key); },
  });
  return handle;
}
export const saveLogicProject = (t) => _saveDaw(t, 'logic');
export const saveMidi = (t) => _saveDaw(t, 'midi');

/**
 * Save the tunes of ``tracks`` (a selection, in list order) as FLAC files in
 * one ZIP (one savable tune: ``saveAudio`` of it).  More savable tunes than one ZIP takes: the error notice, and
 * nothing is asked.  The whole selection goes to the server, which tells for
 * itself what is saved.  ``onAccepted(state)`` once the server took the job
 * (the selection is cleared then) — also when a Try again is taken; a
 * refusal — two exports running, the server away — is an error notice whose
 * Try again sends the same list again.  The same list sent again before the
 * server answered: the same request (a double click makes one ZIP).
 * Answers a promise of the handle (null when nothing was asked).
 */
export async function saveTunes(tracks, { onAccepted = null } = {}) {
  const Toast = window.Toast;
  const list = savableTunes(tracks), s = list.length;
  if (s === 1) {                        // (one tune: Save audio, no ZIP of one)
    const h = saveAudio(list[0]);
    _onTaken(h, onAccepted);
    return h;
  }
  const max = Number((await exportOptions())?.tunes_max) || 50;
  if (s > max) {
    Toast?.error?.(`Select at most ${max} tunes to save at once — ${s} of the selected tracks can be saved.`);
    return null;
  }
  const rows = (tracks || []).filter((t) => t && t.id && !t.stationId && !t.radio)
    .map((t) => (Number.isInteger(t.subsong) ? { id: t.id, subsong: t.subsong } : { id: t.id }));
  return _sendTunes(rows, s, onAccepted);
}

/** ``onAccepted(state)`` once export ``h`` has the server's first answer
 *  (at once when it has one, or when nothing was asked: ``h`` null — the
 *  same file again). */
function _onTaken(h, onAccepted) {
  if (!onAccepted) return;
  const call = (st) => { try { onAccepted(st); } catch (_) { /* the caller's */ } };
  if (!h || h.state) { call(h ? h.state : null); return; }
  const un = h.listen((st) => { un(); call(st); });
}

// Several tunes' requests the server hasn't answered yet: their list (JSON) →
// the handle (a second click of the same list joins the first).
const _tunesAsked = new Map();

function _sendTunes(rows, count, onAccepted) {
  const sig = JSON.stringify(rows);
  if (_tunesAsked.has(sig)) return _tunesAsked.get(sig);
  const job = { kind: 'tunes', title: '', count, startedAt: Date.now(), st: null, end: null, leftAtStart: 0 };
  const handle = startExport(null, { kind: 'tunes', tunes: rows });
  _tunesAsked.set(sig, handle);
  const retry = () => { _sendTunes(rows, count, onAccepted); };
  let taken = false;
  // (the notice comes with the server's answer: the tunes it took, those it left)
  const unlisten = handle.listen((st) => {
    if (taken) return;
    taken = true;
    _tunesAsked.delete(sig);
    unlisten();
    job.st = st;
    job.leftAtStart = Number(st.skipped) || 0;
    try { onAccepted?.(st); } catch (_) { /* the caller's */ }
    followInToast(handle, job, { onRetry: retry });
  });
  handle.done.then((st) => {
    if (taken) return;
    _tunesAsked.delete(sig);
    job.end = st;
    if (st.state === 'error') endToast(job, st, { onRetry: retry });
  });
  return handle;
}
