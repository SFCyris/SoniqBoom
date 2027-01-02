// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * player.js — HTML5 Audio engine with Web Audio API hook for visualizer.
 * Exports: Player singleton
 */
// version bump needed in index.html for player.js (queue/race/EQ chain fixes)
import { TRACKER_FORMAT_NAMES, CHIP_FORMAT_NAMES, XMP_FORMAT_NAMES, ZX_FORMAT_NAMES, MIDI_FORMAT_NAMES, Toast, subsongWireToTune, subsongStartOf, staticArtUrl,
         levelingGain, loudnessTuneKey, measuredLoudness, soundCheck, isRenderOnlyDuration } from './utils.js';
import { fmtDur } from './utils.js';
// Experimental, flag-gated in-browser SID playback (see sid-wasm-player.js).
// Remove the feature by deleting this import + the one branch it guards below.
import { sidWasmPlaybackEnabled, isC64SidTrack, renderSidForPlayback,
         sidWasmSupported, sidRenderStatus } from './sid-wasm-player.js';
import { multiSidTrack } from './vu/vumr.js';

// A render problem only an admin can look into: their toast opens Settings ›
// Renderers (sb:open-settings — app.js); anyone else, and the phone page,
// gets the words.
function _renderersToast(msg) {
  // (only a page with Settings — the desktop page, app.js — offers the way there)
  const admin = typeof window !== 'undefined' && !!window.__sbSettingsHost
    && !!(window.__sbAuth && window.__sbAuth.isAdmin);
  if (admin && typeof Toast.action === 'function') {
    Toast.action(msg, 'Open Renderers', () => document.dispatchEvent(
      new CustomEvent('sb:open-settings', { detail: { page: 'renderers' } })), 15000, { kind: 'error' });
  } else Toast.error(msg);
}

export const Player = (() => {
  const audio = document.getElementById('audio-el');
  let trackId        = null;
  let _track         = null;   // full track object currently loaded
  let _metaDuration  = 0;      // track.duration from library metadata
  let _seekOffset    = 0;      // historical: seconds offset for live-pipe streams.  Now
                                // always 0 because every transcoded path is cached on disk
                                // and served with HTTP Range support.  Kept for the lyrics
                                // / chapter timeline maths that still references it.
  let _isTranscoded  = false;  // historical flag — kept always-false now.  The live
                                // ``_transcode_stream`` ffmpeg pipe was retired in favour
                                // of ``get_or_render`` + ``_range_file_response``.
  let _pendingSeekSec = null;  // seek requested before audio loaded; replayed on canplay
  let _needsConvert  = false;  // true for any format requiring server-side rendering/transcoding

  // ── SID progressive playback state ────────────────────────────────────────
  // When a shorter cached SID is served while the full version renders in bg,
  // _sidPartial tracks the boundary.  The player shows the full target duration
  // and seamlessly switches when the full render is ready.
  let _sidPartial       = false;   // true if currently playing a shorter cached version
  let _sidCachedSec     = 0;       // seconds in the currently playing file
  let _sidTargetSec     = 0;       // target duration being rendered in background
  let _sidFullReady     = false;   // true once the full render is cached
  let _sidPollTimer     = null;    // interval polling render-status

  // "Converting…" badge — shown after a configurable delay for transcoded
  // (non-rendered) formats; rendered ones show "Rendering…" after RENDER_BADGE_DELAY
  const _convertBadge = document.getElementById('converting-badge');
  let _convertTimer   = null;
  const CONVERT_DELAY_KEY = 'sb_convert_delay';
  function _getConvertDelay() {
    const v = localStorage.getItem(CONVERT_DELAY_KEY);
    // Default 6000 ms (was 3000).  A cold DSD transcode's audio element
    // often takes 2-4 s to start actually playing even when the server
    // delivers the first 5 s of PCM in 250 ms (verified 2026-05-23);
    // the browser's own HAVE_FUTURE_DATA gate accounts for the rest.
    // 6 s puts the badge after the typical actual-play-start moment so
    // it only appears for genuinely-slow conversions, not at every
    // track start.  Users who want it earlier can set the localStorage
    // key explicitly.
    return v !== null ? parseFloat(v) : 6000;
  }
  function _showConvertBadge() {
    if (!_convertBadge) return;
    _convertBadge.hidden = false;
    // Resilience watchdog: progress now arrives via the library WebSocket
    // (app.js ``transcode_progress`` branch → _onTranscodeProgress).  If no
    // WS sample for the playing track lands within ~2 s of the badge
    // appearing, fall back to ONE guarded HTTP poll so a dropped WS never
    // leaves the badge stuck on the indeterminate spinner.  Re-enable the
    // poll guard so that fallback fetch is accepted, then arm the watchdog.
    _transcodePollTrackId = trackId;
    _armTranscodeWatchdog(trackId);
    // Promote to cancellable: shows the inline × button declared in
    // index.html.  Wire its click on first show only (idempotent —
    // dataset flag guards against re-wiring on every show).
    _convertBadge.classList.add('cancellable');
    const cancelEl = _convertBadge.querySelector('#converting-badge-cancel');
    // The button ships ``hidden`` (and the global ``[hidden]`` rule wins over
    // ``.cancellable``), so reveal it here.
    if (cancelEl) cancelEl.hidden = false;
    if (cancelEl && !cancelEl.dataset.wired) {
      cancelEl.dataset.wired = '1';
      cancelEl.addEventListener('click', () => {
        // The × hides with its badge, which would drop keyboard focus to
        // <body>: move it to Play (which starts the track again).
        const hadFocus = _convertBadge.contains(document.activeElement);
        _onBadgeCancel();
        if (hadFocus) document.getElementById('btn-play')?.focus();
      });
    }
  }
  // The badge's × (either layout): waiting for a streaming-quality
  // conversion to seek, only the seek is called off — the track plays on
  // where it is; else the start of the track is stopped.
  function _onBadgeCancel() {
    if (_convertSeekWaiting) _cancelConvertSeek();
    else _cancelPendingStart();
  }
  function _hideConvertBadge() {
    // UI-only cleanup — does NOT stop the transcode poll.
    //
    // Why: PERC-9 means audio.play() resolves in well under 100 ms (a
    // chunked first-play kicks off long before the backend's full
    // conversion is done), and the success path then hides the badge.
    // If hiding the badge ALSO killed the poll, the poll would die
    // 30–60 s before the backend flips ``ready: True``, so the
    // ``transcode-ready`` event would never fire and the waveform would
    // never refresh in place — the user would see the silent-padded
    // initial waveform until they navigated away and came back.
    //
    // Callers that legitimately want to abandon the running transcode
    // (cancel button, audio.play() error, SID 5-min timeout, SID
    // switch-to-full handoff) must call ``_stopTranscodePolling()``
    // themselves alongside ``_hideConvertBadge()``.
    clearTimeout(_convertTimer);
    _convertTimer = null;
    if (_convertBadge) _convertBadge.hidden = true;
    _resetConvertBadgeProgress();
  }

  // ── Determinate transcode progress ────────────────────────────────────────
  // While a non-native track is being transcoded server-side, poll
  // /api/stream/{id}/transcode-status and surface live percent + ETA in
  // the badge.  Replaces the indeterminate spinner — Hofman 2009 / Card
  // 1983 / Nielsen all show that a determinate indicator past ~3 s is
  // perceived as significantly faster than an opaque one, even when the
  // actual wall-clock wait is identical.
  let _transcodePollTimer = null;
  let _transcodePollTrackId = null;
  // AbortController for an in-flight transcode-status fetch (the single
  // WS-fallback poll, below).  Held at module scope so a track switch /
  // folder nav can cancel the late response — same pattern as
  // ``_sidPartialAbort``.
  let _transcodePollAbort = null;
  // WS-push is now the primary progress channel (see app.js onmessage
  // ``transcode_progress`` branch).  These drive the resilience watchdog:
  // when the convert badge first shows we arm a short timer; if no WS
  // message for the playing track has arrived by then we fire ONE poll so
  // progress is never lost to a WS blip.  Cleared on WS message / track
  // change.
  let _transcodeWatchdogTimer = null;
  let _transcodeWatchdogTrackId = null;
  const _TRANSCODE_WATCHDOG_MS = 2000;

  // Arm a one-shot fallback: if no WS transcode_progress message for
  // ``trackId`` lands within ~2 s of the badge showing, do a single
  // guarded poll of /api/stream/{id}/transcode-status so a dropped WS
  // connection never leaves the badge stuck on the indeterminate spinner.
  function _armTranscodeWatchdog(watchTrackId) {
    _clearTranscodeWatchdog();
    if (!watchTrackId) return;
    _transcodeWatchdogTrackId = watchTrackId;
    _transcodeWatchdogTimer = setTimeout(() => {
      _transcodeWatchdogTimer = null;
      // Only poll if the track is still current — a switch between arming
      // and firing makes the fallback moot.
      if (trackId === watchTrackId) {
        _transcodePollTrackId = watchTrackId;   // re-enable the guard
        _pollTranscodeStatusOnce(watchTrackId);
      }
      _transcodeWatchdogTrackId = null;
    }, _TRANSCODE_WATCHDOG_MS);
  }

  function _clearTranscodeWatchdog() {
    if (_transcodeWatchdogTimer) {
      clearTimeout(_transcodeWatchdogTimer);
      _transcodeWatchdogTimer = null;
    }
    _transcodeWatchdogTrackId = null;
  }

  function _stopTranscodePolling() {
    if (_transcodePollTimer) {
      clearInterval(_transcodePollTimer);
      _transcodePollTimer = null;
    }
    // Abort any in-flight WS-fallback fetch so its connection slot frees
    // immediately and a late response can't flash into the badge.
    if (_transcodePollAbort) {
      try { _transcodePollAbort.abort(); } catch (_) {}
    }
    _clearTranscodeWatchdog();
    _transcodePollTrackId = null;
    _transcodePollAbort = null;
  }

  // WS-fallback poll: fired ONCE by the watchdog if no transcode_progress
  // message arrived in time.  Determinate transcode progress is normally
  // pushed over the library WebSocket (app.js → _onTranscodeProgress); this
  // single guarded GET is the resilience net against a WS blip.  Aborted
  // on track change / folder nav via ``_transcodePollAbort``.
  async function _pollTranscodeStatusOnce(reqTrackId) {
    // Discard responses after the user has switched tracks — a slow
    // backend can return progress for the *previous* track and we don't
    // want that flashing into the badge mid-switch.
    if (_transcodePollTrackId !== reqTrackId) return;
    const ctrl = (typeof AbortController === 'function') ? new AbortController() : null;
    const prevAbort = _transcodePollAbort;
    _transcodePollAbort = ctrl;
    if (prevAbort && prevAbort !== ctrl) {
      try { prevAbort.abort(); } catch (_) {}
    }
    try {
      const res = await fetch(`/api/stream/${reqTrackId}/transcode-status`,
                              ctrl ? { credentials: 'same-origin', signal: ctrl.signal }
                                   : { credentials: 'same-origin' });
      if (!res.ok) return;
      const j = await res.json();
      if (_transcodePollTrackId !== reqTrackId) return;
      // Route the sample through the same bridge the WS path uses so the
      // dual-purpose (badge progress AND transcode-ready emit) stays in
      // one place.
      _onTranscodeProgress(
        reqTrackId,
        (typeof j.percent === 'number') ? j.percent : 0,
        j.eta_seconds,
        j.ready === true,
        j.error === true,   // tear down the badge if the fallback poll sees a failure
      );
    } catch (err) {
      if (err && err.name === 'AbortError') return;  // intentional — stay quiet
    } finally {
      if (_transcodePollAbort === ctrl) _transcodePollAbort = null;
    }
  }

  // Single source of truth for applying a transcode-progress sample to the
  // UI, driven by BOTH the WebSocket push (app.js) and the WS-fallback poll
  // above.  Preserves the dual duty the old 600 ms poll performed:
  //   (a) in-progress → flip the badge to a determinate bar + ETA;
  //   (b) ready       → snap to 100 %, tear down poll/watchdog + hide the
  //       badge, AND emit ``transcode-ready`` so app.js re-fetches the
  //       waveform off the now-complete file (PERC-9).
  //   (c) error       → tear down poll/watchdog + hide the badge (no emit).
  // ``msgTrackId`` is matched against the live ``trackId`` so a late sample
  // for a track the user already moved past can't flash into the new badge.
  function _onTranscodeProgress(msgTrackId, percent, etaSec, ready, isError) {
    if (msgTrackId !== trackId) return;   // not the playing track — ignore
    // A real sample arrived → the WS (or fallback) channel is alive; the
    // resilience watchdog has done its job.
    _clearTranscodeWatchdog();
    if (isError) {
      // Server reported the transcode failed.  Abandon the poll + badge so
      // the user isn't left staring at a spinner that will never advance.
      // No ``transcode-ready`` emit — the file never completed.
      _stopTranscodePolling();
      _hideConvertBadge();
      return;
    }
    if (ready) {
      // Render finished — the audio element's own load lifecycle will
      // take over from here.  Snap the bar to 100 % for one beat
      // before letting _hideConvertBadge clear it; without this the
      // bar can vanish mid-fill which reads as a glitch.
      _updateConvertBadgeProgress(100, 0);
      _stopTranscodePolling();
      _hideConvertBadge();
      // PERC-9: the waveform served at track-load was computed off
      // the partial in-flight WAV (only a few seconds of audio were
      // on disk).  Now that the full file is cached, re-fetch so the
      // overlay reflects the complete track instead of the silent
      // padding the partial read produced.  app.js's transcode-ready
      // listener owns the canvas re-fetch.
      try { emit('transcode-ready', { trackId: msgTrackId }); }
      catch (_) { /* listener exceptions logged in emit() */ }
      return;
    }
    if (typeof percent === 'number' && percent > 0) {
      // Only flip to determinate once we actually have a sample —
      // showing "0 %" with no movement is worse than "Converting…".
      _updateConvertBadgeProgress(percent, etaSec);
    }
  }

  // Read the now-playing viz toggle straight from localStorage (avoids an
  // import cycle with the viz engine from this core module).
  function _vizPacketsOn() {
    try {
      const s = JSON.parse(localStorage.getItem('sb_viz_settings') || '{}');
      return s.enabled !== false && s.nowPlaying !== false;
    } catch { return true; }
  }

  function _updateConvertBadgeProgress(percent, etaSec) {
    if (!_convertBadge) return;
    let bar = _convertBadge.querySelector('.progress-bar');
    if (!bar) {
      // First sample — promote the badge from text-only to determinate.
      _convertBadge.textContent = '';
      _convertBadge.classList.add('has-progress');
      const label = document.createElement('span');
      label.className = 'progress-label';
      label.textContent = 'Converting…';
      bar = document.createElement('div');
      bar.className = 'progress-bar';
      // Transcode "packet assembly" skin (viz #8): render the fill as
      // discrete blocks growing block-by-block as the WAV is assembled.
      // Pure CSS on the existing fill — preserves the progressbar a11y
      // contract below.  Gated on the now-playing viz group + reduced-motion.
      if (_vizPacketsOn()) bar.classList.add('viz-packets');
      bar.setAttribute('role', 'progressbar');
      bar.setAttribute('aria-valuemin', '0');
      bar.setAttribute('aria-valuemax', '100');
      const fill = document.createElement('div');
      fill.className = 'progress-fill';
      bar.appendChild(fill);
      const eta = document.createElement('span');
      eta.className = 'progress-eta';
      // Cancel button — gives the user an explicit escape from a long
      // transcode (e.g. an accidental DSD play): stops starting the track
      // (see _cancelPendingStart).
      const cancelBtn = document.createElement('button');
      cancelBtn.type = 'button';
      cancelBtn.className = 'progress-cancel';
      cancelBtn.setAttribute('aria-label', 'Cancel conversion');
      cancelBtn.title = 'Cancel conversion';
      cancelBtn.textContent = '×';   // multiplication sign — visual ×
      cancelBtn.addEventListener('click', (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        _onBadgeCancel();
      });
      _convertBadge.appendChild(label);
      _convertBadge.appendChild(bar);
      _convertBadge.appendChild(eta);
      _convertBadge.appendChild(cancelBtn);
    }
    const fill = bar.querySelector('.progress-fill');
    const eta  = _convertBadge.querySelector('.progress-eta');
    const pct  = Math.max(0, Math.min(100, percent));
    fill.style.width = `${pct.toFixed(1)}%`;
    bar.setAttribute('aria-valuenow', String(Math.round(pct)));
    bar.setAttribute('aria-valuetext', `${Math.round(pct)} percent complete`);
    if (etaSec !== null && etaSec !== undefined && etaSec > 0.5) {
      // Round up so the ETA never reads "0 s left" while we're still
      // visibly working — that mismatch dents credibility hard.
      eta.textContent = `${Math.ceil(etaSec)} s left`;
    } else if (pct >= 99.5) {
      eta.textContent = 'finishing…';
    } else {
      eta.textContent = '';
    }
  }

  // Build (or rebuild) the canonical TEXT-ONLY badge: a ``.badge-label`` span
  // plus the hidden inline cancel button that _showConvertBadge wires.  Used
  // (a) to set the label — "Rendering…" for blocking renders vs "Converting…"
  // for transcodes — and (b) to restore the structure after a determinate-
  // progress teardown flattened it to a bare text node (which would otherwise
  // lose both the label span AND the cancel button for the next text-only
  // badge).  Idempotent; safe to call while the badge is hidden.
  function _renderTextOnlyConvertBadge(text) {
    if (!_convertBadge) return;
    _convertBadge.classList.remove('has-progress');
    _convertBadge.textContent = '';
    const lbl = document.createElement('span');
    lbl.className = 'badge-label';
    lbl.textContent = text;
    _convertBadge.appendChild(lbl);
    const cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.className = 'badge-cancel';
    cancel.id = 'converting-badge-cancel';
    const cancelLabel = /^Rendering/.test(text) ? 'Cancel rendering' : 'Cancel conversion';
    cancel.setAttribute('aria-label', cancelLabel);
    cancel.title = cancelLabel;
    cancel.hidden = true;
    cancel.textContent = '×';   // × — multiplication sign
    _convertBadge.appendChild(cancel);
  }

  function _resetConvertBadgeProgress() {
    if (!_convertBadge) return;
    if (!_convertBadge.classList.contains('has-progress')) return;
    // Restore the canonical text-only structure (label + cancel button) rather
    // than a bare "Converting…" text node, so a later label set / cancel wire
    // still finds the elements it expects.
    _renderTextOnlyConvertBadge('Converting…');
  }

  // Formats served as FileResponse with Accept-Ranges (browser can seek
  // natively).  OPUS is gated below per-engine: Safari < 17 can't decode
  // it inside HTML5 <audio>, so on those builds we transcode instead.
  const NATIVE_FORMATS_BASE = new Set(['MP3', 'FLAC', 'WAV', 'OGG', 'AAC']);

  // Safari decodes ALAC natively, so the backend serves the original .m4a
  // directly (with Range support) instead of transcoding to FLAC.  The
  // frontend must mirror that decision so seeks use audio.currentTime
  // rather than the ?seek= reload path (which is for ffmpeg pipes only).
  //
  // The original sniff lumped Chrome-iOS / Edge-iOS / Firefox-iOS into
  // "Safari" because they all carry Safari in the UA.  Those builds use
  // a WebKit core but ship slightly different codec profiles (notably
  // they're more reliable on OPUS than legacy Safari), so we treat them
  // separately.
  const _UA = navigator.userAgent;
  const _IS_IOS = /iP(hone|ad|od)/.test(_UA);
  const _IS_CHROME_IOS = /CriOS/.test(_UA);
  const _IS_EDGE_IOS   = /EdgiOS/.test(_UA);
  const _IS_FIREFOX_IOS = /FxiOS/.test(_UA);
  // Genuine Safari (desktop or iOS): has "Safari" but none of the other
  // engines' markers.
  const _IS_SAFARI = /Safari/.test(_UA)
      && !/Chrome|Chromium|CriOS|FxiOS|EdgiOS|Edg\/|OPR\//.test(_UA);

  // Feature-detect OPUS in HTML5 audio so Safari < 17 doesn't get handed
  // an .opus URL it can't decode (the connection would just stall).
  let _AUDIO_PROBE = null;
  function _opusPlayable() {
    if (_AUDIO_PROBE === null) _AUDIO_PROBE = document.createElement('audio');
    const can = _AUDIO_PROBE.canPlayType('audio/ogg; codecs=opus')
             || _AUDIO_PROBE.canPlayType('audio/opus');
    return !!can && can !== '';
  }

  function _nativeForThisBrowser(fmtUp) {
    // The backend stores combined labels like "AAC/M4A" or "ALAC/AAC"
    // (codec/container) for ambiguous Apple files — split and check each
    // component so an AAC-in-M4A track isn't mis-routed through the
    // transcoded seek path (REG-5: seek used to restart the song and
    // make the lyrics highlight drift, because the backend was already
    // serving the file natively with Range support).
    const parts = fmtUp.split('/').map(s => s.trim()).filter(Boolean);
    for (const p of parts) {
      if (NATIVE_FORMATS_BASE.has(p)) return true;
      if (p === 'OPUS' && _opusPlayable()) return true;
      if (_IS_SAFARI && p === 'ALAC') return true;
    }
    return false;
  }

  // SID / MIDI / Tracker formats are rendered to cached WAV files and served via
  // FileResponse with Accept-Ranges — so they ARE natively seekable, not transcoded.
  // Using ?seek= on these does nothing; the server ignores that param for rendered formats.
  const RENDERED_SEEKABLE_FORMATS = new Set([
    'SID', 'PSID', 'MIDI', 'MID', ...MIDI_FORMAT_NAMES,
    ...TRACKER_FORMAT_NAMES,   // ProTracker, ScreamTracker 3, FastTracker 2, etc.
  ]);

  // Formats that BLOCK until the server finishes rendering the whole tune
  // (sidplayfp / fluidsynth / openmpt123 / adplay write a complete cached WAV
  // before the first byte is served), so a cold-cache play has a guaranteed
  // multi-second silent gap.  These get the "Rendering…" badge — unlike
  // DSD/ALAC/generic transcodes, which stream an in-flight WAV whose audio
  // starts in <100 ms and so keep the delayed "Converting…" badge.  Uppercased
  // so the lookup matches playTrack's ``_fmtUp``.  CHIP_FORMAT_NAMES already
  // includes the AdLib/OPL (ADLIB_FORMAT_NAMES) plus libgme chiptune names.
  const SERVER_RENDERED_FORMATS = new Set(
    ['SID', 'PSID', 'MIDI', 'MID',
     'SNDH', 'YM', 'SC68',
     'PSF', 'PSF2', 'USF', 'GSF', '2SF', 'SSF', 'DSF (DREAMCAST)', 'NCSF', 'S98', 'V2M', 'MDX',
     'SUNVOX', 'MGSDRV', 'GOATTRACKER', 'FAMITRACKER', 'DEFLEMASK', 'FURNACE', 'C64 SIDPLAYER',
     'SAWTEETH', ...TRACKER_FORMAT_NAMES, ...CHIP_FORMAT_NAMES, ...XMP_FORMAT_NAMES,
     ...ZX_FORMAT_NAMES, ...MIDI_FORMAT_NAMES,
    ].map(s => s.toUpperCase())
  );
  // The ~175 exotic-Amiga uade formats carry dynamic names ("TFMX Pro", …);
  // their ["Amiga","Module"] genre pair is the reliable render-badge signal.
  const _isUadeAmiga = (t) => Array.isArray(t && t.genre)
    && t.genre.includes('Amiga') && t.genre.includes('Module');
  // A track the server has to RENDER before it can be played (SID, MIDI,
  // trackers, chip formats, Amiga modules).
  const _isRenderedTrack = (t) => !!t
    && (SERVER_RENDERED_FORMATS.has(String(t.format || '').toUpperCase()) || _isUadeAmiga(t));
  // Endless play (``/api/stream/{id}/endless`` — core/endless.py): a looping
  // tune the engine plays on through its own loop, seamless at the loop point,
  // never faded.  Used for Repeat-One on such a tune, and for every such tune
  // with "Play looping tunes endlessly" (``sb_endless``) on.  The trackers
  // (libopenmpt), the libgme console formats and the uade Amiga formats; the
  // server says no (422) for any other tune, which then plays as usual.
  // SID repeats from its start (sidplayfp can't record endlessly).
  const ENDLESS_KEY = 'sb_endless';
  const _ENDLESS_FORMATS = new Set(
    [...TRACKER_FORMAT_NAMES, 'NSF', 'NSFe', 'SPC', 'GBS', 'VGM', 'VGZ', 'AY', 'SAP', 'HES']
      .map(s => s.toUpperCase()));
  const _endlessCapable = (t) => !!t && !!t.id
    && String(t.format || '').toUpperCase() !== 'HVL'
    && (_ENDLESS_FORMATS.has(String(t.format || '').toUpperCase()) || _isUadeAmiga(t));
  function _endlessPref() {
    try { return localStorage.getItem(ENDLESS_KEY) === '1'; } catch (_) { return false; }
  }
  // Show the "Rendering…" badge after this delay (ms).  Long enough that a
  // warm-cache hit — whose audio starts well under it — clears the timer
  // before it fires (no flash on replays), short enough that a cold render
  // reads as near-immediate feedback instead of the old 6 s of dead air.
  const RENDER_BADGE_DELAY = 1000;
  // [queue-core:begin] — this region + the one below are what
  // tests/js/player_queue.test.mjs extracts and runs; keep them self-contained.
  let queue         = [];
  let queueIdx      = -1;
  let shuffle       = false;
  let repeatMode    = 'none'; // 'none' | 'one' | 'all'

  // ── Queue model ─────────────────────────────────────────────────────────
  // The queue is ALWAYS held in PLAY ORDER: "next" is ``queue[queueIdx + 1]``
  // whether or not shuffle is on.  Shuffle never random-picks an index — it
  // changes what gets queued:
  //
  //   • View-backed queue (``_src``): the queue is a small sliding window over
  //     a server-side order of the view's WHOLE result set — the view's sort
  //     order, or (shuffle) a seeded permutation of every matching track
  //     (``/api/tracks/shuffled``).  The window is extended as playback nears
  //     its end, so shuffle reaches every track of a 250 000-track library while
  //     the browser still holds a few dozen rows.  (The old model random-picked
  //     inside a ≤500-track window — issue #11.)
  //   • Plain-array queue (playlist, album, selection…): shuffle physically
  //     reorders the tracks (Fisher–Yates) and un-shuffle restores the original
  //     order.
  //   One rule for both kinds: a shuffle deals everything that has NOT PLAYED yet
  //   in this queue; what already played stays behind the current track (so Prev
  //   walks back through it) and does not come round again within the pass.
  //   Settings → "Let shuffle repeat tracks you’ve heard" (``sb_shuffle_replay``)
  //   switches that off: the deal then covers every other track of the context.
  //   • In between: a source with no ``ordered`` spec (capped search, a list
  //     re-sorted in the browser).  Its shuffle is server-backed like the first
  //     kind; in list order it IS a plain array of the rows the view had.  Code
  //     that asks "can I page this?" must use ``_srcPageable()``, not ``_src``.
  //
  // A known "next" also means prefetch / gapless / prewarm and Prev all work
  // under shuffle, and nothing repeats within a pass: the server order is a
  // permutation, and tracks that played outside it are kept out (``_shufExtras``).
  const Q_PAGE        = 50;    // tracks fetched per extension
  const Q_LOOKAHEAD   = 10;    // extend when fewer than this remain ahead
  const Q_KEEP_BEHIND = 200;   // played tracks kept behind the current one (older ones are trimmed)
  let _src          = null;    // queue-source descriptor (plain JSON) | null
  let _srcMode      = 'ordered';   // 'ordered' | 'shuffled'
  let _seed         = 0;       // shuffle seed (same seed ⇒ same order ⇒ resumable)
  let _ordNext      = 0;       // next ORDERED offset to append
  let _ordResume    = 0;       // where ordered play resumes when shuffle goes off
  let _shufNext     = 0;       // next SHUFFLED offset to append
  let _srcTotal     = null;    // result-set size when known (null ⇒ detect by short page)
  let _srcEnded     = false;   // the current order has no more pages
  let _srcGen       = 0;       // bumps on every queue replacement → stale fetches drop
  let _extendP      = null;    // in-flight extension (dedup)
  let _origQueue    = null;    // pre-shuffle order, for un-shuffle restore
  let _origIdx      = -1;
  let _origIds      = null;    // …its ids only: all that survives a reload
  let _backP        = null;    // in-flight backward page (Prev at the window head)
  // Ids that played / were queued OUTSIDE the current shuffled order: the track
  // that was on when shuffle went on, the history before it, anything queued by
  // hand.  The permutation reaches each of them eventually, and by then history
  // trimming may have dropped them from ``queue`` — so "did this already play?"
  // cannot be answered from the queue alone.
  let _shufExtras   = new Set();
  // The current track was picked by the listener (a click), not dealt / advanced
  // to — an unplayable pick is reported and left alone, never auto-skipped.
  let _explicitPick = false;
  // The current track came in by the queue's own advance (a track ended, a
  // crossfade, autoplay going on), not by a start the listener asked for.
  let _byQueue      = false;
  // Autoplay (the queue-end provider) held back: ``_oneOff`` — the queue is a
  // single tune played on its own (setQueue opts.oneOff: Track Info's ▶, the
  // Top result, the first start …; cleared by adding to the queue or a list
  // play); ``_autoplayHeld`` — the listener pressed the radio's STOP
  // (holdAutoplay), until they play again.  Session state, never the saved pref.
  let _oneOff       = false;
  let _autoplayHeld = false;
  let _playSeq      = 0;       // bumped by playTrack on every start, so a stale skip timer can tell
  let _playSeqVoid  = 0;       // …the bumps that started nothing (_abandonStart: the queue emptied)
  let _startWatch   = null;    // "▶ Resume"'s start, waited for ({ seq, fin(result), timer } — _watchStart)
  // Tracks the listener queued by hand (Add to queue / Play next).  Re-dealing
  // a view-backed queue replaces what the VIEW put there, never these.
  const _manual     = new WeakSet();
  // …and the ones the app queued itself (Radio Mode's mix): they go right after
  // the current track (behind mix rows already there), and a later re-deal may
  // replace them.
  const _auto       = new WeakSet();
  // Tracks that have started playing in THIS queue (reset with the queue / pass).
  let _played       = new WeakSet();
  // Preference (per browser, read at deal time): may a shuffle deal tracks that
  // already played in this queue?  Default no.
  const SHUFFLE_REPLAY_KEY = 'sb_shuffle_replay';
  function _shuffleReplaysPlayed() {
    try { return localStorage.getItem(SHUFFLE_REPLAY_KEY) === '1'; } catch (_) { return false; }
  }
  // LIST position of each queued track that came from the view's ordered list.
  // Index arithmetic cannot stand in for this: "Play next", a removed row or a
  // trimmed history all shift queue indexes without moving anyone in the list.
  const _ordPos     = new WeakMap();
  // Instant-Mix radio supplies its own curated, ever-refilling order, so while
  // a radio session is active the queue advances sequentially, the view source is
  // not extended, and the shuffle toggle is REFUSED (callers check ``radioActive``
  // and say why) — a shuffled "next" would re-seed the radio from an unrelated
  // track.  Set by radio_session.js (start/stop) via setRadioActive().
  let _radioActive  = false;
  // Settings → "Tracks on unavailable drives": in Mark / Hide mode the server
  // flags a track that can't play right now (its drive or share is offline, no
  // cached copy) with ``offline``, and the queue passes such tracks by whenever
  // it moves on by itself — the next track, the first track of Play all /
  // Shuffle all, ordered paging (``playable=1`` pages leave them out).  A track
  // the listener clicks still plays (and says why it can't).  Show mode: off.
  // Set by offline.js (setOfflineSkip) from the server's setting.
  let _offlineSkip  = false;
  // The last playSource found nothing to start because every track of the list
  // is offline (UIs say so instead of "try again").
  let _startAllOffline = false;
  // A drive went away or came back under the queue: list positions moved
  // (Hide mode's list changed length; with duplicates hidden, a copy stands in
  // for an offline primary at its own place, Mark too), so the next ordered
  // page starts right after the last queued list row (``after=<id>``), not at
  // the old offset.
  let _ordReanchor = false;
  // Settings → "Skip short tunes" (GitHub #37) and reported problems (#36) —
  // the same contract as offline tracks: whenever the queue moves on by itself
  // it passes by a track reported broken (``health``), one no engine can
  // decode (``defect`` corrupt) and a tune whose own length is known (HVSC
  // song lengths) to be shorter than ``_shortSecs``; a track the listener
  // clicks still plays.  The server's pages and shuffles leave the same files
  // out (core/skip_rules.py).  Set by offline.js (setSkipShort).
  let _shortSecs = 0;
  // Stored lengths that stand for "unknown" (the renderers' defaults) — from
  // the server with the setting (core/skip_rules.placeholder_seconds).
  let _placeholderLens = [180];
  // The own length of the tune entry ``t`` plays (seconds), 0 when unknown —
  // as the server judges it (core/skip_rules.known_len): HVSC's song lengths
  // or the lengths the file states (``tune_lengths``), else — for the tune a
  // plain play plays — the stored length of a retro tune (never ordinary
  // audio, never a placeholder).
  const _AUDIO_EXTS = new Set(['.mp3', '.flac', '.m4a', '.mp4', '.m4b', '.aac', '.alac', '.ogg',
    '.oga', '.opus', '.wav', '.wave', '.aif', '.aiff', '.aifc', '.wma', '.ape', '.wv', '.mpc',
    '.dff', '.wsd', '.caf', '.mka', '.webm',
    '.ac3', '.eac3', '.ec3', '.dts', '.dtshd', '.thd', '.truehd', '.mlp',
    '.mp1', '.mp2', '.m2a', '.8svx', '.16sv']);
  const _GME_FADED_EXTS = new Set(['.spc', '.vgm', '.vgz', '.nsfe', '.ay', '.sap']);
  function _suffixOf(t) {
    const tail = String(t.path || '').split('::').pop();
    const dot = tail.lastIndexOf('.');
    return dot > tail.lastIndexOf('/') ? tail.slice(dot).toLowerCase() : '';
  }
  // Seconds of fade-out a stored length includes (a PSF's ``fade_s``; for a
  // length the file states — ``stated`` — a libgme rip's fixed 8 s) — a tune
  // is judged before it.  (A played libgme file's ``duration`` is its render's
  // length: no fade in it when the tune ended by itself.)
  function _fadeOf(t, stated = false, k = -1) {
    // (a SAP file whose tunes end at their TIME: each tune's own — ``tune_fades``)
    const tf = Array.isArray(t.tune_fades) ? Number(t.tune_fades[k]) : NaN;
    if (stated && k >= 0 && Number.isFinite(tf)) return Math.max(0, tf);
    const f = Number(t.fade_s);
    if (t.fade_s !== null && t.fade_s !== undefined && Number.isFinite(f)) return Math.max(0, f);
    return stated && _GME_FADED_EXTS.has(_suffixOf(t)) ? 8 : 0;
  }
  function _tuneLen(t) {
    const wire = Number.isInteger(t.subsong) ? t.subsong : 0;
    const lists = [['hvsc', t.hvsc_lengths], ['file', t.tune_lengths]];
    let k = -1;
    for (const [kind, lens] of lists) {
      if (!Array.isArray(lens) || !lens.length) continue;
      if (k < 0) {
        const count = Number(t.subsongTotal) || Number(t.subsongs) || lens.length;
        if (!Number.isInteger(t.subsong)) {
          // A plain play: the start song, else the tune a probe found
          // (default_subsong).  (A picked tune — even wire 0 — is its wire's.)
          k = 0;
          for (const f of [t.start_subsong, t.default_subsong]) {
            if (Number.isInteger(f) && f > 0 && f < count) { k = f; break; }
          }
        } else {
          k = subsongWireToTune(wire, subsongStartOf(t), count) - 1;
        }
      }
      const v = Number(lens[k]);
      if (v > 0 && v <= 3600) {
        const own = v - (kind === 'file' ? _fadeOf(t, true, k) : 0);
        return own > 0 ? own : 0;
      }
    }
    if (wire === 0 && _isRenderedTrack(t) && !_AUDIO_EXTS.has(_suffixOf(t))) {
      const d = Number(t.duration);
      if (d > 0 && d <= 3600 && !_placeholderLens.some((p) => Math.abs(p - d) < 0.01)) {
        const own = d - _fadeOf(t);
        return own > 0 ? own : 0;
      }
    }
    return 0;
  }
  // Why the queue passes ``t`` by when it moves on by itself: 'offline' |
  // 'broken' | 'corrupt' | 'unplayable' (its renderer refused it twice) |
  // 'empty' (a package with no tune in it) | 'short', or '' (it plays).
  function _skipReason(t) {
    if (!t || typeof t !== 'object') return '';
    if (_offlineSkip && t.offline) return 'offline';
    if (t.defect === 'unplayable') return 'unplayable';
    if (t.health === 'broken') return 'broken';
    if (t.defect === 'corrupt') return 'corrupt';
    if (t.defect === 'empty') return 'empty';
    if (_shortSecs > 0) {
      const n = _tuneLen(t);
      if (n > 0 && n < _shortSecs) return 'short';
    }
    return '';
  }
  function _skipsDealt(t) { return !!_skipReason(t); }
  // Index of the first track at or after ``from`` the queue may move on to.
  function _nextPlayable(from) {
    for (let i = Math.max(0, from); i < queue.length; i++) if (!_skipsDealt(queue[i])) return i;
    return -1;
  }
  // …and the last one at or before ``from`` (Prev).  Prev returns to a short
  // or reported track that already played (the listener heard it); one that
  // never played, or can't play right now, is passed by.
  function _prevPlayable(from) {
    for (let i = Math.min(from, queue.length - 1); i >= 0; i--) {
      const r = _skipReason(queue[i]);
      if (!r || (r !== 'offline' && _played.has(queue[i]))) return i;
    }
    return -1;
  }
  // The reasons the tracks of ``arr`` (from ``from``) are passed by — what a
  // "nothing to play" notice names.
  function _skipReasons(arr, from = 0) {
    const out = new Set();
    for (let i = Math.max(0, from); i < arr.length; i++) { const r = _skipReason(arr[i]); if (r) out.add(r); }
    return [...out];
  }
  // [queue-core:end]

  // ── Crossfade / gapless ────────────────────────────────────────────────
  const CROSSFADE_KEY = 'sb_crossfade';
  function _getCrossfade() {
    const v = localStorage.getItem(CROSSFADE_KEY);
    return v !== null ? parseFloat(v) : 0;  // 0 = disabled (gapless only)
  }
  let _crossfading = false;

  // [xfade-core:begin] — tests/js/crossfade.test.mjs runs this region as is
  // A real crossfade: near the end of a track the rest of it goes on playing on
  // a second <audio> element (the "tail", same URL, same position) and fades
  // out, while the next track starts on the player's own element and fades in —
  // each over the crossfade time (or what is left of the track).  The volumes
  // are ``audio.volume`` ramps (straight lines), 20 steps a second.
  //   * The tail takes over only once it actually plays; until then the track
  //     goes on as it was.  A tail that can't start in time (a source that
  //     can't be reopened, an autoplay block) falls back to fading the track
  //     out on the player's element, then the track ends and the next starts.
  //   * The start of the next track (playTrack) keeps the fade going; any other
  //     start (Next, a click, a station), a pause (by any means — the button,
  //     a cast or radio takeover), a seek or the queue running out stops it:
  //     the tail goes quiet and the volume is the user's again.
  //   * Once the Web Audio graph exists, the tail goes through a copy of the
  //     EQ with the OUTGOING track's ReplayGain, into the same meters.
  //   * Repeat-one plays the track again instead (no crossfade).
  const XF_STEP_MS = 50;
  const XF_LEAD_S = 0.02;          // the tail is put this far ahead (its start latency)
  let _xf = null;                  // the fade under way (see _startCrossfade)
  let _xfTailEl = null;
  function _xfNow() { return (typeof performance !== 'undefined' && performance.now) ? performance.now() : Date.now(); }
  function _xfUserVolume() {
    const v = parseFloat(localStorage.getItem('sb_volume'));
    return Number.isFinite(v) ? Math.max(0, Math.min(1, v)) : 0.8;
  }
  function _xfTail() {
    if (_xfTailEl) return _xfTailEl;
    const el = document.createElement('audio');
    el.id = 'audio-xfade';
    el.preload = 'auto';
    try { el.crossOrigin = audio.crossOrigin || 'anonymous'; } catch (_) {}
    el.setAttribute('playsinline', '');
    el.hidden = true;
    (document.body || document.documentElement).appendChild(el);
    _xfTailEl = el;
    return el;
  }
  // The tail through the Web Audio graph (once it exists): its own copy of
  // the EQ and the outgoing track's ReplayGain, into the same analyser.
  // (createMediaElementSource is once per element: the chain is built once
  // and its values copied from the player's chain at each fade.)
  let _xfChain = null;
  function _xfRouteTail(tail) {
    if (!ctx || !replayGain) return;
    try {
      if (!_xfChain) {
        const src = ctx.createMediaElementSource(tail);
        // (its own stereo-width stage — the outgoing track's width, see
        // _applyStereoWidth — ahead of the EQ copy, as on the player's chain)
        const wd = (typeof _mkWidthStage === 'function' && ctx.createChannelSplitter)
          ? _mkWidthStage() : null;
        const pre = ctx.createGain();
        const eq = (eqFilters || []).map((f) => {
          const n = ctx.createBiquadFilter();
          n.type = f.type; n.frequency.value = f.frequency.value; n.Q.value = f.Q.value;
          return n;
        });
        const rg = ctx.createGain();
        let node = src;
        if (wd) { node.connect(wd.in); wd.out.connect(pre); } else node.connect(pre);
        node = pre;
        for (const f of eq) { node.connect(f); node = f; }
        node.connect(rg);
        rg.connect(analyser || ctx.destination);
        _xfChain = { pre, eq, rg, wd };
      }
      if (_xfChain.wd) _setWidthGains(_xfChain.wd, _widthOn ? _widthPct : 100, false);
      _xfChain.pre.gain.value = eqPreGain ? eqPreGain.gain.value : 1;
      _xfChain.eq.forEach((n, i) => { if (eqFilters[i]) n.gain.value = eqFilters[i].gain.value; });
      _xfChain.rg.gain.value = replayGain.gain.value;
    } catch (_) { /* the tail plays straight to the output */ }
  }
  function _xfQuietTail(x) {
    const t = x && x.tail;
    if (!t) return;
    for (const [ev, fn] of x.listeners || []) t.removeEventListener(ev, fn);
    x.listeners = [];
    try { t.pause(); } catch (_) {}
    try { t.removeAttribute('src'); t.load(); } catch (_) {}
  }
  // Stop any fade: the tail goes quiet, the player's element gets the user's
  // volume back.
  function _cancelCrossfade() {
    const x = _xf;
    if (!x) return;
    _xf = null;
    _crossfading = false;                          // ('ended' advances as without a fade)
    clearInterval(x.timer);
    clearTimeout(x.armTimer);
    _xfQuietTail(x);
    audio.volume = x.to;
  }
  // One step of the ramps.
  function _xfStep() {
    const x = _xf;
    if (!x || x.mode === 'arming') return;         // (no ramp before the tail takes over)
    const now = _xfNow();
    const p = Math.min(1, (now - x.t0) / x.durMs);
    if (x.mode === 'fadeout') {                    // (no tail: the track itself fades)
      audio.volume = x.from * (1 - p);
      return;                                      // 'ended' → the next track → playTrack ends it
    }
    if (x.tail) {
      x.tail.volume = x.from * (1 - p);
      if (p >= 1) { _xfQuietTail(x); x.tail = null; }
    }
    if (x.upAt !== null) {
      const q = Math.min(1, (now - x.upAt) / x.durMs);
      audio.volume = x.to * q;
      if (q >= 1 && !x.tail) { clearInterval(x.timer); _xf = null; audio.volume = x.to; }
    } else if (!x.tail && now - x.t0 > 3 * x.durMs + 30000) {
      _cancelCrossfade();                          // the next track never started
    }
  }
  function _xfRun(x) {
    x.t0 = _xfNow();
    clearInterval(x.timer);
    x.timer = setInterval(_xfStep, XF_STEP_MS);
  }
  // The element's playback rate (1 unless slowed): media seconds → wall clock.
  function _xfRate() { const r = Number(audio.playbackRate); return r > 0 ? r : 1; }
  // The tail couldn't take over: fade the track out where it plays.
  function _xfFallBack(x) {
    if (_xf !== x || x.mode !== 'arming') return;
    clearTimeout(x.armTimer);
    _xfQuietTail(x);
    x.tail = null;
    x.mode = 'fadeout';
    _crossfading = false;                          // ('ended' moves on to the next track)
    const left = (_duration() || 0) - (audio.currentTime || 0);
    // (the fade runs on the wall clock, ``left`` is media time: a slowed
    // element — the Track Info Piano tab's slow play — takes 1 / rate longer)
    x.durMs = Math.max(200, left * 1000 / _xfRate());
    _xfRun(x);
  }
  // Near the end (``remaining`` s left, ``xfade`` s set): begin the crossfade.
  function _startCrossfade(remaining) {
    _cancelCrossfade();
    const src = audio.currentSrc || audio.src;
    const vol = audio.volume;
    const x = { mode: 'arming', from: vol, to: _xfUserVolume(), durMs: remaining * 1000, t0: 0,
                upAt: null, timer: null, armTimer: null, tail: null, listeners: [], handover: false };
    _xf = x;
    if (!src) { _xfFallBack(x); return; }
    const tail = _xfTail();
    x.tail = tail;
    _xfRouteTail(tail);
    const on = (ev, fn) => { tail.addEventListener(ev, fn); x.listeners.push([ev, fn]); };
    // Leave a little time for the switch, else fade where it plays.
    x.armTimer = setTimeout(() => _xfFallBack(x), Math.max(150, Math.min(2000, (remaining - 0.4) * 1000 / _xfRate())));
    on('loadedmetadata', () => {
      if (_xf !== x) return;
      try { tail.currentTime = Math.min((audio.currentTime || 0) + XF_LEAD_S, (tail.duration || Infinity) - 0.05); } catch (_) { _xfFallBack(x); }
    });
    on('seeked', () => {
      if (_xf !== x || x.mode !== 'arming') return;
      // Next to silent until it takes over — but not 0: WebKit pauses an
      // element that started inaudible and then turns audible on its own.
      tail.volume = 0.001;
      const p = tail.play();
      if (p && typeof p.catch === 'function') p.catch(() => _xfFallBack(x));
    });
    on('playing', () => {
      if (_xf !== x || x.mode !== 'arming') return;
      // The tail plays: it takes the track over, the player's element moves on.
      clearTimeout(x.armTimer);
      x.mode = 'crossfade';
      x.from = audio.volume;
      tail.volume = x.from;
      audio.volume = 0;
      x.durMs = Math.max(200, ((tail.duration || 0) - (tail.currentTime || 0)) * 1000 || remaining * 1000);
      x.handover = true;
      _xfRun(x);
      _autoAdvance();
    });
    on('error', () => _xfFallBack(x));
    try { tail.pause(); } catch (_) {}
    tail.volume = 0.001;
    tail.src = src;
    tail.load();
  }
  // WebKit lets an element play audibly on its own only after it was played
  // once from a user action: the first start the user asks for primes the tail
  // (a play() with no source — refused, harmless — inside the click).
  let _xfPrimed = false;
  function _xfPrime() {
    if (_xfPrimed) return;
    _xfPrimed = true;
    try {
      const t = _xfTail();
      const p = t.play();
      if (p && typeof p.catch === 'function') p.catch(() => {});
      t.pause();                                   // (it must not start by itself on a source)
    } catch (_) { /* no media support */ }
  }
  // playTrack: the start of the next track that the crossfade itself asked for
  // keeps the fade (true; the new track starts silent and fades in), any other
  // start stops it (false).
  function _crossfadeOnTrackStart() {
    const x = _xf;
    if (x && x.handover) {
      x.handover = false;                          // (once: a second start stops it)
      audio.volume = 0;
      return true;
    }
    _cancelCrossfade();
    return false;
  }
  // The incoming track started playing: its fade-in runs from now.
  function _crossfadeOnPlaying() {
    if (_xf && _xf.mode === 'crossfade' && _xf.upAt === null && !_xf.handover) _xf.upAt = _xfNow();
  }
  // The user set the volume during a fade: both ramps go to / from it.
  function _crossfadeVolume(v) {
    if (!_xf) return false;
    _xf.to = v;
    if (_xf.mode !== 'fadeout') _xf.from = v;
    if (_xf.mode === 'arming') audio.volume = v;    // (the track still plays here)
    else _xfStep();
    return true;
  }
  // The player's element paused: by the user, a cast / radio takeover, the
  // track's end — the fade stops.  (Not the pause of the switch to the
  // incoming track: that comes after the hand-over, before it plays.)
  function _crossfadeOnPause() {
    const x = _xf;
    if (!x) return;
    if (x.mode === 'crossfade' && x.upAt === null) return;
    _cancelCrossfade();
  }
  // [xfade-core:end]

  // ── Gapless next-track preload ─────────────────────────────────────────
  // Near the end of a track (and only when crossfade is off) the next queue
  // track's stream is fetched into a blob; playTrack then swaps to the blob
  // URL, so the seam pays no network/transcode latency — just the element's
  // own decode start.  Not sample-accurate gapless (one <audio> element),
  // but it removes the audible network gap.  ``sb_gapless`` = '0' disables.
  const GAPLESS_KEY = 'sb_gapless';
  const GAPLESS_WINDOW_S = 20;          // start preloading in the last N seconds
  const GAPLESS_MAX_BYTES = 220 * 1024 * 1024;  // skip preload for huge streams
  function _gaplessEnabled() { return localStorage.getItem(GAPLESS_KEY) !== '0'; }
  let _nextPreload = null;              // { id, url, abort } | null
  let _activeBlobUrl = null;            // blob URL currently used as audio.src
  function _dropNextPreload() {
    if (!_nextPreload) return;
    try { _nextPreload.abort?.abort(); } catch (_) {}
    if (_nextPreload.url) { try { URL.revokeObjectURL(_nextPreload.url); } catch (_) {} }
    _nextPreload = null;
  }
  function _maybeGaplessPreload(dur, current) {
    if (_stationMode) return;   // never seam-swap the queue track sitting under a station
    if (_stopAtEnd) return;     // playback stops at this track's end: nothing follows it now
    if (!_gaplessEnabled() || _getCrossfade() > 0) return;
    if (!(dur > 0) || queue.length === 0) return;
    const next = _peekNext();
    if (!next || !next.id) return;
    const remaining = dur - current;
    if (remaining > GAPLESS_WINDOW_S || remaining <= 1) return;
    // Subsong-aware: a multi-tune file preloaded WITHOUT ?subsong= would seam to
    // its DEFAULT tune, so "Play all" of a SID would play tune 1 N times while
    // the label advanced.  Key + fetch on (id, subsong) — 0-based wire index,
    // null for a plain play of the file (its default tune).
    const nextSub = Number.isInteger(next.subsong) ? next.subsong : null;
    if (_nextPreload && _nextPreload.id === next.id && _nextPreload.subsong === nextSub) return;
    _dropNextPreload();
    const abort = new AbortController();
    _nextPreload = { id: next.id, subsong: nextSub, url: null, abort };
    // No ``pg``: a preload is not a play start of this page (the server would
    // count it as one and retire the page's prewarms / the current render).
    const preQs = new URLSearchParams(_qualityParams(next) || {});
    if (nextSub !== null) preQs.set('subsong', String(nextSub));
    fetch(`/api/stream/${next.id}${preQs.toString() ? `?${preQs}` : ''}`,
          { signal: abort.signal })
      .then(res => {
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const len = parseInt(res.headers.get('content-length') || '0', 10);
        if (len > GAPLESS_MAX_BYTES) throw new Error('too large to preload');
        return res.blob();
      })
      .then(blob => {
        // Guard on !url too: if a drop+re-preload of the same (id, subsong) raced
        // this resolution, overwriting would orphan the fresher blob URL.
        if (_nextPreload && _nextPreload.id === next.id && _nextPreload.subsong === nextSub && !_nextPreload.url) {
          _nextPreload.url = URL.createObjectURL(blob);
        }
      })
      .catch(() => {
        // Preload is best-effort: on any failure the seam simply falls back
        // to the normal network fetch.
        if (_nextPreload && _nextPreload.id === next.id && _nextPreload.subsong === nextSub && !_nextPreload.url) {
          _nextPreload = null;
        }
      });
  }

  // ── Preload buffer ─────────────────────────────────────────────────────
  // Optional anti-stutter cushion: wait until N seconds of audio are
  // buffered ahead of the play head before starting playback.  Default
  // is 0 — we let the browser's own ``canplay`` decide when audio is
  // ready, and rely on the ``waiting`` event below to surface the
  // buffering badge if playback genuinely stalls.  Users who want a
  // hard pre-buffer (slow remote shares, satellite, etc.) can set
  // ``sb_preload_buffer`` in localStorage to a positive number of
  // seconds.  Verified 2026-05-23: default 5 caused a multi-second
  // wait at the start of every cold DSD transcode — the user reported
  // the "starts immediately" behaviour disappeared.  Setting to 0
  // restores it without sacrificing stutter protection (the audio
  // element + the waiting-event badge handle real underruns).
  const PRELOAD_KEY = 'sb_preload_buffer';
  function _getPreloadBuffer() {
    const v = localStorage.getItem(PRELOAD_KEY);
    return v !== null ? Math.max(0, parseFloat(v)) : 0;   // default: no artificial wait
  }
  const _bufferingBadge = document.getElementById('buffering-badge');
  // Same asymmetric-delay treatment we use for the Converting badge:
  // surface only when the wait genuinely exceeds human-perception
  // "instant" budget (~100 ms) plus a tolerance for normal browser
  // load+decode jitter.  2.5 s catches real network / slow-disk waits
  // without flashing for the ~50 ms it takes to start a cached file.
  // (Card et al. 1983, Nielsen "Response Times: 3 Important Limits".)
  let _bufferingTimer = null;
  // True while a blocking-renderer track is loading — suppresses the (centered)
  // buffering badge so it never stacks on the top-right "Rendering…" badge (the
  // early render badge IS the feedback).  The module-scope `waiting` handler
  // can't see playTrack's block-local _serverRendered, so it reads this instead.
  let _suppressBufferingBadge = false;
  // Hofman et al. ("Tolerable Waiting Time for Interactive Web Tasks",
  // 2009): an indeterminate "loading" indicator shown for 1–3 s
  // *increases* perceived wait vs no indicator at all.  Push to 5 s so
  // we only surface the badge when the wait genuinely exceeds the
  // tolerable-wait threshold for media playback.
  const BUFFERING_VISIBLE_DELAY = 5000;
  function _showBufferingBadge() {
    if (!_bufferingBadge) return;
    if (_bufferingTimer) return;
    _bufferingTimer = setTimeout(() => {
      _bufferingBadge.hidden = false;
    }, BUFFERING_VISIBLE_DELAY);
  }
  function _hideBufferingBadge() {
    if (_bufferingTimer) { clearTimeout(_bufferingTimer); _bufferingTimer = null; }
    if (_bufferingBadge) _bufferingBadge.hidden = true;
  }

  /** Seconds of contiguous buffered audio ahead of `currentTime`. */
  function _bufferedAhead(a) {
    if (!a.buffered || !a.buffered.length) return 0;
    const t = a.currentTime || 0;
    for (let i = 0; i < a.buffered.length; i++) {
      if (a.buffered.start(i) <= t && a.buffered.end(i) >= t) {
        return a.buffered.end(i) - t;
      }
    }
    // No range covers currentTime yet — fall back to the largest range.
    return a.buffered.end(a.buffered.length - 1);
  }

  /**
   * Resolves once at least `sec` seconds are buffered ahead, OR the track
   * is shorter than `sec`, OR the audio errors, OR `timeoutMs` elapses.
   * Never rejects — caller can always proceed to play().
   */
  function _waitForBuffer(a, sec, timeoutMs = 8000) {
    return new Promise((resolve) => {
      if (sec <= 0) return resolve();
      if (_bufferedAhead(a) >= sec) return resolve();
      let done = false;
      const finish = () => {
        if (done) return; done = true;
        a.removeEventListener('progress', onProgress);
        a.removeEventListener('canplaythrough', finish);
        a.removeEventListener('loadedmetadata', onMeta);
        a.removeEventListener('error', finish);
        clearTimeout(timer);
        resolve();
      };
      const onProgress = () => { if (_bufferedAhead(a) >= sec) finish(); };
      const onMeta = () => {
        if (a.duration && Number.isFinite(a.duration) && a.duration <= sec) finish();
      };
      const timer = setTimeout(finish, timeoutMs);
      a.addEventListener('progress', onProgress);
      a.addEventListener('canplaythrough', finish);
      a.addEventListener('loadedmetadata', onMeta);
      a.addEventListener('error', finish);
    });
  }

  // Web Audio context — created lazily on first play (requires user gesture)
  let ctx       = null;
  let analyser  = null;
  // Dedicated zero-smoothing analyser for the VU meter.  We fan-out
  // from the same EQ-chain output that ``analyser`` already taps, so
  // there's no serial-chain modification (which caused the Firefox
  // audio-thread crackle on an earlier attempt).  ``smoothingTimeConstant``
  // is 0 here so the bars react frame-by-frame with no decay tail.
  let vuAnalyser = null;
  let source    = null;
  let eqFilters = [];   // 10 BiquadFilterNodes (lowshelf, 8×peaking, highshelf)
  // EQ pre-gain — attenuates the signal *before* the EQ chain so any
  // positive band boost can't push it past 0 dBFS and clip.  Controlled
  // by equalizer.js via the exposed `eqPreGain` getter; default 1.0
  // (no attenuation) when all bands are <= 0 dB.
  let eqPreGain = null;
  // ReplayGain / album-gain — applied between the EQ chain and the
  // analyser so the visualiser sees the levelled signal.  Default 1.0
  // (no adjustment) until a track exposes replaygain_* fields.
  let replayGain = null;
  // Stereo width of a retro tune (rendered formats) — a mid/side matrix
  // between the source and the EQ (_mkWidthStage), in the chain only while
  // a width other than 100 % applies (_applyStereoWidth): at 100 % the chain
  // is exactly the one without it.  The render stays the reference; the
  // server's setting (/api/ui-config ``stereo_width``) or this browser's own
  // (``sb_stereo_width``) says how wide it plays.
  let _width = null;          // the stage on the player's chain
  let _widthOn = false;       // spliced in (source → stage → eqPreGain)
  let _widthPct = 100;        // the width it is set to
  let _widthOffTimer = null;  // the unsplice after a ramp back to 100 %

  const EQ_BAND_DEFS = [
    { freq:    32, type: 'lowshelf',  Q: 1.0 },
    { freq:    64, type: 'peaking',   Q: 1.4 },
    { freq:   125, type: 'peaking',   Q: 1.4 },
    { freq:   250, type: 'peaking',   Q: 1.4 },
    { freq:   500, type: 'peaking',   Q: 1.4 },
    { freq:  1000, type: 'peaking',   Q: 1.4 },
    { freq:  2000, type: 'peaking',   Q: 1.4 },
    { freq:  4000, type: 'peaking',   Q: 1.4 },
    { freq:  8000, type: 'peaking',   Q: 1.4 },
    { freq: 16000, type: 'highshelf', Q: 1.0 },
  ];

  // ── Observers ─────────────────────────────────────────────────────────────
  const _handlers = { timeupdate: [], trackchange: [], ended: [], statechange: [], error: [], queuechange: [], seeked: [], durationknown: [], shufflechange: [], queuestall: [] };
  // Isolate listener failures.  The earlier ``forEach(fn => fn(data))`` form
  // had a sharp edge: a single listener throwing — e.g. visualizer.start()
  // hitting an uninitialised canvas, or a lyrics handler choking on an
  // empty-field track stub from on-demand ingest — would strand EVERY
  // listener registered after it, because ``forEach`` propagates the
  // exception out of emit().  The user-visible failure mode was the player
  // bar going blank: app.js's trackchange listener registers *after*
  // library + visualizer (module import order), so when one of them threw
  // on a particular track shape the title/art update never happened.
  // Wrapping per-listener turns this into a logged warning instead of a
  // silent UI brownout — and keeps the listener chain intact for the next
  // track even if a buggy listener throws on this one.
  function emit(evt, data) {
    _startSaw(evt, data);          // (queue-core: "▶ Resume" waits for its start's outcome)
    const list = _handlers[evt] || [];
    for (let i = 0; i < list.length; i++) {
      try {
        list[i](data);
      } catch (err) {
        // Surface but isolate — keep the rest of the listener chain
        // alive so a single bad listener can't brown out the UI.
        console.error(`[Player] listener #${i} for "${evt}" threw — continuing:`, err);
      }
    }
  }

  // ``seeked`` lets dependents (lyrics, multiroom, mobile mini-player)
  // re-sync immediately after a seek instead of waiting for the next
  // ``timeupdate`` tick (~250 ms).  Fires both for the native-seek and
  // transcoded-reload paths.
  audio.addEventListener('seeked', () => {
    emit('seeked', { current: audio.currentTime + _seekOffset });
  });

  // ── Wake Lock (prevent screen sleep during playback) ─────────────────────
  //
  // Three failure modes the earlier implementation didn't cover:
  //   1. ``navigator.wakeLock`` is undefined when the page is served over
  //      HTTP from a non-localhost origin (most self-hosted LAN installs
  //      load via ``http://192.168.x.x`` or ``http://10.x.x.x``).  The
  //      original code silently returned and the screen drifted to sleep.
  //   2. The browser auto-releases the lock on a variety of events
  //      (visibility change, deep-sleep heuristics).  The original code
  //      only re-acquired on the visibility-change path; everything else
  //      left the lock down for the rest of the session.
  //   3. There was no heartbeat — once down, the lock stayed down.
  //
  // The new implementation:
  //   - Listens for the sentinel's ``release`` event and re-requests
  //     immediately if audio is still playing.
  //   - Heartbeats every 30 s while playing to catch any release that
  //     fell through the event path.
  //   - On a non-secure context (no ``navigator.wakeLock``), falls back
  //     to a NoSleep-style hidden video element fed by a tiny canvas
  //     MediaStream.  Most browsers refuse to sleep the screen while a
  //     video plays.  Doesn't suppress the macOS screensaver itself
  //     (that requires IOPMAssertion, which only native apps can call)
  //     — but it does keep the display awake.
  let _wakeLock = null;
  let _wakeHeartbeat = null;
  let _noSleepVideo = null;
  let _noSleepStream = null;
  // Whether the screen is to be kept on while music plays (``setWakePolicy``):
  // a function asked each time the lock would be taken; none (the default) —
  // always, as the desktop wants it.  The phone page asks for it only while
  // its Now Playing view shows, or as its setting says, and calls
  // ``refreshWake()`` when the answer may have changed.
  let _wakePolicy = null;
  function _wakeWanted() {
    if (!_wakePolicy) return true;
    try { return !!_wakePolicy(); } catch (_) { return true; }
  }

  let _wakeRequesting = false;
  async function _acquireWakeLock() {
    // Only the visibility guard is strict — the platform itself rejects
    // requests when the document is hidden, so calling through would
    // just throw.  The original implementation that "used to work" did
    // not gate on audio.paused; an earlier rewrite added that as belt-
    // and-braces but it created a race where ``statechange{playing:true}``
    // fired a microtask before ``audio.paused`` flipped, and the early
    // return silently skipped the request — the visible symptom being
    // exactly the screensaver activating during playback.
    if (document.visibilityState !== 'visible') return;
    // Not wanted now (the policy): let go of one held, and the heartbeat —
    // ``refreshWake()`` takes it again when it is wanted.
    if (!_wakeWanted()) { _releaseWakeLock(); return; }
    // Native Wake Lock API path — works on Chrome / Edge / Safari 16.4+
    // / Firefox 126+ in any secure context (HTTPS, localhost, file://).
    // It is NOT available on plain-HTTP LAN origins; that's the typical
    // self-hosted SoniqBoom setup, and the NoSleep fallback below picks
    // up there.
    // (one request at a time: a second one, from the heartbeat or
    // refreshWake, would leave the first lock held and out of reach)
    if (navigator.wakeLock && _wakeRequesting) return;
    if (navigator.wakeLock && !_wakeLock) {
      try {
        _wakeRequesting = true;
        let sentinel;
        try { sentinel = await navigator.wakeLock.request('screen'); }
        finally { _wakeRequesting = false; }
        // (the policy changed during the request: not wanted after all)
        if (!_wakeWanted()) { sentinel.release().catch(() => {}); return; }
        _wakeLock = sentinel;
        console.info('[Player] Wake Lock acquired (screen)');
        sentinel.addEventListener('release', () => {
          // Browser auto-released (visibility change, deep-sleep
          // heuristic, etc.).  Re-acquire on the next tick if we're
          // still meant to be awake — same-tick request would be
          // rejected by the platform.
          _wakeLock = null;
          if (audio && !audio.paused && document.visibilityState === 'visible') {
            setTimeout(_acquireWakeLock, 0);
          }
        });
        return;
      } catch (e) {
        // Common reasons: not in secure context, user gesture required,
        // policy disabled.  Fall through to the video fallback.
        console.debug('[Player] Wake Lock unavailable, using fallback:', e.name);
      }
    }
    // Fallback: canvas-fed hidden video keeps the screen awake on
    // platforms / contexts where Wake Lock isn't available.
    _acquireNoSleepFallback();
  }

  function _acquireNoSleepFallback() {
    if (_noSleepVideo) {
      // Already running — ensure it's still playing in case it stalled.
      _noSleepVideo.play().catch(() => {});
      return;
    }
    console.info('[Player] Wake Lock fallback active (canvas-fed video)');
    try {
      const canvas = document.createElement('canvas');
      canvas.width = 1; canvas.height = 1;
      const ctx2d = canvas.getContext('2d');
      ctx2d.fillStyle = '#000'; ctx2d.fillRect(0, 0, 1, 1);
      if (typeof canvas.captureStream !== 'function') return;
      _noSleepStream = canvas.captureStream(1);   // 1 fps black pixel
      _noSleepVideo = document.createElement('video');
      _noSleepVideo.setAttribute('playsinline', '');
      _noSleepVideo.muted = true;
      _noSleepVideo.playsInline = true;
      _noSleepVideo.loop = true;
      Object.assign(_noSleepVideo.style, {
        position: 'fixed', bottom: '0', right: '0',
        width: '1px', height: '1px', opacity: '0',
        pointerEvents: 'none', zIndex: '-1',
      });
      _noSleepVideo.srcObject = _noSleepStream;
      document.body.appendChild(_noSleepVideo);
      _noSleepVideo.play().catch(() => {
        // Some browsers require a user gesture for muted+playsinline
        // video.  Removing the element keeps the DOM clean; the next
        // user click will give us a fresh chance.
        _releaseNoSleepFallback();
      });
    } catch (_) { /* canvas/captureStream not available — give up silently */ }
  }

  function _releaseNoSleepFallback() {
    if (_noSleepVideo) {
      try { _noSleepVideo.pause(); } catch (_) {}
      _noSleepVideo.srcObject = null;
      _noSleepVideo.remove();
      _noSleepVideo = null;
    }
    if (_noSleepStream) {
      try { _noSleepStream.getTracks().forEach(t => t.stop()); } catch (_) {}
      _noSleepStream = null;
    }
  }

  function _releaseWakeLock() {
    if (_wakeLock) {
      _wakeLock.release().catch(() => {});
      _wakeLock = null;
    }
    _releaseNoSleepFallback();
    if (_wakeHeartbeat) {
      clearInterval(_wakeHeartbeat);
      _wakeHeartbeat = null;
    }
  }

  function _startWakeHeartbeat() {
    if (_wakeHeartbeat) return;
    // 30 s cadence — long enough to be free, short enough that any
    // surprise release recovers well before a macOS-default 10 min
    // screensaver kicks in.
    _wakeHeartbeat = setInterval(() => {
      if (audio && !audio.paused && document.visibilityState === 'visible') {
        _acquireWakeLock();
      }
    }, 30_000);
  }

  _handlers.statechange.push(({ playing }) => {
    if (playing) {
      _acquireWakeLock();
      _startWakeHeartbeat();
    } else {
      _releaseWakeLock();
    }
  });
  // ``fn()`` → keep the screen on now?  null: always while playing (default).
  function setWakePolicy(fn) {
    _wakePolicy = typeof fn === 'function' ? fn : null;
    refreshWake();
  }
  // Take or let go of the lock as the policy answers now (while playing).
  function refreshWake() {
    if (!_wakeWanted()) { _releaseWakeLock(); return; }
    if (audio && !audio.paused && document.visibilityState === 'visible') {
      _acquireWakeLock();
      _startWakeHeartbeat();
    }
  }

  // ── Media Session: lock screen, headset and media keys ─────────────────
  // Play and Pause are not toggles (a second "pause" from a headset must not
  // start the music): each does only what it says.  Pause while a track is
  // still starting stops that start (as the "Rendering…" badge's × does; Play
  // starts it again).  "seekto" seeks in the track; the position state gives
  // the lock screen its position and length — only a length the player
  // trusts (not a growing render's, not a station's, not an endless stream's),
  // the position clamped into it (iOS throws on a position past the end).
  function _setSessionHandlers() {
    const ms = navigator.mediaSession;
    const set = (action, fn) => { try { ms.setActionHandler(action, fn); } catch (_) { /* unsupported action */ } };
    set('play', () => {
      if (_isStarting() || (audio.src && !audio.paused)) return;   // starting / playing already
      playPause();
    });
    set('pause', () => {
      if (_isStarting()) { _cancelPendingStart(); return; }
      if (audio.src && !audio.paused) playPause();
    });
    set('previoustrack', () => prev());
    set('nexttrack',     () => next());
    set('seekto', (d) => {
      if (_stationMode || _extAudio || !d || !isFinite(d.seekTime)) return;
      const dur = _duration();
      if (!(dur > 0)) return;
      seek(Math.max(0, Math.min(100, (d.seekTime / dur) * 100)));
    });
  }
  // From a track change until the element loads the new source it still
  // holds the last track's: no position state from it meanwhile.
  let _posHold = false;
  function _positionStateLength() {
    if (_posHold || _stationMode || _extAudio || !trackId || _provisional || _endlessOn || _startFailedNow()) return 0;
    const d = _duration();
    return (isFinite(d) && d > 0 && !_provisionalLength(d)) ? d : 0;
  }
  function _syncPositionState(clear = false) {
    const ms = (typeof navigator !== 'undefined') ? navigator.mediaSession : null;
    if (!ms || typeof ms.setPositionState !== 'function') return;
    try {
      const dur = clear ? 0 : _positionStateLength();
      if (!dur) { ms.setPositionState(); return; }      // (no length: none shown)
      const rate = audio.playbackRate > 0 ? audio.playbackRate : 1;
      const pos = Math.max(0, Math.min(dur, Number(_currentTime()) || 0));
      ms.setPositionState({ duration: dur, playbackRate: rate, position: pos });
    } catch (_) { /* a browser that refuses it: no position shown */ }
  }
  for (const ev of ['loadedmetadata', 'durationchange', 'seeked', 'ratechange', 'playing', 'pause']) {
    audio.addEventListener(ev, () => _syncPositionState());
  }
  // A new track: none until its own length is known (the element still has
  // the last one's); a station or a stop: none.
  _handlers.trackchange.push(() => { _posHold = true; _syncPositionState(true); });
  audio.addEventListener('loadstart', () => { _posHold = false; });
  _handlers.statechange.push(() => _syncPositionState());
  _handlers.durationknown.push(() => _syncPositionState());

  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState !== 'visible') {
      // Auto-released by the browser anyway; clear our reference so the
      // next visible-tick reacquires cleanly.
      _wakeLock = null;
      return;
    }
    if (audio && !audio.paused) {
      _acquireWakeLock();
      _startWakeHeartbeat();
    }
    // Safari suspends the AudioContext when the app backgrounds and does not
    // auto-resume on return. Without this, the media element plays but the
    // source→analyser→destination graph stays idle and output is silent.
    if (ctx && ctx.state === 'suspended') {
      ctx.resume().catch(() => {});
    }
  });

  // ── Stereo width (retro tunes) ────────────────────────────────────────────
  // [width-core:begin] — what tests/js/stereo_width.test.mjs extracts and
  // runs with a fake Web Audio graph; keep it self-contained.
  const STEREO_WIDTH_KEY = 'sb_stereo_width';    // '' / unset: the server's setting
  const WIDTH_RAMP_S = 0.03;                     // a change glides this long (no click)
  const _clampWidth = (v) => Math.round(Math.max(0, Math.min(200, v)));
  // This browser's own width (percent), or null: the server's.
  function _ownWidth() {
    let raw = null;
    try { raw = localStorage.getItem(STEREO_WIDTH_KEY); } catch (_) {}
    if (raw === null || raw === '') return null;
    const v = Number(raw);
    return Number.isFinite(v) ? _clampWidth(v) : null;
  }
  // The server's width (/api/ui-config, which the desktop page reads at
  // start; a page that doesn't — the phone's — asks once, when a retro tune
  // first needs it, and the width follows when the answer comes).
  let _cfgAsked = false;
  function _serverWidth() {
    const cfg = window.__sbConfig || {};
    if (!('stereo_width' in cfg) && !_cfgAsked) {
      _cfgAsked = true;
      fetch('/api/ui-config', { credentials: 'same-origin' }).then((r) => r.json()).then((c) => {
        window.__sbConfig = { ...(window.__sbConfig || {}), stereo_width: c.stereo_width };
        try { _applyStereoWidth(_track); } catch (_) {}
      }).catch(() => {});
    }
    const v = Number(cfg.stereo_width);
    return Number.isFinite(v) ? _clampWidth(v) : 100;
  }
  function _stereoWidthPct() {
    const own = _ownWidth();
    return own !== null ? own : _serverWidth();
  }
  // The width (percent) track ``t`` plays at: a retro tune's setting; 100 for
  // anything else (ordinary audio, a station, the phone's radio).
  function _widthFor(t) {
    if (!t || _extAudio || _stationMode || !_isRenderedTrack(t)) return 100;
    return _stereoWidthPct();
  }
  // L' = same·L + cross·R, R' = cross·L + same·R: the mid (L+R)/2 kept, the
  // side (L−R)/2 scaled by w = pct / 100.  (1, 0) at 100 %, exactly.
  function _widthGains(pct) {
    const w = _clampWidth(pct) / 100;
    return [(1 + w) / 2, (1 - w) / 2];
  }
  // The stage: a 2-channel "speakers" gain (a mono source is up-mixed to both
  // sides first — a splitter alone leaves channel 1 silent), a splitter, the
  // four matrix gains and a merger.
  function _mkWidthStage() {
    const up = ctx.createGain();
    up.channelCount = 2;
    up.channelCountMode = 'explicit';
    up.channelInterpretation = 'speakers';
    const split = ctx.createChannelSplitter(2);
    const merge = ctx.createChannelMerger(2);
    const ll = ctx.createGain(), lr = ctx.createGain(), rl = ctx.createGain(), rr = ctx.createGain();
    ll.gain.value = rr.gain.value = 1;
    lr.gain.value = rl.gain.value = 0;
    up.connect(split);
    split.connect(ll, 0); split.connect(rl, 0);
    split.connect(lr, 1); split.connect(rr, 1);
    ll.connect(merge, 0, 0); lr.connect(merge, 0, 0);
    rl.connect(merge, 0, 1); rr.connect(merge, 0, 1);
    return { in: up, out: merge, same: [ll, rr], cross: [lr, rl] };
  }
  function _setWidthGains(stage, pct, ramp) {
    if (!stage) return;
    const [a, b] = _widthGains(pct);
    const now = ctx ? ctx.currentTime : 0;
    for (const [nodes, v] of [[stage.same, a], [stage.cross, b]]) {
      for (const n of nodes) {
        const g = n.gain;
        try {
          g.cancelScheduledValues(now);
          if (ramp && ctx && ctx.state === 'running') {
            g.setValueAtTime(g.value, now);
            g.linearRampToValueAtTime(v, now + WIDTH_RAMP_S);
          } else {
            g.value = v;
          }
        } catch (_) { g.value = v; }
      }
    }
  }
  // Put the width track ``t`` plays at on the chain: spliced in at its old
  // value 100 % (the same sound) and glided to the new one; back at 100 % it
  // glides there and is taken out again.
  function _applyStereoWidth(t) {
    if (!ctx || !source || !eqPreGain) return;
    const want = _widthFor(t);
    if (want === _widthPct && (_widthOn === (want !== 100))) return;
    try {
      if (!_width) _width = _mkWidthStage();
      if (_widthOffTimer) { clearTimeout(_widthOffTimer); _widthOffTimer = null; }
      if (want !== 100 && !_widthOn) {
        _setWidthGains(_width, 100, false);
        _widthOn = true;
        try { _spliceSource(); } catch (e) { _widthOn = false; throw e; }
      }
      _widthPct = want;
      _setWidthGains(_width, want, true);
      if (want === 100 && _widthOn) {
        const unsplice = () => {
          _widthOffTimer = null;
          if (_widthPct !== 100 || !_widthOn) return;
          _widthOn = false;
          try { _spliceSource(); } catch (_) {}
        };
        if (ctx.state === 'running') _widthOffTimer = setTimeout(unsplice, WIDTH_RAMP_S * 1000 + 20);
        else unsplice();
      }
    } catch (e) {
      console.warn('stereo width unavailable:', e);
    }
  }
  // The one place the element's source is wired to the EQ: source →
  // [voice gate → voice join] → [width stage] → eqPreGain, each stage there
  // only while it applies.  Every stage (the width, the voice mixer's gate)
  // changes its flag and calls this, so they compose and undo in any order;
  // it remembers the links it made and touches only those (disconnecting a
  // link that isn't there throws InvalidAccessError).
  let _srcChain = null;       // the chain it last wired (null: source → eqPreGain)
  const _srcLinks = (chain) => chain.slice(1).map((n, i) => [chain[i].out || chain[i], n.in || n]);
  function _spliceSource() {
    const want = [source];
    if (_voiceGate) want.push(_voiceGate, _voiceJoin);
    if (_widthOn && _width) want.push(_width);
    want.push(eqPreGain);
    const had = _srcLinks(_srcChain || [source, eqPreGain]), next = _srcLinks(want);
    const has = (list, e) => list.some((x) => x[0] === e[0] && x[1] === e[1]);
    for (const e of next) if (!has(had, e)) e[0].connect(e[1]);     // the new path first (no gap)
    for (const e of had) if (!has(next, e)) e[0].disconnect(e[1]);
    _srcChain = want;
  }
  // ── Voice mixer overlay (voices/mixer.js) ────────────────────────────────
  // The mixer plays a render with voices muted in place of the track: its
  // buffers go into the voice join, where the element's signal arrives
  // through this gate — unity unless the mixer closes it — so both take the
  // same path on (the width stage, the EQ) and the gate takes the element out
  // of what is heard meanwhile.  Built on first use; the graph is unchanged
  // until then.
  let _voiceGate = null, _voiceJoin = null;
  function voiceOverlay() {
    _initAudioContext();
    if (!ctx || !source || !eqPreGain) return null;
    if (!_voiceGate) {
      try {
        _voiceGate = ctx.createGain();
        _voiceJoin = ctx.createGain();
        _spliceSource();
      } catch (_) {
        _voiceGate = _voiceJoin = null;
        try { _spliceSource(); } catch (_) {}
        return null;
      }
    }
    if (ctx.state !== 'running') ctx.resume().catch(() => {});
    return { ctx, input: _voiceJoin, gate: _voiceGate };
  }
  // [width-core:end]

  // ── Web Audio setup ───────────────────────────────────────────────────────
  function _initAudioContext() {
    if (ctx) return;
    try {
      // We deliberately let the browser pick the AudioContext sample rate
      // (the output device's preferred rate) rather than matching it to the
      // served file (e.g. a DSD track's X-DSD-Output-Rate).  Matching would
      // require tearing the context down and rebuilding it whenever the rate
      // changes — AudioContext.sampleRate is immutable after creation — and
      // that is unsafe here for three compounding reasons:
      //   1. createMediaElementSource(audio) is single-use per element; once
      //      this element is routed through a context it cannot be re-routed
      //      through a new one without throwing, so a rebuild would break the
      //      element's audio path permanently.
      //   2. The context must be created inside a user gesture (Safari/iOS),
      //      so it cannot be deferred until after a stream response reveals
      //      the rate.
      //   3. The entire output chain — EQ, ReplayGain, analyser/VU meter —
      //      hangs off this one source node; a teardown/rebuild would risk
      //      all of it.
      // The only cost of not matching is a transparent, high-quality browser
      // resample of non-device-rate sources (inaudible; negligible CPU), so
      // the rebuild is not worth the regression surface.
      ctx = new (window.AudioContext || window.webkitAudioContext)();
      analyser = ctx.createAnalyser();
      analyser.fftSize = 256;
      source = ctx.createMediaElementSource(audio);

      // Pre-gain (EQ headroom) and ReplayGain — both default to unity.
      // Equalizer.js drives eqPreGain whenever any band is boosted; the
      // ReplayGain gain is set by the track-load path when the track
      // exposes `replaygain_track_gain` / `replaygain_album_gain`.
      eqPreGain  = ctx.createGain();
      eqPreGain.gain.value  = 1.0;
      replayGain = ctx.createGain();
      replayGain.gain.value = 1.0;

      // Build 10-band EQ filter chain
      eqFilters = EQ_BAND_DEFS.map(def => {
        const f = ctx.createBiquadFilter();
        f.type            = def.type;
        f.frequency.value = def.freq;
        f.Q.value         = def.Q;
        f.gain.value      = 0;
        return f;
      });

      // Restore saved gains before first connection.  ``sb_eq`` is the
      // equalizer's settings object {gains, style, trim} (an older build
      // stored the bare gains array — both are read).
      try {
        const saved = JSON.parse(localStorage.getItem('sb_eq') || 'null');
        const gains = Array.isArray(saved) ? saved : (saved && Array.isArray(saved.gains) ? saved.gains : null);
        if (gains) {
          gains.forEach((g, i) => {
            if (eqFilters[i] && Number.isFinite(g)) eqFilters[i].gain.value = g;
          });
        }
      } catch (_) {}

      // Chain: source → eqPreGain → eq[0..9] → replayGain → analyser → destination
      source.connect(eqPreGain);
      let node = eqPreGain;
      for (const f of eqFilters) { node.connect(f); node = f; }
      node.connect(replayGain);
      replayGain.connect(analyser);
      analyser.connect(ctx.destination);

      // Parallel zero-smoothing tap for the VU meter.  Connecting from
      // the same node (``replayGain`` output) as ``analyser`` means we
      // fan-out, not stack — the audio thread does one extra cheap
      // analyser pass per buffer with no signal-path side effects.
      vuAnalyser = ctx.createAnalyser();
      vuAnalyser.fftSize = 256;
      vuAnalyser.smoothingTimeConstant = 0;
      replayGain.connect(vuAnalyser);
    } catch (e) {
      console.warn('Web Audio API unavailable:', e);
      ctx = null; analyser = null; vuAnalyser = null; source = null; eqFilters = [];
      eqPreGain = null; replayGain = null;
    }

    // Generic state-recovery hook — attached *after* the graph is built so a
    // hypothetical throw from legacy webkitAudioContext can never orphan the
    // MediaElementSource or leave the chain half-connected. Covers Safari/iOS
    // paths beyond visibilitychange (e.g. phone calls, Bluetooth handoff,
    // another app taking audio focus → ctx.state becomes 'interrupted').
    if (ctx && typeof ctx.addEventListener === 'function') {
      try {
        ctx.addEventListener('statechange', () => {
          if (!ctx) return;
          if ((ctx.state === 'suspended' || ctx.state === 'interrupted')
              && ((audio && !audio.paused) || _extPlaying())) {
            ctx.resume().catch(() => {});
          }
        });
      } catch (_) { /* engine without EventTarget support — visibility handler still covers tab cases */ }
    }
    // The EQ graph exists now: equalizer.js puts its pre-gain, bypass and
    // gains on the new nodes (they were built from the saved gains alone).
    if (ctx && eqFilters.length) emit('eqready', { filters: eqFilters });
  }

  // ── EQ panel taps ─────────────────────────────────────────────────────────
  // Analysers for the equalizer panel: ``pre`` on the pre-gain output (before
  // the EQ filters) and ``post`` on the ReplayGain output (what is played) for
  // the spectrum, and ``peaks`` — one per channel, behind a splitter, because
  // an analyser mixes its input down to mono — for the clip lamp.  All are
  // fan-outs like ``vuAnalyser`` (nothing heard changes), connected only while
  // the panel is open: eqTaps() on open, releaseEqTaps() on close.
  let _eqTaps = null;
  function eqTaps() {
    if (!ctx || !eqPreGain || !replayGain) return null;
    try {
      if (!_eqTaps) {
        const mk = (smoothing) => {
          const a = ctx.createAnalyser();
          a.fftSize = 4096;
          a.smoothingTimeConstant = smoothing;
          a.minDecibels = -110;
          a.maxDecibels = 0;
          return a;
        };
        _eqTaps = {
          pre: mk(0.5), post: mk(0.5), peaks: [mk(0), mk(0)],
          split: ctx.createChannelSplitter(2), connected: false,
        };
      }
      if (!_eqTaps.connected) {
        const t = _eqTaps;
        eqPreGain.connect(t.pre);
        replayGain.connect(t.post);
        replayGain.connect(t.split);
        t.split.connect(t.peaks[0], 0);
        t.split.connect(t.peaks[1], 1);
        t.connected = true;
      }
    } catch (_) { releaseEqTaps(); return null; }
    return _eqTaps;
  }
  function releaseEqTaps() {
    const t = _eqTaps;
    if (!t) return;
    try { eqPreGain.disconnect(t.pre); } catch (_) {}
    try { replayGain.disconnect(t.post); } catch (_) {}
    try { replayGain.disconnect(t.split); } catch (_) {}
    try { t.split.disconnect(); } catch (_) {}
    t.connected = false;
  }

  // ── Stereo VU taps (Retro's twin needle meters, Modern's stereo meter) ─────
  // One analyser per channel behind a splitter on the main analyser's output —
  // what is heard, the crossfade tail (_xfRouteTail) included; an analyser
  // passes its input through and mixes down to mono, hence the splitter — read
  // as time-domain samples.  A 2-channel "speakers" gain in front of the
  // splitter up-mixes a mono source to both sides (a splitter alone leaves
  // channel 1 silent: a mono SID showed on L only).  Fan-outs like
  // ``vuAnalyser``, connected only while a meter shows: vuTaps(owner) when it
  // starts, releaseVuTaps(owner) when it stops — a look switch starts one meter
  // before it stops the other, so the taps go with their last owner.  'pulse'
  // (vu/pulse.js) reads the last 52 ms at a time (4096 samples hold them at
  // 44.1 / 48 kHz), the needles 1024 samples.
  let _vuTaps = null;
  const _vuTapOwners = new Set();
  const _vuTapSize = () => {
    let size = 1024;
    if (_vuTapOwners.has('pulse')) while (size < ctx.sampleRate * 0.052 && size < 32768) size *= 2;
    for (const a of _vuTaps.ch) a.fftSize = size;
  };
  // Another element routed through this graph at the EQ's input — the phone's
  // radio (mobile/radio-player.js) — so the equalizer, the analyser and the VU
  // taps follow it.  Like ``source``, one MediaElementSource per element, for
  // good: that element plays only through the graph from then on.  False when
  // there's no graph.  (Call it from a user gesture: it may create the context.)
  const _extSources = new WeakMap();
  const _extEls = new Set();             // (the routed elements: one plays → keep the context running)
  const _extPlaying = () => { for (const el of _extEls) if (!el.paused) return true; return false; };
  function routeExternalAudio(el) {
    _initAudioContext();
    if (!ctx || !eqPreGain || !el) return false;
    try {
      if (!_extSources.has(el)) {
        const s = ctx.createMediaElementSource(el);
        s.connect(eqPreGain);
        _extSources.set(el, s);
        _extEls.add(el);
      }
      if (replayGain) replayGain.gain.value = 1.0;     // this player's track's gain
      if (ctx.state !== 'running') ctx.resume().catch(() => {});
      return true;
    } catch (_) { return false; }
  }
  function vuTaps(owner = 'needles') {
    const from = analyser || replayGain;
    if (!ctx || !from) return null;
    try {
      if (!_vuTaps) {
        const mk = () => {
          const a = ctx.createAnalyser();
          a.fftSize = 1024;
          a.smoothingTimeConstant = 0;
          return a;
        };
        const up = ctx.createGain();
        up.channelCount = 2;
        up.channelCountMode = 'explicit';
        up.channelInterpretation = 'speakers';
        _vuTaps = { from, up, split: ctx.createChannelSplitter(2), ch: [mk(), mk()], connected: false };
      }
      if (!_vuTaps.connected) {
        const t = _vuTaps;
        t.from.connect(t.up);
        t.up.connect(t.split);
        t.split.connect(t.ch[0], 0);
        t.split.connect(t.ch[1], 1);
        t.connected = true;
      }
      _vuTapOwners.add(owner);
      _vuTapSize();
    } catch (_) { _vuTapOwners.clear(); releaseVuTaps(); return null; }
    return _vuTaps;
  }
  function releaseVuTaps(owner = 'needles') {
    const t = _vuTaps;
    _vuTapOwners.delete(owner);
    if (!t) return;
    if (_vuTapOwners.size) { _vuTapSize(); return; }
    try { t.from.disconnect(t.up); } catch (_) {}
    try { t.up.disconnect(); } catch (_) {}
    try { t.split.disconnect(); } catch (_) {}
    t.connected = false;
  }

  // ── Helpers ───────────────────────────────────────────────────────────────
  function fmt(sec) {
    return fmtDur(sec, { empty: '0:00' });
  }

  /** Best-effort duration.
   *  - SID partial: always show the full target duration (not the shorter cached file).
   *  - Transcoded streams (ALAC via ffmpeg pipe): use library metadata — the pipe doesn't
   *    report a reliable duration and seeking works via _seekOffset + ?seek= reload.
   *  - Native / rendered-to-WAV: trust the audio element (more precise after load).
   */
  // [render-core:begin] — the render-core regions are what
  // tests/js/render_core.test.mjs extracts and runs; keep them self-contained.
  // A growing render whose length the server doesn't know yet is playing: the
  // element's duration comes from a provisional header and means nothing —
  // and neither does the row's stored length (it is the default tune's, or
  // one the server did not trust), so the length reads as unknown.
  let _provisional = false;
  // A seek asked for while that length is unknown (percent of the track, or
  // null): the bar keeps showing the place, and the player goes there once the
  // render is complete and its length exact (_watchRenderLength).  Dropped with
  // the track (_resetSidPartial: a new start, the badge's ×, a station).
  let _pendingSeekPct = null;
  // The start whose growing render _watchRenderLength is following (-1: none).
  let _lengthWatchSeq = -1;
  // The element plays the current track's endless stream (ENDLESS_KEY): no
  // length, no end.
  let _endlessOn = false;
  // ── A start under way ─────────────────────────────────────────────────
  // From playTrack until the track plays (the element's 'playing') or the
  // start ends without playing (a failure, the badge's ×, the element paused
  // under it, a station or the phone's radio taking the output, a newer start
  // — which is a start of its own).  The bar's Play key shows it, and
  // Play / Space leave such a start alone (playPause).  'startingchange'
  // {starting} tells the bar when it changes without a 'statechange'.
  let _startingSeq = -1;
  let _startingSince = 0;            // (Date.now() when that start began)
  const START_STOP_AFTER_MS = 10000;
  let _startingShown = false;
  function _isStarting() {
    return _startingSeq >= 0 && _startingSeq === _playSeq && !_stationMode && !_extAudio;
  }
  function _syncStarting() {
    const s = _isStarting();
    if (s === _startingShown) return;
    _startingShown = s;
    emit('startingchange', { starting: s });
  }
  function _endStarting() {
    _startingSeq = -1;
    _syncStarting();
  }
  // A provisional "read to the end" WAV header makes the element claim hours
  // (0xFFFFFFFF bytes ≈ 6.8 h); no rendered tune is that long.  Caught here
  // too because the element reports it before the render-status watch answers.
  const PROVISIONAL_LENGTH_SEC = 3 * 3600;
  function _provisionalLength(d) {
    return _isRenderedTrack(_track) && isFinite(d) && d > PROVISIONAL_LENGTH_SEC;
  }
  function _duration() {
    if (_endlessOn) return 0;               // (an endless stream has no end)
    if (_sidPartial && _sidTargetSec > 0) return _sidTargetSec;
    if (_provisional) return 0;
    if (_isTranscoded) return _metaDuration || 0;
    const d = audio.duration;
    if (_provisionalLength(d)) return 0;
    return (isFinite(d) && d > 0) ? d : (_metaDuration || 0);
  }
  // The element's length as the library may keep it (``durationknown``): 0
  // while a growing render's provisional header is on the element — the
  // complete-file switch reloads it, and its real length is reported then.
  function _knownLength() {
    if (_endlessOn) return 0;
    const d = audio.duration;
    if (!isFinite(d) || d <= 0 || _provisional || _provisionalLength(d)) return 0;
    return d;
  }
  // [render-core:end]

  /** Actual playback position, including any seek offset for transcoded streams. */
  function _currentTime() {
    return audio.currentTime + _seekOffset;
  }

  /** Build a stream URL, appending the file path for on-demand ingestion.
   *  If the track isn't in the store yet (e.g. browsed via fstree before scan),
   *  the server uses the path to extract metadata and upsert on the fly.
   *  ``pg``: this page (``PREWARM_PAGE_ID``, defined further down — read at
   *  call time); the service worker's offline match ignores the query, so it
   *  never splits the download cache.
   */
  // ── Streaming quality (per device) ─────────────────────────────────────
  // ``sb_stream_quality``: '' / 'original' (the file as it is — the default)
  // or a bitrate cap in kbps ('320', '192', '128', '96').  With a cap, ordinary
  // audio files (not the retro renders, not internet radio, not a track
  // downloaded for offline, not in a multi-room room — ``setQualityOff``)
  // are asked for with ``maxBitRate=N``: the server converts a file above the
  // cap — a live encode at once, cached for seeks and replays — and sends one
  // at or below it as it is.
  const QUALITY_KEY = 'sb_stream_quality';
  const QUALITY_KBPS = new Set([320, 192, 128, 96]);
  // The ordinary audio formats (core/metadata.py labels: "Ogg Vorbis", "DSD64" …).
  const _CAPPABLE_FORMAT_RE = /^(MP3|FLAC|WAV|WAVE|AIFF?|ALAC|AAC|M4A|MP4|OGG|OGG VORBIS|VORBIS|OPUS|DSD\d*|DSF|DFF|APE|MONKEY'?S AUDIO|WV|WAVPACK|WMA|WMA PRO|WMA LOSSLESS|MP1|MP2|MPC|MUSEPACK|TTA|TAK|AC-3|E-AC-3|DTS|DTS-HD|DTS-HD MA|DTS-HD HRA|TRUEHD|MLP)$/;
  let _qualityOff = false;
  // The cap the current track's stream was asked with (null: the original) —
  // a setting changed meanwhile applies from the next track, also to seeks.
  let _curCap = null;
  function _qualityKbps() {
    if (_qualityOff) return 0;
    let v = 0;
    try { v = parseInt(localStorage.getItem(QUALITY_KEY) || '0', 10); } catch (_) { /* private mode */ }
    return QUALITY_KBPS.has(v) ? v : 0;
  }
  function _qualityParams(t) {
    const kbps = _qualityKbps();
    if (!kbps || !t || !t.id || _stationMode || _isDownloaded(t.id) || _isRenderedTrack(t)) return null;
    const fmts = String(t.format || '').toUpperCase().split('/').map(x => x.trim());
    if (!fmts.some(f => _CAPPABLE_FORMAT_RE.test(f))) return null;
    // (a bitrate cap only: the server sends a file at or below it as it is,
    // and converts one above it — to MP3 for lossless, in its own codec else)
    return { maxBitRate: String(kbps) };
  }

  function _streamUrl(id, params = {}) {
    let url = `/api/stream/${id}`;
    const qs = new URLSearchParams(params);
    if (_track?.path) qs.set('path', _track.path);
    if (_isDownloaded(id)) qs.set('dl', '1');
    qs.set('pg', PREWARM_PAGE_ID);
    return `${url}?${qs}`;
  }

  // A track downloaded for offline (app.js ``downloadTrack``): its stream URL
  // says so (``dl=1``) — the service worker serves only those from the device
  // (sw.js), and leaves every other stream request to the network.
  function _isDownloaded(id) {
    try { return !!(id && JSON.parse(localStorage.getItem('sb_offline_index') || '{}')[id]); }
    catch (_) { return false; }
  }

  // ── SID progressive helpers ─────────────────────────────────────────────────
  function _resetSidPartial() {
    _sidPartial   = false;
    _sidCachedSec = 0;
    _sidTargetSec = 0;
    _sidFullReady = false;
    _provisional  = false;   // the unknown-length render watch (_watchRenderLength) too
    _pendingSeekPct = null;  // …and a seek it was keeping for the render's end
    if (_sidPollTimer) { clearInterval(_sidPollTimer); _sidPollTimer = null; }
  }

  // Abort controller for the currently-pending _checkSidPartial fetch.
  // Stored at module scope so a rapid track switch can cancel the in-flight
  // request *and* prevent the interval from being installed when the late
  // response finally lands.
  let _sidPartialAbort = null;

  async function _checkSidPartial(track) {
    // Cancel any prior in-flight render-status request — its response is
    // about a track the user already moved past.
    if (_sidPartialAbort) {
      try { _sidPartialAbort.abort(); } catch (_) {}
    }
    const ctrl = (typeof AbortController === 'function') ? new AbortController() : null;
    _sidPartialAbort = ctrl;
    // Capture the trackId at call time — when the response lands, compare
    // against the current ``trackId`` to detect a track switch and bail
    // before installing any timers / mutating shared state.
    const requestedTrackId = track.id;
    // Query the lightweight render-status endpoint to check for partial cache
    try {
      const res = await fetch(`/api/stream/${track.id}/render-status${_subQs(track)}`,
                              ctrl ? { signal: ctrl.signal } : undefined);
      if (requestedTrackId !== trackId) return;   // user switched — abandon
      const j   = await res.json();
      if (requestedTrackId !== trackId) return;   // race after JSON parse
      _takeLoudness(track, j);

      if (j.partial && j.cached_seconds > 0 && j.target_seconds > j.cached_seconds) {
        _sidPartial   = true;
        _sidCachedSec = j.cached_seconds;
        _sidTargetSec = j.target_seconds;
        _sidFullReady = false;
        _metaDuration = j.target_seconds;    // show target duration in UI
        // Poll for full render every 2 s, bounded by a hard ceiling so a
        // stuck server doesn't keep firing forever.
        const _pollStart = Date.now();
        const _POLL_BUDGET_MS = 5 * 60 * 1000;   // 5 minutes
        _sidPollTimer = setInterval(async () => {
          // Guard inside the interval too: a track change between ticks
          // must stop polling immediately.
          if (requestedTrackId !== trackId) {
            clearInterval(_sidPollTimer);
            _sidPollTimer = null;
            return;
          }
          if (Date.now() - _pollStart > _POLL_BUDGET_MS) {
            clearInterval(_sidPollTimer);
            _sidPollTimer = null;
            Toast.warn("Full version is taking longer than expected — stop and retry if it stays stuck.");
            return;
          }
          try {
            const st = await fetch(`/api/stream/${track.id}/render-status${_subQs(track)}`);
            const jr = await st.json();
            if (requestedTrackId !== trackId) {
              clearInterval(_sidPollTimer);
              _sidPollTimer = null;
              return;
            }
            if (jr.ready) {
              _sidFullReady = true;
              clearInterval(_sidPollTimer);
              _sidPollTimer = null;
            }
          } catch (_) {}
        }, 2000);
      } else if (j.target_seconds > 0) {
        _metaDuration = j.target_seconds;    // always trust server's target
      }
    } catch (_) { /* ignore — non-critical (also catches AbortError) */ }
    finally {
      if (_sidPartialAbort === ctrl) _sidPartialAbort = null;
    }
  }

  /** Switch to the full-duration SID version, continuing from `resumeAt`
   *  (``opts`` → _switchToCachedRender). */
  async function _switchToFullSid(resumeAt, opts) {
    if (!trackId || _extAudio) return;   // radio owns output — don't re-arm the SID track
    _sidPartial = false;
    await _switchToCachedRender(resumeAt, opts);
  }

  // ── ReplayGain helper ─────────────────────────────────────────────────────
  // Apply ReplayGain (track_gain / album_gain) from the track metadata to
  // the post-EQ GainNode — else an iTunes Sound Check tag, else the loudness
  // the server measured (``loudness``: SID, modules, chip rips, untagged
  // files — core/loudness.py) — through ``utils.js levelingGain``.  With
  // "Use loudness tags" off, only the measured loudness.  With none, unity
  // gain.  Per album prefers the album gain (the relative
  // levels within an album are kept), falling back to the track gain; Auto
  // takes the album gain only while the queue plays an album in order.
  //
  // `replaygain_track_gain` / `replaygain_album_gain` are expected in dB
  // (the conventional Vorbis-comment format, e.g. "-6.8 dB" or the
  // numeric value).  `replaygain_track_peak` (a measurement's true peak) is
  // used for clip prevention: a +6 dB gain on a track that already peaks at
  // 0.95 would clip, so we back off to keep peak <= 0.99.
  const RG_KEY = 'sb_replaygain';        // 'off' | 'track' | 'album' | 'auto'
  function _getRgMode() {
    const v = localStorage.getItem(RG_KEY);
    return v || 'album';                  // default: album-gain
  }
  // Settings › "Use loudness tags" (default on): level by ReplayGain / R128,
  // else an iTunes Sound Check tag, else the measured loudness.  Off: by the
  // measured loudness alone — the look-ahead asks the server to measure a
  // tagged file too (prewarm ``level=measured``).
  const TAGS_KEY = 'sb_level_tags';     // '0' = off
  function _levelTags() { return localStorage.getItem(TAGS_KEY) !== '0'; }
  function _hasRg(t) {
    return !!t && (_parseRgDb(t.replaygain_track_gain) !== null
                   || _parseRgDb(t.replaygain_album_gain) !== null);
  }
  // Files a Sound Check tag can be in (MP3 / MP4) an older scan didn't look
  // at: render-status reads it (a share's file from the copy a play cached).
  const _scAsked = new Set();
  function _scFile(t) {
    const p = t && t.path ? String(t.path) : '';
    return !!p && !t.soundcheck_read && !p.includes('::') && /\.(mp3|m4a|m4b|mp4)$/i.test(p);
  }
  function _parseRgDb(val) {
    if (val === null || val === undefined) return null;
    if (typeof val === 'number') return val;
    const m = String(val).match(/(-?\d+(\.\d+)?)/);
    return m ? parseFloat(m[1]) : null;
  }
  // An overloaded tracker render (its 32-bit float mix peaks past full scale)
  // plays turned down by exactly its overshoot — render-status ``peak``,
  // ``_watchRenderLength`` — whatever the ReplayGain mode, on top of any
  // ReplayGain.  Peaks seen this page load are kept, so a replay starts at the
  // right level; a first play gets it once the render is complete.
  const _renderPeaks = new Map();         // `${id}~${subsong}` → peak (linear)
  function _peakKey(t) {
    return t ? `${t.id}~${Number.isInteger(t.subsong) ? t.subsong : ''}` : '';
  }
  function _renderGainFor(t) {
    const p = t ? _renderPeaks.get(_peakKey(t)) : undefined;
    return (p && p > 1) ? 1 / p : 1.0;
  }
  function _noteRenderPeak(t, peak) {
    if (!t || !(peak > 0) || !Number.isFinite(peak)) return;
    _renderPeaks.set(_peakKey(t), peak);
    if (_renderPeaks.size > 500) _renderPeaks.delete(_renderPeaks.keys().next().value);
    if (_track && _track.id === t.id) { try { _applyReplayGain(_track); } catch (_) {} }
  }

  // Loudness the server measured (render-status ``loudness``, ``_noteLoudness``)
  // for a tune whose track object carries none yet: `${id}~${tune key}` →
  // { e: entry, seq: the play it was learnt in, early: learnt as that play
  // started }.  One learnt late in a play levels the NEXT play of the tune —
  // never this one (a re-apply mid-play — a render's peak, a switch to the
  // cached render — must not change the level either).
  const _loudSeen = new Map();
  function _loudKey(t) { return t ? `${t.id}~${loudnessTuneKey(t)}` : ''; }
  function _noteLoudness(t, entry, early) {
    if (!t || !Array.isArray(entry) || !(entry.length >= 2)) return false;
    const k = _loudKey(t);
    if (_loudSeen.has(k)) return false;
    _loudSeen.set(k, { e: entry, seq: _playSeq, early: !!early });
    if (_loudSeen.size > 2000) _loudSeen.delete(_loudSeen.keys().next().value);
    return true;
  }
  function _loudFor(t) {
    const m = t ? _loudSeen.get(_loudKey(t)) : null;
    return m && (m.early || m.seq !== _playSeq || _track !== t) ? m.e : null;
  }
  // 'auto': album gain while the queue plays an album in order (not shuffled,
  // and the track before or after it in the queue is from the same album).
  function _albumRun(track) {
    if (shuffle || !track) return false;
    const al = String(track.album || '').trim().toLowerCase();
    if (!al) return false;
    const i = queueIdx >= 0 && queue[queueIdx] && queue[queueIdx].id === track.id ? queueIdx
            : queue.findIndex((q) => q && q.id === track.id);
    if (i < 0) return false;
    return [queue[i - 1], queue[i + 1]].some((q) => q && String(q.album || '').trim().toLowerCase() === al);
  }

  // ``ramp``: glide to the new gain (a measurement that came in as the track
  // started) instead of a step.
  function _applyReplayGain(track, { ramp = false } = {}) {
    if (!replayGain) return;             // Web Audio not initialised yet
    // (the stereo width is the track's too — applied at the same moments)
    try { _applyStereoWidth(_extAudio ? null : track); } catch (_) {}
    if (_extAudio) { replayGain.gain.value = 1.0; return; }   // the phone's radio plays through it
    const mode = _getRgMode();
    const g = levelingGain(track, mode, {
      render: _renderGainFor(track),
      measured: _loudFor(track),
      albumRun: mode === 'auto' && _albumRun(track),
      useTags: _levelTags(),
    });
    if (ramp && ctx && typeof replayGain.gain.setTargetAtTime === 'function') {
      try {
        replayGain.gain.cancelScheduledValues(ctx.currentTime);
        replayGain.gain.setTargetAtTime(g, ctx.currentTime, 0.08);
        return;
      } catch (_) { /* (an old engine) — set it */ }
    }
    // (an earlier glide still scheduled would otherwise go on under the new value)
    try { if (ctx) replayGain.gain.cancelScheduledValues(ctx.currentTime); } catch (_) {}
    replayGain.gain.value = g;
  }

  // A track with no ReplayGain tags and no measured loudness on its object:
  // ask the server (render-status carries a measurement it holds) as the play
  // starts, so a tune measured since the queue was loaded is levelled from
  // its first second.  An answer that comes in after the first second of
  // playback is kept for the next play instead of changing the level mid-way.
  const LOUD_LATE_SEC = 1.0;
  function _fetchLoudness(t, seq) {
    if (!t || !t.id || _getRgMode() === 'off') return;
    const tags = _levelTags();
    if (tags && (_hasRg(t) || soundCheck(t))) return;      // levelled by its tags
    const needLoud = !measuredLoudness(t) && !_loudSeen.has(_loudKey(t));
    const needSc = tags && _scFile(t) && !_scAsked.has(t.id);
    if (!needLoud && !needSc) return;
    if (needLoud && !tags && _hasRg(t) && !measuredLoudness(t)) {
      // Tags off, a tagged file nothing measured yet: measured now (the server
      // measures a local file only — it levels this track's NEXT play).
      // (no conversion asked for: the play already streams this track)
      const q = new URLSearchParams({ priority: 'next', level: 'measured', pw: PREWARM_PAGE_ID });
      if (Number.isInteger(t.subsong)) q.set('subsong', String(t.subsong));
      if (t.path) q.set('path', t.path);
      try {
        fetch(`/api/stream/${t.id}/prewarm?${q}`, { method: 'POST', cache: 'no-store', priority: 'low' })
          .catch(() => {});
      } catch (_) { /* ignore */ }
    }
    if (needSc) {
      _scAsked.add(t.id);
      if (_scAsked.size > 5000) _scAsked.delete(_scAsked.values().next().value);
    }
    fetch(`/api/stream/${encodeURIComponent(t.id)}/render-status${_subQs(t)}`,
          { cache: 'no-store', credentials: 'same-origin' })
      .then((r) => (r.ok ? r.json() : null))
      .then((j) => { if (j) _takeLoudness(t, j, seq); })
      .catch(() => {});
  }
  // A render-status answer ``j`` about ``t``: keep its measurement and level the
  // current play by it while that play is still at its start.
  function _takeLoudness(t, j, seq) {
    if (!j) return;
    const now = _track === t && trackId === t.id && (seq === undefined || seq === _playSeq)
        && !_stationMode && (audio.currentTime || 0) < LOUD_LATE_SEC;
    let changed = false;
    // An older scan's Sound Check tag, read as the track plays: kept on the
    // track object (the next play of it levels by it from the start).
    if (Array.isArray(j.soundcheck) && Number.isFinite(j.soundcheck[0]) && !soundCheck(t)) {
      if (now) {
        t.soundcheck_gain = j.soundcheck[0];
        t.soundcheck_peak = Number.isFinite(j.soundcheck[1]) ? j.soundcheck[1] : null;
        changed = _levelTags();
      } else {
        _scAsked.delete(t.id);          // (late: the next play asks again, levelled from its start)
      }
    } else if (j.soundcheck_pending) {
      _scAsked.delete(t.id);            // (the server reads the file now: the next play asks again)
    }
    if (Array.isArray(j.loudness) && _noteLoudness(t, j.loudness, now)) changed = true;
    if (!changed) return;
    if (now) {
      try { _applyReplayGain(_track, { ramp: !audio.paused }); } catch (_) {}
    }
  }

  // ── Internet-radio station mode ────────────────────────────────────────────
  // A station is NOT a queue track: it streams the server relay endpoint,
  // has no duration/seek, and never advances the queue.  The queue and its
  // index are left untouched so next/prev (or picking any track) drops the
  // user straight back into their music.
  let _stationMode = false;
  let _station = null;
  let _stationLogo = '';   // the current station's logo URL — the art fallback

  // External-audio suspend (mobile).  The mobile UI can hand audio output to a
  // DEDICATED radio <audio> element (radio-player.js) that streams a station
  // directly.  While suspended, the shared library element is paused with its
  // ``src`` detached and MUST NOT auto-resume, advance the queue, recover from
  // errors (force_transcode reload), or hand a SID partial off to its full
  // version — every such path early-returns on this flag so the paused library
  // track can never play UNDERNEATH the live stream.  Cleared when radio stops.
  // (QA 2026-07-05: clearing ``src`` alone was insufficient — the ended/error/
  // SID-handoff paths re-write ``src`` and guarded only on ``_stationMode``,
  // which the mobile radio path never sets.)
  let _extAudio = false;

  // Swap the player-bar art for a station: ``coverUrl`` when a now-playing song
  // cover was identified, else fall back to the station logo.  Re-renders via
  // the normal trackchange path so the art + ambient glow update together.
  function updateStationArt(coverUrl) {
    if (!_stationMode || !_track) return;
    _track.cover_art = coverUrl || _stationLogo || '';
    emit('trackchange', _track);
  }

  // Update the player bar with the now-playing SONG for a station: title shows
  // the song, the subtitle shows the artist (the renderer's normal title/artist
  // path).  Falls back to the station name / "Internet radio" between songs.
  // ``stationName`` and ``song``/``artist`` are also stashed on _track so the
  // radio-mode UI (ticker, station label) can read the structured values.
  function setStationNowPlaying(song, artist) {
    if (!_stationMode || !_track) return;
    _track.song = song || '';
    _track.songArtist = artist || '';
    _track.title  = song   || _track.stationName || (_station && _station.name) || 'Live';
    _track.artist = artist || 'Internet radio';
    emit('trackchange', _track);
  }

  async function playStation(station, relayUrl, codec = '') {
    _noteStart();
    // The library track a station replaces is parked like the phone's
    // (_parkForExternalAudio): Play after the station stops resumes it where it
    // was.  Station → station keeps the first park (trackId is already null).
    if (!_stationMode && !_extAudio) _parkForExternalAudio();
    _stationMode  = true;
    _suppressBufferingBadge = false;   // stations surface their own status
    _station      = station;
    trackId       = null;
    _startingSeq  = -1;                // (a track still starting is replaced by the station)
    _syncStarting();
    _metaDuration = 0;
    _seekOffset   = 0;
    _pendingSeekSec = null;
    _isTranscoded = false;
    _needsConvert = false;
    _playRecorded = true;        // never record a play-stat against a station
    _resetSidPartial();
    _stopTranscodePolling();
    _hideConvertBadge();
    _cancelCrossfade();
    _crossfading = false;
    const savedVol = localStorage.getItem('sb_volume');
    audio.volume = savedVol !== null ? parseFloat(savedVol) : 0.8;

    // Route the station through the Web Audio graph (EQ / ReplayGain / VU /
    // analyser) — playTrack does this, playStation used to skip it.  Without it
    // a radio-only session (no library track played first) leaves
    // createMediaElementSource unbuilt, so the stream bypasses the EQ entirely.
    // Guarded by ``if (ctx) return`` so it's a no-op once built; must run inside
    // the click gesture (Safari/iOS), which playStation is.
    _initAudioContext();
    if (ctx && ctx.state === 'suspended') {
      try { await ctx.resume(); } catch (_) {}
    }
    // Stations carry no ReplayGain tags and a live stream often never fires
    // ``loadedmetadata``, so reset the RG node to unity — otherwise the
    // previous track's gain (e.g. -8 dB) carries over and the station plays
    // too quiet.  ``_applyReplayGain(null)`` collapses to gain = 1.0.
    _applyReplayGain(null);

    // Synthetic "track" so the player bar renders the station like any
    // other now-playing item.  Empty id → art/waveform fetchers fall back
    // to their placeholder paths.
    _track = {
      id: '', title: station.name, artist: 'Internet radio',
      album: station.tags || '', duration: 0,
      format: codec || 'RADIO', station: true, sid: station.sid,
      stationName: station.name, song: '', songArtist: '',
      // Station logo as the default player-bar art; swapped for the
      // now-playing song cover when one is identified (see updateStationArt).
      cover_art: (station.favicon && /^https?:\/\//.test(station.favicon)) ? station.favicon : '',
    };
    _stationLogo = _track.cover_art;
    emit('trackchange', _track);
    // Free the PREVIOUS stream's decoder + close its relay socket before
    // attaching the new one.  Overwriting ``audio.src`` alone leaves the old
    // live-stream media resource alive until GC; with continuous radio streams
    // a couple of un-freed decoders is enough to OOM the renderer (the Edge
    // "Error code: 5" crash on switching stations).  removeAttribute+load()
    // forces the element to abort and release the old resource immediately,
    // which also propagates the disconnect so the server relay closes upstream.
    try { audio.pause(); } catch (_) {}
    audio.removeAttribute('src');
    audio.load();
    audio.src = relayUrl;
    audio.load();
    try {
      await audio.play();
      emit('statechange', { playing: true });
    } catch (err) {
      emit('error', { track: _track, error: err });
      throw err;
    }
  }

  function stopStation() {
    if (!_stationMode) return;
    _stationMode = false;
    _station = null;
    try { audio.pause(); } catch (_) {}
    audio.removeAttribute('src');
    // load() is required to make the element abort + release the live decoder
    // and propagate the disconnect that closes the relay socket — same contract
    // as playStation's teardown.  Without it the last station's decoder/socket
    // leaks until GC.
    audio.load();
    // The synthetic station "track" goes with the station: the bar paints the
    // cued queue entry (app.js _paintCued is skipped while a track is current).
    if (_track && _track.station) _track = null;
    emit('statechange', { playing: false });
    _emitCue();                  // the parked queue entry is what Play starts now
  }

  // ── Core playback ─────────────────────────────────────────────────────────
  async function playTrack(track, opts = {}) {
    const attempt = ++_playSeq;  // ANY start (row double-click, info panel, multiroom) disarms a pending auto-skip
    _noteStart();                // an open "Resume the queue from …?" offer no longer applies
    _clearStartFailed();         // (a new start: nothing failed yet)
    _cancelledStart = false;
    _startingSeq = attempt;
    _startingSince = Date.now();      // starting until it plays or fails (_isStarting)
    // Started from outside the queue logic (similar-tracks row, info panel, a
    // multiroom follower): the listener / master chose THIS track — if it cannot
    // play it is reported, never auto-skipped to an unrelated queue row.
    if (!opts.auto) _explicitPick = true;
    // (a multiroom follower's track — opts.follower — is the master's, not
    // this listener's start: neither re-arms autoplay nor counts as theirs)
    _byQueue       = !!((opts.auto && opts.byQueue) || opts.follower);
    if (!opts.auto && !opts.follower) _autoplayHeld = false;   // (a track the listener started: autoplay again)
    _stationMode   = false;      // any real track ends station mode
    _station       = null;
    _track         = track;
    _metaDuration  = track.duration || 0;
    _seekOffset    = 0;
    _pendingSeekSec = null;
    // A queue resumed from another device starts where that device was — once
    // the element knows its length ('loadedmetadata'; a pending seek would not
    // survive the new source's 'loadstart').
    _resumeSeek = (_resumeAt && _resumeAt.entry === track) ? { seq: attempt, sec: _resumeAt.sec } : null;
    _resumeAt = null;
    // _isTranscoded permanently false: every non-native format is now
    // served from a cached FLAC file via ``_range_file_response`` (real
    // HTTP Range, ``audio.currentTime = X`` triggers a server-side range
    // GET).  The historical ``?seek=`` reload path was only needed for
    // the now-removed live ffmpeg pipe.  Without this fix, DSD/ALAC/AIFF
    // seeks reloaded the URL but the server ignored ``?seek=`` on cached
    // files, so the audio played from byte 0 while the timeline lied.
    const _fmtUp  = (track.format || '').toUpperCase();
    const _native = _nativeForThisBrowser(_fmtUp);
    _isTranscoded  = false;
    _curCap = null;                // (_streamUrlFor sets it for this track's stream)
    // _needsConvert covers ALL non-native formats: both server-transcoded
    // (DSD/ALAC/AIFF) and rendered (SID/MIDI/tracker).  Used only to gate
    // the "Converting…" badge timer, not the seek path.
    _needsConvert  = !_native;
    // Renderer formats (SID/MIDI/tracker/AdLib/GME) block until the full WAV
    // is cached — a guaranteed multi-second silent gap on a cold cache — so
    // they get an early "Rendering…" badge and skip the redundant buffering
    // badge.  In-flight transcodes (DSD/ALAC/generic) stream audio in <100 ms
    // and keep the delayed "Converting…" badge.
    const _serverRendered = _needsConvert
      && (SERVER_RENDERED_FORMATS.has(_fmtUp) || _isUadeAmiga(track));
    // Mirror to the module flag so the 'waiting' event handler (which can't see
    // this block-local const) also suppresses the buffering badge for renderers.
    _suppressBufferingBadge = _serverRendered;
    trackId        = track.id;
    _playRecorded  = false;
    _fetchLoudness(track, attempt);   // (a tune measured since its row was loaded)
    _resetSidPartial();

    // Crossfade: the start it asked for keeps the fade (this track fades in);
    // any other start ends it and the volume is the user's again.
    _crossfading = false;
    if (!_crossfadeOnTrackStart()) {
      const savedVol = localStorage.getItem('sb_volume');
      audio.volume = savedVol !== null ? parseFloat(savedVol) : 0.8;
    }

    emit('trackchange', track);
    // Abort any in-flight transcode-status fetch + watchdog from the prior
    // track so a late response can't flash into the new track's badge and
    // its connection slot frees immediately.  NEVER touches the audio
    // element's own stream — only this ancillary metadata fetch.
    _stopTranscodePolling();

    // Feedback for any format requiring server-side processing.  Renderer
    // formats block with a guaranteed silent gap, so arm a short
    // RENDER_BADGE_DELAY and label the badge "Rendering…"; in-flight
    // transcodes keep the 6 s convert delay that only surfaces for genuinely
    // slow waits.  Either way the badge is hidden the instant audio is audible
    // (the ``playing`` handler + the audio.play() success path).
    _hideConvertBadge();
    if (_needsConvert) {
      _renderTextOnlyConvertBadge(_serverRendered ? 'Rendering…' : 'Converting…');
      _convertTimer = setTimeout(
        _showConvertBadge,
        _serverRendered ? RENDER_BADGE_DELAY : _getConvertDelay(),
      );
      // Determinate progress (bar + ETA) is pushed over the library
      // WebSocket: app.js's ``transcode_progress`` handler filters by the
      // playing track id and calls Player.onTranscodeProgress(...), which
      // drives _updateConvertBadgeProgress and — on ready — the
      // ``transcode-ready`` waveform-refresh emit.  Renderer formats emit no
      // ffmpeg progress, so they stay on the indeterminate "Rendering…" label.
    }

    // Media Session API — enables system media keys + lock screen widget
    if ('mediaSession' in navigator) {
      // The OS Now-Playing widget (macOS Control Center, Android, lock
      // screen) fetches these URLs itself, so they must be ABSOLUTE.
      // ``track.cover_art`` is usually null (art is extracted on demand),
      // so point at the ``/api/art`` endpoint — it returns the real cover
      // or the format placeholder, never nothing.  Without this the widget
      // falls back to the browser's own icon (the "Firefox" logo).
      const artwork = [];
      if (track.id) {
        const base = `${location.origin}/api/art/${encodeURIComponent(track.id)}`;
        artwork.push(
          // (``fallback=placeholder``: see app.js glowSrc)
          { src: `${base}/sm.jpg?fallback=placeholder`, sizes: '256x256', type: 'image/jpeg' },
          { src: `${base}/lg.jpg?fallback=placeholder`, sizes: '512x512', type: 'image/jpeg' },
        );
      } else if (track.cover_art) {
        artwork.push({ src: staticArtUrl(track.cover_art), sizes: '512x512', type: 'image/jpeg' });
      }
      navigator.mediaSession.metadata = new MediaMetadata({
        title:  track.title  || '',
        artist: track.artist || track.album_artist || '',
        album:  track.album  || '',
        artwork,
      });
      _setSessionHandlers();
    }

    emit('statechange', { playing: false, starting: true });
    _syncStarting();

    _initAudioContext();
    _xfPrime();          // (in the click: lets the crossfade tail play later — WebKit)
    if (ctx && ctx.state === 'suspended') {
      try { await ctx.resume(); } catch (_) {}
      // A newer start, or the queue cleared under this one (_abandonStart):
      // this track gets no source.
      if (attempt !== _playSeq) return;
    }

    audio.pause();
    // Gapless seam: if the previous track's tail preloaded THIS track into a
    // blob, play from the blob — no network fetch at the seam.  The blob URL
    // is revoked on the NEXT track change (revoking while it's the active
    // src would kill playback).
    if (_activeBlobUrl) { try { URL.revokeObjectURL(_activeBlobUrl); } catch (_) {} _activeBlobUrl = null; }
    // Match on (id, subsong): a preload for the file's default tune must NOT be
    // reused for a specific subsong (it would play the wrong tune at the seam).
    const _curSub = Number.isInteger(track.subsong) ? track.subsong : null;
    // ── In-browser SID render → server cache-warm (flag-gated) ─────────────
    // SID audio ALWAYS plays from the server's instant progressive/cached stream
    // (the fall-through below) — NEVER blocked on a render or even the probe.
    // When the flag is on AND the browser can render, we ADDITIONALLY run the
    // in-browser render in the BACKGROUND (debounced, entirely off the audio
    // path) to (a) drive the per-voice VU and (b) warm the server cache (WAV+VU)
    // so every later play — any client, cast, offline — is a zero-render cache
    // hit.  Audio never depends on any of it.  Remove = delete this block + the
    // app.js 'sidwarm' handler.  (VU for warm-hits / incapable browsers comes
    // from the server .vu sidecar via _handleVU's poll — see app.js.)
    const _sidWasmActive = false;   // SID always plays the server stream below
    // (not a 2SID / 3SID tune: this render's meter has 3 voices — app.js
    // renders their 6 / 9 — and its warm is refused)
    if (sidWasmPlaybackEnabled() && isC64SidTrack(track) && !multiSidTrack(track) && sidWasmSupported()) {
      _dropNextPreload();
      const _bgId = track.id, _bgSub = _curSub;
      const _bgLens = Array.isArray(track.hvsc_lengths) ? track.hvsc_lengths : null;   // in tune order
      const _bgLen = _bgLens ? Number(_bgLens[subsongWireToTune(_bgSub, subsongStartOf(track),
                                                                 track.subsongTotal || track.subsongs) - 1]) : 0;
      const _bgFallbackDur = Math.max(1, Math.min(600, Math.round(
        (_bgLen > 0 ? _bgLen : (Number(track.duration) || 0)) || 180)));
      (async () => {
        // Debounce (C1): skipping through cold SIDs must not pile full renders
        // on the serial worker — only the tune the user actually lands on renders.
        await new Promise((res) => setTimeout(res, 400));
        if (trackId !== _bgId) return;
        const _status = await sidRenderStatus(_bgId, _bgSub);
        if (trackId !== _bgId) return;
        if (_status && _status.ready) return;              // already warm → nothing to render/warm
        // (its chips learned meanwhile — an online collection's 2SID / 3SID tune,
        // its row read once its file was fetched: one chip is no meter for it)
        if (multiSidTrack(track)) return;
        // Render to the SERVER's target length so a warmed WAV lands in the exact
        // slot /stream requests.
        const _target = (_status && _status.target_seconds > 0) ? _status.target_seconds : _bgFallbackDur;
        if (_target > 600) return;                         // client can't render the full length
        const r = await renderSidForPlayback(_bgId, _bgSub, _target,
                                             { chipsUnknown: !(Number(track.channels) > 0) });
        if (!r || r.superseded) return;
        if (r.url) { try { URL.revokeObjectURL(r.url); } catch (_) {} }   // VU/warm only — audio is the server stream
        if (r.vumr && trackId === _bgId) {
          emit('sidwasmvu', { id: _bgId, subsong: _bgSub, vumr: r.vumr });
        }
        // Warm only when the server can key it (default fidelity + matched
        // target) AND it hasn't self-cached during the listen (F2: re-probe →
        // skip the redundant ~50 MB upload the server would 204-drop anyway).
        // Never the mix of a file that plays two or three SID chips (a row
        // that stores one chip for it): multi-chip audio stays the server's.
        if (_status && _status.warm_eligible && _status.target_seconds === _target && r.wav
            && r.chips === 1) {
          const fresh = await sidRenderStatus(_bgId, _bgSub);
          if (!(fresh && fresh.ready)) {
            emit('sidwarm', { id: _bgId, subsong: _bgSub, dur: _target, wav: r.wav, vumr: r.vumr, tune: r.tune });
          }
        }
      })();
    }
    if (!_sidWasmActive) {
      if (_nextPreload && _nextPreload.id === track.id && _nextPreload.subsong === _curSub && _nextPreload.url) {
        _activeBlobUrl = _nextPreload.url;
        _nextPreload = null;
        audio.src = _activeBlobUrl;
      } else {
        _dropNextPreload();                 // stale preload for some other track/tune
        // Repeat-One / "endlessly" on a looping tune: its endless stream.
        _endlessOn = _endlessWanted(track) && await _endlessOk(track);
        if (attempt !== _playSeq) return;
        audio.src = _streamUrlFor(track.id);
      }
    }
    // Force fetch even though the element has preload="none" — without this
    // the browser would otherwise wait until play() is called to start
    // loading, defeating _waitForBuffer below.
    audio.load();

    // Hold playback until the configured preload buffer (default 5 s) is
    // satisfied. Never blocks longer than 8 s — _waitForBuffer always
    // resolves so the UI stays responsive on slow / transcoding sources.
    const _bufSec = _getPreloadBuffer();
    if (_bufSec > 0) {
      // Renderer formats already show the "Rendering…" badge — don't stack the
      // buffering badge on top of it.
      if (!_serverRendered) _showBufferingBadge();
      try { await _waitForBuffer(audio, _bufSec, 8000); }
      finally { _hideBufferingBadge(); }
      if (attempt !== _playSeq) return;     // a newer start, or the badge's × cancelled this one
    }
    // The element was emptied meanwhile (the queue cleared, the playing entry
    // removed): nothing to start — play() on no source would wait for ever.
    if (!audio.src) { if (_startingSeq === attempt) _endStarting(); return; }

    try {
      await audio.play();
      // Hide the "Converting…" badge now that we're audible, BUT keep
      // the transcode poll running — the backend's full conversion is
      // still in flight (chunked PERC-9 first-play resolves audio.play()
      // in <100 ms, the underlying ffmpeg pass takes 30–60 s).  Killing
      // the poll here was the bug that left the waveform stuck on the
      // silent-padded initial reading until the user navigated away and
      // back; the poll needs to live until ``ready: True`` so it can
      // fire ``transcode-ready`` and trigger the in-place waveform
      // refetch in app.js.
      _hideConvertBadge();
      if (_startingSeq === attempt) _startingSeq = -1;   // (it plays: the 'playing' event may not have come yet)
      _settleStart(attempt, true);
      emit('statechange', { playing: true });
      _syncStarting();

      // Check for SID partial cache (non-blocking, after playback starts)
      const fmt = (track.format || '').toUpperCase();
      if (fmt === 'SID' || fmt === 'PSID') {
        _checkSidPartial(track);
      } else if (!_endlessOn) {
        _watchRenderLength(track, attempt);   // a growing render of unknown length
      }
    } catch (err) {
      // Superseded (a newer start, or the badge's × cancelled this one): the
      // badge, poll and report now belong to whoever superseded it — touching
      // them here would clear the NEW track's "Rendering…" timer.
      if (attempt !== _playSeq) return;
      // audio.play() failed — track is unplayable, abandon both the
      // badge and the poll (no point waiting for a transcode whose
      // output we can't use).
      _stopTranscodePolling();
      _hideConvertBadge();
      if (err.name === 'AbortError') {
        // Interrupted, not superseded: the element was paused or emptied under
        // the start (a cleared queue, a Cast taking over).  Unless something
        // is already starting it again (a codec retry, a restart wait, the
        // render recovery), the start is over and nothing plays: the bar's
        // key stops saying "starting" ('startingchange' only — whoever paused
        // it reports its own state, as before).  (A station or the phone's
        // radio taking the element ended the start already.)
        if (audio.paused && !_stationMode && !_extAudio && _renderRecoverySeq !== attempt
            && _codecRetryState(attempt) !== 'running' && !_restartWaitFor(attempt)) {
          if (_startingSeq === attempt) _startingSeq = -1;
          _syncStarting();
          _settleStart(attempt, false);      // ("▶ Resume": nothing plays)
        }
        return;
      }

      // Stale-track guard: if the user clicked a NEW track after this
      // one's ``audio.play()`` was already in flight, ``trackId`` (the
      // module-level "current track" written above) now points at the
      // new one.  The old play() rejecting later would otherwise toast
      // about the abandoned old track — confusing the user, who sees
      // the new track buffering happily while a red banner blames a
      // different song.  Bail silently in that case; the new track has
      // its own play() and its own error path.
      if (track.id !== trackId) {
        console.warn(
          `audio.play() rejected for "${track.title || track.id}" but the user has moved on to "${trackId}" — suppressing toast`);
        return;
      }

      console.error('audio.play() failed:', err.name, err.message);
      const title = (track && (track.title || track.name)) || 'track';
      if (err.name === 'NotAllowedError') {
        Toast.error('Browser blocked autoplay — click play again.');
        if (_startingSeq === attempt) _startingSeq = -1;
        _settleStart(attempt, false);
        emit('statechange', { playing: false });
        _syncStarting();
        emit('error', { track, error: err });
        return;
      }
      // A rendered track whose first attempt failed while the server may still
      // be rendering it: wait for the render instead of reporting a failure.
      if (_renderRecoverySeq === attempt) return;
      if (_startRenderRecovery(track, attempt, (why, info) => _reportPlayFailure(track, title, err, attempt, why, info))) return;
      _reportPlayFailure(track, title, err, attempt);
    }
  }

  // [render-core:begin]
  // A format name as a failure toast shows it: in the server's own casing
  // ('FastTracker 2', 'MusiclineEditor', 'MP3') — only a short all-lowercase
  // token (an extension-style 'mp3') is upper-cased.
  function _fmtLabel(f) {
    const s = String(f || '').trim();
    return /^[a-z0-9]{2,5}$/.test(s) ? s.toUpperCase() : s;
  }
  // A "couldn't play" toast for ``track``, with the action health.js offers
  // (``setFailAction`` — "Mark broken" for a listener with edit rights) when
  // it offers one for that track.
  let _failAction = null;
  function _failToast(msg, track, gone = false) {
    let a = null;
    try { a = (_failAction && track && !gone) ? _failAction(track, msg) : null; } catch (_) { a = null; }
    if (a && a.label && typeof a.run === 'function') Toast.action(msg, a.label, () => a.run(track), 15000);
    else Toast.error(msg);
  }
  // ── A start that failed ────────────────────────────────────────────────
  // Once a start is reported as failed nothing plays: the list's now-playing
  // marker and the bar's "Playing Now" stand down for it (``nowPlayingId``,
  // ``startFailed``, read on the 'statechange' every failure report sends) —
  // until it is started again or plays after all (a transcode, a retry).
  let _failedStart = null;              // { id, seq }
  // ``settle`` false: play()'s rejection, whose report waits — a transcode
  // retry or a restart wait may still start the track — and settles the
  // start itself once it knows (_settleStartFailed, from its toast).
  function _noteStartFailed(track, seq, settle = true) {
    if (!track || track.id !== trackId || seq !== _playSeq) return;
    _failedStart = { id: track.id, seq };
    if (settle) _settleStartFailed(track, seq);
    _hideBufferingBadge();
    // The OS media controls (lock screen, Control Center) say "not playing"
    // too — WebKit keeps 'playing' from the play() that failed.
    _setSessionState('paused');
  }
  // The start under way is over without playing: the bar's Play key stops
  // saying "starting" and says the start failed (once; not for a track that
  // was already playing — its error toast says that).
  function _settleStartFailed(track, seq) {
    if (!track || track.id !== trackId || seq !== _playSeq) return;
    const was = _startingSeq === seq;
    _endStarting();
    if (was) emit('startfailed', { track });
  }
  function _clearStartFailed() {
    if (!_failedStart) return;
    _failedStart = null;
    _setSessionState('none');          // (the browser follows the element again)
  }
  function _setSessionState(state) {
    try {
      if (typeof navigator !== 'undefined' && navigator.mediaSession) navigator.mediaSession.playbackState = state;
    } catch (_) { /* not supported */ }
  }
  function _startFailedNow() { return !!_failedStart && _failedStart.id === trackId; }
  // A track the server says left the library (HTTP 410: a package of an
  // online collection with no tune in it): ``_onGone(id, reason)`` marks
  // every copy this page holds (set outside this region).
  let _onGone = null;
  // A track its renderer refused twice (render-status ``defect``
  // 'unplayable', or a 422 with ``X-SB-Defect: unplayable``):
  // ``_onUnplayable(id, fields)`` marks every copy this page holds.
  let _onUnplayable = null;
  const _UNPLAYABLE_FIELDS = ['defect', 'defect_detail', 'defect_renderer', 'defect_at'];
  function _unplayableFields(info) {
    const f = {};
    for (const k of _UNPLAYABLE_FIELDS) if (info && info[k] !== undefined) f[k] = info[k];
    f.defect = 'unplayable';
    return f;
  }

  // ── The server restarting ──────────────────────────────────────────────
  // While the server restarts it answers every request with 503 and a
  // Retry-After header, then is gone for a moment.  A start (or a reload of
  // the playing track) that fails then is no codec or file trouble: no
  // force_transcode retry, no failure toast, no skip — the player says the
  // server is restarting, waits until it answers again, and plays the same
  // track again from where it was.
  // The new process isn't listening yet for a moment after the refusals end:
  // a failure to reach the server within ``_RESTART_RECENT_MS`` of a restart
  // signal (a 503 + Retry-After, or the library socket's "server_restarting"
  // event — ``noteServerRestart``) is waited out the same way.  One wait per
  // start: a failure after it is reported as usual.
  let _restartWait = null;            // { seq, id } while waiting out a restart
  let _restartRetried = -1;           // the start (_playSeq) a wait already played again
  let _restartSeenAt = 0;             // when the server last said it restarts
  const _RESTART_MAX_WAIT_MS = 120000;
  const _RESTART_POLL_MS = 1000;
  const _RESTART_RECENT_MS = 60000;
  function _restartWaitFor(seq) { return !!_restartWait && _restartWait.seq === seq; }
  // Playback stopped during the wait (the sleep timer's pauseNow): the source
  // is loaded again once the server is back, but not played — Play plays it.
  // Play during the wait (the element's 'play') lifts that.
  function _holdRestartWait(on) { if (_restartWait) _restartWait.held = !!on; }
  function noteServerRestart() { _restartSeenAt = Date.now(); }
  function _restartRecent() { return _restartSeenAt > 0 && Date.now() - _restartSeenAt < _RESTART_RECENT_MS; }
  // The seconds the server asked to wait when ``res`` is its restarting
  // answer (503 + Retry-After), else 0.
  function _restartRetryAfter(res) {
    if (!res || res.status !== 503 || !res.headers || typeof res.headers.get !== 'function') return 0;
    const v = parseInt(res.headers.get('Retry-After') || '', 10);
    if (!(Number.isFinite(v) && v > 0)) return 0;
    noteServerRestart();
    return Math.min(v, 30);
  }
  // A 1-byte probe of ``url``: the server's Retry-After when it is
  // restarting (or unreachable right after it said it restarts), else 0.
  async function _probeRestarting(url, out = null) {
    // ``out.status``: the HTTP status the probe got (0: none answered) — per
    // probe, so two starts' probes never read each other's.
    let ctrl = null;
    if (out) out.status = 0;
    try { ctrl = new AbortController(); } catch (_) { ctrl = null; }
    try {
      const res = await fetch(url, {
        method: 'GET', headers: { 'Range': 'bytes=0-0' }, credentials: 'same-origin',
        cache: 'no-store', signal: ctrl ? ctrl.signal : undefined,
      });
      if (out) out.status = (res && res.status) || 0;
      const secs = _restartRetryAfter(res);
      try { if (ctrl) ctrl.abort(); } catch (_) {}
      return secs;
    } catch (_) {
      return _restartRecent() ? 1 : 0;
    }
  }
  // Wait out the restart for start ``seq`` of ``track`` (``src``: the URL
  // that failed, ``at``: the position to go back to), then load ``src`` again.
  // True when the wait is (already) under way; false when the start is stale
  // or was already played again once.
  function _waitServerRestart(track, seq, src, at, secs) {
    if (_restartWaitFor(seq)) return true;
    if (!track || seq !== _playSeq || track.id !== trackId || !src || _restartRetried === seq) return false;
    _restartWait = { seq, id: track.id };
    _stopTranscodePolling();
    _hideConvertBadge();
    if (typeof Toast.warn === 'function') {
      Toast.warn('The server is restarting — playback resumes in a moment.');
    }
    emit('statechange', { playing: false });
    const until = Date.now() + _RESTART_MAX_WAIT_MS;
    const ours = () => _restartWaitFor(seq) && seq === _playSeq && trackId === track.id;
    const again = async () => {
      if (!ours()) { if (_restartWaitFor(seq)) _restartWait = null; return; }
      let up = false;
      try {
        const r = await fetch('/api/health', { cache: 'no-store', credentials: 'same-origin' });
        up = !!(r && r.ok);
      } catch (_) { up = false; }
      if (!ours()) { if (_restartWaitFor(seq)) _restartWait = null; return; }
      if (!up) {
        if (Date.now() > until) {
          _restartWait = null;
          if (_startingSeq === seq) _endStarting();      // (nothing plays: the start is over)
          const title = track.title || track.name || 'track';
          Toast.error(`The server didn’t come back — couldn’t play “${title}”.`);
          return;
        }
        setTimeout(again, _RESTART_POLL_MS);
        return;
      }
      const held = !!_restartWait.held;
      _restartWait = null;
      _restartRetried = seq;
      audio.src = _freshUrl(src);
      if (at > 0.5) {
        const seekBack = () => {
          if (seq === _playSeq) { try { audio.currentTime = at; } catch (_) {} }
        };
        audio.addEventListener('loadedmetadata', seekBack, { once: true });
      }
      audio.load();
      if (held) { emit('statechange', { playing: false }); return; }    // (stopped meanwhile: stays stopped)
      // Playing again: say so (transport button, now-playing bars, the phone's
      // mini player), as the render recovery does once its play() resolves.
      audio.play().then(() => {
        if (seq === _playSeq && trackId === track.id) emit('statechange', { playing: true });
      }, (e) => {
        if (seq === _playSeq && e && e.name === 'NotAllowedError') {
          if (_startingSeq === seq) _endStarting();
          Toast.error('Browser blocked autoplay — click play again.');
        }
      });
    };
    setTimeout(again, Math.max(1, secs) * 1000);
    return true;
  }

  // The play() rejection report: one diagnostic toast per attempt.
  // ``serverReason``: why the server's render failed (render-status
  // ``state: 'failed'``) — said as is, with no probe.
  // The browser can't play a track's own file (a codec it lacks — an IMA-ADPCM
  // WAV): the <audio> 'error' handler asks for the server's transcode of it
  // instead (force_transcode).  While that runs, a failure report of the same
  // start waits for it and speaks only if the transcode fails too.
  let _codecRetry = null;          // { seq, state: 'running' | 'played' | 'failed', waiters }
  function _codecRetryBegin(seq) { _codecRetry = { seq, state: 'running', waiters: [] }; }
  function _codecRetryEnd(seq, played) {
    const c = _codecRetry;
    if (!c || c.seq !== seq || c.state !== 'running') return;
    c.state = played ? 'played' : 'failed';
    const w = c.waiters;
    c.waiters = [];
    w.forEach((fn) => { try { fn(played); } catch (_) { /* listener isolation */ } });
  }
  function _codecRetryState(seq) { return _codecRetry && _codecRetry.seq === seq ? _codecRetry.state : null; }

  function _reportPlayFailure(track, title, err, attempt, serverReason = '', serverInfo = null) {
    _noteStartFailed(track, attempt, false);
    // Diagnostic toast: one toast only.  Race a 1-byte probe of the stream
    // against a 400 ms timeout.  Whoever resolves first writes the toast —
    // the other arm is suppressed.  This way the user sees a meaningful
    // "Source unavailable" / "Track or file missing on disk" message when
    // the probe lands quickly, but never has to wait long for a less
    // specific fallback if the server itself is unreachable.
    const fmt = _fmtLabel(track && track.format);
    const fmtHint = fmt ? ` · ${fmt}` : '';
    // ``err`` is a DOMException from play() or, from the <audio> 'error' event, a
    // MediaError (no ``name``, only a ``code``).
    const errName = { NotSupportedError: 'unsupported or missing file', AbortError: 'interrupted',
                      NotAllowedError: 'the browser blocked playback' }[err && err.name]
      || { 2: 'network error', 3: 'unreadable file', 4: 'unsupported or missing file' }[err && err.code]
      || 'playback error';
    const genericReason = `Couldn\u2019t play \u201c${title}\u201d${fmtHint} (${errName}).`;
    let toastShown = false;
    const showOnce = (msg, waited = false, gone = false) => {
      if (toastShown || _restartWaitFor(attempt)) return;
      // The transcode of a file the browser can't decode is being tried: say
      // nothing unless it fails too (and nothing once it plays).  The element's
      // 'error' — which starts it — can come a moment after play() rejected.
      const codec = _codecRetryState(attempt);
      if (codec === 'played') return;
      if (codec === 'running') {
        _codecRetry.waiters.push((played) => { if (!played) showOnce(msg, true); });
        return;
      }
      if (codec === null && !waited) { setTimeout(() => showOnce(msg, true, gone), 250); return; }
      toastShown = true;
      // Guard once more: between the play() failure and the probe
      // resolving the user may have moved on.  Don't backseat-toast.
      if (track.id !== trackId) return;
      _settleStartFailed(track, attempt);        // (nothing starts it again: the start failed)
      // One toast per ATTEMPT, not per track: a retry of the same row that fails
      // again must say so again.
      if (_failToastFor === track.id && _failToastSeq === attempt) return;   // the <audio> 'error' handler already reported it
      _failToastFor = track.id; _failToastSeq = attempt;                     // …and it stays quiet if we got here first
      _failToast(msg + _nextHint(), track, gone);
    };
    const why = typeof serverReason === 'string' ? serverReason.trim().slice(0, 200) : '';
    if (why && serverInfo && serverInfo.defect === 'unplayable') {
      // Its renderer refused it twice: the server's sentence names the track
      // and why — said once, with no "Mark broken" offer — and every copy
      // this page holds takes the mark (the queue passes it by from now on).
      try { if (_onUnplayable) _onUnplayable(track.id, _unplayableFields(serverInfo)); } catch (_) { /* listener isolation */ }
      showOnce(why, false, true);
      emit('statechange', { playing: false });
      emit('error', { track, error: err });
      return;
    }
    if (why) {
      // The render itself failed and the server said why: no probe (it would
      // only run the failing render again).
      showOnce(`Couldn\u2019t play \u201c${title}\u201d${fmtHint}: ${why.replace(/[.\s]+$/, '')}.`);
      emit('statechange', { playing: false });
      emit('error', { track, error: err });
      return;
    }

    // Arm the probe.  A 1-byte Range GET, not HEAD: the stream route has a
    // HEAD handler, but it never renders, transcodes or fetches a remote
    // source, so it cannot surface a render or source failure — a Range
    // request for bytes 0-0 goes through the real GET path (404 / 502 /
    // 200), and its body is at most one byte, so we cancel almost at once.
    // We pass an AbortController so the server doesn't keep transcoding
    // once we've seen the status code.
    try {
      const url = _streamUrlFor(track.id);
      const ctrl = new AbortController();
      fetch(url, {
        method: 'GET',
        headers: { 'Range': 'bytes=0-0' },
        signal: ctrl.signal,
        credentials: 'same-origin',
      }).then(async res => {
        const restartSecs = _restartRetryAfter(res);
        if (restartSecs > 0) {
          // The server is restarting: wait it out, then play this track again.
          try { ctrl.abort(); } catch (_) {}
          if (_waitServerRestart(track, attempt, url, 0, restartSecs)) return;
        }
        if (res.ok || res.status === 206) {
          // 200 or 206 Partial Content → the source is fine; play failed for
          // browser-side reasons (codec, corrupt frame).  Abort the (large)
          // audio body; we only needed the status.  Safari throws on .body
          // access for some opaque responses — guard.
          try { ctrl.abort(); } catch (_) {}
          showOnce(genericReason);
          return;
        }
        const code = res.status;
        // Error responses carry a SMALL JSON body with a human-readable
        // ``detail`` (e.g. "This file is empty or corrupt") — read it and
        // prefer it over the bare status code so the listener understands WHY.
        let detail = '';
        try {
          const body = await res.json();
          if (body && typeof body.detail === 'string') detail = body.detail.trim().slice(0, 200);
        } catch (_) {}
        try { ctrl.abort(); } catch (_) {}
        if (code === 410 && detail) {
          // Gone from the library (a package with no tune in it): the
          // server's sentence says what it holds — no "Mark broken" offer.
          try { if (_onGone) _onGone(track.id, detail); } catch (_) { /* listener isolation */ }
          showOnce(detail, false, true);
          return;
        }
        let defectHdr = '';
        try { defectHdr = (res.headers && typeof res.headers.get === 'function' && res.headers.get('X-SB-Defect')) || ''; } catch (_) { defectHdr = ''; }
        if (code === 422 && detail && defectHdr === 'unplayable') {
          // Its renderer refused it twice: as the render-status answer above
          // (its reason, renderer and date arrive with the server's
          // track_updated — none of an earlier defect's stays meanwhile).
          try {
            if (_onUnplayable) {
              _onUnplayable(track.id, { defect: 'unplayable', defect_detail: null,
                                        defect_renderer: null, defect_at: null });
            }
          } catch (_) { /* listener isolation */ }
          showOnce(detail, false, true);
          return;
        }
        const httpReason = detail ||
          (code === 502 ? `Source unavailable (share unreachable or ffmpeg failed)` :
           code === 503 ? `Server busy — try again in a moment` :
           code === 504 ? `Source timed out — share may be unreachable` :
           code === 404 ? `Track or file missing on disk (rescan to refresh)` :
           code === 403 ? `Sign in required to play this track` :
           code === 401 ? `Sign in required` :
                          `Server returned HTTP ${code}`);
        showOnce(`Couldn\u2019t play \u201c${title}\u201d${fmtHint}: ${String(httpReason).replace(/[.\s]+$/, '')}.`);
      }).catch((err) => {
        if (err && err.name === 'AbortError') return;
        // Unreachable right after the server said it restarts: its new
        // process isn't listening yet — wait for it.
        if (_restartRecent() && _waitServerRestart(track, attempt, url, 0, 1)) return;
        showOnce(`Couldn\u2019t reach the server for \u201c${title}\u201d${fmtHint} \u2014 check your connection.`);
      });
    } catch (_) {
      showOnce(genericReason);
    }
    // Fallback: if the probe doesn't resolve quickly, show the generic
    // toast so the user isn't left wondering (later while a restart is under
    // way: the probe may wait on a server that is just coming back).
    setTimeout(() => showOnce(genericReason), _restartRecent() ? 5000 : 400);

    emit('statechange', { playing: false });
    emit('error', { track, error: err });
  }

  // ``?subsong=N`` for an entry that pins a tune (N = 0 too), '' otherwise:
  // without it the server plays the file's default tune, which is not always
  // tune 1 (a multi-tune Amiga module or console rip starts at its first tune
  // that isn't empty).
  function _subQs(t) {
    return (t && Number.isInteger(t.subsong)) ? `?subsong=${t.subsong}` : '';
  }
  // render-status of track ``id`` — for the tune that is playing when ``id`` is
  // the current track (the waits below only carry the id).
  function _renderStatusUrl(id) {
    return `/api/stream/${encodeURIComponent(id)}/render-status${_subQs(_track && _track.id === id ? _track : null)}`;
  }
  // ``url`` with a throwaway ``r=`` parameter (the server ignores it), for a
  // reload after a failed or growing response: it must fetch anew.  Chromium
  // re-requests on load() anyway (measured); the distinct URL keeps any media
  // cache from answering with the old response.
  function _freshUrl(url) {
    return `${url}${url.includes('?') ? '&' : '?'}r=${Date.now().toString(36)}`;
  }
  // One id per page load (a module constant — never sessionStorage, which a
  // duplicated tab copies), sent as ``pw=`` with every prewarm and retain
  // request — a retain from this page drops only this page's queued
  // prewarms — and as ``pg=`` with every stream request: the server counts
  // each page as its own listener, so a play in one tab doesn't count as
  // another tab moving on (its paused render keeps its slot through the
  // server's grace period, like another device's); ``pagehide`` tells the
  // server when this page goes.  (crypto.randomUUID exists only in secure
  // contexts — plain-http LAN installs get the Math.random id.)
  const PREWARM_PAGE_ID = (() => {
    try {
      if (globalThis.crypto && typeof crypto.randomUUID === 'function') {
        return crypto.randomUUID().replace(/-/g, '');
      }
    } catch (_) { /* fall through */ }
    return (Math.random().toString(36).slice(2) + Date.now().toString(36)).slice(0, 32);
  })();
  // The look-ahead prewarm request for queue entry ``t``.  ``next``: it plays
  // right after the current track, so it jumps the server's background queue.
  // A pinned tune is warmed, not the file's default one.
  function _prewarmUrl(t, next) {
    const params = new URLSearchParams();
    params.set('priority', next ? 'next' : 'ahead');
    if (Number.isInteger(t.subsong)) params.set('subsong', String(t.subsong));
    if (t.path) params.set('path', t.path);
    for (const [k, v] of Object.entries(_qualityParams(t) || {})) params.set(k, v);
    params.set('pw', PREWARM_PAGE_ID);
    // "Use loudness tags" off: the next track is measured even when tagged.
    if (next && _hasRg(t) && !_levelTags() && _getRgMode() !== 'off') params.set('level', 'measured');
    return `/api/stream/${t.id}/prewarm?${params}`;
  }

  // ── Rendered tracks: wait for the render instead of failing ─────────────
  // The first play of a cold SID / Amiga / tracker track can fail while the
  // server is still rendering it (a proxy timeout, the render finishing just
  // after the browser gave up).  Once per attempt: keep "Rendering…" up, ask
  // the server whether it is still working, and play again once it is done —
  // from where playback was (a network blip mid-tune resumes there, not at
  // 0:00) or from a seek the listener asked for meanwhile.  Only when it has
  // nothing (the render failed) is the failure reported — through ``giveUp``,
  // the path that would have reported it anyway, with the server's reason
  // when it names one (``state: 'failed'``, ``error``).
  let _renderRecoverySeq = -1;     // attempt whose recovery is running
  let _renderRecoveryUsed = -1;    // attempt that already had its one recovery
  const RENDER_RECOVERY_MAX_MS = 180000;
  const RENDER_RECOVERY_POLL_MS = 1500;
  function _startRenderRecovery(t, seq, giveUp) {
    if (!t || !_isRenderedTrack(t) || _renderRecoveryUsed === seq || _stationMode || _extAudio) return false;
    _renderRecoveryUsed = seq;
    _renderRecoverySeq = seq;
    const id = t.id;
    // Read now: the failed source is still on the element (0 on a first play).
    const wasAt = audio.currentTime || 0;
    const current = () => trackId === id && _playSeq === seq;
    _renderTextOnlyConvertBadge('Rendering…');
    _showConvertBadge();
    (async () => {
      let state = 'idle', last = null;
      const until = Date.now() + RENDER_RECOVERY_MAX_MS;
      while (Date.now() < until) {
        try {
          const r = await fetch(`/api/stream/${encodeURIComponent(id)}/render-status${_subQs(t)}`,
                                { cache: 'no-store', credentials: 'same-origin' });
          if (r.ok) { last = (await r.json()) || {}; state = last.state || 'idle'; }
        } catch (_) { state = 'unknown'; }
        if (!current()) return;
        if (state !== 'rendering' && state !== 'queued' && state !== 'unknown') break;
        await new Promise((res) => setTimeout(res, RENDER_RECOVERY_POLL_MS));
        if (!current()) return;
      }
      if (!current()) return;
      _renderRecoverySeq = -1;      // a failure from here on is reported normally
      if (state !== 'complete' && state !== 'ready_for_playback') {
        _hideConvertBadge();
        // A failed render names its reason: report that as is.  Anything else
        // (nothing cached, a server without failure reasons) keeps the probe.
        const why = state === 'failed' && last && typeof last.error === 'string' ? last.error : '';
        giveUp(why, state === 'failed' ? last : null);
        return;
      }
      const at = _pendingSeekSec != null ? _pendingSeekSec : wasAt;
      audio.src = _freshUrl(_streamUrlFor(id));
      audio.load();
      // Land on ``at`` before the first frame is heard: metadata arrives before
      // play() can start, so this one-shot seeks first; the check after play()
      // covers an engine that dropped it.
      const target = () => Math.min(at, (isFinite(audio.duration) && audio.duration > 0) ? audio.duration - 0.1 : at);
      const seekOnMeta = () => { if (current()) { try { audio.currentTime = target(); } catch (_) {} } };
      if (at > 0.5) audio.addEventListener('loadedmetadata', seekOnMeta, { once: true });
      try {
        await audio.play();
        if (!current()) return;
        if (at > 0.5 && Math.abs((audio.currentTime || 0) - target()) > 2) {
          try { audio.currentTime = target(); } catch (_) {}
        }
        _hideConvertBadge();
        emit('statechange', { playing: true });
        _watchRenderLength(t, seq);
      } catch (e) {
        audio.removeEventListener('loadedmetadata', seekOnMeta);
        if (!current()) return;
        _hideConvertBadge();
        if (e && e.name === 'NotAllowedError') {
          if (_startingSeq === seq) _startingSeq = -1;
          Toast.error('Browser blocked autoplay — click play again.');
          emit('statechange', { playing: false });
          _syncStarting();
        }
        // Anything else: the <audio> 'error' event reports it (recovery used).
      }
    })();
    return true;
  }

  // ── The × on the "Rendering…" / "Converting…" badge ───────────────────────
  // Stops starting this track, on the client: the server finishes its render
  // into the cache (a later play is then instant).  Bumping the attempt ends the
  // render-recovery poll, a pending buffer wait and any auto-skip; dropping the
  // source ends the stream request and keeps a late error on it quiet.  Play
  // starts the same track again (playPause).
  let _cancelledStart = false;
  function _cancelPendingStart() {
    const seq = ++_playSeq;
    _renderRecoverySeq = -1;
    _renderRecoveryUsed = seq;
    _cancelledStart = true;
    _resetSidPartial();
    _stopTranscodePolling();
    _hideConvertBadge();
    _hideBufferingBadge();
    try { audio.pause(); audio.removeAttribute('src'); audio.load(); } catch (_) {}
    _startingSeq = -1;
    emit('statechange', { playing: false });
    _syncStarting();
  }

  // The queue was cleared, or the entry being played left it with nothing
  // after it (queue-core: setQueue([]), removeFromQueue): a start of it still
  // awaiting (the AudioContext resume, the endless check, the buffer wait up
  // to 8 s) or waiting to try again (a render recovery, a codec retry, a
  // restart wait) is over — each of them sees a newer start and stops, so
  // the removed track never starts; the bar stops saying "Starting…" now.
  // The caller takes the source away (removeAttribute) and reports the stop
  // ('statechange'); load() here ends the stream request, so no late error
  // of it starts a retry.  Play does not start that track again (no
  // _cancelledStart).
  function _abandonStart() {
    try { audio.load(); } catch (_) {}
    ++_playSeq; ++_playSeqVoid;    // (no start: the queue offer stays good)
    _renderRecoverySeq = -1;
    _cancelledStart = false;
    _stopTranscodePolling();
    _hideConvertBadge();
    _hideBufferingBadge();
    _startingSeq = -1;
    _syncStarting();
  }

  // ── A render of unknown length, played while it grows ────────────────────
  // A cold Amiga tune whose length nobody knows yet is streamed while it
  // renders, under a provisional "read to the end" WAV header — the element's
  // duration (hours, or none) means nothing until the render is complete.
  // While the render is still running and the server reports the stream as
  // provisional (``provisional: true``), or the element shows such a length,
  // the length reads as unknown (so seeking is off); once the render is
  // complete the player takes the exact length and moves the element onto the
  // finished file at the same position, so length and seeking are exact.  A
  // track that turns out not to need this costs one render-status request.
  // Runs whatever length the row carries: the server serves a render of
  // unknown length for any tune but the default one (the row's length is the
  // default tune's) and for long tunes, and only its answer says which it is.
  // A growing render served under a KNOWN length is watched to the end too:
  // that length came from the library row, and a stale one would pad the tune
  // with silence or cut it short — once complete, a length more than
  // RENDER_LENGTH_SLACK_SEC off the render's exact one moves the element onto
  // the finished file (a listener already past the tune's real end lands just
  // before it, so the track ends and advances as it naturally would).
  const RENDER_LENGTH_POLL_MS = 2000;
  const RENDER_LENGTH_SLACK_SEC = 1.5;
  const RENDER_LENGTH_BUDGET_MS = 5 * 60 * 1000;
  const RENDER_PEAK_QUICK_MS = 3000;
  function _watchRenderLength(t, seq) {
    if (!t || !_isRenderedTrack(t)) return;
    const fmt = String(t.format || '').toUpperCase();
    if (fmt === 'SID' || fmt === 'PSID') return;       // SID has its own partial → full path
    const id = t.id;
    const current = () => trackId === id && _playSeq === seq && !_stationMode && !_extAudio;
    _lengthWatchSeq = seq;
    (async () => {
     try {
      const until = Date.now() + RENDER_LENGTH_BUDGET_MS;
      while (current() && Date.now() < until) {
        let j = null;
        try {
          const r = await fetch(`/api/stream/${encodeURIComponent(id)}/render-status${_subQs(t)}`,
                                { cache: 'no-store', credentials: 'same-origin' });
          if (r.ok) j = await r.json();
        } catch (_) { /* transient — ask again */ }
        if (!current()) return;
        if (j) _takeLoudness(t, j, seq);
        // A provisional header's length is far off: hours, or none at all.
        const d = audio.duration;
        const exact = (j && Number(j.duration_seconds)) || 0;
        const bogus = !isFinite(d) || d <= 0 || (exact > 0 ? d > exact + 30 : d > PROVISIONAL_LENGTH_SEC);
        if (j && j.state === 'complete') {
          if (Number(j.peak) > 0) _noteRenderPeak(t, Number(j.peak));
          if (exact > 0) {
            _metaDuration = exact;
            // A tune other than the file's default one carries no stored
            // length: its queue entry takes the exact one (the library row
            // keeps the default tune's).
            if (Number.isInteger(t.subsong)) t.duration = exact;
          }
          const wasProvisional = _provisional;
          _provisional = false;
          // The header's length (a stored one) is not the render's: padded or cut.
          const off = exact > 0 && isFinite(d) && d > 0 && Math.abs(d - exact) > RENDER_LENGTH_SLACK_SEC;
          // A seek asked for while the length was unknown goes where it was
          // asked: that share of the exact length.
          const pend = _pendingSeekPct;
          const at = (pend !== null && exact > 0) ? (pend / 100) * exact : (audio.currentTime || 0);
          if (wasProvisional || bogus || off) {
            await _switchToCachedRender(exact > 0 ? Math.min(at, Math.max(0, exact - 0.05)) : at,
                                        { fresh: true });
            if (!current()) return;
          } else if (pend !== null && exact > 0) {
            try { audio.currentTime = Math.min(at, Math.max(0, exact - 0.05)); } catch (_) {}
          }
          // (no exact length: a share of the element's, now that it is trusted)
          if (pend !== null && !(exact > 0)) _applyPendingSeek();
          else _dropPendingSeek();
          return;
        }
        if (j) {
          const growing = j.state === 'ready_for_playback' || j.state === 'rendering';
          // Not a render in progress (nothing running, queued, failed, not a
          // uade render): nothing to watch.
          if (!growing) { _provisional = false; _applyPendingSeek(); return; }
          // Still growing: keep asking until it completes.  The length reads
          // as unknown only when the header's is provisional; a known one
          // keeps seeking on.
          _provisional = j.provisional === true || bogus;
        }
        // Quick at first: a tracker render completes in well under a second,
        // and its peak (above) is wanted before much of it has played.
        const quick = Date.now() < until - RENDER_LENGTH_BUDGET_MS + RENDER_PEAK_QUICK_MS;
        await new Promise((res) => setTimeout(res, quick ? 250 : RENDER_LENGTH_POLL_MS));
      }
      if (current()) { _provisional = false; _applyPendingSeek(); }   // budget spent — trust the element again
     } finally {
      if (_lengthWatchSeq === seq) _lengthWatchSeq = -1;
     }
    })();
  }
  // The kept seek (_pendingSeekPct) is done with: the bar shows the playback
  // position again.
  function _dropPendingSeek() {
    if (_pendingSeekPct === null) return;
    _pendingSeekPct = null;
    emit('seekpending', { pct: null });
  }
  // A seek while a growing render's length is unknown (``seek`` finds no
  // length): the place is kept — the bar shows it ('seekpending') — and the
  // player goes there once the render is complete (above).
  // (Also before the watch's first answer: the element then reports no length
  // at all — the watch, running for this start, applies or drops it.)
  function _keepSeekForRender(pct) {
    const p = Number(pct);
    const d = audio.duration;
    const watched = _lengthWatchSeq >= 0 && _lengthWatchSeq === _playSeq && !isFinite(d);
    if (!trackId || !isFinite(p) || !(_provisional || _provisionalLength(d) || watched)) return false;
    _pendingSeekPct = Math.max(0, Math.min(100, p));
    emit('seekpending', { pct: _pendingSeekPct });
    return true;
  }
  // …or is applied now, to the length the element reports (once it is trusted).
  function _applyPendingSeek() {
    const p = _pendingSeekPct;
    _dropPendingSeek();
    if (p === null) return;
    const len = _duration();
    if (len > 0) { try { audio.currentTime = Math.min((p / 100) * len, Math.max(0, len - 0.05)); } catch (_) {} }
  }

  // Move the element onto the complete cached render of the CURRENT track and
  // carry on from ``resumeAt`` (SID partial → full version; a growing render →
  // the finished file).  A no-op once the listener has moved on (another track,
  // a cancel, a station or radio takeover) — checked again after the bounded
  // wait for ``canplay``.  An error on the new source is the <audio> 'error'
  // handler's to report.  ``play``: resume playback afterwards (default: if it
  // was playing — the end-of-partial hand-off passes true, the element has just
  // ended).  ``fresh``: the same URL just served a growing file (_freshUrl).
  async function _switchToCachedRender(resumeAt, { fresh = false, play = null } = {}) {
    if (!trackId || _extAudio || _stationMode) return;
    const id = trackId, seq = _playSeq;
    const still = () => trackId === id && _playSeq === seq && !_extAudio && !_stationMode;
    _seekOffset = 0;
    const wasPlaying = play !== null ? !!play : !audio.paused;
    audio.pause();
    const url = _streamUrlFor(id);
    audio.src = fresh ? _freshUrl(url) : url;
    // The element is preload="none": without load() it fetches nothing until
    // play(), and ``canplay`` never comes (measured in Chromium: readyState 0,
    // no request).
    audio.load();
    const outcome = await new Promise((res) => {
      let timer = null;
      const done = (v) => {
        clearTimeout(timer);
        audio.removeEventListener('canplay', onReady);
        audio.removeEventListener('error', onError);
        res(v);
      };
      const onReady = () => done('ready'), onError = () => done('error');
      audio.addEventListener('canplay', onReady);
      audio.addEventListener('error', onError);
      timer = setTimeout(() => done('timeout'), 20000);
    });
    if (!still() || outcome === 'error') return;
    if (resumeAt > 0) { try { audio.currentTime = resumeAt; } catch (_) {} }
    if (wasPlaying) {
      audio.play().catch(err => {
        // Hand-off failure: log + surface, otherwise the user sees the
        // badge disappear and the player just sits paused.
        if (err && err.name === 'AbortError') return;
        console.warn('Switch to the cached render failed:', err);
        if (still()) Toast.error("Couldn't continue into the full version — press Play to retry.");
      });
    }
    _hideConvertBadge();
  }
  // [render-core:end]

  // ── Seeking ────────────────────────────────────────────────────────────────
  function seek(pct) {
    if (_stationMode) return;    // live stream — nothing to seek into
    const dur = _duration();
    if (!dur) {
      _keepSeekForRender(pct);   // a growing render of unknown length: kept for its end
      return;
    }
    _dropPendingSeek();
    _cancelCrossfade();          // (a seek during a fade: the listener chose the place)
    const targetSec = (pct / 100) * dur;

    // ── SID partial: seeking past the cached boundary ───────────────────
    if (_sidPartial && targetSec > _sidCachedSec) {
      if (_sidFullReady) {
        // Full version is ready — switch and seek
        _switchToFullSid(targetSec);
        return;
      }
      // Full version still rendering — flash badge and wait, bounded by
      // a 5-minute budget so a stuck render doesn't spin the badge forever.
      // Capture the trackId locally so a track change mid-wait can't
      // slam the *old* SID over the new track when the loop finally
      // resolves (regression PERF-A / UX-C #1 caught).
      _showConvertBadge();
      (async () => {
        const startedAt = Date.now();
        const BUDGET_MS = 5 * 60 * 1000;
        const seekingTrackId = trackId;
        const seekingSeq = _playSeq;       // a cancel from the badge × bumps it
        while (!_sidFullReady) {
          if (_playSeq !== seekingSeq) return;
          if (Date.now() - startedAt > BUDGET_MS) {
            _hideConvertBadge();
            if (trackId === seekingTrackId) {
              _renderersToast('Full SID version exceeded the 5 min render budget — check Settings › Renderers, or play the cached partial.');
            }
            return;
          }
          if (trackId !== seekingTrackId) {
            // User switched tracks while we were waiting — abandon.
            _hideConvertBadge();
            return;
          }
          await new Promise(r => setTimeout(r, 1500));
          try {
            const res = await fetch(_renderStatusUrl(trackId));
            const j   = await res.json();
            if (j.ready) _sidFullReady = true;
          } catch (_) {}
        }
        if (trackId !== seekingTrackId || _playSeq !== seekingSeq) {
          _hideConvertBadge();
          return;
        }
        _hideConvertBadge();
        _switchToFullSid(targetSec);
      })();
      return;
    }

    _seekOffset = 0;
    // A streaming-quality stream still being converted comes from a live
    // encode the browser can't jump around in (WebKit stalls on a far seek):
    // a place not buffered yet waits for the converted file, which then plays
    // from there with Range (_seekWhenConverted).
    if (_cappedLive() && !_isBuffered(targetSec)) {
      _seekWhenConverted(targetSec);
      return;
    }
    // ``audio.readyState`` < HAVE_METADATA means the browser doesn't know
    // the duration yet — setting ``audio.currentTime`` is silently clamped
    // to 0 and the user lands at the start.  This is the DSD-first-play
    // case: server is still rendering, ``audio.src`` is set but no bytes
    // have arrived.  Defer the seek to the ``loadedmetadata`` listener
    // installed in playTrack so the user's click is honoured the moment
    // playback can actually start.
    if (audio.readyState < HTMLMediaElement.HAVE_METADATA) {
      _pendingSeekSec = targetSec;
      // Show the convert badge immediately so the user has feedback that
      // their seek was registered and the wait is purposeful.  The
      // existing 3 s timer covers cache-hit cases (badge stays hidden
      // because audio loads fast); a render-in-progress case needs the
      // badge now since the user just took an action that depends on it.
      _showConvertBadge();
      return;
    }
    // Cached file path served with HTTP Range — native ``audio.currentTime``
    // triggers a server-side byte-range GET.  No URL reload needed.
    audio.currentTime = targetSec;
  }

  // ── Seeking in a streaming-quality stream not converted yet ─────────────
  // The current track plays capped (``_qualityParams``) from a live encode:
  // the element knows no length (the converted file isn't cached yet).
  function _cappedLive() {
    return !!(_track && trackId === _track.id && _curCap)
      && !(isFinite(audio.duration) && audio.duration > 0);
  }
  function _isBuffered(sec) {
    const b = audio.buffered;
    for (let i = 0; i < b.length; i++) if (b.start(i) <= sec && sec < b.end(i) - 0.5) return true;
    return false;
  }
  // Ask the server for the converted file (one byte of it: 206 once it is
  // cached — a live answer, 200, is dropped at once and asked again a second
  // later; no ``pg``: it is no play start), then play it from ``targetSec``.
  // A newer seek, another track or the badge's × ends the wait.
  const CONVERT_SEEK_WAIT_MS = 120000;
  let _convertSeekRun = 0;
  let _convertSeekWaiting = false;      // the badge's × then cancels only the seek
  function _cancelConvertSeek() {
    _convertSeekRun++;
    _convertSeekWaiting = false;
    _hideConvertBadge();
  }
  async function _seekWhenConverted(targetSec) {
    const run = ++_convertSeekRun;
    const seq = _playSeq, id = trackId, t = _track;
    const stale = () => run !== _convertSeekRun || seq !== _playSeq || trackId !== id;
    const qs = new URLSearchParams(_curCap || {});
    if (Number.isInteger(t.subsong)) qs.set('subsong', String(t.subsong));
    if (t.path) qs.set('path', t.path);
    const probe = `/api/stream/${encodeURIComponent(id)}?${qs}`;
    _convertSeekWaiting = true;
    _showConvertBadge();
    const until = Date.now() + CONVERT_SEEK_WAIT_MS;
    for (;;) {
      const ac = new AbortController();
      let ready = false;
      try {
        const r = await fetch(probe, { headers: { Range: 'bytes=0-0' }, cache: 'no-store',
                                       credentials: 'same-origin', signal: ac.signal });
        ready = r.status === 206;
      } catch (_) { /* offline / aborted: asked again */ }
      ac.abort();
      if (stale()) return;
      if (ready) break;
      if (Date.now() > until) {
        _convertSeekWaiting = false;
        _hideConvertBadge();
        Toast.error('This track is still being converted — try the seek again in a moment.');
        return;
      }
      await new Promise((res) => setTimeout(res, 1000));
      if (stale()) return;
    }
    _convertSeekWaiting = false;
    // (paused meanwhile: it stays paused — at the new place)
    const wasPlaying = !audio.paused;
    // (a one-shot seek on the file's metadata — the new source's 'loadstart'
    // drops ``_pendingSeekSec``, as in the render recovery)
    const at = () => Math.min(targetSec, (isFinite(audio.duration) && audio.duration > 0)
      ? audio.duration - 0.1 : targetSec);
    const seekOnMeta = () => { if (!stale()) { try { audio.currentTime = at(); } catch (_) {} } };
    audio.addEventListener('loadedmetadata', seekOnMeta, { once: true });
    audio.src = _freshUrl(_streamUrlFor(id));
    audio.load();
    if (wasPlaying) {
      try {
        await audio.play();
        // (an engine that dropped the one-shot: land there now)
        if (!stale() && Math.abs((audio.currentTime || 0) - at()) > 2) audio.currentTime = at();
      } catch (_) { audio.removeEventListener('loadedmetadata', seekOnMeta); }
    }
    if (!stale()) _hideConvertBadge();
  }

  async function playPause() {
    if (_extAudio) return;   // radio owns output — ignore stray transport calls
    // (the listener pressed Play — not Pause: autoplay is back after the radio's STOP)
    if (!audio.src || audio.paused) _autoplayHeld = false;
    // A track still starting (its bar key shows "Starting…"): Play / Space
    // leave it to start — the element can look paused meanwhile, and pausing
    // there would silently drop the start.  (The badge's × still cancels it.)
    // A start that hangs (a stalled share) is not a trap: once it has taken
    // START_STOP_AFTER_MS, a press stops it, as the badge's × does.
    if (_isStarting()) {
      if (Date.now() - _startingSince >= START_STOP_AFTER_MS) _cancelPendingStart();
      return;
    }
    if (!audio.src) {
      // A start cancelled from the badge ×: Play starts that track again.
      if (_cancelledStart && _track && _track.id && trackId === _track.id) {
        _cancelledStart = false;
        _explicitPick = true;
        const cur = queue[queueIdx];
        if (cur && cur.id === _track.id) _playCurrent();
        else playTrack(_track);
        return;
      }
      // A queue restored after a reload has no source on the element yet: Play /
      // Space must start its current track, not twitch the button and do nothing.
      // (trackId is set as soon as a start is under way — a second Space inside the
      // AudioContext-resume await must not start the same track again.)
      // (queueIdx is -1 after "clear queue → add to queue": start at the top then.)
      const at = Math.max(0, queueIdx);
      const cur = queue.length ? queue[at] : null;
      if (cur && trackId !== cur.id) {
        queueIdx = at;
        _explicitPick = true;
        _playCurrent();            // start + queuechange + save + lookahead (prefetch the next rows)
      }
      return;
    }
    if (audio.paused) {
      if (ctx && ctx.state === 'suspended') {
        try { await ctx.resume(); } catch (_) {}
      }
      audio.play()
        .then(() => emit('statechange', { playing: true }))
        .catch((err) => {
          console.warn(err);
          // The resume didn't happen: the Play key says so (it was turned to
          // ❚❚ at the click) — and, unless something else paused it, that
          // it failed.
          emit('statechange', { playing: !audio.paused });
          if (!(err && err.name === 'AbortError')) emit('startfailed', { track: _track, resume: true });
        });
    } else {
      _cancelCrossfade();          // (a pause also silences a fading-out tail)
      audio.pause();
      emit('statechange', { playing: false });
    }
  }

  function setVolume(v) {
    localStorage.setItem('sb_volume', String(v));
    if (_crossfadeVolume(Math.max(0, Math.min(1, v)))) return;   // (a fade under way: it ramps to it)
    audio.volume = Math.max(0, Math.min(1, v));
  }

  // [queue-core:begin]
  // ── Queue source paging ─────────────────────────────────────────────────
  function _newSeed() {
    // 31 bits: survives JSON + query strings on every engine, plenty of orders.
    return Math.floor(Math.random() * 0x7fffffff) + 1;
  }

  function _shuffleInPlace(a) {
    for (let i = a.length - 1; i > 0; i--) {
      const j = Math.floor(Math.random() * (i + 1));
      [a[i], a[j]] = [a[j], a[i]];
    }
    return a;
  }

  // One page of the source's order.  ``kind`` = 'ordered' (the view's own list
  // endpoint + params) | 'shuffled' (the seeded permutation of the same filter).
  // Both answer either a bare array or ``{total, tracks}``.  ``playable`` (an
  // ordered page the queue moves into by itself, while offline tracks are
  // skipped): ``playable=1`` — the list without the tracks that can't play,
  // each row with its list position ``_pos``, plus ``next_offset`` (where the
  // list goes on) and ``ended``.  A shuffled order never holds those tracks.
  const PAGE_TIMEOUT_MS = 20000;
  async function _fetchPage(src, kind, offset, limit, seed, playable = false, after = null) {
    const spec = src && (kind === 'shuffled' ? src.shuffle : src.ordered);
    if (!spec || !spec.url) return { tracks: [], total: null, ended: true, next: null };
    const p = new URLSearchParams();
    for (const [k, v] of Object.entries(spec.params || {})) {
      if (v !== null && v !== undefined && v !== '') p.set(k, String(v));
    }
    p.set('offset', String(offset));
    p.set('limit', String(limit));
    if (kind === 'shuffled') {
      p.set(spec.seedParam || 'seed', String(seed));
      // (A folder's shuffle reads on past the tracks that can't play and says
      // where it got to — ``next_offset`` / ``ended``; the library's shuffle
      // never deals them and ignores this.)
      if (playable) p.set('playable', '1');
    } else if (playable) {
      p.set('playable', '1');
      if (after && _offlineSkip) p.set('after', String(after));
    }
    // A request that never answers (half-open connection, laptop woken on a dead
    // network) must FAIL, not hang: a pending page would park the lookahead — and
    // "Shuffle all" — for the rest of the session.  A cold deal takes ~0.2 s.
    const init = { credentials: 'same-origin' };
    if (typeof AbortSignal !== 'undefined' && AbortSignal.timeout) init.signal = AbortSignal.timeout(PAGE_TIMEOUT_MS);
    const r = await fetch(`${spec.url}?${p}`, init);
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const j = await r.json();
    const tracks = Array.isArray(j) ? j : (Array.isArray(j?.tracks) ? j.tracks : []);
    const total  = (!Array.isArray(j) && typeof j?.total === 'number') ? j.total : null;
    const next   = (!Array.isArray(j) && typeof j?.next_offset === 'number') ? j.next_offset : null;
    const ended  = (!Array.isArray(j) && typeof j?.ended === 'boolean') ? j.ended : null;
    return { tracks, total, next, ended };
  }

  // ``ended``: a playable page says itself whether the list ended (it may come
  // back empty in the middle of a long run of offline tracks).
  function _pageWasLast(tracks, total, offset, limit, mode, ended = null) {
    if (typeof ended === 'boolean') return ended;     // (a playable page says so itself)
    // A shuffled order reports its own exact length, so only that decides: an
    // empty page inside it just means those ids were deleted since it was dealt.
    if (mode === 'shuffled' && total != null) return offset + limit >= total;
    if (!tracks.length) return true;       // (an ordered view's total can overstate its list)
    if (total != null) return offset + limit >= total;
    return tracks.length < limit;          // bare-array endpoints: short page = end
  }

  // A first page that came back empty because tracks were passed by (not an
  // empty list): a playable page that read rows (``next`` past its start), or —
  // offline tracks being skipped — a shuffle that dealt nothing.
  function _pagePassedBy(page) {
    if (page.next != null && page.next > (page.offset || 0)) return true;
    return _offlineSkip && (page.ended === true || page.total === 0);
  }

  // Can the ACTIVE order be paged from the server?  A source without a spec for
  // the active order — e.g. ``ordered: null`` on a client-sorted or capped list
  // playing in list order — is a plain array in every respect: the loaded rows
  // are all there is, so it wraps, persists whole and is never trimmed.
  function _srcPageable() {
    return !!_src && !!(_srcMode === 'shuffled' ? _src.shuffle : _src.ordered);
  }

  // More tracks exist beyond the loaded window?
  function _srcHasMore() { return _srcPageable() && !_srcEnded && !_radioActive; }

  // The track "next" will play, or null.  A pageable window never wraps to its
  // own first row (that is not the list's first track); a plain array wraps
  // only under repeat-all, as before.
  // (Tracks that can't play right now are passed by — see _offlineSkip.)
  function _peekNext() {
    const i = _nextPlayable(queueIdx + 1);
    if (i >= 0) return queue[i];
    if (!_srcPageable() && repeatMode === 'all' && queue.length > 1) {
      const j = _nextPlayable(0);
      return j >= 0 && j !== queueIdx ? queue[j] : null;
    }
    return null;
  }
  function _hasNextTrack() {
    return _nextPlayable(queueIdx + 1) >= 0 || _srcHasMore();
  }

  function _trimBehind() {
    if (!_srcPageable()) return;
    const drop = queueIdx - Q_KEEP_BEHIND;
    if (drop <= 0) return;
    queue = queue.slice(drop);
    queueIdx -= drop;
  }

  // A playable page's rows say their own list position (``_pos``): offline
  // tracks were left out between them.
  function _notePositions(tracks, firstPos) {
    tracks.forEach((t, i) => {
      if (t && typeof t === 'object') _ordPos.set(t, typeof t._pos === 'number' ? t._pos : firstPos + i);
    });
  }

  // The list row that would play next in list order: the first upcoming track
  // that has a list position, else the row after the current one, else wherever
  // ordered paging had got to.
  function _orderedResumePoint() {
    for (let i = queueIdx + 1; i < queue.length; i++) {
      const pos = _ordPos.get(queue[i]);
      if (pos != null) return pos;
    }
    const cur = _ordPos.get(queue[queueIdx]);
    return cur != null ? cur + 1 : _ordNext;
  }

  // Keep at least Q_LOOKAHEAD tracks queued ahead of the current one by pulling
  // the next page of the active order.  Idempotent + deduped; safe to call on
  // every advance.
  function _ensureLookahead() {
    if (!_srcHasMore() || _extendP) return;
    if (_aheadCount() >= Q_LOOKAHEAD) return;
    const gen = _srcGen, mode = _srcMode, src = _src, seed = _seed;
    const off = mode === 'shuffled' ? _shufNext : _ordNext;
    const after = (mode === 'ordered' && _ordReanchor) ? _anchorId() : null;
    if (!after && _srcTotal != null && off >= _srcTotal) { _srcEnded = true; return; }
    const p = _fetchPage(src, mode, off, Q_PAGE, seed, true, after).then(({ tracks, total, next, ended }) => {
      if (gen !== _srcGen || mode !== _srcMode) return;      // queue was replaced meanwhile
      if (after) _ordReanchor = false;
      if (total != null) _srcTotal = total;
      if (mode === 'shuffled') _shufNext = next != null ? Math.max(next, off + 1) : off + Q_PAGE;
      else { _ordNext = next != null ? Math.max(next, off) : off + Q_PAGE; _notePositions(tracks, off); }
      if (_pageWasLast(tracks, _srcTotal, off, Q_PAGE, mode, ended)) _srcEnded = true;
      // Ordered: skip anything already queued.  Shuffled: skip what is current /
      // still ahead, and whatever already PLAYED outside this order (the pinned
      // track reappears once in the permutation).  Rows left behind the current
      // track that never played are fair game — the deal covers them too.
      const have = new Set((mode === 'shuffled' ? queue.slice(queueIdx) : queue).map(t => t && t.id));
      const fresh = tracks.filter(t => t && t.id && !have.has(t.id)
        && !(mode === 'shuffled' && _shufExtras.has(t.id)));
      if (fresh.length) {
        queue = queue.concat(fresh);
        _trimBehind();
        emit('queuechange', { queue, queueIdx });
        _saveQueueSoon();
      }
      return true;
    }).catch(() => false);      // offline / 5xx: give up quietly, the next advance retries
    _extendP = p;
    p.then((ok) => {
      if (_extendP === p) _extendP = null;
      // A page that added nothing (all duplicates) leaves the window short —
      // pull the next one.  Never on failure, or a dead server would hot-loop.
      if (ok && gen === _srcGen) _ensureLookahead();
    });
  }

  // The ids of the last queued rows that came from the ordered list, newest
  // first (comma-joined; the server starts after the newest it still lists —
  // the newest may be hidden now), or null.
  function _anchorId() {
    const ids = [];
    for (let i = queue.length - 1; i >= 0 && ids.length < 8; i--) {
      const t = queue[i];
      if (t && typeof t === 'object' && t.id && _ordPos.has(t)) ids.push(t.id);
    }
    return ids.length ? ids.join(',') : null;
  }

  // Tracks queued after the current one that the queue may still move on to.
  function _aheadCount() {
    let n = 0;
    for (let i = queueIdx + 1; i < queue.length; i++) if (!_skipsDealt(queue[i])) n++;
    return n;
  }

  // The first page of an order the queue starts by itself (a restart, Play
  // all): for a playable ordered page that came back empty in the middle of a
  // long run of offline tracks — or a shuffled page whose tracks are all
  // offline (a folder's shuffle skips them page by page) — read on (bounded)
  // until something can play.
  const FIRST_PAGE_HOPS = 200;
  async function _firstPage(desc, mode, offset, seed, playable) {
    let off = offset;
    let page = await _fetchPage(desc, mode, off, Q_PAGE, seed, playable);
    for (let hops = 0; playable && !page.tracks.length && hops < FIRST_PAGE_HOPS; hops++) {
      if (page.ended === false && page.next != null && page.next > off) {
        off = page.next;                      // (a playable page: where it got to)
      } else if (mode === 'shuffled' && page.ended == null && page.total != null
                 && off + Q_PAGE < page.total) {
        off += Q_PAGE;                        // (a plain shuffled page with a gap)
      } else {
        break;
      }
      page = await _fetchPage(desc, mode, off, Q_PAGE, seed, playable);
    }
    page.offset = off;
    return page;
  }

  // ``byQueue``: the queue moved on by itself (a track ended, a crossfade,
  // autoplay going on) — not a start the listener asked for (startedByUser).
  function _startTrack(t, byQueue = false) {
    if (t && typeof t === 'object') _played.add(t);
    playTrack(t, { auto: true, byQueue }); // queue-driven start: _explicitPick is the caller's call (bumps _playSeq)
  }

  function _playCurrent(byQueue = false) {
    _startTrack(queue[queueIdx], byQueue);
    emit('queuechange', { queue, queueIdx });
    _saveQueueSoon();
    _ensureLookahead();
  }

  // Start the active order over (end of list under repeat-all, or a manual Next
  // on the very last track): ordered → from the top, shuffled → a fresh seed.
  async function _restartSource(byQueue = false) {
    const gen = ++_srcGen;
    const last = queue[queueIdx];
    const mode = _srcMode;
    const seed = mode === 'shuffled' ? _newSeed() : _seed;
    _extendP = null;
    // Nothing of the OLD pass is touched until the first page of the new one is
    // in hand: a failed fetch must leave seed / offsets / extras exactly as they
    // were, so the next attempt restarts cleanly instead of resuming a half-reset
    // order (which skipped the rows still sitting in the window).
    let page, failed = false;
    try { page = await _firstPage(_src, mode, 0, seed, true); }
    catch (_) { page = { tracks: [] }; failed = true; }
    if (gen !== _srcGen || mode !== _srcMode) return;
    if (!page.tracks.length) {
      emit('statechange', { playing: false });
      if (failed) emit('queuestall', {});
      // (Read to its end with nothing to start: every track is offline now.)
      else if (_pagePassedBy(page)) emit('offlinequeue', { reasons: [] });
      return;
    }
    if (page.total != null) _srcTotal = page.total;
    if (_srcMode === 'shuffled') {
      _seed = seed;
      _shufNext = page.next != null ? page.next : (page.offset || 0) + Q_PAGE;   // (past what was read on)
      _shufExtras = new Set();                    // a new pass: everything may play again
      _played = new WeakSet();
      // …but not the track that just ended, back to back.
      if (page.tracks.length > 1 && last && page.tracks[0].id === last.id) {
        page.tracks.push(page.tracks.shift());
      }
    } else {
      _ordNext = page.next != null ? page.next : page.offset + Q_PAGE;
      _notePositions(page.tracks, page.offset);
    }
    _srcEnded = _pageWasLast(page.tracks, _srcTotal, page.offset, Q_PAGE, _srcMode, page.ended);
    queue = page.tracks;
    queueIdx = Math.max(0, _nextPlayable(0));
    _playCurrent(byQueue);
  }

  // Advance to the next track in play order.  NOT a user action — natural
  // track end and crossfade come through here, so they never count as a skip.
  function _advance(byQueue = false) {
    if (!queue.length) return;
    _explicitPick = false;
    // The next track the queue may move on to: tracks that can't play right now
    // (Mark / Hide — see _offlineSkip), reported broken or short tunes are
    // passed by, never started.
    const nextIdx = _nextPlayable(queueIdx + 1);
    if (nextIdx >= 0) {
      const passed = queue.slice(queueIdx + 1, nextIdx);
      queueIdx = nextIdx;
      _playCurrent(byQueue);
      // (health.js teaches the rule the first time something is passed by.)
      if (passed.length) emit('dealtskip', { tracks: passed.map(t => ({ track: t, reason: _skipReason(t) })) });
      return;
    }
    if (_srcHasMore()) {
      // Ran past the loaded window faster than the lookahead (rapid skipping):
      // wait for the pending page, then step.
      _ensureLookahead();
      const pending = _extendP;
      if (pending) {
        const gen = _srcGen;
        pending.then((ok) => {
          if (gen !== _srcGen) return;
          const at = _nextPlayable(queueIdx + 1);
          if (at >= 0) { queueIdx = at; _playCurrent(byQueue); }
          else if (ok) _advance(byQueue);     // page added nothing new → keep going / wrap
          else {
            // The next page could not be fetched and nothing is left to play.  Stay
            // put (the next Next / Play retries) — but SAY so: music that just stops
            // reads as a crash.
            emit('statechange', { playing: false });
            emit('queuestall', {});
          }
        });
        return;
      }
      // No fetch was needed after all (the order just ended) → fall through.
      if (_srcHasMore()) return;
    }
    _wrapToStart(byQueue);
  }

  function _wrapToStart(byQueue = false) {
    if (_srcPageable() && !_radioActive) { _restartSource(byQueue); return; }
    if (_nextPlayable(0) < 0) {
      // Nothing in this queue plays through (every track is offline, reported
      // broken or a short tune): stop rather than go round failing.
      emit('statechange', { playing: false });
      emit('offlinequeue', { reasons: _skipReasons(queue) });
      return;
    }
    _newPass();
    queueIdx = _nextPlayable(0);
    _playCurrent(byQueue);
  }
  // A plain queue starts over (Repeat-All): everything may play again, and a
  // shuffled one is dealt a new order rather than replaying the identical one.
  function _newPass() {
    _played = new WeakSet();
    if (shuffle && !_radioActive && queue.length > 1) {
      const last = queue[queueIdx];
      queue = _shuffleInPlace(queue.slice());   // own copy — never reorder a caller's array
      if (queue[0] === last) [queue[0], queue[queue.length - 1]] = [queue[queue.length - 1], queue[0]];
    }
  }

  // Crossfade reached the fade window: the listener let the track play out, so
  // this is a CONTINUE for the P(skip) model (the old track's 'ended' never
  // fires once src changes, so it has to be recorded here).
  function _autoAdvance() {
    _recordAdvance(false);
    _invalidatePContinue();
    _advance(true);
  }

  function next() {
    if (!queue.length) return;
    // User-driven Next click counts as a SKIP for the P(continue)
    // heuristic.  Natural track-end is recorded in the 'ended' handler
    // below — that's CONTINUE.
    _recordAdvance(true);
    _invalidatePContinue();   // history changed; recompute on next read
    _advance();
  }

  function prev() {
    if (!queue.length) return;
    if (_currentTime() > 3) {
      // If more than 3 s in, restart from beginning
      _seekOffset = 0;
      if (!_isTranscoded) {
        audio.currentTime = 0;
      } else {
        audio.src = _streamUrlFor(trackId);
        audio.play().catch(() => {});
      }
      return;
    }
    _invalidatePContinue();   // trackId is about to change
    _explicitPick = true;     // the listener asked for THIS track: report a failure, don't bounce them forward
    // The queue is in play order, so "previous" is simply the entry before —
    // under shuffle that is the track that actually played before this one.
    // (Tracks that can't play right now are passed by, as Next does.)
    const before = _prevPlayable(queueIdx - 1);
    if (before >= 0) {
      queueIdx = before;
      _playCurrent();
      return;
    }
    if (_srcPageable()) {
      _pageBack(0);
      return;
    }
    const last = _prevPlayable(queue.length - 1);   // plain array: wrap, as before
    if (last < 0) return;
    queueIdx = last;
    _playCurrent();
  }

  // First playable row of a pageable window reached going back: page BACKWARDS
  // through the ordered list from the window's first list position (a dealt /
  // hand-queued first row has none, so there is no "before"), and land on the
  // last row of that page that can play — reading further back over a run of
  // offline tracks (bounded).
  function _pageBack(hops) {
    const first = _srcMode === 'ordered' ? _ordPos.get(queue[0]) : undefined;
    if (!(first > 0) || (_backP && hops === 0)) return;     // one backward walk at a time
    const gen = _srcGen, src = _src;
    const start = Math.max(0, first - Q_PAGE);
    const p = _fetchPage(src, 'ordered', start, first - start, 0).then(({ tracks }) => {
      if (gen !== _srcGen || !tracks.length) return;
      _notePositions(tracks, start);
      // The row right before queue[0] always goes in (Prev lands at or before
      // it); older rows that are already queued elsewhere are left out.
      const have = new Set(queue.map(t => t && t.id));
      const lastI = tracks.length - 1;
      const fresh = tracks.filter((t, i) => t && t.id && (i === lastI || !have.has(t.id)));
      if (!fresh.length) return;
      const shift = fresh.length;
      queue = fresh.concat(queue);
      const at = _prevPlayable(shift - 1);
      if (at >= 0) {
        queueIdx = at;
        _playCurrent();
        return;
      }
      queueIdx += shift;                      // (the current track, where it moved to)
      emit('queuechange', { queue, queueIdx });
      if (hops < 20) return _pageBack(hops + 1);
    }).catch(() => {});
    _backP = p;
    p.then(() => { if (_backP === p) _backP = null; });
  }

  // Queue persistence across reloads — Apple Music / Spotify / Plexamp /
  // Roon all keep the queue across a refresh.  The previous behaviour
  // dumped a carefully-built listening session on every F5.  Save the
  // queue + index to localStorage on change; restore on construction.
  //
  // Stored compactly (``v: 2``): only the current entry and a few around it
  // (``Q_NEAR_*``) as rows, so the bar shows the track at once and offline;
  // every other library entry as its id — a string, or ``{r: id, …pins}`` for
  // one tune of a multi-tune file (``Q_PIN_KEYS``).  The ids are hydrated on
  // restore via /api/tracks/meta/batch (``_hydrateQueueStubs``); entries the
  // server can't hand back by id (stations, streams, unscanned files) are
  // stored whole.  A save from before (rows only) restores as it always did.
  let _saveQueueTimer = null;
  const Q_NEAR_BEFORE = 5, Q_NEAR_AFTER = 20;
  const Q_PIN_KEYS = ['subsong', 'subsongTotal', 'subsongStart', 'subsongLabel', 'tune_lengths', 'duration'];
  // Fields no queue / player / list code reads from a row (the server's
  // ``search_sets.LIST_DROP`` — a test keeps this a subset of it): left out of
  // the stored rows.
  const Q_ROW_DROP = ['embedding', 'stil', 'instruments', 'patterns', 'songdb_fields', 'scene_use'];
  const _qStubs = new WeakSet();          // restored entries still waiting for their row
  function _qByIdOk(t) {
    return !!t && typeof t === 'object' && typeof t.id === 'string' && !!t.id
      && !t.station && !t.stream && t._scanned !== false;
  }
  function _qEncode(from, to) {
    const out = new Array(Math.max(0, to - from));
    for (let i = from; i < to; i++) {
      const t = queue[i];
      const near = i >= queueIdx - Q_NEAR_BEFORE && i <= queueIdx + Q_NEAR_AFTER;
      if (!_qByIdOk(t) || (near && !_qStubs.has(t))) {
        if (t && typeof t === 'object' && Q_ROW_DROP.some(k => k in t)) {
          const row = { ...t };
          for (const k of Q_ROW_DROP) delete row[k];
          out[i - from] = row;
        } else out[i - from] = t;
        continue;
      }
      let ref = null;
      if (Number.isInteger(t.subsong)) {
        ref = { r: t.id };
        for (const k of Q_PIN_KEYS) if (t[k] !== undefined) ref[k] = t[k];
      }
      out[i - from] = ref || t.id;
    }
    return out;
  }
  function _saveQueueSoon() {
    if (_saveQueueTimer) clearTimeout(_saveQueueTimer);
    _saveQueueTimer = setTimeout(_saveQueueNow, 250);
  }
  function _saveQueueNow() {
    _saveQueueTimer = null;
    _scheduleQueueSync();
    try {
      // A pageable queue re-extends itself from ``src`` after a reload, so
      // only a slice around the current track needs to be stored — not the
      // whole window.  Anything that cannot be re-fetched (plain arrays, and a
      // source whose active order has no spec) is stored whole, as before.
      let from = 0, to = queue.length;
      if (_srcPageable() && queue.length > 120) {
        from = Math.max(0, queueIdx - 20);
        to   = Math.min(queue.length, queueIdx + 100);
      }
      const tracks = (from === 0 && to === queue.length) ? queue : queue.slice(from, to);
      const data = { v: 2, tracks: _qEncode(from, to), idx: queueIdx - from, shuffle, savedAt: Date.now() };
      if (_src) {
        // Tail rows that were loaded but NOT stored must be fetched again after
        // a reload.  Back the resume offset up by that many rows plus one page
        // of slack (pages can hold skipped duplicates); any overlap is dropped
        // by id on append, so the only cost is one partly-redundant fetch.
        const cut = queue.length - to;
        const back = cut ? cut + Q_PAGE : 0;
        data.src = {
          desc: _src, mode: _srcMode, seed: _seed, total: _srcTotal,
          ordNext:  _srcMode === 'ordered'  ? Math.max(0, _ordNext  - back) : _ordNext,
          shufNext: _srcMode === 'shuffled' ? Math.max(0, _shufNext - back) : _shufNext,
          ordResume: _ordResume, ended: _srcEnded,
          // List positions of the stored rows (null = dealt / hand-queued).
          pos: tracks.map(t => { const v = _ordPos.get(t); return v == null ? null : v; }),
          // One short id each.  10,000 (≈ 400 KB) is a backstop for a marathon pass:
          // beyond it the OLDEST ids fall off and those tracks could be dealt again.
          extras: _srcMode === 'shuffled' ? [..._shufExtras].slice(-10000) : [],
        };
      }
      // What object identity / WeakSets carry in memory, as plain data:
      const man = tracks.map(t => (t && _manual.has(t) ? 1 : 0));
      if (man.includes(1)) data.man = man;
      // …and which rows actually PLAYED.  Position cannot stand in for it: a
      // playlist clicked at row 50 has 50 rows behind the current one that never
      // played, and the next shuffle must still be able to deal them.
      data.played = tracks.map(t => (t && typeof t === 'object' && _played.has(t) ? 1 : 0));
      const origIds = _origQueue ? _origQueue.map(t => t && t.id).filter(Boolean) : _origIds;
      if (origIds && origIds.length && origIds.length <= 50000) {   // ids only: ~40 B each
        data.orig = { ids: origIds, idx: _origIdx };     // the pre-shuffle list's ORDER
      }
      try {
        localStorage.setItem('sb_queue', JSON.stringify(data));
      } catch (_) {
        // Over quota (a few thousand unpageable rows).  An OLDER queue left on
        // disk would come back after a reload, so store what fits — the rows
        // around the current track, still WITH the source (so "shuffle everything"
        // survives the reload) — or nothing.
        try {
          const a = Math.max(0, queueIdx - 20), b = Math.min(queue.length, queueIdx + 300);
          const part = queue.slice(a, b);
          const small = { v: 2, tracks: _qEncode(a, b), idx: queueIdx - a, shuffle, savedAt: data.savedAt };
          if (data.src) {
            small.src = { ...data.src, extras: data.src.extras.slice(-2000),
                          pos: part.map(t => { const v = _ordPos.get(t); return v == null ? null : v; }) };
          }
          if (data.orig) small.orig = data.orig;
          small.played = part.map(t => (t && typeof t === 'object' && _played.has(t) ? 1 : 0));
          const sman = part.map(t => (t && _manual.has(t) ? 1 : 0));
          if (sman.includes(1)) small.man = sman;
          localStorage.setItem('sb_queue', JSON.stringify(small));
        } catch (_) {
          try { localStorage.removeItem('sb_queue'); } catch (_) {}
        }
      }
    } catch { /* malformed state — drop */ }
  }
  function _restoreQueueIfAny() {
    try {
      const raw = localStorage.getItem('sb_queue');
      if (!raw) return;
      const data = JSON.parse(raw);
      if (Array.isArray(data?.tracks) && data.tracks.length) {
        // (an id → a stub of the entry, filled in by _hydrateQueueStubs)
        let stubs = 0;
        queue = data.tracks.map((e) => {
          if (typeof e === 'string') e = { id: e };
          else if (e && typeof e === 'object' && typeof e.r === 'string' && !('id' in e)) {
            const { r, ...pins } = e;
            e = { id: r, ...pins };
          } else return e;
          _qStubs.add(e);
          stubs++;
          return e;
        });
        queueIdx = Math.max(0, Math.min(data.tracks.length - 1, data.idx ?? 0));
        // Which rows played before the reload (the current one always did).  A
        // save from before this was recorded falls back to "everything behind it".
        const pl = Array.isArray(data.played) ? data.played : null;
        for (let i = 0; i < queue.length; i++) {
          const t = queue[i];
          if (!t || typeof t !== 'object') continue;
          if (i === queueIdx || (pl ? pl[i] : i < queueIdx)) _played.add(t);
        }
        const s = data.src;
        if (s && s.desc && typeof s.desc === 'object') {
          _src = s.desc;
          _srcMode = s.mode === 'shuffled' ? 'shuffled' : 'ordered';
          _seed = Number(s.seed) || _newSeed();
          _srcTotal = typeof s.total === 'number' ? s.total : null;
          _ordNext = Number(s.ordNext) || 0;
          _shufNext = Number(s.shufNext) || 0;
          _ordResume = Number(s.ordResume) || 0;
          if (Array.isArray(s.pos)) {
            queue.forEach((t, i) => {
              if (t && typeof t === 'object' && typeof s.pos[i] === 'number') _ordPos.set(t, s.pos[i]);
            });
          }
          if (Array.isArray(s.extras)) _shufExtras = new Set(s.extras.filter(x => typeof x === 'string'));
          _srcEnded = !!s.ended;
        }
        if (Array.isArray(data.man)) {
          queue.forEach((t, i) => { if (t && typeof t === 'object' && data.man[i]) _manual.add(t); });
        }
        if (data.orig && Array.isArray(data.orig.ids) && data.orig.ids.length) {
          _origIds = data.orig.ids.filter(x => typeof x === 'string');
          _origIdx = Number.isInteger(data.orig.idx) ? data.orig.idx : -1;
        }
        if (data.shuffle === true && !shuffle) {
          shuffle = true;
          emit('shufflechange', { shuffle });
        }
        // The place the current entry was left at (``sb_queue_pos``): Play
        // starts it there, and the cue says so (cuedSec — Home's resume card).
        const pos = _readQueuePos();
        const cur = queue[queueIdx];
        // (by the entry's id and tune: a long pageable queue is saved as a
        // slice, so its index there is not the one the place was kept at)
        if (pos && cur && typeof cur === 'object' && pos.id === cur.id
            && pos.ss === (Number.isInteger(cur.subsong) ? cur.subsong : null)) {
          _resumeAt = _placeAt(cur, pos.sec);
        }
        // A view-backed queue saved while radio had shuffle suspended can carry
        // a flag that disagrees with its order — settle it before anything plays.
        // (Plain arrays are left exactly as saved: their order IS the state.)
        if (_src && shuffle !== (_srcMode === 'shuffled') && (shuffle ? _src.shuffle : true)) {
          if (shuffle) _shuffleUpcoming(); else _unshuffleUpcoming();
        }
        emit('queuechange', { queue, queueIdx });
        // Don't auto-play — load the queue silently so the user presses
        // Play themselves (browsers block autoplay without interaction
        // anyway).  The player bar shows what Play will start.
        _emitCue();
        if (stubs) _hydrateQueueStubs();
      }
    } catch { /* malformed — ignore */ }
  }
  // The restored entries saved as ids get their rows (/api/tracks/meta/batch),
  // in place: each object keeps its identity in _played / _manual / _ordPos,
  // and a pinned tune keeps its own fields.  An id the library no longer holds
  // leaves the queue (not the current entry: it may be playing).  With the
  // server out of reach or failing, the entries stay — a downloaded track takes
  // its title from the offline index — and are asked for again: once the
  // browser is back online, and after 5, 10, 20, 40 and 80 s.
  let _qHydrateTries = 0, _qOnlineWait = false;
  async function _hydrateQueueStubs() {
    const stubs = queue.filter(t => t && _qStubs.has(t));
    if (!stubs.length) return;
    const ids = [...new Set(stubs.map(t => t.id))];
    const byId = new Map();
    try {
      for (let i = 0; i < ids.length; i += 5000) {        // (the server's cap per request)
        const r = await fetch('/api/tracks/meta/batch', {
          method: 'POST', credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ ids: ids.slice(i, i + 5000), fields: 'list' }),
        });
        if (!r.ok) throw new Error('HTTP ' + r.status);
        for (const row of (await r.json()) || []) if (row && row.id) byId.set(row.id, row);
      }
    } catch (_) {
      let ix = null;
      try { ix = JSON.parse(localStorage.getItem('sb_offline_index') || 'null'); } catch (_) {}
      for (const t of stubs) {
        const d = ix && ix[t.id];
        if (d && !t.title) Object.assign(t, { title: d.title || '', artist: d.artist || '', format: d.format || '' });
      }
      if (!_qOnlineWait && typeof window !== 'undefined' && window.addEventListener) {
        _qOnlineWait = true;
        window.addEventListener('online', () => { _qOnlineWait = false; _hydrateQueueStubs(); }, { once: true });
      }
      if (_qHydrateTries < 5) setTimeout(_hydrateQueueStubs, 5000 * 2 ** _qHydrateTries++);
      emit('queuechange', { queue, queueIdx });
      _emitCue();
      return;
    }
    _qHydrateTries = 0;
    const gone = new Set();
    for (const t of stubs) {
      if (!_qStubs.has(t)) continue;                      // (another pass filled it meanwhile)
      const row = byId.get(t.id);
      if (!row) { gone.add(t); continue; }
      const pins = {};
      for (const k of Q_PIN_KEYS) if (t[k] !== undefined) pins[k] = t[k];
      if (!('offline' in row)) delete t.offline;          // (a re-check's flag from before: the row says now)
      Object.assign(t, row, pins);
      _qStubs.delete(t);
    }
    gone.delete(queue[queueIdx]);
    if (gone.size) {
      const cur = queue[queueIdx];
      queue = queue.filter(t => !gone.has(t));
      const at = queue.indexOf(cur);
      queueIdx = at >= 0 ? at : Math.max(0, Math.min(queueIdx, queue.length - 1));
    }
    emit('queuechange', { queue, queueIdx });
    _emitCue();
    _saveQueueSoon();
  }
  // Restore on next microtask so callers binding to ``queuechange``
  // during their own init have time to attach listeners.
  Promise.resolve().then(_restoreQueueIfAny);

  // ── The queue on the server (sync across devices) ─────────────────────────
  // The queue is also kept on the server as the listener's play queue — the one
  // Subsonic apps read with getPlayQueue — so another device can pick it up:
  // PUT /api/me/play-queue QSYNC_DELAY_MS after the last change (a queue edit or
  // track change — every local save — or a pause), holding the library tracks in
  // a window around the current one, and only when that window, the current
  // entry or the position (to 5 s) changed: a paused tab sends nothing.  A page
  // being closed sends a pending change at once.  On load, a queue another
  // device saved AFTER this browser's own is offered ("Resume"), never applied
  // on its own.  Per browser: ``sb_queue_sync`` = '0' turns both off.  A server
  // without the endpoint (404 / 405) turns it off for the page.
  const QSYNC_KEY = 'sb_queue_sync';
  const QSYNC_OWN_KEY = 'sb_queue_sync_own';     // ``changed`` of this browser's last save
  const QSYNC_DELAY_MS = 10000;
  const QSYNC_BEFORE = 50, QSYNC_AFTER = 450;
  const QSYNC_URL = '/api/me/play-queue';
  let _qsyncTimer = null;
  let _qsyncSent = '';            // key of the last window sent
  let _qsyncSupported = null;     // null: not known yet · false: no endpoint
  let _resumeAt = null;           // { entry, sec }: where a resumed queue's first play starts
  // A kept place worth resuming at: past the first second and short of the
  // last two (a place saved at a tune's end would start it only to end it, so
  // Play starts that one from the top).  ``null``: no place.
  function _placeAt(entry, sec) {
    const s = Number(sec) || 0;
    if (!entry || s <= 1) return null;
    const d = (typeof entry === 'object') ? Number(entry.duration) : 0;
    if (d > 0 && s >= d - 2) return null;
    return { entry, sec: s };
  }
  let _resumeSeek = null;         // { seq, sec }: that start, until its metadata arrives
  // Where this browser's current entry was left (``sb_queue_pos``: {id, ss,
  // idx, sec, at}) — written on a pause and when the page goes away (the
  // ``sb_queue`` save is written on queue changes only, without a place),
  // dropped by every start (_noteStart).  A reload cues the entry there
  // (_restoreQueueIfAny → _resumeAt): Play resumes it, cuedSec / the cue
  // event show it, and the server save keeps it (_qsyncBody).
  const QPOS_KEY = 'sb_queue_pos';
  function _readQueuePos() {
    try {
      const p = JSON.parse(localStorage.getItem(QPOS_KEY) || 'null');
      if (!p || typeof p !== 'object' || typeof p.id !== 'string' || !p.id) return null;
      const sec = Number(p.sec), idx = Number(p.idx);
      if (!(sec > 1) || !Number.isInteger(idx) || idx < 0) return null;
      return { id: p.id, ss: Number.isInteger(p.ss) ? p.ss : null, idx, sec, at: Number(p.at) || 0 };
    } catch (_) { return null; }
  }
  function _saveQueuePos() {
    if (!queue.length) return;
    const entry = queue[Math.max(0, queueIdx)];
    if (!entry || typeof entry !== 'object' || typeof entry.id !== 'string') return;
    let sec;
    if (trackId === entry.id) {
      // loaded: where it is (a resumed start still seeking: the place it seeks to)
      if (_stationMode || _extAudio) return;
      const pending = (_resumeSeek && _resumeSeek.seq === _playSeq) ? (Number(_resumeSeek.sec) || 0) : 0;
      sec = Math.max(Number(_currentTime()) || 0, pending);
    } else if (_resumeAt && _resumeAt.entry === entry) {
      sec = Number(_resumeAt.sec) || 0;      // cued at a place (restored, parked by a station, resumed from another device)
    } else sec = 0;                          // cued at its start: no place
    const d = Number(audio.duration);
    const len = Number.isFinite(d) && d > 0 ? d + (_seekOffset || 0) : (Number(entry.duration) || 0);
    try {
      if (sec <= 1 || (len > 0 && sec >= len - 1)) { localStorage.removeItem(QPOS_KEY); return; }
      localStorage.setItem(QPOS_KEY, JSON.stringify({
        id: entry.id, ss: Number.isInteger(entry.subsong) ? entry.subsong : null, idx: Math.max(0, queueIdx),
        sec: Math.round(sec * 1000) / 1000, at: Date.now(),
      }));
    } catch (_) { /* storage off / full: no place kept */ }
  }
  audio.addEventListener('pause', () => _saveQueuePos());
  if (typeof window !== 'undefined' && window.addEventListener) {
    window.addEventListener('pagehide', () => _saveQueuePos());
  }
  if (typeof document !== 'undefined' && document.addEventListener) {
    document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'hidden') _saveQueuePos(); });
  }
  function queueSyncEnabled() {
    try { return localStorage.getItem(QSYNC_KEY) !== '0'; } catch (_) { return true; }
  }
  function setQueueSyncEnabled(on) {
    try { localStorage.setItem(QSYNC_KEY, on ? '1' : '0'); } catch (_) {}
    if (on) _scheduleQueueSync();
    else { clearTimeout(_qsyncTimer); _qsyncTimer = null; }
  }
  // Who saved the queue, as other players show it: the shell's name plus a short
  // browser / OS hint ("SoniqBoom Web · Firefox on Mac"), so two browsers of the
  // same app tell apart.  At most 60 characters (the server takes 64).
  function _uaHint() {
    try {
      const ua = String((typeof navigator !== 'undefined' && navigator.userAgent) || '');
      const b = /Edg[A-Z]?\//.test(ua) ? 'Edge' : /OPR\//.test(ua) ? 'Opera'
        : /Firefox\/|FxiOS\//.test(ua) ? 'Firefox' : /Chrome\/|CriOS\//.test(ua) ? 'Chrome'
        : /Safari\//.test(ua) ? 'Safari' : '';
      if (!b) return '';
      const os = /iPhone/.test(ua) ? 'iPhone' : /iPad/.test(ua) ? 'iPad' : /Android/.test(ua) ? 'Android'
        : /CrOS/.test(ua) ? 'ChromeOS' : /Macintosh|Mac OS X/.test(ua) ? 'Mac'
        : /Windows/.test(ua) ? 'Windows' : /Linux/.test(ua) ? 'Linux' : '';
      return os ? `${b} on ${os}` : b;
    } catch (_) { return ''; }
  }
  const _qsyncClient = () => {
    const base = (typeof window !== 'undefined' && window.__sbClientLabel) || 'SoniqBoom Web';
    const hint = _uaHint();
    return (hint ? `${base} · ${hint}` : base).slice(0, 60);
  };
  const _qsyncSignedIn = () => !!(typeof window !== 'undefined' && window.__sbAuth && window.__sbAuth.user);
  // A library entry's Subsonic song id (``<id>~<wire>`` for a pinned tune);
  // '' for anything else (a station, a stream, a bare file).
  function _qsyncId(t) {
    if (!t || typeof t !== 'object' || t.station || t.stream) return '';
    const id = typeof t.id === 'string' ? t.id : '';
    if (!id || id.includes('~')) return '';
    const ss = Number(t.subsong);
    return ss > 0 ? `${id}~${Math.floor(ss)}` : id;
  }
  function _qsyncBody() {
    if (_stationMode || !queue.length || queueIdx < 0 || queueIdx >= queue.length) return null;
    const from = Math.max(0, queueIdx - QSYNC_BEFORE);
    const to = Math.min(queue.length, queueIdx + QSYNC_AFTER);
    const ids = [];
    let cur = -1;
    for (let i = from; i < to; i++) {
      const id = _qsyncId(queue[i]);
      if (!id) continue;
      if (i === queueIdx) cur = ids.length;
      ids.push(id);
    }
    if (cur < 0) return null;                    // the current entry is not a library track
    const entry = queue[queueIdx];
    // Loaded: where it is now.  Cued (a queue resumed from another device, or
    // the track a station parked): the place Play will start it at, so saving
    // never overwrites a resumable position with 0.
    const sec = (entry && trackId === entry.id) ? (_currentTime() || 0)
      : (_resumeAt && _resumeAt.entry === entry) ? (Number(_resumeAt.sec) || 0) : 0;
    return { ids, current_index: cur, position: Math.max(0, Math.round(sec * 1000)),
             client: _qsyncClient() };
  }
  function _scheduleQueueSync() {
    if (_qsyncSupported === false || !queueSyncEnabled()) return;
    clearTimeout(_qsyncTimer);
    _qsyncTimer = setTimeout(() => { _qsyncTimer = null; _pushQueueSync(); }, QSYNC_DELAY_MS);
  }
  async function _pushQueueSync(keepalive = false) {
    if (_qsyncSupported === false || !queueSyncEnabled() || !_qsyncSignedIn()) return;
    const body = _qsyncBody();
    if (!body) return;
    const key = `${body.ids.join(',')}|${body.current_index}|${Math.floor(body.position / 5000)}`;
    if (key === _qsyncSent) return;
    _qsyncSent = key;
    try {
      const r = await fetch(QSYNC_URL, {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body), credentials: 'same-origin', keepalive,
      });
      if (r.status === 404 || r.status === 405) { _qsyncSupported = false; return; }
      if (!r.ok) { _qsyncSent = ''; return; }
      _qsyncSupported = true;
      // Remember the server's stamp of this save, so a later page load in this
      // browser never offers its own queue back.  A server that doesn't return
      // it is asked once — if the saved queue is still the one just sent.
      const j = await r.json().catch(() => null);
      let changed = j && Number(j.changed);
      if (!(changed > 0) && !keepalive) {
        const g = await fetch(QSYNC_URL, { cache: 'no-store', credentials: 'same-origin' });
        const q = g.ok ? await g.json().catch(() => null) : null;
        if (q && Array.isArray(q.ids) && q.ids.join(',') === body.ids.join(',')) changed = Number(q.changed);
      }
      if (changed > 0) { try { localStorage.setItem(QSYNC_OWN_KEY, String(changed)); } catch (_) {} }
    } catch (_) { _qsyncSent = ''; }       // offline — the next change tries again
  }
  audio.addEventListener('pause', () => { if (!_stationMode && !_extAudio) _scheduleQueueSync(); });
  // Leaving the page: send a pending change now (keepalive outlives the page).
  if (typeof window !== 'undefined') {
    window.addEventListener('pagehide', () => {
      if (!_qsyncTimer) return;
      clearTimeout(_qsyncTimer); _qsyncTimer = null;
      _pushQueueSync(true);
    });
  }
  // On load: offer the server's queue when ANOTHER device saved it after this
  // browser's own save, it differs from the queue here, and nothing has been
  // started since the page loaded.  The offer is a toast plus a "Resume" row in
  // the Queue panel ('queueoffer' {who}); both go once anything starts playing
  // (a track, a station, radio taking over) or the queue is resumed.
  const _qsyncLoadSeq = _playSeq - _playSeqVoid;   // starts so far: none, at load
  let _qsyncStarted = false;            // a station / external audio started on this page
  let _qsyncOffer = null;               // { q, who, el }: the offer still open
  function _clearQueueOffer() {
    if (!_qsyncOffer) return;
    const el = _qsyncOffer.el;
    _qsyncOffer = null;
    try { if (el && Toast.dismiss) Toast.dismiss(el); } catch (_) {}
    emit('queueoffer', { who: null });
  }
  // Called by every start (playTrack, playStation, radio taking the output).
  function _noteStart() {
    _qsyncStarted = true;
    try { localStorage.removeItem(QPOS_KEY); } catch (_) {}   // (the place left is for the entry cued at load)
    _cueStamp = null;                   // (cuedSavedAt: a start here makes it this browser's queue)
    _clearQueueOffer();
  }
  const _qsyncMovedOn = () => _qsyncStarted || _playSeq - _playSeqVoid !== _qsyncLoadSeq;
  // What the toast waits for before it shows (setOfferGate: the desktop page's
  // startup logo and first-run guide), or null: at once.
  let _offerGate = null;
  function setOfferGate(fn) { _offerGate = typeof fn === 'function' ? fn : null; }
  // The page's own place for the offer (setOfferSurface: Home's resume card).
  // ``fn(info)`` (info as ``queueOfferInfo``) is asked when an offer is due —
  // before the gate, and again after it — and answers ``true`` to take it
  // (inside the call the offer is not open yet: read ``info``, not the getters):
  // then no toast is raised for that offer, ever; ``Player.queueOffer`` /
  // ``queueOfferInfo`` and the Queue panel's row hold it until a start or a
  // resume, as for a toast's offer.  ``false``, a throw or no surface: the toast.
  let _offerSurface = null;
  // The page's first server check (begun by the surface or the 2.5 s timer)
  // and the promise whenQueueOffer() waits on until it is done.
  let _offerCheck = null;
  let _offerCheckDone = null;
  const _offerCheckP = new Promise((res) => { _offerCheckDone = res; });
  let _offerWaitTimer = null;           // waiting for the sign-in (a surface came first)
  // The queue this browser stored, as found at page load (before a restore
  // saves it again): its current entry's id and when it was saved — the
  // "Paused here · n min ago" of a restored queue.
  let _loadCued = null;                 // { id, at }
  try {
    const d = JSON.parse(localStorage.getItem('sb_queue') || 'null');
    const ix = d && Array.isArray(d.tracks) ? Math.max(0, Math.min(d.tracks.length - 1, Number(d.idx) || 0)) : -1;
    const e = ix >= 0 ? d.tracks[ix] : null;
    const id = typeof e === 'string' ? e : (e && typeof e === 'object') ? (typeof e.r === 'string' ? e.r : e.id) : null;
    // ("Paused here · n min ago": when it was left — the place's stamp when it
    // is the one the restore uses — else when the queue was saved)
    const pos = _readQueuePos();
    const ss = e && typeof e === 'object' && Number.isInteger(e.subsong) ? e.subsong : null;
    const at = (pos && pos.id === id && pos.ss === ss && pos.at > 0)
      ? pos.at : (Number(d && d.savedAt) || 0);
    if (id && at > 0) _loadCued = { id, at };
  } catch (_) {}
  let _cueStamp = null;                 // { entry, at }: a resumed queue's cued entry, saved elsewhere at ``at`` (ms)
  function _beginOfferCheck() {
    if (_offerCheck) return;
    clearTimeout(_offerWaitTimer); _offerWaitTimer = null;
    _offerCheck = _offerServerQueue().catch(() => {}).then(() => _offerCheckDone());
  }
  function setOfferSurface(fn) {
    _offerSurface = typeof fn === 'function' ? fn : null;
    if (!_offerSurface || _offerCheck || _offerWaitTimer) return;
    // Asked right away rather than 2.5 s after load, so the card is there at
    // first paint; a page still signing in asks once it is signed in.
    let tries = 0;
    const go = () => {
      _offerWaitTimer = null;
      if (_offerCheck) return;
      if (_qsyncSignedIn()) { _beginOfferCheck(); return; }
      if (++tries < 2400) _offerWaitTimer = setTimeout(go, 250);   // (10 min; then the 2.5 s path's rule: none)
      else _beginOfferCheck();
    };
    go();
  }
  // → a promise of the open offer (``queueOfferInfo``) or null once the page's
  // first check is done (at once while an offer is open).
  function whenQueueOffer() {
    if (_qsyncOffer) return Promise.resolve(_offerInfo());
    return _offerCheckP.then(() => _offerInfo());
  }
  // { who, changed, count, index, position, currentId, subsong } of an offer —
  // ``changed`` in ms since the epoch (the other device's save), ``position``
  // in seconds into the current entry, ``currentId`` its library id (the tune
  // number of a pinned tune in ``subsong``, else 0) — or null.
  function _offerInfo(o = _qsyncOffer) {
    if (!o || !o.q || !Array.isArray(o.q.ids) || !o.q.ids.length) return null;
    const q = o.q;
    const count = q.ids.length;
    const index = Math.max(0, Math.min(count - 1, Math.floor(Number(q.current_index)) || 0));
    const sid = typeof q.ids[index] === 'string' ? q.ids[index] : '';
    const m = /^(.*)~(\d+)$/.exec(sid);
    return { who: o.who, changed: Math.round((Number(q.changed) || 0) * 1000), count, index,
             position: Math.max(0, Number(q.position) || 0) / 1000,
             currentId: (m ? m[1] : sid) || null, subsong: m ? Number(m[2]) : 0 };
  }
  // The surface takes the offer (→ true: no toast), or not.
  function _surfaceTakes(offer) {
    if (!_offerSurface || _qsyncOffer) return false;
    let took = false;
    try { took = _offerSurface(_offerInfo({ q: offer.q, who: offer.who })) === true; } catch (_) { took = false; }
    if (!took) return false;
    if (_qsyncOffer) return true;         // (opened meanwhile, by the surface's own call)
    _qsyncOffer = { q: offer.q, who: offer.who, el: null };      // (no toast: el stays null)
    emit('queueoffer', { who: offer.who });
    return true;
  }
  // ``resumeQueueOffer()``: the queue is loaded and cued ("…Press Play."); true
  // when there was an offer to resume.  ``resumeQueueOffer({play: true})`` (a
  // click on Home's "▶ Resume"): a promise — 'playing' once the saved entry's
  // start has played (the element's play() resolved — _watchStart), 'cued'
  // when the browser refused it or it failed (the track stays loaded and
  // paused: Play plays it), or the click's activation was spent by the time
  // the tracks were in (Play starts it), 'none' when nothing was resumed or
  // another start took over.
  function resumeQueueOffer(opts) {
    const play = !!(opts && opts.play);
    if (!_qsyncOffer || _qsyncMovedOn()) return play ? Promise.resolve('none') : false;
    if (!play) { _applyServerQueue(_qsyncOffer.q); return true; }
    // Still inside the click: build / wake the audio graph while the gesture
    // counts (Safari / iOS), as a start from a row does.
    try {
      if (typeof _initAudioContext === 'function') _initAudioContext();
      if (typeof _xfPrime === 'function') _xfPrime();
      if (typeof ctx !== 'undefined' && ctx && ctx.state === 'suspended') ctx.resume().catch(() => {});
    } catch (_) {}
    return _applyServerQueue(_qsyncOffer.q, { play: true });
  }
  // The start "▶ Resume" made (start ``seq``): → a promise of 'playing' once
  // its play() resolved, 'cued' once the browser refused it or it failed
  // (_settleStart, from playTrack / the render recovery; a 'startfailed'),
  // 'none' once another start replaced it.  With no word after START_WATCH_MS
  // (and nothing still starting) it answers what the element shows: 'cued'
  // when paused, else 'playing'.
  const START_WATCH_MS = 30000;
  function _watchStart(seq) {
    if (_startWatch) _startWatch.fin('none');
    return new Promise((resolve) => {
      const w = { seq, timer: null };
      w.fin = (r) => {
        if (_startWatch !== w) return;
        _startWatch = null;
        clearTimeout(w.timer);
        resolve(r);
      };
      // (still starting — a long render, the render recovery: wait on)
      const due = () => {
        if (_playSeq === seq && audio.paused && _startStillRunning()) { w.timer = setTimeout(due, 5000); return; }
        w.fin(_playSeq !== seq ? 'none' : (audio.paused ? 'cued' : 'playing'));
      };
      w.timer = setTimeout(due, START_WATCH_MS);
      _startWatch = w;
    });
  }
  // Start ``seq``'s play() resolved (``ok``) or was refused / failed.  Once a
  // newer start than the watched one came, the watch ends with 'none'.
  function _settleStart(seq, ok) {
    const w = _startWatch;
    if (!w) return;
    if (_playSeq !== w.seq || seq > w.seq) w.fin('none');
    else if (seq === w.seq) w.fin(ok ? 'playing' : 'cued');
  }
  // (playTrack's own "starting" state, outside this region)
  function _startStillRunning() {
    try { return _isStarting(); } catch (_) { return false; }
  }
  // (emit's own look: a start that ended without reaching playTrack's play()
  // — the render recovery's or a restart's — says so on the bus)
  function _startSaw(evt, data) {
    if (!_startWatch) return;
    if (evt === 'statechange' && data && data.playing && trackId && _playSeq === _startWatch.seq) _startWatch.fin('playing');
    else if (evt === 'startfailed' && _playSeq === _startWatch.seq) _startWatch.fin('cued');
  }
  // May a start from here still play?  The click's transient activation (about
  // 5 s in the engines that have it); no such API: assumed so.
  function _gestureLive() {
    try {
      const ua = typeof navigator !== 'undefined' ? navigator.userActivation : null;
      return !ua || ua.isActive !== false;
    } catch (_) { return true; }
  }
  // The server's saved queue when it is worth offering here — { q, who } — or
  // null (none, this browser's own, older than this browser's, or the song
  // current here already; also null when the listener has moved on).
  async function _readServerQueueOffer() {
    let q = null;
    try {
      const r = await fetch(QSYNC_URL, { cache: 'no-store', credentials: 'same-origin' });
      if (r.status === 404 || r.status === 405) { _qsyncSupported = false; emit('queuesync', { supported: false }); return null; }
      if (!r.ok) return null;
      _qsyncSupported = true;
      emit('queuesync', { supported: true });
      q = await r.json().catch(() => null);
    } catch (_) { return null; }
    // Something was started since the page loaded: the listener has moved on.
    if (!q || !Array.isArray(q.ids) || !q.ids.length || _qsyncMovedOn()) return null;
    const changed = Number(q.changed);
    if (!(changed > 0)) return null;
    let own = 0, savedAt = 0;
    try { own = Number(localStorage.getItem(QSYNC_OWN_KEY)) || 0; } catch (_) {}
    try { savedAt = Number((JSON.parse(localStorage.getItem('sb_queue') || 'null') || {}).savedAt) || 0; } catch (_) {}
    if (Math.abs(changed - own) < 0.001) return null;  // this browser saved it
    if (changed * 1000 <= savedAt) return null;        // this browser's queue is newer
    // The same song is current here already: nothing worth resuming.
    const mine = _qsyncBody();
    if (mine && mine.ids[mine.current_index] === q.ids[q.current_index]) return null;
    let who = (typeof q.changed_by === 'string' && q.changed_by.trim()) ? q.changed_by.trim().slice(0, 60) : 'another device';
    if (who === _qsyncClient()) who = 'another browser';      // same app, same browser kind
    return { q, who };
  }
  async function _offerServerQueue() {
    if (_qsyncSupported === false || !queueSyncEnabled() || !_qsyncSignedIn()) return;
    let offer = await _readServerQueueOffer();
    if (!offer) return;
    // Home on screen: its card takes it — at once, not after the logo / guide.
    if (_surfaceTakes(offer) || _qsyncOffer) return;
    if (_offerGate) {
      try { await _offerGate(); } catch (_) { /* offered all the same */ }
      // (meanwhile: something started, the sync was turned off, or an offer is up)
      if (_qsyncMovedOn() || !queueSyncEnabled() || _qsyncOffer) return;
      // The other device may have played on while the guide was open: offer
      // the queue as it is now.
      offer = await _readServerQueueOffer();
      if (!offer || _qsyncOffer) return;
      if (_surfaceTakes(offer)) return;      // (Home came on screen meanwhile)
    }
    const { q, who } = offer;
    _qsyncOffer = { q, who, el: null };
    const el = Toast.action?.(`Resume the queue from ${who}?`, 'Resume', () => { resumeQueueOffer(); });
    if (_qsyncOffer) _qsyncOffer.el = el || null;
    emit('queueoffer', { who });
  }
  // Replace the queue with the server's: a plain list (no view behind it), the
  // current entry selected and started only by Play — at the saved position.
  // A start while the tracks load (a row double-click) wins: nothing changes.
  // ``play`` (resumeQueueOffer({play: true})): the entry is started there once
  // the tracks are in, while the click's activation lasts; else it stays cued.
  // → 'playing' | 'cued' | 'none'.
  async function _applyServerQueue(q, { play = false } = {}) {
    _clearQueueOffer();
    const seq0 = _playSeq;
    const want = q.ids.filter(x => typeof x === 'string').slice(0, 5000);
    const base = [...new Set(want.map(x => x.replace(/~\d+$/, '')))];
    let rows = [];
    try {
      const r = await fetch('/api/tracks/meta/batch', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ids: base }), credentials: 'same-origin',
      });
      if (r.ok) rows = await r.json();
    } catch (_) { /* reported below */ }
    const byId = new Map((Array.isArray(rows) ? rows : []).filter(t => t && t.id).map(t => [t.id, t]));
    const tracks = [];
    let idx = -1;
    want.forEach((sid, i) => {
      const m = /^(.*)~(\d+)$/.exec(sid);
      const t = byId.get(m ? m[1] : sid);
      if (!t) return;
      if (i === q.current_index) idx = tracks.length;
      const n = m ? Number(m[2]) : 0;
      tracks.push(n > 0 ? { ...t, subsong: n, subsongTotal: t.subsongs } : { ...t });
    });
    if (_playSeq !== seq0 || _qsyncStarted) return 'none';    // the listener started something meanwhile
    if (!tracks.length) { Toast.error('That queue\u2019s tracks are no longer in the library.'); return 'none'; }
    const at = idx >= 0 ? idx : 0;
    _clearSource();
    _setShuffleFlag(false);      // the saved list is already in play order
    queue = tracks;
    queueIdx = at;
    _played.add(queue[at]);
    const sec = idx >= 0 ? (Number(q.position) || 0) / 1000 : 0;
    _resumeAt = _placeAt(queue[at], sec);
    const stamp = Math.round((Number(q.changed) || 0) * 1000);
    _cueStamp = stamp > 0 ? { entry: queue[at], at: stamp } : null;
    _qsyncSent = '';
    // "▶ Resume": started as Play would start the cued entry (playPause), at
    // its place (``_resumeAt``).
    if (play && _gestureLive() && trackId !== queue[at].id && !_extAudio && !_stationMode) {
      _explicitPick = true;
      _playCurrent();              // start + queuechange + save + lookahead
      return _watchStart(_playSeq);
    }
    emit('queuechange', { queue, queueIdx });
    _emitCue();
    _saveQueueSoon();
    _saveQueuePos();             // (the other device's place, not one kept here before)
    // The shell names its own Play control (the phone's is in the mini player).
    const hint = (typeof window !== 'undefined' && window.__sbPlayHint) || 'Press Play.';
    Toast.ok(`Queue resumed \u2014 ${tracks.length} track${tracks.length === 1 ? '' : 's'}. ${hint}`);
    return 'cued';
  }
  // The queue's current entry while nothing is loaded yet (a queue restored
  // after a reload, or resumed from another device): what Play starts \u2014
  // playPause's own test.  null while a track is loaded or starting (trackId is
  // set at once), while radio owns the output (_extAudio; its takeover parks
  // the track — _parkForExternalAudio), or with no queue.
  function _cuedTrack() {
    if (_extAudio || _stationMode || audio.getAttribute('src')) return null;
    const cur = queue.length ? queue[Math.max(0, queueIdx)] : null;
    if (!cur || typeof cur !== 'object' || trackId === cur.id) return null;
    return cur;
  }
  // When the cued queue was saved (ms since the epoch), or null with nothing
  // cued: a resumed queue's — on the device that saved it (until a start
  // here); else, while the restored entry is cued and nothing has started on
  // this page, this browser's save as found at load; else its latest save.
  function _cuedSavedAt() {
    const c = _cuedTrack();
    if (!c) return null;
    if (_cueStamp && _cueStamp.entry === c) return _cueStamp.at;
    if (_loadCued && !_qsyncMovedOn() && c.id === _loadCued.id) return _loadCued.at;
    let at = 0;
    try { at = Number((JSON.parse(localStorage.getItem('sb_queue') || 'null') || {}).savedAt) || 0; } catch (_) {}
    return at || null;
  }
  // \u2026and where Play starts it (a resumed queue's saved position), in seconds.
  function _cuedSec() {
    const c = _cuedTrack();
    return (c && _resumeAt && _resumeAt.entry === c) ? _resumeAt.sec : 0;
  }
  // Tells the player bar / mini player what Play would start ('cue' {track, sec}).
  function _emitCue() {
    const track = _cuedTrack();
    if (track) emit('cue', { track, sec: _cuedSec() });
  }
  // After first paint, off the critical path — unless a surface (Home) asked
  // first (setOfferSurface; it waits for the sign-in itself).
  setTimeout(() => { if (!_offerCheck && !_offerWaitTimer) _beginOfferCheck(); }, 2500);

  function _clearSource() {
    _srcGen++;
    _extendP = null;
    _src = null;
    _srcMode = 'ordered';
    _srcTotal = null;
    _srcEnded = false;
    _origQueue = null;
    _origIdx = -1;
    _origIds = null;
    _backP = null;
    _shufExtras = new Set();
    _played = new WeakSet();
  }

  function _setShuffleFlag(v) {
    v = !!v;
    if (shuffle === v) return;
    shuffle = v;
    emit('shufflechange', { shuffle });
  }

  // Upcoming tracks the listener queued by hand — they survive a re-deal.
  function _manualUpcoming() {
    return queue.slice(queueIdx + 1).filter(t => t && _manual.has(t));
  }

  // Re-deal what plays AFTER the current track: everything in the context that
  // has not played yet, in random order.  The current track keeps playing and
  // what already played stays behind it.
  function _shuffleUpcoming() {
    if (!queue.length || queueIdx < 0 || _radioActive) return;
    const cur = queue[queueIdx];
    if (_src && _src.shuffle) {
      // View-backed: upcoming = a fresh seeded permutation of the ENTIRE result
      // set, pulled page by page.  Remember where ordered play had got to so
      // un-shuffle can pick the list back up from there.
      if (_srcMode === 'ordered') _ordResume = _orderedResumePoint();
      if (!_src.ordered && !_origIds) {           // (pending ids = the list is already on file)
        _origQueue = queue.slice();
        _origIdx = queueIdx;
      }
      _srcGen++;
      _extendP = null;
      _srcMode = 'shuffled';
      _seed = _newSeed();
      _shufNext = 0;
      _srcEnded = false;
      queue = queue.slice(0, queueIdx + 1).concat(_manualUpcoming());
      const replay = _shuffleReplaysPlayed();
      _shufExtras = new Set(queue
        .filter((t, i) => t && (i >= queueIdx || (!replay && _played.has(t))))
        .map(t => t.id));
      emit('queuechange', { queue, queueIdx });
      _saveQueueSoon();
      _ensureLookahead();
      return;
    }
    // Plain array: [what already played…, current, …everything else in random
    // order] — a click with shuffle already on has played nothing, so that is
    // simply the current track followed by the whole rest of the list.
    _origQueue = queue.slice();
    _origIdx = queueIdx;
    _origIds = null;
    const keep = !_shuffleReplaysPlayed();
    const isBehind = (t, i) => keep && i !== queueIdx && t && typeof t === 'object' && _played.has(t);
    // Tracks queued by hand to play NEXT keep their place, as in a view-backed deal.
    const mine = new Set(_manualUpcoming().filter(t => !(keep && _played.has(t))));   // (a played one goes behind)
    const behind = queue.filter(isBehind);                       // one pass each — a plain
    const rest = queue.filter((t, i) => i !== queueIdx && !isBehind(t, i) && !mine.has(t));   // queue can be thousands of rows
    queue = [...behind, cur, ...mine, ..._shuffleInPlace(rest)];
    queueIdx = behind.length;
    emit('queuechange', { queue, queueIdx });
    _saveQueueSoon();
  }

  // The pre-shuffle list as track objects, from the ids that survived a reload:
  // objects still in the queue first (a playlist may hold one track twice, so
  // they are handed out in order), the rest — rows a view-backed deal replaced —
  // from the server when ``fetchMissing``.  ``done`` runs synchronously when
  // nothing has to be fetched.
  function _rowsForOrigIds(fetchMissing, done) {
    const ids = _origIds || [];
    const local = new Map();
    for (const t of queue) {
      if (!t || !t.id) continue;
      const l = local.get(t.id);
      if (l) l.push(t); else local.set(t.id, [t]);
    }
    const build = (extra) => ids.map((id) => {
      const l = local.get(id);
      if (l && l.length) return l.length > 1 ? l.shift() : l[0];
      return extra.get(id);
    }).filter(Boolean);
    const missing = fetchMissing ? [...new Set(ids.filter(id => !local.has(id)))] : [];
    if (!missing.length) { done(build(new Map())); return; }
    const gen = _srcGen;
    fetch('/api/tracks/meta/batch', {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ids: missing }),
    }).then((r) => { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
      .then((list) => {
        if (gen !== _srcGen) return;              // the queue moved on meanwhile
        // Full Track records come back; the queue holds list rows — drop the one
        // heavy extra field (the similarity embedding) before they are persisted.
        const extra = new Map((Array.isArray(list) ? list : []).map((t) => {
          const { embedding, ...row } = t;
          return [row.id, row];
        }));
        done(build(extra));
      })
      .catch(() => {});
  }

  // Shuffle switched off: put the upcoming tracks back in list order.
  function _unshuffleUpcoming() {
    if (!queue.length || queueIdx < 0 || _radioActive) return;
    const cur = queue[queueIdx];
    if (_src && _srcMode === 'shuffled' && _src.ordered) {
      // Resume the view's own order from where ordered play left off.
      _srcGen++;
      _extendP = null;
      _srcMode = 'ordered';
      _ordNext = _ordResume;
      _srcEnded = false;
      _origQueue = null;
      queue = queue.slice(0, queueIdx + 1).concat(_manualUpcoming());
      emit('queuechange', { queue, queueIdx });
      _saveQueueSoon();
      _ensureLookahead();
      return;
    }
    if (_src && _srcMode === 'shuffled') {
      // No ordered paging for this view (client-sorted / capped list): its list
      // order is the rows it had loaded.  The dealt tracks came from the server
      // as NEW objects, so match by id — history stays, then whatever the
      // listener queued by hand, then the list from the row after where ordered
      // play left off (minus anything the shuffle already played).
      _srcGen++;
      _extendP = null;
      _srcMode = 'ordered';
      _srcEnded = true;
      const apply = (orig) => {
        const head = queue.slice(0, queueIdx + 1).concat(_manualUpcoming());
        const have = new Set(head.map(t => t && t.id));
        const rest = orig.slice(Math.max(_origIdx, -1) + 1)
          .filter(t => t && !have.has(t.id));
        queue = head.concat(rest);
        _origQueue = null;
        _origIds = null;
        emit('queuechange', { queue, queueIdx });
        _saveQueueSoon();
      };
      if (_origQueue) apply(_origQueue);
      else if (_origIds) _rowsForOrigIds(true, apply);      // reloaded since: rows come back by id
      else { emit('queuechange', { queue, queueIdx }); _saveQueueSoon(); }
      return;
    }
    if (!_origQueue && _origIds) {
      // Reloaded since shuffle went on: the list's ORDER survived as ids, and a
      // plain array still holds every track — put the objects back in that order.
      _rowsForOrigIds(false, (rows) => { _origQueue = rows; });
      _origIds = null;
    }
    if (!_origQueue) return;       // nothing to restore — keep the order as is
    // Tracks are the same object refs, so identity tells us what was removed
    // from / added to the queue while it was shuffled.
    const live = new Set(queue);
    const orig = new Set(_origQueue);
    const restored = _origQueue.filter(t => live.has(t));
    const added = queue.filter(t => !orig.has(t) && t !== cur);
    let at = restored.indexOf(cur);
    if (at < 0) {                  // current track came from the server shuffle
      at = Math.min(Math.max(_origIdx, -1) + 1, restored.length);
      restored.splice(at, 0, cur);
    }
    queue = restored.concat(added);
    queueIdx = at;
    _origQueue = null;
    emit('queuechange', { queue, queueIdx });
    _saveQueueSoon();
  }

  // opts.source  — queue-source descriptor: the queue is a window over a larger
  //                server-side list (see "Queue model" above).  ``source.offset``
  //                is the ordered position of ``tracks[0]``.
  // opts.shuffle — true: switch shuffle ON and start on a RANDOM track
  //                ("Shuffle all").  Otherwise the track at ``startIdx`` plays
  //                first and, if shuffle is already on, everything after it is
  //                shuffled.
  // The element let go of its source with the queue emptied (setQueue([]), the
  // last entry removed): nothing is loaded any more — trackId / _track and the
  // cued place go, as a park does (_parkForExternalAudio, _cueAfterStop).  The
  // stale trackId made playPause's "no source" branch take the same track,
  // added again, for the one already loaded: Play did nothing.
  function _forgetLoaded() {
    trackId = null;
    _track = null;
    _resumeSeek = null;
    _cueStamp = null;
  }
  function setQueue(tracks, startIdx = 0, opts = {}) {
    // Guard: empty queue must not call playTrack(undefined) — that would
    // dereference `.id` / `.duration` on `undefined` and crash playback for
    // the rest of the session.  Treat empty as a clear: pause the element
    // and emit the queuechange so listeners (queue panel, mini-player) can
    // render the empty state.
    if (!tracks || !tracks.length) {
      _clearSource();
      queue    = [];
      queueIdx = -1;
      _resumeAt = null;              // (no entry left to resume)
      _cancelCrossfade();
      // A station owns the element (desktop _stationMode, the phone's radio
      // _extAudio): clearing the queue clears the queue only — the station
      // plays on, its key keeps showing ❚❚.
      if (_stationMode || _extAudio) {
        emit('queuechange', { queue, queueIdx });
        _emitCue();
        _saveQueueSoon();
        return;
      }
      try { audio.pause(); } catch (_) {}
      audio.removeAttribute('src');
      _abandonStart();               // (a start still awaiting never plays the cleared track)
      _forgetLoaded();               // (nothing loaded: the same track added again + Play plays it)
      emit('queuechange', { queue, queueIdx });
      // Stopped: the element's own 'pause' says nothing to the UI, so the Play
      // key, the OS media controls and every other 'statechange' listener are
      // told here — a queue cleared mid-play left the key showing ❚❚.  (Not
      // while the phone's radio owns the output: it plays on.)
      if (!_extAudio) {
        emit('statechange', { playing: false });
        try {
          if (typeof navigator !== 'undefined' && navigator.mediaSession) navigator.mediaSession.playbackState = 'none';
        } catch (_) { /* not supported */ }
      }
      _saveQueueSoon();
      return;
    }
    // Same array handed back = "jump to this row of the current queue" (queue
    // panel click).  Keep the source / play order intact.
    if (tracks === queue && !opts.source && !opts.shuffle) {
      queueIdx = Math.max(0, Math.min(queue.length - 1, startIdx | 0));
      _explicitPick = opts.explicit !== false;   // (a row the listener clicked: a failure is reported, not skipped)
      _autoplayHeld = false;
      _playCurrent();
      return true;
    }

    // "Play all" / "Shuffle all" of rows none of which plays through (offline
    // — see _offlineSkip —, reported broken, short): read on from the server
    // past them when the list can be paged, else say so and leave the current
    // queue alone.
    const _srcOpt = opts.source && typeof opts.source === 'object' ? opts.source : null;
    if ((opts.shuffle || opts.explicit === false)
        && !(opts.shuffle && _srcOpt && _srcOpt.shuffle)) {
      const arr = Array.isArray(tracks) ? tracks : Array.from(tracks);
      const from = opts.shuffle ? 0 : Math.max(0, Math.min(arr.length - 1, startIdx | 0));
      let any = false;
      for (let i = from; i < arr.length && !any; i++) any = !_skipsDealt(arr[i]);
      if (!any) {
        if (!opts.shuffle && _srcOpt && _srcOpt.ordered) {
          return playSource(_srcOpt, { offset: (Number(_srcOpt.offset) || 0) + arr.length, explicit: false });
        }
        _startAllOffline = true;
        emit('offlinequeue', { reasons: _skipReasons(arr, from) });
        return false;
      }
    }
    _startAllOffline = false;

    _clearSource();
    const src = opts.source && typeof opts.source === 'object' ? opts.source : null;
    _explicitPick = !opts.shuffle && opts.explicit !== false;   // a row the listener chose (not "play / shuffle all")
    if (opts.shuffle && !(src && src.shuffle)) _setShuffleFlag(true);   // playSource sets it once it has a page
    const wantShuffle = (shuffle || !!opts.shuffle) && !_radioActive;

    if (opts.shuffle && src && src.shuffle) {
      // "Shuffle all" on a view-backed list: even the FIRST track must come
      // from the whole result set, so don't start from the rows at hand.
      return playSource(src, { shuffle: true });
    }

    queue    = Array.isArray(tracks) ? tracks.slice() : Array.from(tracks);
    queueIdx = Math.max(0, Math.min(queue.length - 1, startIdx | 0));
    _oneOff = !!opts.oneOff;              // (a single tune on its own: no autoplay after it)
    _autoplayHeld = false;                // (a play the listener started)
    if (opts.shuffle) {
      // A random first track — one that can play right now (see _offlineSkip).
      const ok = [];
      queue.forEach((t, i) => { if (!_skipsDealt(t)) ok.push(i); });
      queueIdx = ok.length ? ok[Math.floor(Math.random() * ok.length)]
                           : Math.floor(Math.random() * queue.length);
    } else if (!_explicitPick && _skipsDealt(queue[queueIdx])) {
      // "Play all" from a row whose drive is offline: start at the next one that plays.
      const j = _nextPlayable(queueIdx);
      if (j >= 0) queueIdx = j;
    }

    if (src) {
      const base = Number(src.offset) || 0;
      _src = { ordered: src.ordered || null, shuffle: src.shuffle || null,
               total: typeof src.total === 'number' ? src.total : null,
               label: src.label || '' };
      _srcMode = 'ordered';
      _srcTotal = _src.total;
      _ordNext = base + queue.length;
      _ordResume = base + queueIdx + 1;
      if (_src.ordered) _notePositions(queue, base);
      _srcEnded = !_src.ordered || (_srcTotal != null && _ordNext >= _srcTotal);
    }

    _startTrack(queue[queueIdx]);
    if (wantShuffle && (queue.length > 1 || _src)) {
      _shuffleUpcoming();                 // emits queuechange + saves + extends
    } else {
      emit('queuechange', { queue, queueIdx });
      _saveQueueSoon();
      _ensureLookahead();
    }
    return true;
  }

  // Start playing a view-backed list WITHOUT having its rows at hand (a windowed
  // list may have evicted them) — the first page comes straight from the source.
  //   opts.shuffle — switch shuffle ON; the first track is then drawn from the
  //                  whole result set ("Shuffle all").
  //   opts.offset  — start at this ORDERED position; that row plays first and, if
  //                  shuffle is on, everything after it is shuffled.
  //   opts.rows    — the view's loaded rows, for a source with no ``ordered`` spec.
  // Resolves true once playback started, false if it could not start, and null
  // if a newer setQueue / playSource superseded it (callers must not report that
  // as an error).
  async function playSource(source, opts = {}) {
    if (!source || typeof source !== 'object') return false;
    // Supersede any in-flight extension, but keep the live queue's source until
    // the new first page has actually landed (a failed fetch must not strand it).
    const gen = ++_srcGen;
    _extendP = null;
    _oneOff = false;                      // (a list play)
    _autoplayHeld = false;
    const pinned = opts.offset != null;
    _explicitPick = pinned && opts.explicit !== false;
    const startOff = pinned ? Math.max(0, Number(opts.offset) || 0) : 0;
    const wantShuffle = (shuffle || !!opts.shuffle) && !_radioActive;
    const mode = (!pinned && wantShuffle && source.shuffle) ? 'shuffled' : 'ordered';
    const desc = { ordered: source.ordered || null, shuffle: source.shuffle || null,
                   total: typeof source.total === 'number' ? source.total : null,
                   label: source.label || '' };
    const seed = _newSeed();
    let page;
    // (A row the listener picked plays even when it can't — and says why; Play
    // all / Shuffle all start with a track that can play right now.)
    try { page = await _firstPage(desc, mode, startOff, seed, !_explicitPick); }
    catch (_) {
      if (gen !== _srcGen) return null;   // a superseded request that ALSO failed is still not a failure
      _startAllOffline = false;           // (a failure, not "everything is offline")
      return false;
    }
    if (gen !== _srcGen) return null;              // superseded by a newer request — not a failure
    if (!page.tracks.length) {
      // Every track of the list is on a drive / share that is offline right now
      // (an ordered list read to its end, or a shuffle that dealt nothing).
      // (Or nothing could play as far as the first page read on.)
      _startAllOffline = !_explicitPick && _pagePassedBy(page)
        && (page.ended === true || page.ended === false
            || (mode === 'shuffled' && page.total != null
                && (page.offset || 0) + Q_PAGE >= page.total));
      if (_startAllOffline) emit('offlinequeue', { reasons: [] });
      return false;
    }
    _startAllOffline = false;
    if (opts.shuffle) _setShuffleFlag(true);       // only now: a failed start must not light the button
    // A list with no ordered endpoint gets its list order back (shuffle off)
    // from the rows the view had — which only the caller can supply.
    _origQueue = (mode === 'shuffled' && !desc.ordered && Array.isArray(opts.rows))
      ? opts.rows.slice() : null;
    _origIdx = -1;
    _origIds = null;
    _shufExtras = new Set();
    _src = desc;
    _srcMode = mode;
    _seed = seed;
    _srcTotal = page.total != null ? page.total : desc.total;
    const first = page.offset != null ? page.offset : startOff;
    _ordNext   = mode === 'ordered'  ? (page.next != null ? page.next : first + Q_PAGE) : 0;
    _shufNext  = mode === 'shuffled' ? (page.next != null ? page.next : first + Q_PAGE) : 0;
    if (mode === 'ordered') _notePositions(page.tracks, first);
    const firstPos = mode === 'ordered' ? _ordPos.get(page.tracks[0]) : undefined;
    _ordResume = mode === 'ordered'  ? (firstPos != null ? firstPos : first) + 1 : 0;
    _srcEnded = _pageWasLast(page.tracks, _srcTotal, first, Q_PAGE, mode, page.ended);
    queue = page.tracks;
    queueIdx = 0;
    _startTrack(queue[0]);
    if (mode === 'ordered' && wantShuffle) {
      _shuffleUpcoming();                 // chosen row first, the rest shuffled
    } else {
      emit('queuechange', { queue, queueIdx });
      _saveQueueSoon();
      _ensureLookahead();
    }
    return true;
  }

  // "Undo clear": the queue together with its play-order state.  Going back
  // through setQueue() would drop the source and re-deal a shuffled order.
  function snapshotQueue() {
    return {
      queue: queue.slice(), queueIdx, src: _src, mode: _srcMode, seed: _seed,
      ordNext: _ordNext, ordResume: _ordResume,
      shufNext: _shufNext, total: _srcTotal, ended: _srcEnded,
      origQueue: _origQueue ? _origQueue.slice() : null, origIdx: _origIdx,
      origIds: _origIds ? _origIds.slice() : null, extras: [..._shufExtras],
      played: queue.filter(t => t && typeof t === 'object' && _played.has(t)),
    };
  }
  // Puts a snapshotQueue() result back and plays its current track.
  function restoreQueue(snap) {
    if (!snap || !Array.isArray(snap.queue) || !snap.queue.length) return false;
    _clearSource();
    queue = snap.queue.slice();
    queueIdx = Math.max(0, Math.min(queue.length - 1, snap.queueIdx | 0));
    if (snap.src) {
      _src = snap.src;
      _srcMode = snap.mode === 'shuffled' ? 'shuffled' : 'ordered';
      _seed = snap.seed;
      _ordNext = snap.ordNext; _ordResume = snap.ordResume;
      _shufNext = snap.shufNext;
      _srcTotal = snap.total;
      _srcEnded = !!snap.ended;
    }
    _origQueue = snap.origQueue ? snap.origQueue.slice() : null;
    _origIdx = snap.origIdx;
    _origIds = snap.origIds ? snap.origIds.slice() : null;
    _shufExtras = new Set(snap.extras || []);
    (snap.played || []).forEach(t => _played.add(t));
    _playCurrent();
    _reconcileShuffle();          // shuffle may have been toggled while it was empty
    return true;
  }

  // opts.auto — queued by the app itself (Radio Mode's mix), not picked by the
  //             listener: it goes right AFTER the current track, behind earlier
  //             auto tracks, and a later re-deal may replace it.
  function addToQueue(track, opts = {}) {
    if (!opts.auto) _oneOff = false;      // (the listener made it a queue)
    if (track && typeof track === 'object') {
      if (opts.auto) _auto.add(track); else _manual.add(track);
      if (track.id) _shufExtras.add(track.id);
    }
    if (opts.auto) {
      // Behind the LAST mix track still ahead (a hand-queued "play next" may sit
      // in between), else right after the current track.
      // Behind everything the listener or the radio already lined up next —
      // never in front of a hand-queued "play next".
      let at = queueIdx + 1;
      while (at < queue.length && (_auto.has(queue[at]) || _manual.has(queue[at]))) at++;
      queue = [...queue.slice(0, at), track, ...queue.slice(at)];
    } else {
      queue = [...queue, track];
    }
    emit('queuechange', { queue, queueIdx });
    _saveQueueSoon();
  }

  // Several tracks, in order — the same as addToQueue for each, with one copy of
  // the queue and one queuechange (adding thousands one by one copied the queue
  // and re-rendered the queue panel per track).  With opts.auto each goes behind
  // what is already lined up next, exactly as one by one.
  function addAllToQueue(tracks, opts = {}) {
    const list = Array.from(tracks || []);
    if (!list.length) return;
    if (!opts.auto) _oneOff = false;      // (the listener made it a queue)
    const q = opts.auto ? queue.slice() : null;
    for (const track of list) {
      if (track && typeof track === 'object') {
        if (opts.auto) _auto.add(track); else _manual.add(track);
        if (track.id) _shufExtras.add(track.id);
      }
      if (q) {                      // (each placed as addToQueue would, on one copy)
        let at = queueIdx + 1;
        while (at < q.length && (_auto.has(q[at]) || _manual.has(q[at]))) at++;
        q.splice(at, 0, track);
      }
    }
    queue = q || [...queue, ...list];
    emit('queuechange', { queue, queueIdx });
    _saveQueueSoon();
  }

  // The radio mix that is actually UP NEXT: the run of mix / hand-queued rows
  // right after the current track.  A mix row the listener dragged far down the
  // queue must not count, or the radio would think it still has plenty queued.
  function _autoUpcoming() {
    const out = [];
    for (let i = queueIdx + 1; i < queue.length; i++) {
      const t = queue[i];
      if (_auto.has(t)) out.push(t);
      else if (!_manual.has(t)) break;
    }
    return out;
  }

  // A NEW Radio Mode session: drop what an earlier mix left ahead, so the new
  // seed's mix plays next and the refill counter starts from zero.
  function clearAutoUpcoming() {
    const keep = queue.filter((t, i) => i <= queueIdx || !(t && _auto.has(t)));
    if (keep.length === queue.length) return;
    // Like removeFromQueue: a mix row that never played is an ordinary member of
    // the shuffle pass again (unless the same track is still queued elsewhere).
    const kept = new Set(keep.map(t => t && t.id));
    for (const t of queue) {
      if (t && t.id && !kept.has(t.id) && !_played.has(t)) _shufExtras.delete(t.id);
    }
    queue = keep;
    emit('queuechange', { queue, queueIdx });
    _saveQueueSoon();
  }

  // Insert right after the currently-playing track (front when nothing plays)
  // so the "Play next" action jumps the queue without disturbing what's on.
  function playNext(track) {
    _oneOff = false;                      // (the listener made it a queue)
    const at = queueIdx >= 0 ? queueIdx + 1 : 0;
    if (track && typeof track === 'object') {
      _manual.add(track);
      if (track.id) _shufExtras.add(track.id);
    }
    queue = [...queue.slice(0, at), track, ...queue.slice(at)];
    emit('queuechange', { queue, queueIdx });
    _saveQueueSoon();
  }

  // A queued package of an online collection opened into its tunes (the
  // entry became the first one): the others follow it, in the archive's
  // order — those not queued already.  Like "Play next", outside the shuffle
  // order.  Returns how many went in.
  function insertAfterTrack(id, tracks) {
    let at = -1;
    for (let i = Math.max(0, queueIdx); i < queue.length; i++) {
      if (queue[i] && queue[i].id === id) { at = i; break; }
    }
    if (at < 0) at = queue.findIndex(t => t && t.id === id);
    if (at < 0 || !Array.isArray(tracks)) return 0;
    const have = new Set(queue.map(t => t && t.id));
    const add = tracks.filter(t => t && t.id && !have.has(t.id));
    if (!add.length) return 0;
    for (const t of add) { _manual.add(t); _shufExtras.add(t.id); }
    queue = [...queue.slice(0, at + 1), ...add, ...queue.slice(at + 1)];
    emit('queuechange', { queue, queueIdx });
    _saveQueueSoon();
    return add.length;
  }

  // Returns what reinsertInQueue() needs to put the entry back (undefined when
  // there was no entry ``idx``).
  function removeFromQueue(idx) {
    if (idx < 0 || idx >= queue.length) return;
    const wasCurrent = (idx === queueIdx);
    const gone = queue[idx];
    const rec = { track: gone, current: wasCurrent, extra: !!(gone && gone.id && _shufExtras.has(gone.id)),
                  successor: null };
    queue = queue.filter((_, i) => i !== idx);
    // Taken out before it played: it is an ordinary member of the shuffle pass
    // again (queuing it by hand had marked it "plays outside the order").
    if (gone && gone.id && !wasCurrent && !(typeof gone === 'object' && _played.has(gone))
        && !queue.some(t => t && t.id === gone.id)) {
      _shufExtras.delete(gone.id);
    }
    if (idx < queueIdx) {
      queueIdx = queueIdx - 1;
    } else if (wasCurrent) {
      // Currently playing track removed — pause the element so the
      // now-deleted track doesn't keep playing while the UI shows the
      // next entry as "current".  Then either swap to the new track at
      // the same slot (so removing track N starts track N+1) or clear
      // playback entirely if the queue is now empty.
      _cancelCrossfade();
      try { audio.pause(); } catch (_) {}
      if (queue.length === 0) {
        queueIdx = -1;
        audio.removeAttribute('src');
        _abandonStart();             // (a start still awaiting never plays the removed track)
        _forgetLoaded();             // (the same track added again + Play plays it)
        emit('statechange', { playing: false });
        emit('queuechange', { queue, queueIdx });
        _saveQueueSoon();
        return rec;
      }
      queueIdx = Math.min(queueIdx, queue.length - 1);
      // Property: after this call, the current track is in the queue
      // (we just loaded queue[queueIdx]) — satisfies the invariant.
      _startTrack(queue[queueIdx]);
      rec.successor = queue[queueIdx];
    }
    emit('queuechange', { queue, queueIdx });
    _saveQueueSoon();
    return rec;
  }

  // Undo of removeFromQueue(): ``rec`` (its result) goes back in at ``at``.
  // The entry that was playing plays again (from its start) — while what its
  // removal started is still the current one; otherwise what plays now keeps
  // playing and its marker follows it.
  function reinsertInQueue(at, rec) {
    if (!rec || !rec.track) return false;
    const replay = rec.current && (rec.successor ? queue[queueIdx] === rec.successor : queueIdx < 0);
    at = Math.max(0, Math.min(queue.length, at | 0));
    queue = [...queue.slice(0, at), rec.track, ...queue.slice(at)];
    if (rec.extra && rec.track.id) _shufExtras.add(rec.track.id);
    if (replay) {
      queueIdx = at;
      _playCurrent();                 // (emits queuechange, saves)
      return true;
    }
    if (queueIdx >= at) queueIdx++;
    emit('queuechange', { queue, queueIdx });
    _saveQueueSoon();
    return true;
  }

  function moveInQueue(fromIdx, toIdx) {
    if (fromIdx < 0 || fromIdx >= queue.length) return;
    if (toIdx   < 0 || toIdx   >= queue.length) return;
    if (fromIdx === toIdx) return;
    const newQueue = [...queue];
    const [moved] = newQueue.splice(fromIdx, 1);
    newQueue.splice(toIdx, 0, moved);
    // Adjust queueIdx to follow the currently playing track
    if (queueIdx === fromIdx) {
      queueIdx = toIdx;
    } else if (fromIdx < queueIdx && toIdx >= queueIdx) {
      queueIdx = queueIdx - 1;
    } else if (fromIdx > queueIdx && toIdx <= queueIdx) {
      queueIdx = queueIdx + 1;
    }
    queue = newQueue;
    emit('queuechange', { queue, queueIdx });
    _saveQueueSoon();   // persist reorders like every other queue mutation
  }

  // Shuffle is a property of WHAT IS QUEUED NEXT, not of how "next" picks: turning
  // it on re-deals everything after the current track from the whole context
  // (server-side for a view-backed queue), turning it off restores list order.
  // Returns the new state synchronously (callers paint their button from it).
  function toggleShuffle() {
    // Radio Mode plays its own curated order; a lit shuffle button that does
    // nothing (and would throw the mix away when radio stops) is worse than a
    // refusal — callers check ``radioActive`` to tell the listener why.
    if (_radioActive) return shuffle;
    shuffle = !shuffle;
    if (shuffle) _shuffleUpcoming(); else _unshuffleUpcoming();
    emit('shufflechange', { shuffle });
    _saveQueueSoon();
    return shuffle;
  }
  // RadioMode tells the player a curated-radio session is (in)active so queue
  // advance follows the radio's order regardless of the shuffle toggle (and a
  // view-backed queue stops extending — the radio refills the queue itself).
  function setRadioActive(v) {
    const was = _radioActive;
    _radioActive = !!v;
    if (_radioActive) { _oneOff = false; _autoplayHeld = false; }   // (a radio runs: its own refills)
    // Radio over → the toggle takes effect again, whichever way it was left.
    if (was && !_radioActive) _reconcileShuffle();
  }

  // Make the upcoming order agree with the shuffle flag.  The two drift apart
  // while a radio session suspends shuffle (the toggle is refused meanwhile),
  // and a reload in that state restores the mismatch.
  function _reconcileShuffle() {
    if (_radioActive || !queue.length || queueIdx < 0) return;
    const dealt = (!!_src && _srcMode === 'shuffled') || !!_origQueue;
    if (shuffle && !dealt) _shuffleUpcoming();
    else if (!shuffle && dealt) _unshuffleUpcoming();
  }
  // Mobile: suspend/resume the shared element while a dedicated radio element
  // owns audio output.  See ``_extAudio`` for the full rationale.
  function suspendForExternalAudio(v) {
    _extAudio = !!v;
    if (_extAudio) _cancelCrossfade();   // (the output went elsewhere: no tail fading on here)
    if (_extAudio) _noteStart();     // the phone's radio took the output
    if (_extAudio) _parkForExternalAudio();
    if (_extAudio && replayGain) replayGain.gain.value = 1.0;   // (routeExternalAudio's listener)
    // Back to the library: its track's gain again (routeExternalAudio held it
    // at 1 — also for a tune-in that never went live and left the track loaded).
    if (!_extAudio) { try { _applyReplayGain(_track); } catch (_) { /* never fatal */ } }
    if (!_extAudio) _emitCue();      // (the parked entry is what Play starts now)
  }
  // The phone's radio is about to detach this element (it clears ``src`` once
  // the station plays): the track loaded here is PARKED like a queue restored
  // after a reload — nothing loaded (trackId / _track cleared), the queue's
  // current entry cued (``_cuedTrack``) at the place it had reached
  // (``_resumeAt``; not when that entry isn't the track that played, or the
  // track was at its end).  So Play after the station stops starts that entry
  // there, where it used to do nothing (playPause saw no source and the old
  // trackId on the entry).  The desktop's playStation parks the same way, so
  // its Play after a station also resumes the entry at its place.
  // A second station (already parked) changes nothing.
  function _parkForExternalAudio() {
    if (!trackId) return;
    const entry = queue.length ? queue[Math.max(0, queueIdx)] : null;
    const same = !!entry && typeof entry === 'object' && !!_track && (entry === _track
      || (entry.id === _track.id && (entry.subsong ?? null) === (_track.subsong ?? null)));
    // (a resumed entry still loading has its place in _resumeSeek, not yet on
    // the element: keep that, or the station would cost it and the next queue
    // save would write 0 over the other device's place)
    const pending = (_resumeSeek && _resumeSeek.seq === _playSeq) ? (Number(_resumeSeek.sec) || 0) : 0;
    const sec = same ? Math.max(Number(_currentTime()) || 0, pending) : 0;
    const len = Number(entry && entry.duration) || 0;
    _resumeAt = (same && sec > 1 && !(len > 0 && sec >= len - 1)) ? { entry, sec } : null;
    trackId = null;
    _track = null;
    _saveQueuePos();               // (a reload after the station resumes it there too)
  }

  // ── Stop after this track (the sleep timer's "End of this track") ────────
  // Armed (setStopAtEnd, outside this region), the playing track plays to its
  // end and playback stops there: no crossfade or gapless preload starts,
  // Repeat-One doesn't play it again, an endless tune goes back to its own
  // length.  A track started meanwhile (Next, a click) is the one that stops.
  let _stopAtEnd = false;
  function _armStopAtEnd(on) { _stopAtEnd = !!on; }
  // What the end of the playing track does ('ended'): 'stop' (stop after this
  // track), 'repeat' (Repeat-One), 'advance' (on to the next entry) or 'end'
  // (nothing left to play).
  function _endAction() {
    if (_stopAtEnd) return 'stop';
    if (repeatMode === 'one') return 'repeat';
    if (repeatMode === 'all' || _hasNextTrack()) return 'advance';
    return 'end';
  }
  // The queue ran out ('end' above): what plays on.  ``setQueueEndProvider(fn)``
  // registers ``fn(lastTrack, {signal}) → Promise<{tracks, label} | null>``
  // (app.js: autoplay — radio_session.js ``autoplayProvider``).  Its tracks go
  // in as the app's own picks (``auto`` rows, after the last track) and play
  // on — as do rows queued meanwhile (a refill that landed, an Add to queue);
  // nothing playable after the last track, null, a throw, or no answer within
  // QUEUE_END_WAIT_MS (the signal aborts) → it stops as it always did.  The
  // Play key says "stopped" while the provider is asked.  Never for a station
  // (its stream has no queue end), and a start meanwhile (a click, a station,
  // Play on the ended track) wins: nothing is added.  Emits 'queueend'
  // {track, continued, label}.
  const QUEUE_END_WAIT_MS = 4000;
  let _queueEndProvider = null;
  function setQueueEndProvider(fn) { _queueEndProvider = typeof fn === 'function' ? fn : null; }
  // The radio's STOP (app.js, the phone's Now Playing): no autoplay at the
  // queue's end until the listener plays again (playPause, a list, a pick).
  function holdAutoplay() { _autoplayHeld = true; }
  async function _queueEndStep(lastTrack) {
    const stop = () => {
      emit('queueend', { track: lastTrack || null, continued: false, label: '' });
      return false;
    };
    emit('statechange', { playing: false });
    if (!_queueEndProvider || _stationMode || _extAudio) return stop();
    // (a tune played on its own, or the radio's STOP pressed since the last play:
    // the queue just ends — unless a radio still runs: it goes on with its own)
    if ((_oneOff || _autoplayHeld) && !_radioActive) return stop();
    const seq = _playSeq;
    const ac = typeof AbortController === 'function' ? new AbortController() : null;
    let timer = null, res = null;
    try {
      res = await Promise.race([
        Promise.resolve().then(() => _queueEndProvider(lastTrack || null, { signal: ac ? ac.signal : undefined })),
        new Promise((resolve) => { timer = setTimeout(() => { try { ac && ac.abort(); } catch (_) {} resolve(null); }, QUEUE_END_WAIT_MS); }),
      ]);
    } catch (_) {
      res = null;
    } finally {
      clearTimeout(timer);
    }
    // Something else started while the provider was asked: leave it be.
    if (seq !== _playSeq || _stationMode || _extAudio || !audio.paused) return false;
    const tracks = (res && Array.isArray(res.tracks)) ? res.tracks.filter((t) => t && typeof t === 'object' && t.id) : [];
    if (tracks.length) addAllToQueue(tracks, { auto: true });
    // (none of them can play now: no wrap to the start of the old queue)
    if (_nextPlayable(queueIdx + 1) < 0) return stop();
    _advance(true);                     // (autoplay brought it in: not the listener's start)
    emit('queueend', { track: lastTrack || null, continued: true, label: String((res && res.label) || '') });
    return true;
  }
  // Stopped after this track: the flag clears and the NEXT queue entry is
  // cued — nothing loaded (the element lets go of its source, trackId /
  // _track cleared, as a station's park), queueIdx on that entry, so Play
  // (playPause's "no source" branch) starts it and the bar shows it as up
  // next.  Repeat-All at the end of a plain queue cues its first entry; a
  // pageable window waits for its next page.  Nothing after it (or a pageable
  // order that would start over): the track stays loaded at its end, as when
  // a queue runs out — Play plays it again.
  function _cueAfterStop() {
    _stopAtEnd = false;
    try { audio.pause(); } catch (_) {}
    emit('stopatend', {});
    emit('stopatendchange', { on: false });
    emit('statechange', { playing: false });
    const endedId = trackId;
    const park = (idx) => {
      try { audio.removeAttribute('src'); } catch (_) {}
      _abandonStart();                 // (render-core) ends the stream request; a late wait of it drops
      trackId = null;
      _track = null;
      _resumeAt = null;
      queueIdx = idx;
      emit('queuechange', { queue, queueIdx });
      _emitCue();
      _saveQueueSoon();
    };
    let to = _nextPlayable(queueIdx + 1);
    if (to < 0 && !_srcPageable() && repeatMode === 'all' && _nextPlayable(0) >= 0) {
      _newPass();                      // (as _wrapToStart: a shuffled queue gets a new order)
      to = _nextPlayable(0);
    }
    if (to >= 0) { park(to); return; }
    if (!_srcHasMore()) return;
    _ensureLookahead();
    const pending = _extendP, gen = _srcGen;
    if (!pending) return;
    pending.then(() => {
      // (still stopped on the same track: no Play, no other start meanwhile)
      if (gen !== _srcGen || trackId !== endedId || !audio.paused) return;
      const at = _nextPlayable(queueIdx + 1);
      if (at >= 0) park(at);
    });
  }

  function toggleRepeat() {
    const modes = ['none', 'all', 'one'];
    repeatMode = modes[(modes.indexOf(repeatMode) + 1) % modes.length];
    return repeatMode;
  }
  // [queue-core:end]

  // The repeat button: ``toggleRepeat``, and out of Repeat-One while the tune
  // plays endlessly (with "endlessly" off) back on its usual stream where it
  // is — or, past its own length, on to what comes next.
  function _toggleRepeatButton() {
    const mode = toggleRepeat();
    if (mode !== 'one' && _endlessOn && !_endlessPref()) {
      try { _leaveEndless(); } catch (_) {}
    }
    return mode;
  }
  function _leaveEndless() {
    const at = _currentTime();
    const len = Number(_track && _track.duration) || 0;
    if (len > 0 && at < len - 1) { _setEndless(false, at); return; }
    _endlessOn = false;
    if (repeatMode === 'all' || _hasNextTrack()) _advance();
    else { audio.pause(); emit('statechange', { playing: false }); }
  }

  // Stop after this track: arm / disarm (the queue-core side is _endAction /
  // _cueAfterStop).  Arming drops a crossfade that hasn't handed over yet (the
  // track plays out here and ends) and the gapless preload; a tune playing
  // endlessly goes back to its own length — or, already past it, stops at the
  // end of the pass it is in; its length unknown, where its render ends
  // (_endlessStopPlan).
  // ``keepLooping`` (the sleep timer's fade): a tune playing endlessly keeps
  // looping — the fade's end stops it.
  // [stop-at-end:begin] — tests/js/sleep_timer.test.mjs runs this region as is
  // Where "End of this track" stops a tune playing endlessly, ``at`` seconds
  // in, its own length ``len`` (0: not known): before its length → back on
  // its usual stream, which ends there ('own'); past it → at the end of the
  // pass it is in, len·⌈at/len⌉ ('pass', ``stopAt``); length unknown →
  // endless off, so it ends where the render ends ('render').  Never at once.
  function _endlessStopPlan(at, len) {
    at = Math.max(0, Number(at) || 0);
    len = Number(len) || 0;
    if (!(len > 0)) return { mode: 'render' };
    if (at < len - 1) return { mode: 'own' };
    return { mode: 'pass', stopAt: len * Math.max(1, Math.ceil(at / len)) };
  }
  // [stop-at-end:end]
  // Stop ``seq``'s endless pass at ``sec`` (_endlessStopPlan 'pass', its
  // length ``len``): checked on every timeupdate (_onTimeUpdate); a new start
  // or a disarm drops it.  A seek into another pass (back before this one, or
  // on past its end) stops at the end of that pass instead.
  let _passStop = null;           // { seq, sec, len }
  function _checkPassStop(current) {
    const p = _passStop;
    if (!p) return;
    if (p.seq !== _playSeq || !_stopAtEnd || !_endlessOn) { _passStop = null; return; }
    if (current < p.sec - p.len - 0.5 || current > p.sec + 2) {
      const plan = _endlessStopPlan(current, p.len);   // ('own': the first pass)
      p.sec = plan.mode === 'pass' ? plan.stopAt : p.len;
      return;
    }
    if (current >= p.sec - 0.05) {
      _passStop = null;
      _endlessOn = false;
      _cueAfterStop();
    }
  }
  function setStopAtEnd(on, { keepLooping = false } = {}) {
    on = !!on;
    if (on === _stopAtEnd) return;
    _armStopAtEnd(on);
    _passStop = null;
    if (on) {
      if (_xf && _xf.mode !== 'crossfade') _cancelCrossfade();
      _dropNextPreload();
      if (_endlessOn && !keepLooping && !_stationMode && !_extAudio) {
        const at = _currentTime();
        const len = Number(_track && _track.duration) || 0;
        const plan = _endlessStopPlan(at, len);
        if (plan.mode === 'pass') _passStop = { seq: _playSeq, sec: plan.stopAt, len };
        else _setEndless(false, at);          // ('own', 'render': its usual stream ends it)
      }
    }
    emit('stopatendchange', { on });
  }
  // Pause at once (the sleep timer's timed stop): a start still under way is
  // cancelled as the badge's × does (Play starts that track again), a running
  // crossfade stops, the element pauses.  Never a toggle (playPause).
  // A wait for a restarting server (render-core: _waitServerRestart) loads
  // the track again when the server is back but doesn't play it.  Says
  // 'pausenow' (the restart overlay, restart.js, does not start playback
  // again then — on an element it parked there is no 'pause' to see).
  function pauseNow() {
    if (_extAudio) return;
    if (_isStarting()) { _cancelPendingStart(); emit('pausenow', {}); return; }
    _cancelCrossfade();
    if (!audio.paused) audio.pause();
    _holdRestartWait(true);
    emit('statechange', { playing: false });
    emit('pausenow', {});
  }
  audio.addEventListener('play', () => _holdRestartWait(false));    // (Play: a wait plays again)

  // A reload / tab close inside the 250 ms debounce (or in a background tab,
  // where timers are throttled) must not lose the latest queue state.
  window.addEventListener('pagehide', () => {
    if (_saveQueueTimer) { clearTimeout(_saveQueueTimer); _saveQueueNow(); }
  });

  // ── DOM events ────────────────────────────────────────────────────────────
  // Consolidated timeupdate handler.  The browser fires timeupdate ~4 Hz,
  // and we previously had THREE separate listeners on the same event —
  // each one re-running the addEventListener dispatcher and re-reading
  // audio.currentTime / audio.duration.  Roll them into one entry point
  // that fans out to cheap helpers; each helper is a quick boolean check
  // so the fast path costs roughly the same as one listener used to.
  function _onTimeUpdate() {
    const dur     = _duration();
    const current = _currentTime();
    emit('timeupdate', {
      current,
      duration: dur,
      pct: dur ? Math.min(100, (current / dur) * 100) : 0,
      endless: _endlessOn,
    });
    if (_passStop) _checkPassStop(current);
    _maybeCrossfade(dur, current);
    _maybeGaplessPreload(dur, current);
    _checkPlayRecording();
    _maybePrefetchNext();
  }

  function _maybeCrossfade(dur, current) {
    if (_stationMode || _extAudio) return;   // a live station has no track end to cross-fade into
    if (_stopAtEnd) return;                   // playback stops at this track's end (setStopAtEnd)
    if (repeatMode === 'one') return;         // the track plays again: 'ended' restarts it
    // Crossfade: when approaching end of track, trigger crossfade to next
    const xfade = _getCrossfade();
    if (xfade > 0 && !_crossfading && !_xf && dur > 0 && queue.length > 0 && !audio.paused) {
      const remaining = dur - current;
      // Only fade out when the next track is actually IN HAND.  At the edge of a
      // pageable window "there is more" still means a fetch, and a fade that
      // finishes before (or without) it would leave the player silent at volume 0;
      // there the track simply plays out and 'ended' advances.
      const nextReady = !!_peekNext() || (repeatMode === 'all' && !_srcPageable());
      if (remaining <= xfade && remaining > 0.2 && nextReady) {
        if (remaining < 0.5) {
          // Too little time left for a fade: straight to the next track.
          _crossfading = true;
          _autoAdvance();
          return;
        }
        // The next track starts once the tail took the rest of this one over
        // (_startCrossfade); 'ended' must not advance a second time meanwhile.
        _crossfading = true;
        try {
          _startCrossfade(remaining);
        } catch (err) {
          _cancelCrossfade();
          _crossfading = false;
          throw err;
        }
      }
    }
  }

  // When metadata loads for a native file, refresh duration display.
  // Also replay any seek the user attempted while we were still rendering
  // / loading — they clicked the timeline expecting "jump here when ready"
  // and we owe them that jump now, not a re-start from zero.
  audio.addEventListener('loadedmetadata', () => {
    if (_resumeSeek) {
      const r = _resumeSeek;
      _resumeSeek = null;
      if (r.seq === _playSeq && isFinite(audio.duration) && audio.duration > r.sec + 1) {
        try { audio.currentTime = r.sec; } catch (_) { /* race with track change */ }
      } else if (r.seq === _playSeq && r.sec > 1 && _cappedLive()) {
        _seekWhenConverted(r.sec);          // (a capped stream not converted yet)
      }
    }
    if (_pendingSeekSec !== null && _cappedLive()) {
      const at = _pendingSeekSec;
      _pendingSeekSec = null;
      _seekWhenConverted(at);
    }
    if (_pendingSeekSec !== null && isFinite(audio.duration) && audio.duration > 0) {
      const target = Math.min(_pendingSeekSec, audio.duration - 0.1);
      _pendingSeekSec = null;
      try { audio.currentTime = target; } catch (_) { /* race with track change */ }
      // Hide the convert badge — the wait the user accepted is over and
      // audio is about to start at their chosen position.
      _hideConvertBadge();
    }
    // Apply ReplayGain on metadata-ready — by now the track object's
    // `replaygain_*` fields have been read from the library response and
    // the Web Audio chain (built in _initAudioContext) is connected.
    try { _applyReplayGain(_track); } catch (_) { /* never fatal */ }
    // The decoded WAV's true length is now known — tell the library so it can
    // correct an AdLib/IMF "3:00" placeholder row in place (the server also
    // persists it via backfill).  Use raw audio.duration, not _duration()'s
    // metadata fallback — but never a growing render's provisional header
    // (_knownLength).  ``subsong``: the row's length is its default tune's —
    // a picked tune's (any explicit wire, 0 included) must not land on it.
    const known = _knownLength();
    if (trackId && known > 0) {
      const bare = !Number.isInteger(_track && _track.subsong);
      // (compared before the library takes it: its row may be this very object)
      const off = bare && isRenderOnlyDuration(_track)
        && Math.abs(known - (Number(_track.duration) || 0)) >= 0.5;
      emit('durationknown', { id: trackId, seconds: known, subsong: bare ? null : _track.subsong });
      // The queue, an open Track Info and a playlist take it too (as a length
      // the duration probe measured): the server stored it before this page
      // could hear of it, or never needed to.
      if (off) {
        document.dispatchEvent(new CustomEvent('soniqboom:durations-probed',
          { detail: { durations: { [trackId]: Math.round(known * 100) / 100 } } }));
      }
    }
    const dur     = _duration();
    const current = _currentTime();
    emit('timeupdate', {
      current,
      duration: dur,
      pct: dur ? Math.min(100, (current / dur) * 100) : 0,
      endless: _endlessOn,
    });
  });

  // Record play once the track's been heard substantially: >=30s listened, OR
  // >=50% AND at least 20s actually listened.  The 20s LISTEN floor keeps
  // chiptune SFX/jingle subsongs honest — a 2s tune played to its end clears a
  // bare 50% rule, so "Add all" of a short-tune SID would otherwise log dozens
  // of junk plays/scrobbles — while STILL counting genuinely-short songs the
  // user sat through (a 25s track played fully is >=20s).  (The natural-end path
  // below floors on a >=20s duration for the same reason.)
  let _playRecorded = false;
  function _checkPlayRecording() {
    if (_playRecorded || !trackId) return;
    const dur = _duration();
    const cur = _currentTime();
    if (cur >= 30 || (cur >= 20 && dur > 0 && cur / dur >= 0.5)) {
      _playRecorded = true;
      // ``sendBeacon`` is preferred — the browser queues the POST for
      // OS-level delivery, which survives page-hide / iOS backgrounding
      // (UX-under-load #6).  Fall back to ``fetch`` (with ``keepalive``)
      // when sendBeacon isn't available or rejects the call.
      const _recId = trackId;
      const url = `/api/tracks/${_recId}/played`;
      const ok = !!(navigator.sendBeacon && navigator.sendBeacon(url));
      if (!ok) {
        fetch(url, { method: 'POST', keepalive: true }).catch(() => {});
      }
      // mark_played has no server push, so an already-open "Listening History"
      // / "Most Played" view would stay stale until a manual reload.  Announce
      // the recorded play so app.js can live-refresh it.  (This path is shared
      // by server-stream AND in-browser blob playback, so it fixes both.)
      emit('playrecorded', { trackId: _recId });
    }
  }

  // ── Next-track prefetch (gapless warmup) ──────────────────────────────────
  // Strategy depends on the *next* track's format:
  //   - Native (MP3/FLAC/WAV/OGG/Opus) — issue a 256 KB Range to warm the
  //     browser HTTP cache + server range handler so the audio element can
  //     start decoding the moment we set its .src.
  //   - Non-native (DSD/ALAC/AIFF/SID/MIDI/MOD/…) — ask the server to
  //     prewarm the cached transcode/render via /prewarm.  The server
  //     bounds in-flight prewarms (cap 4) and cancels the oldest if the
  //     user advances faster than renders complete.
  // Lookahead window is asymmetric: native warmup is cheap so 15 s is
  // plenty; non-native renders need ~5–30 s of CPU, so we start at 30 s
  // to give them time to finish before the boundary.  Also looks at N+2
  // (not just N+1) for non-native — Spotify-style speculative warming.
  let _prefetchDoneForId = null;
  // Snapshot of the N+1 / N+2 / N+3 track ids that were prewarmed for the
  // current ``_prefetchDoneForId``.  When the queue is reordered (drag-drop
  // in the queue panel, add-next, etc.) the lookahead slots can point at
  // different tracks — in that case we must redo the prefetch so the user
  // gets a warm cache for the *new* upcoming track, not the one we warmed
  // before the reorder.
  let _prefetchedNextIds = [];
  const PREFETCH_NATIVE_WINDOW = 15;     // seconds before end of current
  const PREFETCH_TRANS_WINDOW  = 30;     // wider window for transcoded
  const PREFETCH_RANGE = '0-262143';     // first 256 KB for native warmup
  // Rendered next tracks are prepared this many seconds into the current one.
  const PREFETCH_RENDER_SETTLE = 3;
  let _prewarmsIssued = false;           // any server prewarm asked for this session

  // ── P(skip) heuristic ────────────────────────────────────────────────
  // Exponential-decay continue-rate over the user's last 30 advance events.
  // We bin each track-change as either CONTINUE (audio ended naturally) or
  // SKIP (user pressed next, or seek+abandon).  P(continue) > 0.7 → warm
  // one further track ahead (N+3); below that, stay at N+1/N+2.  The
  // decay constant alpha=0.15 gives a half-life of ~4–5 decisions, so
  // the model is responsive but not jittery.
  //
  // Spotify's published Sequential Skip Prediction work uses RNNs over
  // session-level features; this is the simplest analog that still gets
  // ~60% of the gain at ~5 % of the complexity, fits in 30 lines, and
  // doesn't need a server round-trip.
  const _SKIP_KEY = 'sb_skip_history';
  const _SKIP_ALPHA = 0.15;
  function _skipHistory() {
    try {
      const raw = localStorage.getItem(_SKIP_KEY);
      return raw ? JSON.parse(raw).slice(-30) : [];
    } catch { return []; }
  }
  function _recordAdvance(wasSkip) {
    const hist = _skipHistory();
    hist.push(wasSkip ? 0 : 1);
    try { localStorage.setItem(_SKIP_KEY, JSON.stringify(hist.slice(-30))); }
    catch { /* quota / private-browsing — ignore */ }
  }
  // Cache _pContinue per trackId.  The inner loop does ~30 Math.pow calls
  // and is invoked on every timeupdate (4 Hz) via _maybePrefetchNext.  The
  // input (_skipHistory) only changes on track advance — next() / prev() /
  // natural-ended — so caching per trackId avoids ~120 Math.pow calls per
  // second during steady-state playback.  Cache key is trackId; nullified
  // whenever the queue position changes.
  let _pContinueCacheId = null;
  let _pContinueCacheVal = 0.5;
  function _pContinue() {
    if (_pContinueCacheId === trackId && trackId !== null) {
      return _pContinueCacheVal;
    }
    const hist = _skipHistory();
    let result;
    if (!hist.length) {
      result = 0.5;  // unknown user — neutral prior
    } else {
      // Exponentially-weighted moving average, most recent has highest weight.
      let num = 0, den = 0;
      for (let i = 0; i < hist.length; i++) {
        const w = Math.pow(1 - _SKIP_ALPHA, hist.length - 1 - i);
        num += w * hist[i];
        den += w;
      }
      result = den ? num / den : 0.5;
    }
    _pContinueCacheId  = trackId;
    _pContinueCacheVal = result;
    return result;
  }
  function _invalidatePContinue() {
    _pContinueCacheId  = null;
    _pContinueCacheVal = 0.5;
  }

  function _isNativeFormat(fmt) {
    // Mirror _nativeForThisBrowser but without the browser-specific Safari
    // ALAC carve-out: for prewarm purposes, ALAC always needs the cached
    // transcode path because we don't know yet which browser will play it.
    const up = (fmt || '').toUpperCase();
    for (const p of up.split('/').map(s => s.trim())) {
      if (NATIVE_FORMATS_BASE.has(p)) return true;
      if (p === 'OPUS' && _opusPlayable()) return true;
    }
    return false;
  }

  function _maybePrefetchNext() {
    // The queue is in play order even under shuffle, so the lookahead below is
    // always the real upcoming tracks (it used to be skipped for shuffle, which
    // cold-started every shuffled SID / tracker / AdLib render).
    if (!trackId || _prefetchDoneForId === trackId) return;
    const dur = _duration();
    const cur = _currentTime();
    if (!queue.length) return;

    // Bounds: N+1, and N+2 for non-native (Spotify-style 2-ahead).
    const idxs = [];
    // Wrapping to the head is only meaningful for a plain array under
    // repeat-all; a view-backed window's row 0 is NOT what plays after its end.
    const wraps = !_srcPageable() && repeatMode === 'all';
    const n1 = (queueIdx + 1) % queue.length;
    if (n1 !== queueIdx &&
        !(!wraps && n1 === 0 && queueIdx === queue.length - 1)) {
      idxs.push(n1);
    }
    const n2 = (queueIdx + 2) % queue.length;
    if (n2 !== queueIdx && n2 !== n1 &&
        !(!wraps && n2 <= queueIdx)) {
      idxs.push(n2);
    }
    // P(skip) heuristic: if the user historically continues through
    // their queue (P(continue) > 0.7), warm one further track.
    // Spotify's published research shows N+3 prewarm pays off only for
    // continue-heavy listeners; for skip-heavy users it's wasted ffmpeg
    // budget that gets cancelled before completing.
    if (_pContinue() > 0.7) {
      const n3 = (queueIdx + 3) % queue.length;
      if (n3 !== queueIdx && n3 !== n1 && n3 !== n2 &&
          !(!wraps && n3 <= queueIdx)) {
        idxs.push(n3);
      }
    }
    if (idxs.length === 0) return;

    // Pick the lookahead window based on the *immediate* next track —
    // if N+1 is transcoded, we want the wider 30s lead even if N+2 is
    // native, because the work to fire is dominated by N+1.
    const next1 = queue[n1];
    const next1Native = next1 && _isNativeFormat(next1.format);
    const next1Rendered = !!next1 && !next1Native && _isRenderedTrack(next1);
    if (next1Rendered) {
      // A render can take longer than the last 30 s of a track, and a cold
      // SID / Amiga track has no known length yet — so prepare the next one as
      // soon as this one is actually PLAYING (after a short settle, so
      // skipping through the queue doesn't queue renders nobody will hear).
      if (audio.paused || cur < PREFETCH_RENDER_SETTLE) return;
    } else {
      if (!dur) return;
      const window = next1Native ? PREFETCH_NATIVE_WINDOW : PREFETCH_TRANS_WINDOW;
      if (dur - cur > window) return;
    }
    _prefetchDoneForId = trackId;
    // Snapshot the lookahead ids so a later queue reorder can detect
    // whether we still have a warm cache for the right tracks.
    _prefetchedNextIds = idxs.map(i => queue[i] && queue[i].id).filter(Boolean);
    // Drop our own queued prewarms for tracks that are no longer coming up
    // (skipped, dequeued, reshuffled) so the server spends CPU on what plays.
    if (_prewarmsIssued) {
      try {
        fetch(`/api/stream/prewarm/retain?pw=${PREWARM_PAGE_ID}`, {
          method: 'POST', cache: 'no-store', priority: 'low',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ ids: [trackId, ..._prefetchedNextIds] }),
        }).catch(() => {});
      } catch { /* ignore */ }
    }

    for (const idx of idxs) {
      const t = queue[idx];
      if (!t || !t.id) continue;
      // (a streaming-quality cap: the server prepares the MP3 — prewarm below)
      if (_isNativeFormat(t.format) && !_qualityParams(t)) {
        // Cheap browser-cache warmup — only worth doing for N+1, skip N+2
        // since the first track's loadstart will trigger native preload.
        if (idx !== n1) continue;
        try {
          fetch(`/api/stream/${t.id}`, {
            headers: { Range: `bytes=${PREFETCH_RANGE}` },
            cache: 'default',
            priority: 'low',
          }).catch(() => {});
        } catch { /* ignore */ }
        // Warm the server-side waveform compute for the immediate-next native
        // track so its seek-bar waveform is ready the moment it becomes
        // current, instead of computing on track-change.  The endpoint sends
        // no-store (browser won't cache stale placeholders), so this GET always
        // reaches the server and populates its computed-waveform cache; a blank
        // result (unreadable source) isn't persisted, so an early fire is safe.
        // Native only — a transcoded track's waveform needs its render, which
        // the prewarm above only just kicked off, so warming it here would
        // decode a not-yet-rendered file and throw the blank away.
        try {
          fetch(`/api/tracks/${t.id}/waveform`, { cache: 'no-cache', priority: 'low' })
            .catch(() => {});
        } catch { /* ignore */ }
        // A file without ReplayGain tags or a measured loudness: the server's
        // look-ahead measures it now (its prewarm of a native file does only
        // that), so it plays levelled (core/loudness.py).
        // With "Use loudness tags" off, a tagged file is measured too.
        if (_getRgMode() !== 'off' && !measuredLoudness(t) && (!_hasRg(t) || !_levelTags())) {
          try {
            fetch(_prewarmUrl(t, true), { method: 'POST', cache: 'no-store', priority: 'low' })
              .catch(() => {});
          } catch { /* ignore */ }
        }
      } else {
        // Server-side cached transcode/render prewarm.  Renders are heavy:
        // one track ahead (the NEXT one, served first), a second only for a
        // listener who usually plays on (P(continue) > 0.7).
        const renderT = _isRenderedTrack(t);
        if (renderT && idx !== n1 && (idx !== n2 || _pContinue() <= 0.7)) continue;
        _prewarmsIssued = true;
        try {
          fetch(_prewarmUrl(t, idx === n1), {
            method: 'POST',
            cache: 'no-store',
            priority: 'low',
          }).catch(() => {});
        } catch { /* ignore */ }
      }
    }
  }
  // Single timeupdate listener — fans out internally to _maybeCrossfade
  // (declared above), _checkPlayRecording, and _maybePrefetchNext.  All
  // three are cheap conditional checks until their gate fires, so the
  // fast path here is ~10 ns more than a single listener doing the same
  // work.  See _onTimeUpdate above for the consolidation rationale.
  audio.addEventListener('timeupdate', _onTimeUpdate);
  // Reset the per-track lock whenever the current track flips.
  audio.addEventListener('loadstart', () => {
    _prefetchDoneForId = null;
    _prefetchedNextIds = [];
    // A new src means any pending-seek from the old track is irrelevant.
    // playTrack() also resets this, but loadstart fires for src reloads
    // that bypass playTrack (rare, but covers seek-bar future calls etc.).
    _pendingSeekSec = null;
  });

  // ── Stall-detection: surface the buffering badge only when playback
  // actually stalls (browser fired 'waiting' because the buffer ran dry).
  // The 5-second BUFFERING_VISIBLE_DELAY (above) means a brief mid-track
  // refetch (<5 s) never flashes the badge — only sustained stalls do.
  // Replaces the start-of-track preload wait that the user reported as a
  // multi-second "conversion" delay before audio began.
  audio.addEventListener('waiting', () => {
    // Stations show their own status; blocking-renderer tracks show the early
    // "Rendering…" badge — don't stack the buffering badge on top of either.
    if (_stationMode || _suppressBufferingBadge) return;
    _showBufferingBadge();
  });
  audio.addEventListener('playing', () => {
    _clearStartFailed();                 // (it plays after all — a retry, a transcode)
    if (_startingSeq >= 0) _endStarting();   // the start is done: the Play key says so
    _hideBufferingBadge();
    // ``playing`` fires the instant audio frames start hitting the
    // output device — earlier than the audio.play() promise resolves
    // in practice.  Tearing down the Converting badge here means the
    // user's perception of "audio started" matches the visual cue.
    // Verified 2026-05-23: previously the badge was clearing on the
    // play() promise which could resolve a second after audible playback
    // had already begun, leaving a confusing post-start "Converting…"
    // overlay.
    _hideConvertBadge();
    // Audio is audible now — scope the renderer buffering-badge suppression to
    // the load window only, so a genuine mid-track underrun can still surface
    // the buffering badge.
    _suppressBufferingBadge = false;
  });
  audio.addEventListener('canplay', () => {
    // ``canplay`` fires before ``playing``; if the browser is now ready
    // to resume, kill any pending badge timer that hadn't fired yet.
    _hideBufferingBadge();
  });
  // Listen for queue reorders / inserts — if N+1 / N+2 / N+3 are now
  // different tracks than the ones we already warmed, invalidate the
  // per-track lock so _maybePrefetchNext can redo the work for the new
  // upcoming tracks on the next timeupdate.  Without this, dragging a
  // fresh track into the next slot would still serve cold for the user
  // because _prefetchDoneForId === trackId short-circuits the prefetch.
  _handlers.queuechange.push(() => {
    if (!_prefetchDoneForId || !_prefetchedNextIds.length) return;
    if (queueIdx < 0 || !queue.length) return;
    const n1 = (queueIdx + 1) % queue.length;
    const n2 = (queueIdx + 2) % queue.length;
    const n3 = (queueIdx + 3) % queue.length;
    const currentNextIds = [n1, n2, n3]
      .map(i => queue[i] && queue[i].id)
      .filter(Boolean);
    // If any id we previously prefetched is no longer in the upcoming
    // window, the prewarm is stale — let the prefetcher run again.
    const stillFresh = _prefetchedNextIds.every(id => currentNextIds.includes(id));
    if (!stillFresh) {
      _prefetchDoneForId = null;
      _prefetchedNextIds = [];
    }
  });

  audio.addEventListener('ended', async () => {
    // A live station stream "ending" is an upstream drop, not a queue
    // advance — stations.js owns reconnect/downgrade; never auto-next.
    // ``_extAudio``: the mobile radio takeover detached this element; a stray
    // 'ended' must not repeat-one/SID-handoff/next the paused library track
    // under the live stream.
    if (_stationMode || _extAudio) return;
    // A damaged FLAC (missing stretches, core/flac_damage.py): Firefox takes
    // the first hole for the end of the file — no error, just 'ended' long
    // before the track's length.  Retry from here once with the transcode,
    // which keeps every sound in place and the gaps as silence.
    const endedAt = _flacEndedEarly();
    if (endedAt != null) {
      const id = _idFromSrc(audio.src);
      console.warn(`"${(_track && _track.title) || id}" ended at ${endedAt.toFixed(1)} s of ${Number(_track.duration).toFixed(1)} s — retrying with force_transcode=1`);
      _onMediaError({ code: 3, message: 'the file ended early' }, id, false, endedAt);
      return;
    }
    // Natural ended → user listened the whole way through → CONTINUE
    // signal for the P(skip) model.  Guarded by !_sidPartial because
    // SID partials also fire 'ended' at the cached boundary, and that's
    // technically a render-state event, not a user preference.
    if (!_sidPartial) {
      _recordAdvance(false);
      _invalidatePContinue();
    }
    // ── SID partial: audio ended at the cached boundary ─────────────────
    if (_sidPartial && !_sidFullReady) {
      // Full version still rendering — show badge and wait, bounded so a
      // hung render doesn't keep the badge spinning forever.
      _showConvertBadge();
      const waitSeq = _playSeq, waitId = trackId;    // a new track or a badge-× cancel ends the wait
      const _waitForFull = () => new Promise((resolve, reject) => {
        const started = Date.now();
        const BUDGET_MS = 5 * 60 * 1000;
        const iv = setInterval(async () => {
          if (_playSeq !== waitSeq || trackId !== waitId) {
            clearInterval(iv);
            reject(new Error('superseded'));
            return;
          }
          if (Date.now() - started > BUDGET_MS) {
            clearInterval(iv);
            reject(new Error('SID render exceeded 5 minute budget'));
            return;
          }
          try {
            const r = await fetch(_renderStatusUrl(waitId));
            const j = await r.json();
            if (j.ready) { clearInterval(iv); _sidFullReady = true; resolve(); }
          } catch (_) {}
        }, 1500);
      });
      try {
        await _waitForFull();
      } catch (err) {
        if (err && err.message === 'superseded') return;
        _hideConvertBadge();
        _renderersToast('Full SID render exceeded 5 min — check Settings › Renderers (sidplayfp may be stuck or missing).');
        return;
      }
      if (_playSeq !== waitSeq || trackId !== waitId) return;
      _hideConvertBadge();
      await _switchToFullSid(_sidCachedSec, { play: true });   // the element has ended — play on
      return;
    }
    if (_sidPartial && _sidFullReady) {
      // Full version ready — seamless switch at the boundary
      await _switchToFullSid(_sidCachedSec, { play: true });
      return;
    }

    // Ensure play is recorded on natural end — but floor on a >=20s duration, so
    // a short subsong (chiptune SFX/jingle) that simply plays out isn't logged
    // as a play + scrobbled, while a genuinely-short song still counts.
    if (!_playRecorded && trackId && _duration() >= 20) {
      _playRecorded = true;
      // ``sendBeacon`` is preferred — the browser queues the POST for
      // OS-level delivery, which survives page-hide / iOS backgrounding
      // (UX-under-load #6).  Fall back to ``fetch`` (with ``keepalive``)
      // when sendBeacon isn't available or rejects the call.
      const url = `/api/tracks/${trackId}/played`;
      const ok = !!(navigator.sendBeacon && navigator.sendBeacon(url));
      if (!ok) {
        fetch(url, { method: 'POST', keepalive: true }).catch(() => {});
      }
    }
    emit('ended', {});
    // If crossfade already triggered next(), don't double-advance
    if (_crossfading) { _crossfading = false; return; }
    const act = _endAction();
    if (act === 'stop') { _cueAfterStop(); return; }       // stop after this track (before Repeat-One)
    if (act === 'repeat') {
      _seekOffset = 0;
      if (!_endlessOn && _endlessWanted(_track)) {
        // (Repeat-One switched on during the play: from here on the tune
        // repeats through its own loop, without a gap)
        _setEndless(true, 0);
        return;
      }
      audio.currentTime = 0;
      audio.play().catch(() => {});
    } else if (act === 'advance') {
      // _advance(), not next(): this handler already logged the CONTINUE above;
      // next() would log a SKIP on top of it and drag P(continue) down on every
      // track that simply played out.
      _advance(true);
    } else {
      // The queue ran out: autoplay may go on (_queueEndStep, queue-core).
      _queueEndStep(queue[queueIdx] || _track);
    }
  });

  // Track IDs that already retried via ?force_transcode=1.  Persisted to
  // localStorage so subsequent sessions skip the doomed first attempt
  // — a known-corrupt FLAC otherwise gives the user one failing play
  // per session before the transcoded version kicks in.
  const FORCE_KEY = 'sb_force_transcode_ids';
  let _forcedIds = new Set();
  try {
    const raw = localStorage.getItem(FORCE_KEY);
    if (raw) _forcedIds = new Set(JSON.parse(raw));
  } catch (_) { /* corrupt JSON — fall back to empty Set */ }
  function _markForceTranscoded(id) {
    if (!id || _forcedIds.has(id)) return;
    _forcedIds.add(id);
    try {
      localStorage.setItem(FORCE_KEY, JSON.stringify([..._forcedIds]));
    } catch (_) { /* quota / private-mode — best effort */ }
  }
  /** Public hook used by ``playTrack`` to apply the persistent mark. */
  function _endlessWanted(t) {
    return (repeatMode === 'one' || _endlessPref()) && _endlessCapable(t)
      && !_stopAtEnd                     // (it is to stop at its end: its own length)
      && !_stationMode && !_extAudio && !_isDownloaded(t.id);
  }
  function _endlessUrl(id) {
    const qs = new URLSearchParams();
    if (_track && _track.id === id && Number.isInteger(_track.subsong)) qs.set('subsong', String(_track.subsong));
    qs.set('pg', PREWARM_PAGE_ID);
    return `/api/stream/${id}/endless?${qs}`;
  }
  // Does the server play ``t`` endlessly?  A 1-byte Range GET inside the WAV
  // header: it starts no engine.
  async function _endlessOk(t) {
    try {
      const r = await fetch(_endlessUrl(t.id), { headers: { Range: 'bytes=0-0' },
                                                credentials: 'same-origin', cache: 'no-store' });
      return r.status === 206;
    } catch (_) { return false; }
  }
  // Move the playing track onto its endless stream from ``at`` seconds (the
  // same timeline: the engine starts there), or off it back onto the usual
  // stream (``on`` false) — the track then ends at its own length.
  async function _setEndless(on, at) {
    if (!trackId || !_track || _stationMode || _extAudio) return;
    const id = trackId, seq = _playSeq;
    if (on && !(await _endlessOk(_track))) {
      if (trackId === id && _playSeq === seq) { audio.currentTime = 0; audio.play().catch(() => {}); }
      return;
    }
    if (trackId !== id || _playSeq !== seq) return;
    _endlessOn = !!on;
    const wasPlaying = !audio.paused || on;
    audio.pause();
    audio.src = _streamUrlFor(id);
    audio.load();
    if (at > 0) {
      await new Promise((res) => {
        const done = () => { audio.removeEventListener('loadedmetadata', done); res(); };
        audio.addEventListener('loadedmetadata', done);
        setTimeout(done, 8000);
      });
      if (trackId !== id || _playSeq !== seq) return;
      try { audio.currentTime = at; } catch (_) {}
    }
    if (wasPlaying) audio.play().catch(() => {});
  }

  function _streamUrlFor(id) {
    if (_endlessOn && _track && _track.id === id) return _endlessUrl(id);
    const params = {};
    if (_forcedIds.has(id)) params.force_transcode = '1';
    // Subsong is 0-based on the wire (matches the server's ?subsong=).  The
    // current track object carries the wire index in ``subsong``; forward it
    // verbatim (0 included) — but only for the track it belongs to, so a stale
    // ``_track`` left by a prefetch can't leak its subsong onto a different id.
    // Absent means the file's default tune.
    if (_track && _track.id === id && Number.isInteger(_track.subsong)) {
      params.subsong = String(_track.subsong);
    }
    if (_track && _track.id === id) {
      _curCap = _qualityParams(_track);
      Object.assign(params, _curCap);
    }
    return _streamUrl(id, params);
  }

  // This page is going away (closed, reloaded, navigated): the server counts
  // the renders it was reading as moved on at once, as a skip here would —
  // a reloaded page has a new page id and its old render must not hold a
  // render slot for the grace period.
  try {
    globalThis.addEventListener?.('pagehide', () => {
      try { navigator.sendBeacon?.(`/api/stream/page-gone?pg=${PREWARM_PAGE_ID}`); }
      catch (_) { /* best effort */ }
    });
  } catch (_) { /* not a browser */ }

  /** Extract the track id from a stream URL, regardless of query params.
   *  We can't rely on the closure's ``trackId`` because anything that
   *  set ``audio.src`` outside ``playTrack`` (a direct probe, a queue
   *  prefetch, etc.) leaves it stale. */
  function _idFromSrc(src) {
    if (!src) return '';
    const m = String(src).match(/\/api\/stream\/([0-9a-f-]{8,})/i);
    return m ? m[1] : '';
  }

  audio.addEventListener('error', () => {
    const err = audio.error;
    if (!err) return;
    // MEDIA_ERR_ABORTED (code 1) is the normal value the element reports
    // when the *user* switched src to play a different track.  Don't toast
    // for that — only the real failure modes deserve a banner.
    if (err.code === 1) return;
    // (the queue emptied under it: no source, nothing to retry or report)
    if (!audio.getAttribute('src')) return;

    // Radio owns output — the shared element was intentionally detached by the
    // mobile takeover; its abort/decode errors are expected and must NOT
    // trigger a force_transcode reload that would replay the library track
    // under the live stream.
    if (_extAudio) return;

    // Stale-src guard: when the user clicks a new track, ``audio.src`` is
    // replaced.  If the OLD src had a pending decode error, it can fire
    // this listener after ``trackId`` has already moved on to the new
    // track.  Cross-check the URL's track id against the current
    // ``trackId`` (the one ``playTrack`` last wrote); silently skip the
    // toast when they disagree — the new track has its own error path.
    const srcId = _idFromSrc(audio.src);
    if (srcId && trackId && srcId !== trackId) {
      console.warn(
        `audio error code=${err.code} for stale src ${srcId} (current=${trackId}) — suppressing toast`);
      return;
    }

    const id = trackId || _idFromSrc(audio.src);
    // A file the browser can't decode or play: its transcode is tried next
    // (_onMediaError) — failure reports of this start wait for it from now on.
    if (_codecFallbackEligible(err, id)) _codecRetryBegin(_playSeq);
    // The server restarting (503 + Retry-After): neither a codec nor a file
    // problem — wait it out and play the same track again (_waitServerRestart).
    // An element can't see the HTTP status, so a load failure asks once.
    if (_restartWaitFor(_playSeq)) return;
    // (A rendered track is never probed — the probe would start its failing
    // render again; its render recovery's report probes when it has to.)
    const renderedNow = !!(_track && _track.id === id && _isRenderedTrack(_track));
    if (id && renderedNow && _restartRecent() && (err.code === 2 || err.code === 4)
        && _waitServerRestart(_track, _playSeq, audio.src, audio.currentTime || 0, 1)) return;
    if (id && !renderedNow && (err.code === 2 || err.code === 4) && navigator.onLine !== false) {
      const seq = _playSeq, t = _track, src = audio.src, at = audio.currentTime || 0;
      const probe = { status: 0 };
      _probeRestarting(src, probe).then((secs) => {
        if (seq !== _playSeq || audio.src !== src) return;          // another start meanwhile
        if (secs > 0 && t && t.id === id && _waitServerRestart(t, seq, src, at, secs)) return;
        // The server refused the file itself (404 / 410 / 415 / 422 …): no
        // codec trouble — no transcode to try, the failure is said at once.
        const st = probe.status;
        _onMediaError(err, id, st >= 400 && st < 500 && st !== 408 && st !== 429);
      });
      return;
    }
    _onMediaError(err, id);
  });

  // The element's own source failed in a way the server's transcode can fix:
  // a decode error (MEDIA_ERR_DECODE — Firefox's answer to a codec it lacks)
  // or an unsupported source (MEDIA_ERR_SRC_NOT_SUPPORTED — Chromium / WebKit),
  // not a rendered track, not already the transcode, not a track known to need
  // it, and online.
  function _codecFallbackEligible(err, id) {
    if (!err || (err.code !== 3 && err.code !== 4) || !id) return false;
    if (_track && _track.id === id && _isRenderedTrack(_track)) return false;
    if (/[?&]force_transcode=1/.test(audio.src) || _forcedIds.has(id)) return false;
    return navigator.onLine !== false;
  }

  // Where the playhead really was when it ran out: Firefox, at a FLAC's hole,
  // moves ``currentTime`` straight to the end in one 'timeupdate' — no
  // 'seeking' — and then fires 'ended' at once.  The last such unasked jump:
  // from where, to where, when (a stalled tab's late tick lands mid-track,
  // not on the end, and is no early end).
  let _tickAt = 0, _jump = null;
  const _tickReset = () => { _tickAt = audio.currentTime || 0; _jump = null; };
  audio.addEventListener('seeking', _tickReset);
  audio.addEventListener('loadstart', _tickReset);
  audio.addEventListener('timeupdate', () => {
    const now = audio.currentTime || 0;
    if (now - _tickAt > 3) _jump = { from: _tickAt, to: now, at: performance.now() };
    _tickAt = now;
  });
  // The position a jump onto the end of the file (within 1 s of it, 'ended'
  // within 1.5 s) left from, or null.
  function _jumpedToEndFrom() {
    const j = _jump, d = audio.duration;
    if (!j || !(d > 0) || d - j.to > 1 || performance.now() - j.at > 1500) return null;
    return j.from;
  }

  // 'ended' more than 3 s before a library FLAC's length (exact for FLAC: the
  // stream header counts its samples) on the file itself, with the transcode
  // still untried for it: the file has holes (see the 'ended' handler).  The
  // position it really ended at, or null.
  function _flacEndedEarly() {
    const t = _track, id = _idFromSrc(audio.src);
    if (!t || !id || t.id !== id || _isRenderedTrack(t)) return null;
    const fmt = String(t.format || '').toLowerCase();
    if (fmt !== 'flac' && !/\.flac$/i.test(String(t.path || ''))) return null;
    const want = Number(t.duration) || 0;
    const jumped = _jumpedToEndFrom();
    const at = jumped != null ? jumped : (audio.currentTime || 0);
    if (!(want > 0) || !(want - at > 3)) return null;
    return _codecFallbackEligible({ code: 3 }, id) ? at : null;
  }

  // The <audio> error after the restart check: codec fallback, render
  // recovery, or the failure report.
  function _onMediaError(err, id, refused = false, resumeAt = null) {
    const codes = { 2: 'NETWORK', 3: 'DECODE', 4: 'SRC_NOT_SUPPORTED' };
    const tag = codes[err.code] || err.code;
    const title = (_track && (_track.title || _track.name)) || 'track';
    // SRC_NOT_SUPPORTED mid-stream (code 4) almost always means the
    // demuxer hit an unparseable frame in an otherwise-valid container
    // — corrupt-frame LOST_SYNC on FLAC, bad MPEG header on MP3, MJPEG
    // attached_pic with no PTS, etc.  The server-side
    // ``force_transcode=1`` query forces ffmpeg's libavcodec demuxer
    // (which tolerates these by resynchronising / dropping the PTS-less
    // picture stream) to produce a clean WAV.  Retry once, then mark
    // the trackId so future sessions skip the doomed first attempt.
    //
    // The id comes from the current ``audio.src`` rather than the
    // closure's ``trackId`` — that way the retry fires for any code
    // path that put a stream URL on the element, not just ones routed
    // through ``playTrack`` (which is the only writer of ``trackId``).
    // Also skip if the src already carries ``force_transcode`` to
    // prevent a transcoded-WAV failure from triggering another retry.
    // A rendered track (SID, Amiga, tracker, …) that failed while the server
    // may still be rendering it: wait for the render instead of reporting —
    // and never mark it for force_transcode, which means nothing for a render.
    const rendered = !!(_track && _track.id === id && _isRenderedTrack(_track));
    if (rendered) {
      if (_renderRecoverySeq === _playSeq) return;            // recovery running — it reports
      // When the render has nothing to offer, say WHY (the server's reason — an
      // offline share, a file gone from disk — via the probe in
      // _reportPlayFailure, which speaks within 400 ms), then let
      // _reportMediaError do the rest: its own later toast stays quiet once the
      // probe has reported, and a dealt track still auto-skips.
      const seq = _playSeq, t = _track;
      if (_startRenderRecovery(t, seq, (why, info) => {
        _reportPlayFailure(t, title, err, seq, why, info);
        _reportMediaError(tag, title, err);
      })) return;
    }
    // (Offline, the failure is no codec trouble: nothing to retry or remember.)
    if (!rendered && !refused && _codecFallbackEligible(err, id)) {
      console.warn(`Media error [${tag}] on "${title}" — retrying with force_transcode=1`);
      const seq = _playSeq;
      if (_codecRetryState(seq) !== 'running') _codecRetryBegin(seq);
      // (a transcode that neither plays nor fails within 30 s: the waiting
      // failure report is said after all)
      setTimeout(() => _codecRetryEnd(seq, false), 30000);
      const wasAt = resumeAt != null ? resumeAt : (audio.currentTime || 0);
      audio.src = _streamUrl(id, { force_transcode: '1', ...(_curCap || {}) });
      audio.load();
      const _onReady = () => {
        audio.removeEventListener('canplay', _onReady);
        // (Another track since — the retry failed and this one loaded.)
        if (_idFromSrc(audio.src) !== id || !/[?&]force_transcode=1/.test(audio.src)) return;
        // Remembered only once the transcode plays: a file that can't be
        // reached (a share, an online collection) is no codec trouble.
        _markForceTranscoded(id);
        if (wasAt > 0.5) {
          try { audio.currentTime = wasAt; } catch (_) {}
        }
        audio.play().then(() => {
          if (seq !== _playSeq) return;
          _codecRetryEnd(seq, true);
          emit('statechange', { playing: true });
        }, () => _codecRetryEnd(seq, false));
      };
      audio.addEventListener('canplay', _onReady);
      return;
    }
    _reportMediaError(tag, title, err);
  }

  // The <audio> error report: one toast per attempt, then auto-skip a dealt track.
  function _reportMediaError(tag, title, err) {
    _codecRetryEnd(_playSeq, false);                 // (the transcode, if tried, failed too)
    if (_restartWaitFor(_playSeq)) return;           // waiting out a restart: nothing failed
    console.error(`Media error [${tag}]: ${err && err.message}`);
    // ONE message per failed track: play()'s rejection path explains the failure
    // better (HTTP status, missing file, unreachable share) and lands within
    // ~400 ms — only speak up here if it did not.
    const failedId = trackId, failedSeq = _playSeq;
    const failedFmt = _fmtLabel(_track && _track.format);
    const failedTrack = _track;
    _noteStartFailed(failedTrack, failedSeq);
    setTimeout(() => {
      const told = _failToastFor === failedId && _failToastSeq === failedSeq;
      if (!told && trackId === failedId && _playSeq === failedSeq) {
        _failToastFor = failedId; _failToastSeq = failedSeq;
        const why = { NETWORK: 'network error', DECODE: 'unreadable file', SRC_NOT_SUPPORTED: 'unsupported or missing file' }[tag] || tag;
        _failToast(`Couldn\u2019t play \u201c${title}\u201d${failedFmt ? ` \u00b7 ${failedFmt}` : ''} (${why}).` + _nextHint(), failedTrack);
      }
    }, 700);
    emit('statechange', { playing: false });
    emit('error', { track: _track, error: err });
    _skipUnplayable();
  }

  // A pick that failed is left alone (no auto-skip) — tell the listener how to move
  // on, but only when there is somewhere to move on TO.
  function _nextHint() { return (_explicitPick && _hasNextTrack()) ? ' Press Next to move on.' : ''; }

  // [queue-core:begin]
  // One unplayable track (an offline share, a broken file) must not end the
  // session — now that shuffle deals from the whole library, hitting one is
  // routine.  Move on after a beat; but a RUN of failures means the source is
  // down, and skipping through thousands of dead tracks helps nobody.
  const MAX_FAILS_IN_A_ROW = 3;
  let _failStreak = 0;
  let _failToastFor = null;      // track id whose failure has already been reported…
  let _failToastSeq = -1;        // …for THIS start (_playSeq): a retry that fails again is reported again
  let _skipTimer = null;
  audio.addEventListener('playing', () => { _failStreak = 0; _failToastFor = null; });
  audio.addEventListener('playing', () => _crossfadeOnPlaying());   // the incoming track's fade-in
  audio.addEventListener('pause', () => _crossfadeOnPause());       // a pause stops a fade
  function _skipUnplayable() {
    const failedId = trackId;
    if (_skipTimer) { clearTimeout(_skipTimer); _skipTimer = null; }
    if (!failedId) return;
    // A track the listener clicked: tell them, and leave it — starting something
    // else half a second after their pick failed is not what they asked for.
    if (_explicitPick) return;
    if (!_hasNextTrack() && repeatMode !== 'all') return;
    if (++_failStreak >= MAX_FAILS_IN_A_ROW) {
      _failStreak = 0;
      Toast.error('Several tracks in a row couldn\u2019t be played \u2014 stopped. Is the music source online?');
      return;
    }
    const startedAt = _playSeq;
    _skipTimer = setTimeout(() => {
      _skipTimer = null;
      // Only if NOTHING was started meanwhile — a retry of the same track counts.
      if (trackId === failedId && _playSeq === startedAt) _advance(_byQueue);   // (whoever started the dead one)
    }, 1200);
  }
  // [queue-core:end]

  const savedVol = localStorage.getItem('sb_volume');
  if (savedVol !== null) audio.volume = parseFloat(savedVol);

  // The server re-read a track (a catalogue tune's first play): the loaded
  // track and its queue entries take the stored fields.  A picked tune keeps
  // what makes it that tune (``subsong`` …, and its own length).
  const _TUNE_KEYS = ['subsong', 'subsongTotal', 'subsongStart', 'subsongLabel'];
  // Returns the fields that differed on any of its entries (null: the
  // track isn't in the player).
  // Tracks that left the library (``ids``: a package of an online collection
  // with no tune in it — the play's 410, or the library socket's
  // ``catalogue_tracks_left``): every copy this page holds is marked
  // (``defect`` 'empty', ``defect_detail`` the server's reason), so the queue
  // shows why and passes them by when it moves on.
  function markGone(ids, reasons = {}) {
    const list = (Array.isArray(ids) ? ids : [ids]).filter(Boolean);
    let hit = false;
    for (const id of list) {
      const why = (reasons && typeof reasons[id] === 'string') ? reasons[id] : '';
      const ch = patchTrackFields(id, { defect: 'empty', defect_detail: why });
      if (ch && Object.keys(ch).length) hit = true;
    }
    if (hit) { emit('queuechange', { queue, queueIdx }); _saveQueueSoon(); }
    if (list.length) emit('trackgone', { ids: list, reasons: reasons || {} });
  }
  _onGone = (id, reason) => markGone([id], { [id]: reason });

  // A track its renderer refused twice (the play's answer — core/unplayable.py
  // on the server): every copy this page holds takes ``fields`` (``defect``
  // 'unplayable' and its reason), so the queue shows why and passes it by;
  // health.js spreads it to the open views (``trackunplayable``).  The
  // server also tells every open page (``track_updated``).
  function markUnplayable(id, fields) {
    if (!id || !fields) return;
    const ch = patchTrackFields(id, fields);
    if (ch && Object.keys(ch).length) { emit('queuechange', { queue, queueIdx }); _saveQueueSoon(); }
    emit('trackunplayable', { id, fields });
  }
  _onUnplayable = (id, fields) => markUnplayable(id, fields);

  // Measured lengths (``map``: id → seconds) of render-only tunes, whose rows
  // carry a placeholder until they are rendered: the loaded track and the queue
  // entries take them.  A picked tune keeps its own.
  function takeMeasuredLengths(map) {
    let hit = false;
    const apply = (t) => {
      if (!t || typeof t !== 'object' || Number.isInteger(t.subsong)) return;
      const sec = Number(map[t.id]);
      if (!(sec > 0) || !isRenderOnlyDuration(t)) return;
      if (Math.abs(sec - (Number(t.duration) || 0)) < 0.5) return;
      t.duration = sec;
      hit = true;
    };
    queue.forEach(apply);
    if (_track && !queue.includes(_track)) apply(_track);
    if (hit) { emit('queuechange', { queue, queueIdx }); _saveQueueSoon(); }
    return hit;
  }
  document.addEventListener('soniqboom:durations-probed', (e) => {
    const map = e && e.detail && e.detail.durations;
    if (map && typeof map === 'object') takeMeasuredLengths(map);
  });

  function patchTrackFields(id, fields) {
    if (!id || !fields || typeof fields !== 'object') return null;
    let changed = null;
    const apply = (t) => {
      if (!t || typeof t !== 'object' || t.id !== id) return;
      const keep = {};
      for (const k of _TUNE_KEYS) if (k in t) keep[k] = t[k];
      if (Number.isInteger(t.subsong)) keep.duration = t.duration;
      changed = changed || {};
      for (const [k, v] of Object.entries(fields)) {
        if (!(k in keep) && !(k in changed) && JSON.stringify(t[k]) !== JSON.stringify(v)) changed[k] = v;
      }
      Object.assign(t, fields, keep);
    };
    queue.forEach(apply);
    if (_track && !queue.includes(_track)) apply(_track);
    if (changed && _track && _track.id === id && 'mediaSession' in navigator
        && ('title' in changed || 'artist' in changed || 'album' in changed)) {
      try {
        const m = navigator.mediaSession.metadata;
        navigator.mediaSession.metadata = new MediaMetadata({
          title: _track.title || '', artist: _track.artist || _track.album_artist || '',
          album: _track.album || '', artwork: (m && m.artwork) ? [...m.artwork] : [],
        });
      } catch (_) {}
    }
    return changed;
  }

  return {
    patchTrackFields, markGone, markUnplayable,
    get analyser()       { return analyser; },
    get vuAnalyser()     { return vuAnalyser; },
    get ctx()            { return ctx; },
    get eqFilters()      { return eqFilters; },
    get eqPreGain()      { return eqPreGain; },
    // The EQ band definitions {freq, type, Q} (exist before the graph does).
    get eqBandDefs()     { return EQ_BAND_DEFS.map(d => ({ ...d })); },
    eqTaps, releaseEqTaps,
    vuTaps, releaseVuTaps, routeExternalAudio, voiceOverlay,
    get replayGain()     { return replayGain; },
    get currentTrackId() { return trackId; },
    // The track the now-playing markers show: the current one, unless its
    // start failed (nothing plays) — then ''.
    get nowPlayingId()   { return _startFailedNow() ? '' : (trackId || ''); },
    get startFailed()    { return _startFailedNow(); },
    get playing()        { return !audio.paused; },
    // A track still starting (playTrack → its 'playing'): Play / Space leave
    // it alone; the bar's Play key shows it ('startingchange').
    get isStarting()     { return _isStarting(); },
    // A seek kept for the end of a growing render of unknown length (percent),
    // or null ('seekpending').
    get pendingSeekPct() { return _pendingSeekPct; },
    get queue()          { return queue; },
    get queueIdx()       { return queueIdx; },
    get currentTrack()   { return _track; },
    get repeatMode()     { return repeatMode; },
    get shuffle()        { return shuffle; },
    get currentTime()    { return _currentTime(); },
    get audio()          { return audio; },
    // This page's ``pw=`` tag for prewarm requests made elsewhere (row hover).
    get prewarmId()      { return PREWARM_PAGE_ID; },
    // Streaming quality (per device; '' = the original file): read / set —
    // a new setting applies from the next track.  ``setQualityOff``: this
    // page always plays the original (a multi-room room).
    get streamQuality() {
      try { return localStorage.getItem(QUALITY_KEY) || ''; } catch (_) { return ''; }
    },
    setStreamQuality(v) {
      const n = parseInt(v, 10);
      try {
        if (QUALITY_KBPS.has(n)) localStorage.setItem(QUALITY_KEY, String(n));
        else localStorage.removeItem(QUALITY_KEY);
      } catch (_) { /* private mode: the original */ }
      emit('qualitychange', { quality: QUALITY_KBPS.has(n) ? String(n) : '' });
    },
    setQualityOff(on) { _qualityOff = !!on; },
    getAudioContext()    { return ctx; },
    getSourceNode()      { return source; },
    fmt,
    playTrack, playPause, seek, setVolume, next, prev, setQueue, playSource,
    // Stop after this track (the sleep timer): arm / read it; ``pauseNow``
    // pauses at once (never a toggle); ``cancelCrossfade`` ends a fade under
    // way (the sleep fade owns the volume).  Events 'stopatendchange' {on},
    // 'stopatend' (it stopped there; the next entry is cued).
    setStopAtEnd, get stopAtEnd() { return _stopAtEnd; }, pauseNow,
    cancelCrossfade: () => _cancelCrossfade(),
    // Keep the screen on while playing?  ``fn()`` is asked each time (null:
    // always — the default); ``refreshWake()`` when its answer may have changed.
    setWakePolicy, refreshWake,
    noteServerRestart,
    // Diagnostics / tests: the live queue-source state (null for a plain array).
    // Radio Mode: how many of ITS tracks are still queued right after the current one.
    get radioActive() { return _radioActive; },
    clearAutoUpcoming,
    // What plays on when the queue runs out (autoplay): see _queueEndStep.
    setQueueEndProvider,
    holdAutoplay,
    get autoUpcoming() { return _autoUpcoming(); },
    get autoAhead() { return _autoUpcoming().length; },
    get queueSource() {
      return _src ? { desc: _src, mode: _srcMode, seed: _seed, total: _srcTotal,
                      ordNext: _ordNext, shufNext: _shufNext, ended: _srcEnded,
                      hasMore: _srcHasMore() } : null;
    },
    addToQueue, addAllToQueue, playNext, insertAfterTrack, removeFromQueue, reinsertInQueue, moveInQueue,
    playStation, stopStation, updateStationArt, setStationNowPlaying,
    get stationMode() { return _stationMode; },
    get station()     { return _station; },
    snapshotQueue, restoreQueue,
    // Queue sync across devices (per browser; see _offerServerQueue).
    get queueSync()          { return queueSyncEnabled(); },
    setQueueSync(on)         { setQueueSyncEnabled(!!on); },
    get queueSyncSupported() { return _qsyncSupported; },
    // Who saved the queue on offer ("Resume the queue from …?"), or null.
    get queueOffer()         { return _qsyncOffer ? _qsyncOffer.who : null; },
    // …and the rest of it: { who, changed (ms), count, index, position (s),
    // currentId, subsong }, or null.
    get queueOfferInfo()     { return _offerInfo(); },
    // () → true / false; ({play: true}) → a promise of 'playing' / 'cued' / 'none'.
    resumeQueueOffer,
    // ``fn()`` → a promise the toast waits for before it shows (app.js: the
    // startup logo and the first-run guide are over).
    setOfferGate,
    // ``fn(info)`` → true while the page shows the offer itself (Home's resume
    // card): no toast.  Registering one asks the server at once (once signed in).
    setOfferSurface,
    // → a promise of ``queueOfferInfo`` (or null) once the first check is done.
    whenQueueOffer,
    // What Play starts while nothing is loaded (a restored / resumed queue), and where.
    get cuedTrack()          { return _cuedTrack(); },
    get cuedSec()            { return _cuedSec(); },
    // When that cued queue was saved (ms since the epoch), or null.
    get cuedSavedAt()        { return _cuedSavedAt(); },
    toggleShuffle, toggleRepeat: _toggleRepeatButton, setRadioActive,
    // (a track still starting is replaced by the phone's radio: no longer starting)
    suspendForExternalAudio: (v) => { if (v) _startingSeq = -1; suspendForExternalAudio(v); _syncStarting(); },
    // Stop the transcode-status poll + WS-fallback watchdog and abort any
    // in-flight transcode-status fetch.  Called by app.js's
    // _cancelAncillaryFetches() on folder navigation to free a browser
    // connection slot.  Never touches the playing audio stream.
    cancelAncillaryFetches() { _stopTranscodePolling(); },
    // WS bridge: app.js's library-WebSocket ``transcode_progress`` handler
    // feeds samples here.  Drives the convert badge AND, on ready, the
    // ``transcode-ready`` waveform-refresh emit; on error, tears the badge
    // down.  Filters internally by the playing trackId so stale per-track
    // messages are ignored.
    onTranscodeProgress(trackId, percent, etaSeconds, ready, error) {
      _onTranscodeProgress(trackId, percent, etaSeconds, ready, error);
    },
    get convertDelay()       { return _getConvertDelay(); },
    setConvertDelay(ms)      { localStorage.setItem(CONVERT_DELAY_KEY, String(ms)); },
    get shuffleReplaysPlayed() { return _shuffleReplaysPlayed(); },
    // Settings → "Tracks on unavailable drives" (offline.js): Mark / Hide → the
    // queue passes tracks flagged ``offline`` by when it moves on by itself.
    get offlineSkip()        { return _offlineSkip; },
    get lastStartAllOffline() { return _startAllOffline; },
    setOfflineSkip(on)       { _offlineSkip = !!on; },
    // Settings → "Skip short tunes" (seconds, 0 = off) — health.js.
    setSkipShort(secs, placeholders) {
      const n = Number(secs); _shortSecs = Number.isFinite(n) && n > 0 ? n : 0;
      if (Array.isArray(placeholders) && placeholders.length) _placeholderLens = placeholders.map(Number);
    },
    get skipShortSecs()      { return _shortSecs; },
    // The current track was picked by the listener (a click), not dealt.
    get explicitPick()       { return _explicitPick; },
    // The current track's start was the listener's (a click, Play, Next / Prev,
    // a list or radio they started) — false when the queue moved on by itself
    // (a track ended, a crossfade, autoplay or a radio refill going on).
    get startedByUser()      { return !_byQueue; },
    get autoplayHeld()       { return _oneOff || _autoplayHeld; },
    // ``fn(track, message)`` → ``{ label, run(track) }`` | null: an action the
    // "couldn't play" toast offers for that track (health.js: Mark broken).
    setFailAction(fn)        { _failAction = typeof fn === 'function' ? fn : null; },
    // Why auto-play passes ``t`` by ('offline' | 'unplayable' | 'broken' | 'corrupt' |
    // 'short' | '') — the queue panel's reasons, the multi-room master's skip.
    skipReason(t)            { return _skipReason(t); },
    // Does the server render ``t`` (SID, trackers, Amiga, chip formats, MIDI…)?
    isRenderedTrack(t)       { return _isRenderedTrack(t); },
    // The own length of the tune entry ``t`` plays (seconds, 0 = unknown).
    tuneLength(t)            { return t && typeof t === 'object' ? _tuneLen(t) : 0; },
    reanchorOrdered()        { _ordReanchor = true; if (_srcMode === 'ordered') _srcEnded = false; },
    // Rows of the queue changed in place (offline.js re-flagged them): repaint
    // the queue views and keep the saved copy in step.
    refreshQueueView()       { emit('queuechange', { queue, queueIdx }); _saveQueueSoon(); },
    // Takes effect at the next deal (shuffle switched on, or a new queue).
    setShuffleReplaysPlayed(on) {
      try { localStorage.setItem(SHUFFLE_REPLAY_KEY, on ? '1' : '0'); } catch (_) {}
    },
    get crossfade()          { return _getCrossfade(); },
    setCrossfade(sec)        { localStorage.setItem(CROSSFADE_KEY, String(Math.max(0, Math.min(12, sec)))); },
    // Stereo width of retro tunes, percent: this browser's own (null: the
    // server's setting) — ``setStereoWidth(null)`` follows the server again.
    // Endless play of looping tunes in this browser (see ENDLESS_KEY), and
    // whether the current track plays endlessly now.
    get endlessPref()        { return _endlessPref(); },
    setEndlessPref(on)       { try { localStorage.setItem(ENDLESS_KEY, on ? '1' : '0'); } catch (_) {} },
    get endless()            { return _endlessOn; },
    get stereoWidthOwn()     { return _ownWidth(); },
    get stereoWidth()        { return _stereoWidthPct(); },
    setStereoWidth(pct)      {
      try {
        if (pct === null || pct === undefined || pct === '') localStorage.removeItem(STEREO_WIDTH_KEY);
        else localStorage.setItem(STEREO_WIDTH_KEY, String(_clampWidth(Number(pct))));
      } catch (_) {}
      try { _applyStereoWidth(_track); } catch (_) {}
    },
    // What the chain does now (tests, diagnostics): {pct, on, same, cross}.
    widthState()             {
      const g = _width ? [_width.same[0].gain.value, _width.cross[0].gain.value] : [1, 0];
      return { pct: _widthPct, on: _widthOn, same: g[0], cross: g[1] };
    },
    get replayGainMode()     { return _getRgMode(); },
    get levelTags()          { return _levelTags(); },
    setLevelTags(on)         {
      localStorage.setItem(TAGS_KEY, on ? '1' : '0');
      try { _applyReplayGain(_track); } catch (_) {}
      // Off: the current track levels by a measurement it has (render-status);
      // a tagged file without one is measured now, for its next play.
      if (!on && _track) { try { _fetchLoudness(_track, _playSeq); } catch (_) {} }
    },
    setReplayGainMode(m)     {
      const next = (m === 'off' || m === 'track' || m === 'album' || m === 'auto') ? m : 'album';
      localStorage.setItem(RG_KEY, next);
      // Re-apply for the currently loaded track so the user hears the
      // change immediately instead of waiting for the next track.
      try { _applyReplayGain(_track); } catch (_) {}
    },
    // Any event name: the list is made on first use.  (A fixed list here once
    // dropped every listener for an event it did not name — 'transcode-ready',
    // 'playrecorded', 'sidwasmvu', 'sidwarm' never reached app.js.)
    on(evt, fn) { if (typeof fn === 'function') (_handlers[evt] ||= []).push(fn); },
  };
})();
