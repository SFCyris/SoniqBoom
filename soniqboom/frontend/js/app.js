// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * app.js — Bootstrap: wires all modules together, binds global UI events.
 *
 * IMPORTANT: every import below uses the bare ``./<module>.js`` URL with
 * NO ``?v=`` query string.  Under ES module semantics two URLs that differ
 * only in query string are *different modules* — each gets its own copy
 * of every closure-scoped state (``STATE.user``, ``_track``, ``_handlers``,
 * etc).  The other modules (library.js, queue.js, trackinfo.js, …) all
 * import each other with the bare URL, so app.js must do the same or
 * we end up with two singletons for every module: one initialized via
 * app.js's boot, one read by everyone else.  The visible failure mode
 * was the admin gear demanding re-login because admin.js's Auth instance
 * had ``STATE.user = null`` even after the user signed in — app.js's
 * Auth had STATE.user populated, but admin.js was reading from the
 * other copy.  Same bug recurred for Player (player-bar not updating),
 * which prompted this fix.
 *
 * Cache invalidation is handled at TWO layers above this file:
 *   1. ``app.js?v=N`` in index.html — bumping N forces a fresh fetch
 *      of app.js, which re-runs all top-level evaluation (including
 *      every import here).
 *   2. ``SHELL_VERSION`` in sw.js — bumping wipes the entire SW asset
 *      cache so stale ``./<module>.js`` entries from before the fix
 *      get discarded.
 */
import { Auth }       from './auth.js';
import { Player }     from './player.js';
// Experimental in-browser SID playback flag — see sid-wasm-player.js.  Removing
// the feature: delete this import + the two references to it below.
import { sidWasmPlaybackEnabled } from './sid-wasm-player.js';
// The voice mixer's read-ahead of a tune that starts playing (its Mute / Solo
// run on the server): with the page, not with Track Info, which loads lazily.
import { voicesOffered, voicesConfirmed } from './voices/warm.js';
// The ways to Track Info › Voices: the meter as a button, X, the bar's keys.
import { syncVoicesButton, VOICES_NONE_TEXT } from './voices/discover.js';
// The player bar's VOICES · PIANO / VOICES · PATTERN keys (UX8 P10, D20).
import { barKeys, engagedKey, openOnceDue, openOnceTab, openOnceText, fitMode, paintKeys,
         DONT_OPEN_LABEL } from './player/voices_keys.js';
import { pianoOffered } from './ti_tabs.js';
import { patternOffered } from './home_model.js';
// Expose Player on the global so the cast picker (a plain non-module
// script — see index.html) can read currentTrackId without becoming
// an ES module itself.  Module-isolation purists may wince; this is
// a deliberate single-call-site escape hatch.
window.SoniqBoom = window.SoniqBoom || {};
window.SoniqBoom.player = Player;
import { Library }    from './library.js';
import { forgetCover, forgetAllCovers } from './cover_status.js';
import { watchPlays } from './art_intent.js';
import { LibSync, snapshotPlan, watchBootLoads } from './lib_sync.js';
import { Search }     from './search.js';
import { FolderTree } from './foldertree.js';
// Equalizer stays a static import on purpose: its module body restores the
// saved EQ gains from localStorage into Player.eqFilters at load — deferring
// it would play everything flat until the user first presses E.  Imported
// bare (no ?v=) like the other shell modules — it's precached and cache-busted
// by the service worker's SHELL_VERSION, not a per-file query string.
import { Equalizer }  from './equalizer.js';
import { Queue }      from './queue.js';
import { Playlist }   from './playlist.js';
import { RadioMode }  from './radio.js';
// The radio session (outlives its panel; autoplay at a queue's end), the ♥
// and the offline downloads — shared with the phone (UX8).
import { initRadioSession } from './radio_session.js';
import { Stars } from './stars.js';
import { isDownloaded, downloadTrack, removeDownload } from './offline_audio.js';
import { Offline }    from './offline.js';
import { Health, nothingToPlayText } from './health.js';

// ── Lazily-loaded modules ─────────────────────────────────────────────────────
// admin.js (~150 KB), visualizer.js (~108 KB) and trackinfo.js (+ its viz
// deps) together are ~45% of the eager JS bundle but none are needed for
// first paint.  Admin and TrackInfo load on the interaction that opens
// them.  Visualizer is different: its module body attaches the Player
// hooks that auto-start the canvas with playback, so it loads on first
// idle (not first keypress) and reconciles if playback already started.
//
// Each is a lazyModule (lazy_load.js): a failed load is tried again on the
// next use, and a failure somebody asked for is told with Reload
// (lazy_panels.js panelFailed).
// The Settings panel's markup waits in <template id="admin-panel-tpl"> (inside
// #admin-overlay) until this first call: it goes into place BEFORE admin.js is
// imported, since that module's body looks its elements up.
const _mountAdminPanel = () => {
  const tpl = document.getElementById('admin-panel-tpl');
  if (tpl && !document.getElementById('admin-panel')) tpl.replaceWith(tpl.content.cloneNode(true));
};
const loadAdmin = lazyModule('./admin.js', {
  pick: m => m.Admin, before: _mountAdminPanel, onFail: panelFailed('Settings') });
const loadTrackInfo = lazyModule('./trackinfo.js', {
  pick: m => m.TrackInfo, onFail: panelFailed('Track Info') });
const loadVisualizer = lazyModule('./visualizer.js', {
  pick: m => m.Visualizer, onFail: panelFailed('The visualizer') });
import { lazyModule } from './lazy_load.js';
import { loadStations, panelFailed } from './lazy_panels.js';
import { readOpenOn, landing, homeNoticeDue } from './open_on.js';
import { Toast, trapFocus, subsongWireToTune, subsongStartOf, staticArtUrl } from './utils.js';
// The per-voice VU meter's data (sidecar parse / fetch, eligibility, levels,
// label thinning, re-ask ladders) — shared with the phone's Now Playing.
import { parseVUMR, createVumrFetcher, vuEligible, vuKeyOf, vuLabelStep,
         vumrLevelsAt, fftColumnLevels, vuFallbackText, FFT_FALLBACK_BARS,
         serverPassTrack, vuVoiceLabel, multiSidTrack, vuExpectedVoices, MULTI_SID_VU_RETRY_MS,
         psidChipCount,
         vuRetryDelay,
         SID_VU_RETRY_MS, AMIGA_VU_RETRY_MS, AMIGA_VU_SETTLE_S,
         AMIGA_VU_SETTLE_POLL_MS, AMIGA_VU_SETTLE_MAX_WAITS } from './vu/vumr.js';
// Modern's meter, Pulse: mirrored capsules on a canvas (Retro: LED columns, needles).
import { createPulseMeter } from './vu/pulse.js';
// The shared Modern / Retro hi-fi look: the waveform's colours follow it, and
// the Retro player bar adds twin needle meters to the VU meter.
import { getUiStyle, setUiStyle, onUiStyleChange } from './ui_style.js';
import { styleSwitchText } from './ui_style_switch.js';
import { welcomeLead } from './welcome_lead.js';
import { parseSettingsHash } from './settings_link.js';
import { parseRoute } from './routes.js';
import { upgradeSettingsPaths } from './settings_open.js';
import { introWanted, armIntroDismiss } from './startup_intro.js';
import { multiroomOn, paintMultiroomEntries } from './multiroom_entry.js';
import { castOn, paintCastEntries } from './cast_entry.js';
import { initSidebarFades } from './sidebar_fade.js';
import { createVuNeedles } from './player/vu_needles.js';
import { bindWaveSeek } from './player/wave_seek.js';
import { createBarMedium } from './player/bar_medium.js';
import { createLiveWave } from './player/live_wave.js';
import { createScanRate, feedScan, scanLine } from './scan_eta.js';
// Expose Toast globally so the classic-script cast picker (cast_picker.js,
// not an ES module) can call ``Toast.info(…)``.  Without this all
// ``if (window.Toast) Toast.x(…)`` guards in cast_picker fall through —
// QA-2 P0 flagged the user-visible result: no codec-choice toast, no
// "stopped casting" confirmation.  Same global-escape-hatch pattern as
// ``window.SoniqBoom.player`` above; documented at that comment.
window.Toast = Toast;

// The page's first loads report the library generation they were served at
// (lib_sync.js): one that answers after the first sync point at another
// generation re-reads the view once.
watchBootLoads(LibSync, () => _rereadLibrary());

// Abort all playback-ancillary fetches (waveform, VUMR, transcode-status
// poll) when the user navigates folders, so a slow remote response can't
// keep holding one of the browser's ~6 per-host connection slots while the
// user is waiting on the folder listing.  NEVER touches the playing audio
// element's stream — only metadata/preparation fetches.  Invoked at the
// top of the FolderTree.onSelect callback.  ``_waveformFetchAbort`` and
// ``_vuFetch`` are module-scope bindings declared elsewhere in this
// file; this function only runs at user-navigation time, well after module
// init, so their bindings are always live by then.
function _cancelAncillaryFetches() {
  if (_waveformFetchAbort) {
    try { _waveformFetchAbort.abort(); } catch (_) {}
    _waveformFetchAbort = null;
  }
  _vuFetch.abort();
  try {
    if (Player && typeof Player.cancelAncillaryFetches === 'function') {
      Player.cancelAncillaryFetches();
    }
  } catch (_) { /* player not ready / no-op — non-critical */ }
}

// ── Codec capability handshake (WIN 5) ──────────────────────────────────
// Probe what this browser can actually decode via canPlayType and hand the
// result to the server in the ``sb_caps`` cookie, so the stream endpoint can
// direct-serve ALAC/AAC/Opus to capable browsers (no transcode) and transcode
// only for the rest — driven by real capability, not UA-sniffing.  FUTURE-PROOF:
// when a browser gains a codec, canPlayType reports it and the server adapts
// with no code change.  Runs at top-level so the cookie is set before the first
// stream request.  Best-effort — any failure just leaves the server on its UA
// heuristics.
(function setCodecCaps() {
  try {
    const a = document.createElement('audio');
    const can = (t) => { const r = a.canPlayType(t); return r === 'probably' || r === 'maybe'; };
    const caps = [];
    if (can('audio/mp4; codecs="alac"'))       caps.push('alac');
    if (can('audio/mp4; codecs="mp4a.40.2"'))  caps.push('aac');
    if (can('audio/ogg; codecs="opus"'))       caps.push('opus');
    if (can('audio/ogg; codecs="vorbis"'))     caps.push('vorbis');
    if (can('audio/flac'))                     caps.push('flac');
    // 1-year, path=/, Lax so it rides every same-origin stream request.  An
    // empty value (no codec probed true) is treated server-side as undeclared
    // → UA fallback, so it's harmless.
    document.cookie = 'sb_caps=' + caps.join('.')
      + '; path=/; max-age=31536000; SameSite=Lax';
  } catch (_) { /* no-op — server falls back to UA detection */ }
})();

// ── Service Worker — offline-instant shell (PERC-6) ─────────────────────
// Registered at top-level so the SW takes control on the first
// navigation; subsequent loads paint from the precache in <50 ms.
// Skipped on http:// (only) because Service Workers require a secure
// context (https or localhost).  Best-effort — registration failure is
// silent because the app works perfectly without an SW.

// True once the user has interacted with the page (a click or a key).  The SW
// auto-apply below refuses to silently reload after ANY interaction, so it can
// never eat a click — e.g. a double-click-to-play whose auto-reload would
// swallow the first click, leaving "nothing happens, click again to play" — nor
// discard a half-typed form.  Those cases fall back to the dismissible banner.
let _userInteracted = false;
const _markInteracted = () => { _userInteracted = true; };
window.addEventListener('pointerdown', _markInteracted, { capture: true });
window.addEventListener('keydown', _markInteracted, { capture: true });

if ('serviceWorker' in navigator) {
  window.addEventListener('load', () => {
    navigator.serviceWorker.register('/sw.js', { scope: '/' })
      .then((reg) => {
        // Force an immediate update check — don't wait for the browser's lazy
        // (~24 h) one — so a fresh deploy is detected on THIS load.
        // (Its promise rejects when the check can't run — offline, the worker
        // being replaced (Firefox: InvalidStateError): nothing to do then.)
        try { const u = reg.update(); if (u && typeof u.catch === 'function') u.catch(() => {}); } catch (_) {}

        // Apply a newly-installed UPDATE.  Auto-apply (skip-waiting + one
        // reload) ONLY when the tab is pristine: the update landed within
        // AUTO_WINDOW_MS of page open, the user has NOT interacted yet
        // (_userInteracted — so we can never eat a click or reload mid-play/
        // -render), and nothing is playing/buffering (_audioBusy).  Any of
        // those false → the dismissible banner instead, so a silent reload can
        // never swallow a click, cut playback, or wipe a half-typed form.  A
        // once-per-session guard stops a wedged activation from re-firing.
        // (Only act when there's already a controller — the first-ever install
        // activates silently and must not reload.)
        const AUTO_WINDOW_MS = 12000;
        const consider = (worker) => {
          if (!worker || !navigator.serviceWorker.controller) return;
          // Refresh was pressed and the page reloaded before the new version
          // took over: finish what the listener asked for (once).
          let asked = false;
          try { asked = sessionStorage.getItem('sb_sw_update_asked') === '1';
                sessionStorage.removeItem('sb_sw_update_asked'); } catch {}
          if (asked) {
            _applyUpdate(worker);
            setTimeout(() => _showUpdatePrompt(worker), 5000);
            return;
          }
          let autoTried = false;
          try { autoTried = sessionStorage.getItem('sb_sw_autoupdate') === '1'; } catch {}
          const fresh = (typeof performance !== 'undefined')
            ? performance.now() < AUTO_WINDOW_MS : false;
          if (fresh && !autoTried && !_userInteracted && !_audioBusy()) {
            try { sessionStorage.setItem('sb_sw_autoupdate', '1'); } catch {}
            _applyUpdate(worker);
            // If activation wedges (no controllerchange → no reload), surface
            // the banner after a grace period so the update stays reachable.
            setTimeout(() => _showUpdatePrompt(worker), 5000);
          } else {
            _showUpdatePrompt(worker);
          }
        };
        // Consider a worker once it reaches `installed`, whatever state it is in
        // now.  Handling reg.installing (not just reg.waiting + a FUTURE
        // updatefound) closes a Firefox-only gap: Gecko interleaves the
        // navigation soft-update vs `load` differently, so the new SW can be
        // MID-INSTALL (updatefound already fired before this listener attached)
        // when we get here — previously that update was never applied and the
        // tab stayed on the old SW, serving stale unversioned modules.
        const watch = (worker) => {
          if (!worker) return;
          if (worker.state === 'installed') { consider(worker); return; }
          worker.addEventListener('statechange', () => {
            if (worker.state === 'installed') consider(worker);
          });
        };
        if (reg.waiting) consider(reg.waiting);         // already installed & waiting at load
        else { try { sessionStorage.removeItem('sb_sw_autoupdate'); } catch {} }   // re-arm for a future update
        if (reg.installing) watch(reg.installing);      // mid-install at load (Firefox timing) — previously missed
        reg.addEventListener('updatefound', () => watch(reg.installing));
        // A tab left open for days still hears of a new version (its banner
        // above): look again when it comes back into view, at most every 30
        // minutes.  (sw.js is small; an unchanged one is a 304.)
        // A tab that stays in view (a second screen) looks on a 30-minute timer.
        let lastLook = Date.now();
        const lookAgain = () => {
          if (document.visibilityState !== 'visible' || Date.now() - lastLook < 30 * 60000) return;
          lastLook = Date.now();
          try { const u = reg.update(); if (u && typeof u.catch === 'function') u.catch(() => {}); } catch (_) {}
        };
        document.addEventListener('visibilitychange', lookAgain);
        setInterval(lookAgain, 5 * 60000);
      })
      .catch(() => { /* SW disabled in this browser — no fallback needed */ });
  });
}

// True if any media element is actively in use — playing, buffering/RENDERING
// toward playback, or paused mid-track — so a SW update never interrupts it.
// `currentTime > 0` alone would miss the buffering/rendering window (play()
// flips paused→false but currentTime stays 0 for SECONDS on a server-rendered
// SID / remote DSD), so key on a real source + not-ended + (playing OR advanced
// OR data-ready).  Errs busy (true) on any exception.
function _audioBusy() {
  try {
    return [...document.querySelectorAll('audio')].some(a =>
      (a.currentSrc || a.src) && !a.ended
      && (!a.paused || a.currentTime > 0 || a.readyState >= 2));
  } catch { return true; }
}

// Skip-waiting the freshly-installed SW and reload ONCE as soon as it takes
// control of the page, so the new JS/CSS is picked up.  Shared by the idle
// auto-update path (consider() above) and the banner's Refresh button (which
// may ask again: the first ask may have gone to a worker a newer one replaced).
let _swReloadArmed = false;
function _applyUpdate(worker) {
  if (!worker) return;
  if (!_swReloadArmed) {
    _swReloadArmed = true;
    navigator.serviceWorker.addEventListener(
      'controllerchange', () => window.location.reload(), { once: true },
    );
  }
  worker.postMessage({ type: 'SKIP_WAITING' });
}

// The update the banner applies: the one it was shown for, or a newer one
// that arrived while it was up (another deploy / server restart).
let _promptWorker = null;
// Reload anyway this long after Refresh when the new version hasn't taken
// over: its activation may wait on a request of the old one (the reload ends
// those), and the new page activates or offers the newest version.
const _UPDATE_RELOAD_MS = 4000;

// A small, dismissible banner shown when a newer build's SW is waiting AND
// audio is playing (so we don't auto-reload mid-song).  Clicking Refresh
// applies the update via _applyUpdate — a single click.
let _updatePromptShown = false;
function _showUpdatePrompt(worker) {
  if (!worker) return;
  _promptWorker = worker;
  if (_updatePromptShown) return;
  _updatePromptShown = true;
  const bar = document.createElement('div');
  bar.id = 'sb-update-prompt';   // utils.js docks toasts above it while it is up
  bar.setAttribute('role', 'status');
  bar.style.cssText = (
    'position:fixed;left:50%;transform:translateX(-50%);'
    + 'bottom:calc(var(--player-h, 88px) + 16px);z-index:9999;'
    + 'background:#1f3f7a;color:#fff;padding:10px 14px;border-radius:8px;'
    + 'box-shadow:0 6px 24px rgba(0,0,0,0.45);font:13px/1.4 system-ui,sans-serif;'
    + 'display:flex;align-items:center;gap:12px;max-width:90vw;pointer-events:auto;'
  );
  const msg = document.createElement('span');
  msg.textContent = 'A new version of SoniqBoom is available.';
  const refresh = document.createElement('button');
  refresh.textContent = 'Refresh';
  refresh.style.cssText = (
    'background:#fff;color:#1f3f7a;border:none;border-radius:5px;'
    + 'padding:5px 12px;font:600 13px system-ui,sans-serif;cursor:pointer;'
  );
  const dismiss = document.createElement('button');
  dismiss.textContent = '×';
  dismiss.setAttribute('aria-label', 'Dismiss');
  dismiss.style.cssText = (
    'background:none;color:#fff;border:none;font-size:18px;line-height:1;'
    + 'cursor:pointer;opacity:0.8;'
  );
  refresh.addEventListener('click', async () => {
    refresh.disabled = true;
    refresh.textContent = 'Updating…';
    let w = _promptWorker;
    try {
      const reg = await navigator.serviceWorker.getRegistration();
      w = (reg && reg.waiting) || w;     // the newest installed version
    } catch (_) { /* the one the banner knows */ }
    _applyUpdate(w);
    setTimeout(() => {
      try { sessionStorage.setItem('sb_sw_update_asked', '1'); } catch {}
      window.location.reload();
    }, _UPDATE_RELOAD_MS);
  });
  // Toasts already up move above the banner, and back down once it goes.
  // (``?.``: an older cached utils.js has no redock.)
  dismiss.addEventListener('click', () => { bar.remove(); _updatePromptShown = false; Toast.redock?.(); });
  bar.append(msg, refresh, dismiss);
  document.body.appendChild(bar);
  Toast.redock?.();
}

// Gate the rest of app boot on the auth overlay: if there's no valid
// session cookie, Auth.boot() shows the login overlay and the promise
// only resolves once the user signs in (or registers).  Anything below
// the awaited promise runs *after* we have a Auth.user identity.
// (auth/me, auth/status, ui-config and the track count are asked for while the
// modules load — index.html's boot-prefetch script hands their answers over.)
//
// The boot's one /api/ui-config answer (the alias map, the startup logo, …):
// ``window.__sbConfigP`` resolves to it (rejects when the request failed).  It
// is promised here, before the first await, so cast_picker.js (a deferred
// classic script that runs while this module awaits the sign-in) finds it; it
// is asked for once signed in — a signed-out answer leaves the folder names out.
let _sbConfigSettle = null;
window.__sbConfigP = new Promise((res, rej) => { _sbConfigSettle = { res, rej }; });
window.__sbConfigP.catch(() => {});
await Auth.boot();
await Auth.ready;
fetch('/api/ui-config').then((r) => {
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return r.json();
}).then(_sbConfigSettle.res, _sbConfigSettle.rej);

// Admins: a newer release (one toast per version) and the last upgrade's
// result — after the boot's own requests (update_notice.js).
if (Auth.isAdmin) {
  setTimeout(() => {
    import('./update_notice.js').then((m) => m.initUpdateNotice()).catch(() => {});
  }, 4000);
}

// The panels that load on first use (Settings, Track Info, Stations): their
// modules go into the HTTP cache once the page is idle — not while the audio
// is buffering (lazy_panels.js preloadLater; fetched, never run).
import('./lazy_panels.js').then((m) => m.preloadLater({
  busy: () => { const a = Player.audio; return !!a && !a.paused && a.readyState < 3; },
})).catch(() => {});

// ── Player bar UI bindings ────────────────────────────────────────────────────
const btnPlay    = document.getElementById('btn-play');
const btnPrev    = document.getElementById('btn-prev');
const btnNext    = document.getElementById('btn-next');
const btnShuffle = document.getElementById('btn-shuffle');
const btnRepeat  = document.getElementById('btn-repeat');
const btnRadio   = document.getElementById('btn-radio');
const seekBar    = document.getElementById('seek-bar');
const volBar     = document.getElementById('volume-bar');
const timeCur    = document.getElementById('time-cur');
const timeDur    = document.getElementById('time-dur');
const playerTitle    = document.getElementById('player-title');
const playerMetaTags = document.getElementById('player-meta-tags');
const playerPathCrumb = document.getElementById('player-path-crumb');
const playerArt      = document.getElementById('player-art');
// Retro: the cover printed on the music's medium (player/bar_medium.js) — what
// the bar paints goes on its label, ``barMedium.slot()`` (Modern: #player-art).
const barMedium      = createBarMedium({ host: playerArt, player: Player });

// ── Waveform canvas ──────────────────────────────────────────────────────────
const waveformCanvas = document.getElementById('waveform-canvas');
const waveformCtx    = waveformCanvas ? waveformCanvas.getContext('2d') : null;
const waveformHit    = document.getElementById('waveform-hit');
let _waveformData    = null;   // Float array [0..1], 200 values
// AbortController for the in-flight waveform fetch.  Aborted on track
// change (a fresh _fetchWaveform supersedes it) and on folder navigation
// (_cancelAncillaryFetches) so the connection slot frees immediately.
let _waveformFetchAbort = null;
// Pending re-ask for a waveform whose audio was still being rendered (see
// _WAVEFORM_RETRY_MS).  A new fetch replaces it; a failed track stops it.
let _waveformRetryTimer = null;
// Track whose re-asks were stopped by a playback failure — asked once more if
// it does start playing after all (Play pressed again, a retry).
let _waveformStoppedFor = null;

const WAVE_H = 44; // visual height of waveform — much taller than the 3px seek-bar track

// Cached once per track so the per-tick draw never hits getComputedStyle
// (which forces a synchronous style/layout recalc and was contributing to
// Firefox audio-thread underruns and Chromium oscilloscope stutter).
let _accentColor = '#f0722a';
let _dimColor = 'rgba(255,255,255,0.32)';
let _lastSplitBar = -1;
let _cachedBarGeom = null; // { w, h, barCount, barW, gap }

// Played / not-yet-played bar colours: ``--pb-wave-on`` / ``--pb-wave-off`` on
// #player-bar (css/player-styles.css — the accent in Modern, an amber LCD in
// Retro hi-fi), else the accent and a dim white.
function _refreshAccentColor() {
  const bar = document.getElementById('player-bar');
  const cs = getComputedStyle(bar || document.documentElement);
  const on = cs.getPropertyValue('--pb-wave-on').trim()
    || getComputedStyle(document.documentElement).getPropertyValue('--accent').trim();
  const off = cs.getPropertyValue('--pb-wave-off').trim();
  if (on) _accentColor = on;
  _dimColor = off || 'rgba(255,255,255,0.32)';
}

// A look or theme change recolours the waveform, and re-fits it: the Retro
// time readouts are wider, so the seek bar it lies on is narrower.
function _restyleWaveform() {
  _refreshAccentColor();
  if (!waveformCanvas || !waveformCanvas.style.width) return;   // never placed yet
  _resizeWaveformCanvas();
  if (_waveformData) _drawWaveform(parseFloat(seekBar.value) || 0);
}
onUiStyleChange(() => requestAnimationFrame(_restyleWaveform));
new MutationObserver(() => requestAnimationFrame(_restyleWaveform))
  .observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });

function _resizeWaveformCanvas() {
  if (!waveformCanvas) return;
  const sb = document.getElementById('seek-bar');
  if (!sb) return;
  const sbRect     = sb.getBoundingClientRect();
  const parentRect = sb.parentElement.getBoundingClientRect();
  const dpr        = window.devicePixelRatio || 1;

  // Centre the taller canvas on the seek-bar track
  const topOffset = sbRect.top - parentRect.top - (WAVE_H - sbRect.height) / 2;
  waveformCanvas.style.left   = (sbRect.left - parentRect.left) + 'px';
  waveformCanvas.style.top    = topOffset + 'px';
  waveformCanvas.style.width  = sbRect.width + 'px';
  waveformCanvas.style.height = WAVE_H + 'px';
  if (waveformHit) {                // (the seek target over it — js/player/wave_seek.js)
    waveformHit.style.left   = waveformCanvas.style.left;
    waveformHit.style.top    = waveformCanvas.style.top;
    waveformHit.style.width  = waveformCanvas.style.width;
    waveformHit.style.height = waveformCanvas.style.height;
  }
  waveformCanvas.width  = sbRect.width * dpr;
  waveformCanvas.height = WAVE_H * dpr;
  waveformCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
  _cachedBarGeom = null;   // force geometry recompute on next draw
  _lastSplitBar  = -1;
}

function _drawWaveform(pct = 0) {
  if (!waveformCtx || !_waveformData || !_waveformData.length) return;

  // Bar geometry is stable for the lifetime of a track — compute once.
  if (!_cachedBarGeom) {
    const w = parseFloat(waveformCanvas.style.width)  || waveformCanvas.width;
    const h = parseFloat(waveformCanvas.style.height) || waveformCanvas.height;
    const barCount = _waveformData.length;
    const barW     = Math.max(1, w / barCount - 0.5);
    const gap      = (w - barW * barCount) / barCount;
    _cachedBarGeom = { w, h, barCount, barW, gap };
  }
  const { w, h, barCount, barW, gap } = _cachedBarGeom;

  // Convert pct → which bar is the split, and skip redraw if unchanged.
  // timeupdate fires ~4×/sec; on a 400-bar waveform that's still only
  // ~1 bar per tick of movement, so 3 out of every 4 redraws are no-ops.
  const stride    = barW + gap;
  const splitX    = (pct / 100) * w;
  const splitBar  = Math.min(barCount, Math.max(0, Math.floor(splitX / stride) + 1));
  if (splitBar === _lastSplitBar) return;
  _lastSplitBar = splitBar;

  // Two-pass fill, one fillStyle mutation per pass instead of per bar.
  waveformCtx.clearRect(0, 0, w, h);
  const halfH = h * 0.85;
  const yMid  = h / 2;

  waveformCtx.fillStyle = _accentColor;
  for (let i = 0; i < splitBar; i++) {
    const amp  = _waveformData[i];
    const barH = amp * halfH; if (barH < 1) continue;
    waveformCtx.fillRect(i * stride, yMid - barH / 2, barW, barH);
  }
  waveformCtx.fillStyle = _dimColor;
  for (let i = splitBar; i < barCount; i++) {
    const amp  = _waveformData[i];
    const barH = amp * halfH; if (barH < 1) continue;
    waveformCtx.fillRect(i * stride, yMid - barH / 2, barW, barH);
  }
}

// ``subsong``: the tune that is playing (a multi-tune SID / Amiga file renders
// each tune on its own) — the waveform is that tune's.  No subsong (a plain
// play of the file): the tune the server plays for it, its default.
// ``again``: the next ask for a waveform drawn while its audio renders — the
// bars drawn so far stay up until the answer replaces them.
// A FLAC with parts of its audio missing (server: core/flac_damage.py) says so
// once per page and track when it starts — found on this play (the waveform's
// reply) or before (the track's ``defect``) — instead of only skipping quietly.
const _damagedTold = new Set();
function _damagedNotice(trackId, detail) {
  if (!trackId || _damagedTold.has(trackId)) return;
  const cur = Player.currentTrack;
  if (!cur || cur.id !== trackId) return;
  _damagedTold.add(trackId);
  const what = String(detail || 'parts of its audio are missing').replace(/[.\s]+$/, '');
  Toast.warn(`“${cur.title || 'This track'}” is a damaged file: ${what}.`);
}

async function _fetchWaveform(trackId, subsong = null, attempt = 0, again = false) {
  const ss = Number.isInteger(subsong) ? subsong : null;
  const progressEl = document.querySelector('.player-progress');
  if (!again) { _wavePartialProgress = -1; _wavePartialStill = 0; _wavePartialAsks = 0; }
  // No waveform after all (an answer without one, a failure): bars drawn
  // while the audio rendered must not stay up.
  const blank = () => {
    _waveformData = null; _cachedBarGeom = null; _lastSplitBar = -1;
    if (waveformCtx && waveformCanvas) {
      waveformCtx.clearRect(0, 0, waveformCanvas.width, waveformCanvas.height);
    }
    progressEl?.classList.remove('has-waveform');
  };
  // Clear the OLD track's waveform immediately so the canvas blanks the
  // moment the user clicks a new song — otherwise the prior song's bars
  // stay painted (via the 4Hz timeupdate redraw loop) for the entire
  // fetch+compute round-trip (can be several seconds on a remote DSF).
  // Reads as "the new track inherits the old waveform briefly".  Also
  // resets the bar-geometry + last-split caches so the eventual real
  // data draws cleanly (same reason as the v17 fix when fresh data lands
  // — without resetting, the first paint at the same split position as
  // the prior frame gets no-op-skipped).
  if (!again) {
    _waveformData  = null;
    _cachedBarGeom = null;
    _lastSplitBar  = -1;
    if (waveformCtx && waveformCanvas) {
      waveformCtx.clearRect(0, 0, waveformCanvas.width, waveformCanvas.height);
    }
    progressEl?.classList.remove('has-waveform');
  }

  // Abort any waveform fetch still in flight from the prior track / call
  // so its connection slot frees immediately and its late response can't
  // race the fresh one below.  (The isStillCurrent() guard already drops
  // stale data, but aborting also frees the HTTP slot.)
  if (_waveformFetchAbort) {
    try { _waveformFetchAbort.abort(); } catch (_) {}
  }
  clearTimeout(_waveformRetryTimer);
  _waveformRetryTimer = null;
  _waveformStoppedFor = null;
  if (!trackId) return;   // a station: no track, no waveform (the empty-id request could only 404)

  // Stash this fetch's trackId so that, if the user advances tracks
  // while we're awaiting the response, the LATE arrival of the prior
  // track's waveform doesn't overwrite the now-current track's data.
  // Compared against the current track at every assignment site below.
  const fetchedFor = trackId;
  const isStillCurrent = () => {
    const cur = Player.currentTrack || (Player.queue && Player.queue[Player.queueIdx]);
    // Same file, same tune: a switch to another tune of it drops a late reply.
    return !!cur && cur.id === fetchedFor && (Number.isInteger(cur.subsong) ? cur.subsong : null) === ss;
  };

  const ctrl = (typeof AbortController === 'function') ? new AbortController() : null;
  _waveformFetchAbort = ctrl;

  try {
    // ``cache: 'no-cache'`` is intentional — without it the browser's
    // HTTP cache happily reuses the FIRST fetch's response (often the
    // silent-padded reading taken while the in-flight WAV was still
    // partial, or the all-zero placeholder from before the backend
    // self-heal landed) for every subsequent call against the same
    // URL.  ``transcode-ready`` then fires, we hit the endpoint again,
    // and the browser hands us the stale bytes — so the canvas paints
    // the same nothing-burger that was there at track-load.  Manifests
    // as "the waveform updates sometimes but not others" because cache
    // population/eviction is timing-dependent across formats and
    // browsers (Chrome's disk-cache eviction is LRU + size-bound; what
    // gets reused varies per session).  ``no-cache`` forces a
    // revalidation hit; combined with the backend's ``Cache-Control:
    // no-store`` header on this endpoint the body is always fresh.
    // ``partial=1``: while the audio renders, the part rendered so far.
    const res  = await fetch(`/api/tracks/${trackId}/waveform?partial=1${ss !== null ? `&subsong=${ss}` : ''}`,
                             ctrl ? { cache: 'no-cache', signal: ctrl.signal }
                                  : { cache: 'no-cache' });
    if (!isStillCurrent()) return;  // user advanced; discard late response
    if (!res.ok || res.status === 204) {          // 204: no waveform for this track
      blank(); return;
    }
    const data = await res.json();
    if (!isStillCurrent()) return;
    // A rendered track (SID, Amiga, tracker…) whose audio isn't rendered yet:
    // the server no longer renders just for the waveform — ask again shortly.
    if (data && data.pending) {
      if (again && _waveformData) {
        // (between two answers of a render being drawn — e.g. its file was
        // just moving into the cache: the bars drawn so far stay, ask again)
        const fast = ++_wavePartialStill < _WAVEFORM_PARTIAL_STALL;
        if (fast || attempt < _WAVEFORM_RETRY_MS.length) {
          _waveformRetryTimer = setTimeout(() => {
            _waveformRetryTimer = null;
            if (isStillCurrent()) _fetchWaveform(trackId, ss, fast ? attempt : attempt + 1, true);
          }, fast ? _WAVEFORM_PARTIAL_MS : _WAVEFORM_RETRY_MS[attempt]);
        }
        return;
      }
      if (attempt < _WAVEFORM_RETRY_MS.length) {
        _waveformRetryTimer = setTimeout(() => {
          _waveformRetryTimer = null;
          if (isStillCurrent()) _fetchWaveform(trackId, ss, attempt + 1);
        }, _WAVEFORM_RETRY_MS[attempt]);
      }
      return;
    }
    // The waveform endpoint returns two shapes that drifted apart over
    // time:
    //   • First fetch (computed inline)   → `{peaks: [...], rms: [...]}`
    //   • Cached fetch (read from store)  → flat list of RMS values
    // Both should render visibly.  Earlier code path treated _waveformData
    // as a Float array unconditionally, so the dict shape rendered
    // nothing (`_waveformData.length === undefined`) and the dim bars
    // RMS produces on high-dynamic-range tracks (DSD with clipping-loud
    // transients) read as "blocks with gaps" — every quieter chunk
    // normalised to <0.1 of peak became a 1-pixel bar invisible against
    // the dark seek-track.  Normalise to a single representation here:
    // prefer peaks (visually higher and more uniform) when available,
    // fall back to the rms list otherwise.  Apply a √ curve so the
    // small bars are still visible without losing the contrast at peaks.
    if (data && data.damaged) _damagedNotice(trackId, data.damaged.detail);
    let arr = null;
    if (Array.isArray(data.waveform)) {
      arr = data.waveform;
    } else if (data.waveform && typeof data.waveform === 'object') {
      arr = data.waveform.peaks || data.waveform.rms || null;
    }
    if (arr && arr.length) {
      // Square-root curve compresses the dynamic range so a 10:1 peak-to-
      // background ratio renders as ~3.2:1 visually — quiet music stays
      // visible (4-8 px instead of 1 px), loud peaks still stand out.
      // (Same trick Audacity / iZotope / Spotify use for visible
      // waveform display vs analytical RMS.)
      _waveformData = arr.map(v => {
        const n = Math.max(0, Math.min(1, Number(v) || 0));
        return Math.sqrt(n);
      });
    } else {
      _waveformData = null;
    }
    if (_waveformData) {
      progressEl?.classList.add('has-waveform');
      _refreshAccentColor();
      _resizeWaveformCanvas();
      // Invalidate the per-frame no-op-skip caches BEFORE drawing.
      // ``_drawWaveform`` short-circuits when ``splitBar === _lastSplitBar``
      // so consecutive timeupdate ticks at the same play position don't
      // repaint.  After ``_fetchWaveform`` swapped in fresh ``_waveformData``
      // that guard would silently swallow our redraw — the old pixels
      // stayed on the canvas (the silent-padded waveform from the partial
      // in-flight WAV) until something *else* moved the split.  The
      // SACD/DSF transcode-ready refresh hit this every time: new data
      // loaded, split still at the same position as the prior frame,
      // ``return`` before the new bars hit the canvas.  Resetting both
      // caches and using the current seek-bar position as the split point
      // forces a clean repaint at the correct play position.
      _cachedBarGeom = null;
      _lastSplitBar  = -1;
      const curPct = parseFloat(seekBar.value) || 0;
      _drawWaveform(curPct);
    } else {
      blank();
    }
    if (!(data && data.partial)) _wavePartialProgress = -1;     // (the whole waveform, or none)
    if (data && data.partial) {
      // Still rendering (points not rendered yet are null → no bar): ask
      // again — while the render moves on; a render that stopped moving is
      // asked on the slow schedule.
      const p = Number(data.progress) || 0;
      // (a render running past the length it was expected to have stays at
      // 1 until it ends: still moving)
      _wavePartialStill = (p > _wavePartialProgress || p >= 1) ? 0 : _wavePartialStill + 1;
      _wavePartialProgress = p;
      const fast = _wavePartialStill < _WAVEFORM_PARTIAL_STALL
                   && ++_wavePartialAsks <= _WAVEFORM_PARTIAL_MAX;
      if (fast || attempt < _WAVEFORM_RETRY_MS.length) {
        _waveformRetryTimer = setTimeout(() => {
          _waveformRetryTimer = null;
          if (isStillCurrent()) _fetchWaveform(trackId, ss, fast ? attempt : attempt + 1, true);
        }, fast ? _WAVEFORM_PARTIAL_MS : _WAVEFORM_RETRY_MS[attempt]);
      }
    }
  } catch (err) {
    // Swallow AbortError: an intentional cancel (track change / folder
    // nav) must NOT clear the canvas — the superseding fetch (or the
    // track-change canvas-clear above) owns the display now.  Only real
    // fetch failures blank the waveform.
    if (!(err && err.name === 'AbortError')) {
      blank();
    } else if (_waveformFetchAbort === null && _wavePartialProgress >= 0 && !_waveformRetryTimer
               && _waveformStoppedFor !== trackId && isStillCurrent()) {
      // A waveform being drawn while its audio renders, its ask cancelled by
      // a folder change (not by a newer ask, nor a failed play): ask on.
      _waveformRetryTimer = setTimeout(() => {
        _waveformRetryTimer = null;
        if (isStillCurrent()) _fetchWaveform(trackId, ss, attempt, true);
      }, _WAVEFORM_PARTIAL_MS);
    }
  } finally {
    if (_waveformFetchAbort === ctrl) _waveformFetchAbort = null;
  }
}

// Re-ask schedule for a waveform whose audio was still being rendered.
const _WAVEFORM_RETRY_MS = [2000, 4000, 8000, 15000, 30000];
// A waveform drawn while its audio renders: asked again this often, until the
// render has not moved for this many asks.
const _WAVEFORM_PARTIAL_MS = 1000;
const _WAVEFORM_PARTIAL_STALL = 20;
const _WAVEFORM_PARTIAL_MAX = 900;            // (15 minutes of asks at most)
let _wavePartialProgress = -1, _wavePartialStill = 0, _wavePartialAsks = 0;

// A track that failed to play will not get rendered audio from this attempt —
// stop re-asking for its waveform (each re-ask holds a connection up to 5 s).
// An autoplay block is not a failure: that track plays on the next click.  A
// waveform already drawn stays.
Player.on('error', ({ track, error } = {}) => {
  if (!track || !track.id || (error && error.name === 'NotAllowedError')) return;
  const cur = Player.currentTrack;
  if (!cur || cur.id !== track.id) return;
  if (_waveformRetryTimer || _waveformFetchAbort) {
    clearTimeout(_waveformRetryTimer);
    _waveformRetryTimer = null;
    if (_waveformFetchAbort) { try { _waveformFetchAbort.abort(); } catch (_) {} _waveformFetchAbort = null; }
    // (no waveform, or only the part drawn while it rendered: asked again
    // when the track does play)
    if (!_waveformData || _wavePartialProgress >= 0) _waveformStoppedFor = track.id;
  }
});
// The "now playing" equaliser icons (the list row, Track Info's tune row)
// stand still while playback is paused (app.css ``body.sb-paused``).
Player.on('statechange', ({ playing } = {}) => {
  document.body.classList.toggle('sb-paused', !playing);
});

Player.on('statechange', ({ playing } = {}) => {
  if (!playing || !_waveformStoppedFor) return;
  const cur = Player.currentTrack;
  if (cur && cur.id === _waveformStoppedFor && (!_waveformData || _wavePartialProgress >= 0)) _fetchWaveform(cur.id, cur.subsong);
  else _waveformStoppedFor = null;
});

// Debounce ``resize`` via rAF: the event fires many times per drag (often
// once per pixel) and each call to ``_resizeWaveformCanvas`` forces a
// layout read + DPR-scaled canvas rebuild.  Coalesce to a single pass per
// frame.
let _resizePending = false;
function _onSeekResize() {
  // A placed canvas follows the seek bar even without a waveform: Retro
  // hi-fi paints it as the LCD strip's glass.
  if (!_waveformData && !(waveformCanvas && waveformCanvas.style.width)) return;
  if (_resizePending) return;
  _resizePending = true;
  requestAnimationFrame(() => {
    _resizePending = false;
    _resizeWaveformCanvas();
    if (_waveformData) _drawWaveform(parseFloat(seekBar.value));
  });
}
window.addEventListener('resize', _onSeekResize);
// The seek bar also changes width without a window resize (the Retro row
// spanning the meters, a look switch) — the canvas follows it.
if ('ResizeObserver' in window && seekBar) new ResizeObserver(_onSeekResize).observe(seekBar);

// A station: a live, scrolling waveform in the same canvas (player/live_wave.js
// runs and stops itself; gated like the VU meter, by _nowPlayingVizOn).
window.SoniqBoom.liveWave = createLiveWave({
  canvas: waveformCanvas, bar: document.getElementById('player-bar'), player: Player,
  vizOn: _nowPlayingVizOn, place: _resizeWaveformCanvas,
});

// ── VU Meters for tracker/module playback ─────────────────────────────────────
const vuContainer = document.getElementById('vu-meters');
// Retro hi-fi: twin L/R needle meters beside the transport for the tracks
// WITHOUT this meter — ordinary audio (MP3, FLAC, …); a tracker / chip tune
// keeps its LED columns only (js/player/vu_needles.js).  _initVU, _stopVU and
// _placeVUContainer call its sync(); it follows the look, size and playback
// itself.  It reads the level before the volume setting (the slider's value).
const _vuNeedles = createVuNeedles({
  host: document.getElementById('vu-needles'),
  bar: document.getElementById('player-bar'),
  player: Player,
  volume: () => parseFloat(volBar.value),
  show: () => {
    const t = Player.currentTrack;
    return !!t && !t.station && !_vuEligible(t) && _nowPlayingVizOn();
  },
  fallback: () => {
    if (!_vuTapBuf || !_vuChannelCount) return null;
    let m = 0;
    for (let i = 0; i < _vuChannelCount; i++) if (_vuTapBuf[i] > m) m = _vuTapBuf[i];
    return [m, m];
  },
});
window.SoniqBoom.vuNeedles = _vuNeedles;   // debug / verification handle
// (the Pulse meter's state: layout, shown levels, whether its loop runs)
window.SoniqBoom.vuMeter = () => (_vuPulse ? _vuPulse.state : null);
let _vuAnalyser = null;
let _vuBars = [];
// Modern: the Pulse canvas meter (vu/pulse.js) instead of the DOM columns — a
// tune's voices, or the L / R levels of ordinary audio (_vuStereo) — null
// otherwise.
let _vuPulse = null;
let _vuStereo = false;
let _vuAnimFrame = null;
let _vuChannelCount = 0;

// Whether the now-playing viz group (which the VU meter belongs to) is ON.
// The player-bar VU meter is a now-playing visualization, so the "Enable
// visualizations" master switch and the "Now-playing" group toggle must gate
// whether it renders at ALL (the meter once kept dancing with every toggle
// off).  Read straight from localStorage
// to avoid an import cycle with the viz engine module — the key / shape is the
// engine's ``sb_viz_settings``.
function _nowPlayingVizOn() {
  try {
    const s = JSON.parse(localStorage.getItem('sb_viz_settings') || '{}');
    return s.enabled !== false && s.nowPlaying !== false;
  } catch {
    return true;   // default-on: never let a parse error hide the meter
  }
}

// The Modern look draws a tune's per-voice meter as the Pulse canvas; Retro
// (LED columns) and the FFT spectrum keep the DOM bars.
let _vuPulseFailed = false;   // (the canvas couldn't be made: DOM columns from then on)
function _wantPulse(useVUMR) {
  return !!useVUMR && !_vuPulseFailed && getUiStyle() !== 'retro';
}

// Modern: ordinary audio (MP3, FLAC, MIDI …) gets Pulse in stereo, the tracks
// Retro's needles show for.
let _vuStereoFailed = false;    // (no Web Audio: nothing to read, on this page)
function _wantStereoPulse(t) {
  return !!t && !t.station && !_vuEligible(t) && _nowPlayingVizOn()
    && !_vuPulseFailed && !_vuStereoFailed && getUiStyle() !== 'retro';
}

/** Start the stereo Pulse for ``track`` (false: none for it, or it runs). */
function _startStereoPulse(track) {
  if (!vuContainer || _vuStereo || !_wantStereoPulse(track)) return false;
  _stopVU();
  vuContainer.hidden = false;
  vuContainer.dataset.source = 'stereo';
  vuContainer.dataset.render = 'pulse';
  try {
    _vuPulse = createPulseMeter({
      host: vuContainer,
      stereo: {
        taps: () => Player.vuTaps('pulse'),
        release: () => Player.releaseVuTaps('pulse'),
        volume: () => parseFloat(volBar.value),
        unavailable: () => { _vuStereoFailed = true; _stopVU(); _placeVUContainer(); },
      },
      playing: () => !!(Player && Player.playing),
      reducedMotion: _vuRM,
      onScreen: () => _vuOnScreen,
    });
  } catch (e) {
    console.warn('VU: Pulse meter unavailable', e);
    _vuPulseFailed = true;
    _stopVU();
    return false;
  }
  _vuStereo = true;
  _vuChannelCount = 2;
  _placeVUContainer();
  return true;
}

// What the Pulse calls a voice the sidecar gives no name: a SID's are
// voices (V1 V2 V3, as the Voices tab's "Voice 1"), everything else's channels.
function _vuUnnamedKind(track) {
  return String((track && track.format) || '').split('/')[0].trim()
    .replace(/^PSID$/, 'SID') === 'SID' ? 'voice' : 'channel';
}

// Last track handed to _handleVU — so a live settings change can re-init the
// meter for the current track when the group is toggled back ON.
let _vuLastTrack = null;

// VU draw cadence — pinned to 15 Hz instead of the browser's
// requestAnimationFrame default (60 Hz).  The earlier 60 Hz draw was
// what triggered Firefox audio underruns: the main thread spending
// time per-frame inside ``getByteFrequencyData`` while the audio thread
// was also reading from the analyser starved the pipeline.  15 Hz looks
// identical to the eye for a VU meter and frees the budget back up.
const _VU_INTERVAL_MS = 66;
let _vuDrawTimer = null;
let _vuBuffer = null;
let _vuRunning = false;
let _vuOnScreen = true;   // opt 1.8: IntersectionObserver gate — pause the draw when the meter is off-screen
// prefers-reduced-motion gate for the VU meter.  The bars are driven by a JS
// setTimeout loop writing the `--vu-level` custom property as an inline style;
// the global CSS animation-neutralizer only catches @keyframes, NOT inline
// custom-property mutations, so reduced-motion must be enforced here in JS.
const _vuRM = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : null;

function _initVU(channelCount, opts) {
  if (!vuContainer) return;
  _stopVU();   // clears + hides the container (vuContainer.hidden = true)

  // Master / now-playing viz gate.  This is the single choke point every VU
  // render path funnels through (_handleVU, the modal re-parent in
  // _placeVUContainer, the SID retry ladder), so gating here hides the meter
  // in ALL instances when visualizations are off — _stopVU above already hid
  // it, so we just decline to rebuild.
  if (!_nowPlayingVizOn()) return;

  const useVUMR = !!(opts && opts.useVUMR);
  // Restore the parsed VUMR sidecar AFTER _stopVU cleared it — see
  // _handleVU for the reasoning.  When useVUMR is false (FFT path),
  // ``_vumr`` stays null and the FFT branch in _drawVU drives the bars.
  if (useVUMR && opts.vumr) {
    _vumr = opts.vumr;
  }
  _vuChannelCount = channelCount || 4;
  vuContainer.innerHTML = '';
  vuContainer.hidden = false;
  _vuBars = [];

  // Responsive preset: pick a layout based on bar width at the
  // container's current width.  Re-evaluated on every track change;
  // not on resize (cheap to re-init by triggering _handleVU again
  // from a resize handler if needed).
  // Decide whether this init is happening in (or destined for) the
  // track-info modal vs the player bar — affects the density tiers.
  // We read it from the actual parent at init time; _placeVUContainer
  // will trigger a rebuild if the destination changes mid-life.
  const _tiArtNow      = document.getElementById('ti-art');
  // (Retro: on the cover, #ti-art; Modern: under it, in .ti-left)
  const isInModalNow   = !!_tiArtNow && (vuContainer.parentNode === _tiArtNow
                         || vuContainer.parentNode === _tiArtNow.parentNode);
  const hostWidth      = vuContainer.clientWidth
                         || (isInModalNow ? 260 : window.innerWidth || 800);
  const preset = _layoutPreset(_vuChannelCount, hostWidth, isInModalNow);
  vuContainer.dataset.preset = preset;
  vuContainer.dataset.source = useVUMR ? 'vumr' : 'fft';

  // Channel numbers that don't fit their column (many channels, a narrow
  // meter) thin out to every 2nd / 4th / 8th / 16th channel, the others
  // marked with a dot — a mixing desk's scale; above 48 channels never
  // closer than every 8th.  (They overlapped into an unreadable strip.)
  const labelStep = vuLabelStep(_vuChannelCount, hostWidth);
  vuContainer.dataset.labelStep = String(labelStep);

  // Modern: the Pulse canvas meter (vu/pulse.js) — no DOM columns.  Its
  // own loop draws at display rate with meter ballistics; the 15 Hz chain
  // below still feeds the pattern-grid wash (__sbVuTap).
  let pulse = _wantPulse(useVUMR) && !!_vumr;
  if (pulse) {
    vuContainer.dataset.render = 'pulse';
    try {
      _vuPulse = createPulseMeter({
        host: vuContainer,
        vumr: _vumr,
        channels: _vuChannelCount,
        now: () => ((Player && typeof Player.currentTime === 'number') ? Player.currentTime : 0),
        playing: () => !!(Player && Player.playing),
        reducedMotion: _vuRM,
        onScreen: () => _vuOnScreen,
        // (a SID's three unnamed voices: V1 V2 V3, "Voice 1" — a tracker's
        // channels keep their numbers, "Channel 1")
        unnamed: _vuUnnamedKind(Player && Player.currentTrack),
      });
    } catch (e) {
      // (no 2D canvas): the DOM columns, for this page — not a retry per placement
      console.warn('VU: Pulse meter unavailable, using bars', e);
      _vuPulseFailed = true;
      _vuPulse = null;
      pulse = false;
    }
  }
  if (!pulse) delete vuContainer.dataset.render;

  for (let i = 0; i < (pulse ? 0 : _vuChannelCount); i++) {
    const col = document.createElement('div');
    col.className = 'vu-col';

    const bar = document.createElement('div');
    bar.className = 'vu-bar';
    bar.style.setProperty('--vu-hue', `${(i * 360 / _vuChannelCount) + 15}`);
    col.appendChild(bar);

    // Per-channel label visibility:
    //   roomy    → "CH:N" + pan circles    (≤4 ch in modal, wide in bar)
    //   compact  → "N"    + pan circles    (5-8 ch)
    //   numeric  → "N"    no pan           (>8 ch — keeps density manageable)
    //   mini     → no label, no pan         (truly narrow bars)
    if (preset !== 'mini') {
      const label = document.createElement('div');
      label.className = 'vu-col-label';
      const n = i + 1;
      if (labelStep > 1 && n !== 1 && n % labelStep !== 0) {
        label.classList.add('vu-col-dot');
        label.textContent = '·';
      } else {
        // A voice's name where it fits (a chip's "SQ1" / "DSP3" / "FM2"),
        // else its number; the full name is the tooltip.
        label.textContent = vuVoiceLabel(useVUMR ? _vumr : null, i, preset);
      }
      if (useVUMR && _vumr && _vumr.names && _vumr.names[i]) col.title = _vumr.names[i];
      col.appendChild(label);

      // Pan circles only meaningful with real VUMR data and only
      // legible when there's room (i.e. roomy / compact).  Numeric &
      // mini omit them.
      if (preset !== 'numeric') {
        const panRow = document.createElement('div');
        panRow.className = 'vu-col-pan';
        const panVal = useVUMR && _vumr ? (_vumr.pan[i] || 0) : 0;
        panRow.textContent = _buildPanCircle(panVal);
        col.appendChild(panRow);
      }
    }

    vuContainer.appendChild(col);
    _vuBars.push(bar);
  }
  // (Modern: the spectrum's caption lives in this well — the rebuild above
  // dropped it; Retro's is under the seek row and untouched)
  if (!useVUMR && _vuFallbackLabel) _mountFallbackLabel();

  // If the track-info modal is already open when a new tracker/SID
  // track starts playing, the meters need to be re-parented onto the
  // cover-art box right now — the dedicated open/close listeners
  // (defined further down) only fire on overlay open/close.  Calling
  // unconditionally keeps the container in the player bar otherwise.
  if (typeof _placeVUContainer === 'function') _placeVUContainer();

  if (useVUMR) {
    // No AnalyserNode needed — VUMR path indexes by audio.currentTime.
    _vuAnalyser = null;
    _vuBuffer = null;
    _vuRunning = true;
    _scheduleNextVU();
    return;
  }

  // FFT-spectrum fallback path.
  try {
    _vuAnalyser = Player.vuAnalyser || Player.analyser || null;
    if (!_vuAnalyser) {
      _vuBars.forEach(bar => bar.classList.add('vu-animated'));
      return;
    }
  } catch (e) {
    _vuBars.forEach(bar => bar.classList.add('vu-animated'));
    return;
  }

  if (!_vuBuffer || _vuBuffer.length !== _vuAnalyser.frequencyBinCount) {
    _vuBuffer = new Uint8Array(_vuAnalyser.frequencyBinCount);
  }
  _vuRunning = true;
  _scheduleNextVU();
}

function _scheduleNextVU() {
  if (!_vuRunning) return;
  if (document.hidden) {
    // Stop the chain — visibilitychange below will restart it.
    _vuDrawTimer = null;
    return;
  }
  if (!_vuOnScreen) {
    // Meter scrolled/toggled off-screen — stop; the IntersectionObserver below
    // restarts the chain when it returns to view.
    _vuDrawTimer = null;
    return;
  }
  if (_vuRM && _vuRM.matches) {
    // Reduced motion: paint one representative static frame and stop the
    // chain.  The bars stay visibly present but do not dance.
    _freezeVU();
    _vuDrawTimer = null;
    return;
  }
  // (one chain only: a nested _initVU — _placeVUContainer rebuilding the meter
  // in its new parent — has already scheduled one when the outer call ends)
  if (_vuDrawTimer) clearTimeout(_vuDrawTimer);
  _vuDrawTimer = setTimeout(() => {
    _drawVU();
    _scheduleNextVU();
  }, _VU_INTERVAL_MS);
}

/** Pin every VU bar to a fixed representative level (reduced-motion). */
function _freezeVU() {
  for (let ch = 0; ch < _vuChannelCount; ch++) {
    if (_vuBars[ch]) _vuBars[ch].style.setProperty('--vu-level', '0.4');
  }
}

// Reused per-tick level buffer for the __sbVuTap mirror (see below) —
// allocated once per channel-count change, so the 15 Hz tick stays
// allocation-free.
let _vuTapBuf = null;

/** Mirror the per-channel levels to trackinfo's pattern-grid overlay.
 *  ``window.__sbVuTap`` is registered by trackinfo.js and self-guards
 *  (no-ops unless the modal's pattern grid is showing the playing
 *  track), so this costs one function call when it isn't in use. */
function _vuTapEmit() {
  if (typeof window.__sbVuTap === 'function' && _vuTapBuf) {
    try { window.__sbVuTap(_vuTapBuf, _vuChannelCount); } catch (_) {}
  }
}

function _drawVU() {
  if (!_vuBars.length && !_vuPulse) return;
  if (document.hidden || !_vuOnScreen) return;
  if (!_vuTapBuf || _vuTapBuf.length < _vuChannelCount) {
    _vuTapBuf = new Float32Array(Math.max(1, _vuChannelCount));
  }

  // VUMR (real per-channel) path — index by audio.currentTime (vu/vumr.js:
  // the level with a mild 0.7 gamma, as the FFT path).
  if (_vumr) {
    const t = (Player && typeof Player.currentTime === 'number')
              ? Player.currentTime : 0;
    vumrLevelsAt(_vumr, t, _vuTapBuf, _vuChannelCount);
  } else {
    // FFT-spectrum fallback path.
    if (!_vuAnalyser || !_vuBuffer) return;
    _vuAnalyser.getByteFrequencyData(_vuBuffer);
    fftColumnLevels(_vuBuffer, _vuChannelCount, _vuTapBuf);
  }
  for (let ch = 0; ch < _vuBars.length; ch++) {
    _vuBars[ch].style.setProperty('--vu-level', _vuTapBuf[ch].toFixed(3));
  }
  _vuTapEmit();
}

// Resume the VU draw chain when the tab regains visibility.  We only
// re-arm if a draw was previously running — _vuRunning is the flag
// _initVU set and _stopVU clears.
document.addEventListener('visibilitychange', () => {
  if (!document.hidden && _vuRunning && !_vuDrawTimer) _scheduleNextVU();
  if (!document.hidden && _vuPulse) _vuPulse.kick();
});
// The Pulse meter falls to rest on pause (its loop then stops) and starts
// again on play.
Player.on('statechange', () => { if (_vuPulse) _vuPulse.kick(); });

// Off-screen gate (opt 1.8): pause the 15 Hz draw when the VU meter isn't
// visible — a meter you can't see is pure waste.  Mirrors the
// IntersectionObserver every other visualizer already uses.
if (vuContainer && 'IntersectionObserver' in window) {
  const _vuIO = new IntersectionObserver((entries) => {
    const on = entries.some(e => e.isIntersecting);
    if (on === _vuOnScreen) return;
    _vuOnScreen = on;
    if (on) {
      if (_vuRunning && !document.hidden && !_vuDrawTimer) _scheduleNextVU();
      if (_vuPulse) _vuPulse.kick();
    } else if (_vuDrawTimer) {
      clearTimeout(_vuDrawTimer);
      _vuDrawTimer = null;
    }
  }, { threshold: 0 });
  _vuIO.observe(vuContainer);
}

// Re-evaluate when the reduced-motion preference flips at runtime: freeze the
// bars if it turns on, re-arm the draw chain if it turns off mid-playback.
if (_vuRM) {
  const _onVuRM = () => {
    if (!_vuRunning || document.hidden) return;
    if (_vuRM.matches) _freezeVU();
    else if (!_vuDrawTimer) _scheduleNextVU();
  };
  if (_vuRM.addEventListener) _vuRM.addEventListener('change', _onVuRM);
  else if (_vuRM.addListener) _vuRM.addListener(_onVuRM);   // Safari < 14
}

// Live re-gate when the viz settings change (fired by setVizSettings in the
// viz engine).  Turning the master/now-playing group OFF stops + hides the
// meter immediately; turning it back ON re-inits it for the current track —
// without either, the meter kept dancing until the next track change.  Only
// act when the now-playing gate actually FLIPPED — a Library/Admin
// change fires the same event but must not churn (re-fetch + rebuild) the meter.
let _vuVizWasOn = _nowPlayingVizOn();
window.addEventListener('sb:viz-settings', () => {
  const on = _nowPlayingVizOn();
  if (on === _vuVizWasOn) return;
  _vuVizWasOn = on;
  if (!on) {
    _stopVU();
    _removeFallbackLabel();
    _syncTiVuSlot(false);              // (no meter now: Track Info's empty well goes too)
  } else if (_vuLastTrack) {
    _handleVU(_vuLastTrack);
  }
});

function _stopVU() {
  _vuRunning = false;
  if (_vuDrawTimer) {
    clearTimeout(_vuDrawTimer);
    _vuDrawTimer = null;
  }
  if (_vuAnimFrame) {
    cancelAnimationFrame(_vuAnimFrame);
    _vuAnimFrame = null;
  }
  if (_vuAnalyser && typeof _vuAnalyser.disconnect === 'function'
      && _vuAnalyser !== Player.analyser) {
    try { _vuAnalyser.disconnect(); } catch (_) {}
  }
  if (_vuPulse) {
    _vuPulse.destroy();
    _vuPulse = null;
  }
  _vuStereo = false;
  if (vuContainer) {
    vuContainer.hidden = true;
    vuContainer.innerHTML = '';
    delete vuContainer.dataset.render;
    delete vuContainer.dataset.caption;          // (its caption went with innerHTML)
    vuContainer.style.removeProperty('--vu-n');
    syncVoicesButton(vuContainer, null);
  }
  // Clear the pattern-grid VU wash (trackinfo's __sbVuTap) — otherwise the
  // last-painted per-column tint stays frozen on the grid after the meter
  // stops (e.g. when the now-playing viz is toggled off mid-play).  The tap
  // self-guards when the grid isn't open, so this is a no-op off the pattern tab.
  if (_vuChannelCount > 0 && typeof window.__sbVuTap === 'function') {
    try { window.__sbVuTap(new Float32Array(_vuChannelCount), _vuChannelCount); } catch (_) {}
  }
  _vuBars = [];
  _vuAnalyser = null;
  _vuBuffer = null;
  _vumr = null;   // clear the cached sidecar so the next track gets a fresh fetch
  _vuNeedles.sync();   // hidden with the meter (the container is hidden above)
}

// ── Per-channel VU sidecar (VUMR v1) ─────────────────────────────────
//
// When the backend has a ``.vu`` sidecar for the current track (real
// per-channel data from libopenmpt), we fetch it and drive the bars
// from it directly — indexed by ``audio.currentTime``.  When no
// sidecar is available, we fall back to the existing FFT-spectrum
// visualiser and label it honestly so the user knows what they're
// looking at.
//
// The sidecar's layout, its parse and the /vu request: vu/vumr.js (shared
// with the phone's Now Playing).

let _vumr = null;   // { channels, rateHz, frames, samples (Uint8Array), pan (Uint8Array) }
let _vuFallbackLabel = null;   // the spectrum's caption <div> (_mountFallbackLabel places it)

// FFT fallback bar count (vu/vumr.js).  32 bars hit the sweet spot: visually
// rich, fits even narrow player widths at ~25 px per bar on a 800-px-wide player.
const _FFT_FALLBACK_BARS = FFT_FALLBACK_BARS;

function _parseVUMR(arrayBuf) { return parseVUMR(arrayBuf); }

// The /vu reader (vu/vumr.js createVumrFetcher): one request in flight —
// aborted on track change (a fresh _fetchVUMR supersedes it) and on folder
// navigation (_cancelAncillaryFetches) to free the connection slot.
// _fetchVUMR's answer when the server says no sidecar is coming for this track
// — ``{unavailable: true, reason}``, from a 204 carrying ``X-VU-Unavailable``:
// 'off' (per-voice Amiga meters are switched off), 'unsupported' (this uade
// build can't make them) or 'skipped' (this tune's pass ran without a result)
// — as opposed to null, "not yet / try later".  ``start=0``: answer from the
// cache only — a miss must not start the Amiga per-voice pass (the re-ask
// ladder asks for it once the track has played a few seconds).
const _vuFetch = createVumrFetcher();
function _fetchVUMR(trackId, subsong, opts) {
  return _vuFetch.fetch(trackId, subsong, opts);
}

function _buildPanCircle(panValue) {
  // panValue: 0=center, 1=left, 2=right
  const left   = panValue === 1 ? '●' : '○';
  const center = panValue === 0 ? '●' : '○';
  const right  = panValue === 2 ? '●' : '○';
  return left + center + right;
}

function _layoutPreset(channels, hostWidth, inModal) {
  // Density tiers — user-requested for the modal cover-art box where
  // 16ch FastTracker / ScreamTracker bars were too dense at 260px:
  //   ≤4 ch  → roomy   (CH:N + pan)
  //   5-8 ch → compact (N    + pan)
  //   >8 ch  → numeric (N    no pan)
  //
  // In the player bar (wider canvas, often 800-1200 px) the channel-
  // count rule still applies as a CEILING, but width can demote
  // further (e.g. a narrow mobile bar → ``mini`` with no labels).
  if (inModal) {
    if (channels <= 4) return 'roomy';
    if (channels <= 8) return 'compact';
    return 'numeric';
  }
  const barW = hostWidth / Math.max(1, channels);
  if (barW < 15) return 'mini';
  if (channels <= 4 && barW >= 60) return 'roomy';
  if (channels <= 8) return 'compact';
  return 'numeric';
}

// Format named by the spectrum label, so the ladder can turn "loading…" into
// "not available" once it gives up.
let _vuFallbackFormat = '';
// The spectrum label's words when no per-voice meters will come: why, when the
// server said (``X-VU-Unavailable``), else "not available for <format>".
function _vuFallbackText(format, reason) {
  return vuFallbackText(format, reason, Auth.isAdmin);
}
// ``pending``: a per-voice sidecar may still arrive (a re-ask ladder is
// polling for it) — say it is loading, not that there is none.  ``reason``:
// the server's ``X-VU-Unavailable`` value, when it said none is coming.
function _addFallbackLabel(format, pending = false, reason = '') {
  _vuFallbackFormat = format;
  const msg = pending ? 'Spectrum — per-voice meters loading…' : _vuFallbackText(format, reason);
  if (!_vuFallbackLabel) {
    _vuFallbackLabel = document.createElement('div');
    _vuFallbackLabel.className = 'vu-fallback-label';
  }
  _vuFallbackLabel.textContent = msg;
  _mountFallbackLabel();
}

// Where the spectrum's caption goes.  Modern: inside the meter's own well,
// above the spectrum it names (css/app.css "The spectrum (no per-voice data") —
// the well under the title, or Track Info's under the cover.  Retro hi-fi:
// inside ``.player-progress``, positioned ABSOLUTELY below the seek-bar /
// waveform row (``.player-progress`` is ``position: relative``, so
// ``top: 100%`` lands it just under the waveform without taking flex-flow
// space — the seek bar and waveform keep their geometry):
//
//   ┌─────────┐  Title
//   │  cover  │  meta tags
//   │   art   │  path crumb     [ ▒▒▒▒ waveform/seek bar ▒▒▒▒ ]
//   └─────────┘                 Spectrum — per-voice meters not yet…
//
// (Modern's bar is 124 px tall: there that line fell below the window — with
// no well up, Modern keeps the caption unseen.)
function _mountFallbackLabel() {
  const label = _vuFallbackLabel;
  if (!label) return;
  const inWell = getUiStyle() !== 'retro' && !!vuContainer && !vuContainer.hidden
    && vuContainer.dataset.source === 'fft';
  const host = inWell ? vuContainer : document.querySelector('.player-progress');
  if (!host) return;
  if (inWell) {
    label.style.cssText = '';                     // (css/app.css styles it in the well)
    label.title = label.textContent;              // (two lines at most: the whole of it here)
    vuContainer.dataset.caption = '';
    vuContainer.style.setProperty('--vu-n', String(Math.max(1, _vuChannelCount)));
    if (label.parentNode !== host || host.firstElementChild !== label) host.prepend(label);
    return;
  }
  if (vuContainer && label.parentNode === vuContainer) {
    delete vuContainer.dataset.caption;
    vuContainer.style.removeProperty('--vu-n');
  }
  label.removeAttribute('title');
  if (getUiStyle() !== 'retro') {
    // Modern with no spectrum well up (the meter off, hidden): kept, unseen —
    // never Retro's line under the seek bar, which falls below Modern's bar.
    label.style.cssText = 'display:none';
    if (label.parentNode !== host) host.appendChild(label);
    return;
  }
  // ``top: 100%`` anchors at the bottom of ``.player-progress`` (the seek-bar
  // row); the waveform canvas is centred on the seek-bar and extends
  // ~(WAVE_H/2 - seek_h/2) ≈ 20 px BELOW that bottom.  Margin-top pushes the
  // label past the waveform's bottom edge so the spectrum and label never
  // collide.  ``pointer-events: none`` so the label never intercepts
  // seek-bar clicks.
  label.style.cssText = (
    'position:absolute;top:100%;left:0;right:0;'
    + `margin-top:${Math.round(WAVE_H / 2 - 1)}px;text-align:center;`
    + 'font-size:var(--fs-10, 10px);line-height:1.2;color:var(--text2,#888);'
    + 'opacity:0.65;font-style:italic;'
    + 'overflow:hidden;text-overflow:ellipsis;white-space:nowrap;'
    + 'pointer-events:none;'
  );
  if (label.parentNode !== host) host.appendChild(label);
}

function _removeFallbackLabel() {
  if (_vuFallbackLabel) {
    if (vuContainer && _vuFallbackLabel.parentNode === vuContainer) {
      delete vuContainer.dataset.caption;
      vuContainer.style.removeProperty('--vu-n');
    }
    _vuFallbackLabel.remove();
    _vuFallbackLabel = null;
  }
}

// The re-ask ladder ended without meters: a "loading…" label still showing
// becomes the final "not available" (with the server's ``reason`` when it said
// none is coming).  No label (meters painted, viz off) → nothing to do.
function _settleFallbackLabel(reason = '') {
  if (_vuFallbackLabel && _vuFallbackLabel.isConnected) {
    _addFallbackLabel(_vuFallbackFormat || 'this format', false, reason);
  }
}

// ── VU container placement (player bar vs track-info modal) ──────────
//
// When the track-info modal opens on the playing track, the meter is far
// more useful there than behind the modal in the player bar (the modal
// occludes the bar at typical desktop sizes): Retro lays it over the
// 260×260 cover-art box, Modern in a well of its own under the cover.  We
// move the SAME ``#vu-meters`` element between the parents and rebuild it
// for the new size (_initVU via the parent check below).  On close it goes
// back under the bar's title lines (.player-meta).
const _tiOverlayEl  = document.getElementById('ti-overlay');
const _tiArtEl      = document.getElementById('ti-art');
const _playerBarEl  = document.getElementById('player-bar');

// The track currently DISPLAYED in the track-info modal.  The modal
// has prev/next navigation, so the displayed track may differ from
// the playing track.  We park the VU overlay on the modal's cover
// art ONLY when these match — otherwise an XM file's info card
// would carry the playing SID's FFT spectrum, which is a visual lie
// (user-reported D12).
let _modalDisplayedTrackId = null;

// Modern Track Info, browsing to a track other than the playing one: an empty
// well where the meter was (css/app.css .vu-meters-slot), so the format card
// under it doesn't jump up and back.  Only while a meter is up — a track with
// no meter has no well on either side.
let _tiVuSlot = null;
function _syncTiVuSlot(show) {
  if (!_tiArtEl) return;
  if (show && !_tiVuSlot) {
    _tiVuSlot = document.createElement('div');
    _tiVuSlot.className = 'vu-meters-slot';
    _tiVuSlot.setAttribute('aria-hidden', 'true');
  }
  if (!_tiVuSlot) return;
  if (show && _tiVuSlot.previousElementSibling !== _tiArtEl) _tiArtEl.after(_tiVuSlot);
  _tiVuSlot.hidden = !show;
}

function _placeVUContainer() {
  if (!vuContainer) return;
  const modalOpen = _tiOverlayEl && !_tiOverlayEl.classList.contains('hidden');
  const playingId = (typeof Player !== 'undefined' && Player.currentTrack)
    ? Player.currentTrack.id
    : null;
  const modalShowsPlaying = modalOpen
    && _modalDisplayedTrackId
    && playingId
    && _modalDisplayedTrackId === playingId;

  const oldParent = vuContainer.parentNode;
  let parentChanged = false;

  const retro = getUiStyle() === 'retro';
  if (modalShowsPlaying && _tiArtEl) {
    // Retro: over the cover (its LED columns let the art show through);
    // Modern: a well of its own under the cover, before the format card.
    if (retro) {
      if (vuContainer.parentNode !== _tiArtEl) {
        _tiArtEl.appendChild(vuContainer);
        parentChanged = true;
      }
    } else if (vuContainer.previousElementSibling !== _tiArtEl) {
      _tiArtEl.after(vuContainer);
      parentChanged = true;
    }
    // ALWAYS sync the class with the modal state — even if the
    // container is already parented correctly.  Without this, an
    // earlier reparent that crashed mid-way could leave the class
    // out of sync with the parentNode (QA-flagged P0 — the close
    // event dispatch could in principle land mid-throw on the
    // listener and skip the previous unconditional remove).
    vuContainer.classList.add('in-modal');
  } else {
    // Modal closed, no #ti-art element, OR modal showing a DIFFERENT
    // track than the one playing — VU lives in the player bar.
    // Removing the class FIRST so even if the reparent below short-
    // circuits, the class is in a consistent state with the
    // container's actual position.
    vuContainer.classList.remove('in-modal');
    // The meter sits under the title lines: Retro hi-fi as a level display
    // inside the title's VFD (player-styles.css), Modern in a well of its own
    // (app.css) — no longer painted behind the whole bar.
    const meta = _playerBarEl ? _playerBarEl.querySelector('.player-meta') : null;
    if (meta) {
      if (vuContainer.parentNode !== meta) {
        meta.appendChild(vuContainer);
        parentChanged = true;
      }
    } else if (_playerBarEl && vuContainer.parentNode !== _playerBarEl) {
      const artInfo = _playerBarEl.querySelector('.player-art-info');
      if (artInfo) _playerBarEl.insertBefore(vuContainer, artInfo);
      else         _playerBarEl.appendChild(vuContainer);
      parentChanged = true;
    }
  }

  // When the container crossed from one parent to the other AND we
  // have an active VU display, rebuild the bars so the density tier
  // (roomy / compact / numeric / mini) matches the new container's
  // width.  Without this, a 16-channel tracker that initialised in
  // the wide player bar (preset=numeric) carries those columns into
  // the 260 px modal box unchanged (still legible because they share
  // the same preset), but more importantly a 4-channel ProTracker
  // that started in the player bar (preset=numeric due to width)
  // shows up in the modal without the CH:N labels the user expects
  // for ≤4 channels.
  // (also when the look changed under it: Retro's LED columns ↔ Modern's
  // Pulse canvas share the title block).  The stereo Pulse needs no rebuild:
  // it follows its size, and starts / stops with the look below.
  const lookChanged = !_vuStereo && !vuContainer.hidden && _vuChannelCount > 0
    && _wantPulse(!!_vumr) !== !!_vuPulse;
  if (!_vuStereo && (parentChanged && oldParent || lookChanged) && !vuContainer.hidden && _vuChannelCount > 0) {
    const useVUMR = !!_vumr;
    _initVU(_vuChannelCount, { useVUMR, vumr: _vumr });
  }
  // The Retro needles show only while the meter is in the player bar.
  _vuNeedles.sync();
  // In the player bar, for a tune with voices, the meter is the Voices key.
  syncVoicesButton(vuContainer, Player.currentTrack);
  // (a look switch: the spectrum's caption changes place — app.js above)
  if (_vuFallbackLabel) _mountFallbackLabel();
  _syncTiVuSlot(!!modalOpen && !modalShowsPlaying && !retro && !vuContainer.hidden && _vuChannelCount > 0);
}

// Listen for modal open / close / render — dispatched from
// trackinfo.js.  ``trackinfo:render`` carries ``{trackId}`` for the
// currently-displayed track; ``trackinfo:close`` resets the tracked
// id so a re-open without an immediate render doesn't see stale
// state.
if (_tiOverlayEl) {
  _tiOverlayEl.addEventListener('trackinfo:open', _placeVUContainer);
  _tiOverlayEl.addEventListener('trackinfo:close', () => {
    _modalDisplayedTrackId = null;
    _placeVUContainer();
  });
  _tiOverlayEl.addEventListener('trackinfo:render', (e) => {
    _modalDisplayedTrackId = e?.detail?.trackId || null;
    _placeVUContainer();
  });
}
// A look switch moves the meter between the bar and the title's VFD.
// (ordinary audio: Retro's needles ↔ Modern's stereo Pulse)
onUiStyleChange(() => {
  if (_vuStereo && getUiStyle() === 'retro') _stopVU();
  else _startStereoPulse(Player.currentTrack);
  _placeVUContainer();
});

/** Init the VU meters for tracker / SID formats; tear down otherwise. */
// Which "<trackId>:<subsong>" the VU meter is currently showing/retrying.  The
// SID retry is guarded on THIS key (not a bump-every-call counter): _handleVU
// re-fires during playback for the SAME subsong, and a counter would cancel the
// pending retry each time — so a subsong's meter never arrived until a manual
// reclick.  Keying on track+subsong lets the retry SURVIVE same-subsong
// re-fires and stop only on a genuine track/subsong change.
let _vuKey = '';
// SID's per-voice sidecar is generated by 3 background sidplayfp renders on the
// first play, so /vu answers 204 at track-load.  Re-poll on this schedule to swap the
// FFT fallback for the real 3-voice meter mid-play (instant on every later play
// once the sidecar is cached).  Subsongs render short → catch quickly.
//
// Cumulative ~3/8/16/28/44/66/96/141/201/261 s.  The old ladder stopped at ~93 s
// nominal — but its comment ("~50-60 s") predated the server's client-offload
// grace window, which is strictly ADDITIVE on top of the render, so the real
// budget was ~63 s of useful polling against a measured ~84 s sidecar latency:
// the poll reliably died BEFORE the sidecar landed, stranding the listener on
// FFT for the rest of the tune.  The server side now spawns the VU pass at play
// start with a shorter grace (≈8 s + ~23 s render ≈ 31 s typical), but the pass
// is serialised behind a Semaphore(1), so a few queued tunes can push it minutes
// out.  Poll long and back off — a 204 is cheap, a dead meter is not.
const _SID_VU_RETRY_MS = SID_VU_RETRY_MS;          // (vu/vumr.js)
// Amiga modules: the server builds the sidecar once the render is cached — 4 s
// later (a head start for the next track's prewarm), one more uade pass
// (0.2–6.4 s on the local fixtures) — so it lands some 5–12 s after the first
// ask (measured 6 s JamCracker, 9 s Hippel-COSO tune 2).  Ask every 3 s through
// that window, then back off — but never beyond 15 s: the server drops a queued
// pass that has not been polled for ``_UADE_VU_POLL_FRESH_S`` (20 s, api/
// stream.py), so every rung stays under it with room for fetch latency and
// timer drift (tests/js/frontend_contracts.test.mjs checks the two against
// each other).  Cumulative ~3/6/9/12/15/19/24/32/44/59/74/89/104/119/134/149/
// 164 s after the pass was asked for.  (The ladder itself: vu/vumr.js.)
const _AMIGA_VU_RETRY_MS = AMIGA_VU_RETRY_MS;
// The Amiga pass is asked for only once the track has played this long (the
// player's next-track prewarm settle): a track skipped sooner never costs it.
const _AMIGA_VU_SETTLE_S = AMIGA_VU_SETTLE_S;
const _AMIGA_VU_SETTLE_POLL_MS = AMIGA_VU_SETTLE_POLL_MS;
const _AMIGA_VU_SETTLE_MAX_WAITS = AMIGA_VU_SETTLE_MAX_WAITS;   // an hour paused in the first seconds

function _vuKeyOf(track) { return vuKeyOf(track); }

// Set to the _vuKey the in-browser render has already painted in full (and,
// for one chip, uploaded), so the server-poll fallback stops (no redundant
// re-fetch / meter re-init flicker).
let _sidClientDone = '';

// The key with a live retry ladder, so a same-track replay (which re-fires
// _handleVU with an UNCHANGED key) can re-arm the poll when it landed on FFT
// without spawning a SECOND ladder alongside a still-running one.
let _sidPollActive = '';

function _scheduleSidVURetry(track, key, attempt = 0, settleWaits = 0) {
  // (Amiga and chip tunes: the server's pass starts on the first ask, once
  // the track has played a few seconds — vu/vumr.js serverPassTrack.)
  const amiga = serverPassTrack(track);
  const ladder = amiga ? _AMIGA_VU_RETRY_MS
    : multiSidTrack(track) ? MULTI_SID_VU_RETRY_MS     // (2SID / 3SID: the server's pass starts at once)
    : _SID_VU_RETRY_MS;
  if (attempt === 0 && settleWaits === 0) _sidPollActive = key;
  // ``final``: polling ended without meters for the track still playing — the
  // spectrum label stops saying "loading…".
  const _end = (final = false, reason = '') => {
    if (_sidPollActive === key) _sidPollActive = '';
    if (final && key === _vuKey) _settleFallbackLabel(reason);
  };
  // (a 2SID / 3SID tune asks on at the last rung while it plays — vuRetryDelay)
  const wait = vuRetryDelay(track, ladder, attempt);
  if (wait === null) { _end(true); return; }   // ladder exhausted
  setTimeout(async () => {
    if (key !== _vuKey) return _end();          // a different track/subsong took over
    if (key === _sidClientDone) return _end();  // client render COMPLETED — the meter is whole
    // Amiga: this first ask starts the server's per-voice pass — wait until the
    // track has actually played a few seconds (paused, or still rendering,
    // counts as not yet).
    if (amiga && attempt === 0 && !(Player.playing && (Player.currentTime || 0) >= _AMIGA_VU_SETTLE_S)) {
      if (settleWaits < _AMIGA_VU_SETTLE_MAX_WAITS) {
        _scheduleSidVURetry(track, key, 0, settleWaits + 1);
      } else {
        _end();
      }
      return;
    }
    let fetched = null;
    try { fetched = await _fetchVUMR(track.id, track.subsong, { voices: vuExpectedVoices(track) }); } catch (_) {}
    if (key !== _vuKey) return _end();
    if (fetched && fetched.unavailable) return _end(true, fetched.reason);   // none is coming — stop asking
    if (fetched) {
      // The server's sidecar landed first — whatever the client is still
      // grinding on is now redundant, so stop it (see _cancelSidVURender).
      _cancelSidVURender();
      _initVU(fetched.channels, { useVUMR: true, vumr: fetched });
      _removeFallbackLabel();
      _end();
    } else {
      _scheduleSidVURetry(track, key, attempt + 1);
    }
  }, settleWaits > 0 ? _AMIGA_VU_SETTLE_POLL_MS : wait);
}

/** Abandon any in-flight / queued client WASM VU render.
 *
 *  The worker renders a tune serially and can't be interrupted mid-render, so
 *  terminating it is the only way to stop one.  Worth doing: on Gecko the render
 *  runs at ~1.4x realtime (measured 900/2760 frames in 22 s, vs Blink finishing
 *  the same tune in 8.2 s), so an abandoned render would otherwise keep a core
 *  busy for MINUTES producing a sidecar the server has already handed us.
 *  ``_sidVuUnavailable`` is left alone — this is a deliberate cancellation, not
 *  a capability failure, so the next track may still use the client path.
 */
function _cancelSidVURender() {
  if (_sidVuDebounce) { clearTimeout(_sidVuDebounce); _sidVuDebounce = null; }
  if (_sidVuPending) {
    const p = _sidVuPending; _sidVuPending = null;
    try { p.reject(new Error('superseded')); } catch (_) {}
  }
  if (_sidVuWorker) {
    try { _sidVuWorker.terminate(); } catch (_) {}
    _sidVuWorker = null;                        // _getSidVuWorker respawns on demand
  }
}

// ── Client-side WASM SID VU offload ──────────────────────────────────
// Instead of only waiting for the server's background sidplayfp renders,
// render the SID's per-voice VU IN THE BROWSER (libsidplayfp + libresidfp WASM
// in a Web Worker), show it immediately, and upload a one-chip sidecar so the
// server caches it for every later play (any client).  A 2SID / 3SID tune's
// 6 / 9 voices paint here too; its cached meter is the server's own pass.  The
// server keeps its renderer as the fallback for cast streamers /
// WASM-incapable browsers.
let _sidVuWorker = null;
let _sidVuReqId = 0;
let _sidVuPending = null;                         // {id, resolve, reject, onPartial, key}
let _sidVuUnavailable = false;                    // worker/WASM failed to load → stop trying

function _getSidVuWorker() {
  if (_sidVuWorker || _sidVuUnavailable) return _sidVuWorker;
  if (typeof Worker !== 'function') { _sidVuUnavailable = true; return null; }
  try {
    const w = new Worker('/assets/js/vu-sid-worker.js?v=7');
    w.onmessage = (e) => {
      const m = e.data || {};
      const pend = _sidVuPending;
      if (!pend || m.id !== pend.id) return;     // stale / superseded
      if (m.type === 'partial') { if (pend.onPartial) pend.onPartial(m); }
      else if (m.type === 'done')  { _sidVuPending = null; pend.resolve(m); }
      else if (m.type === 'error') { _sidVuPending = null; pend.reject(new Error(m.error || 'worker error')); }
    };
    w.onerror = () => {
      _sidVuUnavailable = true;                  // e.g. WASM blocked / OOM — give up gracefully
      if (_sidVuPending) { const p = _sidVuPending; _sidVuPending = null; p.reject(new Error('worker crashed')); }
    };
    _sidVuWorker = w;
  } catch (_) {
    _sidVuUnavailable = true;
  }
  return _sidVuWorker;
}

function _renderSidVUInWorker(sidBytes, subsong, dur, chips, onPartial, key) {
  // The worker renders one tune at a time and can't be interrupted: a render
  // still running for another tune (one skipped past) is stopped, so this
  // one starts at once instead of after it (a 3SID tune's takes minutes).
  if (_sidVuPending && _sidVuPending.key !== key) _cancelSidVURender();
  return new Promise((resolve, reject) => {
    const w = _getSidVuWorker();
    if (!w) { reject(new Error('worker unavailable')); return; }
    // A newer request supersedes any in-flight one (worker handles one at a time).
    if (_sidVuPending) { const p = _sidVuPending; _sidVuPending = null; p.reject(new Error('superseded')); }
    const id = ++_sidVuReqId;
    _sidVuPending = { id, resolve, reject, onPartial, key };
    w.postMessage({ id, sidBytes, subsong, dur, chips }, [sidBytes]);   // transfer the .sid buffer
  });
}

// Duration for the client render — mirror the server's target_dur source
// (the tune's HVSC length — hvsc_lengths is in tune order, and the wire
// subsong maps to a tune via the start song — else track duration) so the
// client sidecar's frame count matches what the server would produce.
// Clamped to the server's bound.
function _sidDurFor(track) {
  const ss = Number.isInteger(track.subsong) ? track.subsong : 0;
  const lens = Array.isArray(track.hvsc_lengths) ? track.hvsc_lengths : null;
  const ti = subsongWireToTune(ss, subsongStartOf(track), track.subsongTotal || track.subsongs) - 1;
  let dur = (lens && lens[ti] > 0) ? lens[ti] : 0;
  if (!dur) dur = Number(track.duration) || 0;
  if (!dur) dur = 180;
  return Math.max(1, Math.min(600, Math.round(dur)));
}

// The query naming what a browser-rendered SID upload (POST /vu, /sid-audio)
// holds: ``subsong=<wire>``, plus ``tune=<n>`` — the 1-based tune the worker
// rendered (its 'done' message) — for any wire but 0: the server requires it
// and checks it against its own tune for that wire.  null when a wire > 0 comes
// without a tune: that upload would be refused, so it is not sent.
// (Kept here, not in utils.js: a new named import from an unversioned module
// fails to link against a stale cached copy.)
function _sidUploadQuery(subsong, tune) {
  const ss = (Number.isInteger(subsong) && subsong > 0) ? subsong : 0;
  if (!ss) return 'subsong=0';
  if (!(Number.isInteger(tune) && tune >= 1)) return null;
  return `subsong=${ss}&tune=${tune}`;
}

async function _uploadVUMR(trackId, subsong, buf, tune) {
  try {
    const which = _sidUploadQuery(subsong, tune);
    if (!which) return;
    if (!(self.crypto && crypto.subtle)) return;    // needs SHA-256 for the integrity hash
    const digest = await crypto.subtle.digest('SHA-256', buf);
    const hash = Array.from(new Uint8Array(digest))
      .map((b) => b.toString(16).padStart(2, '0')).join('');
    await fetch(
      `/api/tracks/${encodeURIComponent(trackId)}/vu?${which}&content_hash=${hash}`,
      { method: 'POST', credentials: 'include', keepalive: true,
        headers: { 'Content-Type': 'application/octet-stream' }, body: buf },
    );
  } catch (_) { /* best-effort — the server renderer remains the fallback */ }
}

// Upload a browser-rendered SID WAV to warm the server cache so the NEXT play
// (any client, cast, offline) streams it with ZERO render.  Plain fetch — NOT
// keepalive: browsers cap keepalive bodies at 64 KB and this WAV is megabytes.
// Returns true on 204; a 409/422/415 gate rejection is a benign no-op (the
// server just keeps rendering that tune).
async function _uploadSidWav(trackId, subsong, dur, wav, tune) {
  try {
    const which = _sidUploadQuery(subsong, tune);
    if (!which) return false;
    if (!(self.crypto && crypto.subtle) || !wav || !wav.byteLength) return false;
    const digest = await crypto.subtle.digest('SHA-256', wav);
    const hash = Array.from(new Uint8Array(digest))
      .map((b) => b.toString(16).padStart(2, '0')).join('');
    // (``engine``: the WASM this page runs — the server takes a render only
    // from the engine its cache key names, core/conversion_cache.SID_BROWSER_ENGINE)
    const r = await fetch(
      `/api/tracks/${encodeURIComponent(trackId)}/sid-audio`
        + `?${which}&duration=${Math.round(dur)}&wav_sha256=${hash}&engine=lsp-3.1.2`,
      { method: 'POST', credentials: 'include',
        headers: { 'Content-Type': 'application/octet-stream' }, body: wav },
    );
    return r.ok;
  } catch (_) { return false; }
}

// Debounce the client render so rapid track-skipping doesn't queue a full
// 3-pass WASM render per skipped tune (the worker is serial + can't be
// interrupted mid-render).  Only the tune the user actually lands on renders;
// skipped-past tunes never post.  400 ms is below the perception threshold for
// "the meter is taking a moment" while easily absorbing a scroll through a list.
let _sidVuDebounce = null;
function _debouncedSidVU(track, key) {
  if (_sidVuDebounce) clearTimeout(_sidVuDebounce);
  _sidVuDebounce = setTimeout(() => {
    _sidVuDebounce = null;
    if (key !== _vuKey) return;                  // user moved on during the debounce
    _generateSidVUClient(track, key);
  }, 400);
}

// A tune for two or three SID chips, by the row in hand or the playing one
// (the same track: a patch may have reached either object first).
function _sidMulti(track) {
  const cur = Player.currentTrack;
  return multiSidTrack(track) || (!!cur && !!track && cur.id === track.id && multiSidTrack(cur));
}

// The voices a SID tune's meter has — 3 per chip of its stored chip count —
// by the row in hand or the playing one, whichever has more (``_sidMulti``).
function _sidVoices(track) {
  const cur = Player.currentTrack;
  const mine = vuExpectedVoices(track);
  return (cur && track && cur.id === track.id) ? Math.max(mine, vuExpectedVoices(cur)) : mine;
}

// A SID tune's chip count read from its file (``_generateSidVUClient``): the
// player, the open list and Track Info take it as from a re-read row — the
// server's own ``track_updated`` then finds nothing new for this page.
function _noteSidChips(id, chips) {
  const fields = { channels: chips };
  Player.patchTrackFields?.(id, fields);
  try { Library.patchTrack(id, fields); } catch (_) {}
  document.dispatchEvent(new CustomEvent('soniqboom:track-refreshed', { detail: { id, fields } }));
}

// The page learned the playing SID tune's chips late — an online collection's
// tune, its row read on its first play (the bytes the meter fetched, or the
// server's ``track_updated``): a 3-voice meter the browser painted gives way
// to a new one of 6 / 9 voices — the browser renders it again for that many
// chips, and the poll asks on for the server's pass.  Nothing when the meter
// already shows every voice.
function _sidChipsLearned(track) {
  if (!track || _vuKeyOf(track) !== _vuKey || !_sidMulti(track)) return;
  const cur = Player.currentTrack;
  const t = cur && cur.id === track.id && multiSidTrack(cur) ? cur : track;
  if (_vumr && _vumr.channels >= vuExpectedVoices(t)) return;
  _cancelSidVURender();
  if (_sidClientDone === _vuKey) _sidClientDone = '';
  _handleVU(t);
}

// Fetch the raw .sid, render its VU in the worker, show it, and upload it
// (one chip's: the server keeps a 2SID / 3SID tune's meter from its own pass).
// Returns true when the meter was populated locally; false → let the
// server-poll fallback (_scheduleSidVURetry) handle it.
async function _generateSidVUClient(track, key) {
  if (_sidVuUnavailable) return false;
  try {
    const res = await fetch(`/api/tracks/${encodeURIComponent(track.id)}/sid`,
                            { credentials: 'include' });
    if (!res.ok) return false;                    // not a C64 SID / unreachable
    const sidBytes = await res.arrayBuffer();
    if (key !== _vuKey) return false;             // track changed while fetching
    const chips = psidChipCount(new Uint8Array(sidBytes));
    if (chips >= 2 && !(Number(track.channels) > 0)) {
      // A 2SID / 3SID tune whose row doesn't carry its chips yet (an online
      // collection's tune before its first play is read — the server stores
      // them from this same header now): the page takes them, and the meter
      // starts again for 6 / 9 voices (_sidChipsLearned → _handleVU → this
      // render for that count).  (A row that stores a count keeps it: the
      // server renders and meters by the stored count.)
      _noteSidChips(track.id, chips);
      if (!multiSidTrack(track)) track.channels = chips;
      _sidChipsLearned(track);
      return false;
    }

    // The meter's voices: 3 per chip of the stored chip count (a stored count
    // wins over the header — the server renders and meters by it).  The worker
    // renders that many chips' voices, or fails when the file plays another
    // count of chips (the server's pass meters it then).
    const voices = _sidVoices(track);

    // Stream the meter live: each partial re-normalises the frames rendered so
    // far, so the meter appears ~1s in and fills toward the playhead (the
    // render runs ~13x realtime for one chip, ~5x for three, staying ahead of
    // playback) instead of showing FFT for the whole render.  We mutate ONE
    // vumr object in place — _initVU stores it by reference and _drawVU reads
    // .samples/.frames live.  It goes up on the spectrum only: never over
    // another meter (the server's sidecar — it wins, as the poll's does), and
    // again when a replay of the tune put the spectrum back up meanwhile.
    let streamVumr = null;
    const onPartial = (m) => {
      // (a newer track took over, or its chip count changed: another render's meter)
      if (key !== _vuKey || _sidVoices(track) !== voices || m.channels !== voices) return;
      if (_vumr && _vumr !== streamVumr) return;    // (another meter is up)
      if (streamVumr) {
        streamVumr.samples = m.samples;          // live update — meter reflects next frame
        streamVumr.frames = m.done;
      } else {
        streamVumr = { channels: voices, rateHz: 30, frames: m.done,
                       pan: new Uint8Array(voices), samples: m.samples };
      }
      if (!_vumr) {
        _initVU(voices, { useVUMR: true, vumr: streamVumr });
        _removeFallbackLabel();
        // NB: _sidClientDone is deliberately NOT set here.  The first partial
        // means "a meter is painting", not "a sidecar exists" — latching on it
        // killed the server poll ~1 s in, and on a browser whose render never
        // finishes (Gecko: ~1.4x realtime vs Blink's ~13x) the safety net was
        // gone for the rest of the tune.  It is set only on a COMPLETE render
        // below, where a real sidecar has actually been produced.
      }
    };

    const result = await _renderSidVUInWorker(
      sidBytes, track.subsong || 0, _sidDurFor(track), voices / 3, onPartial, key);
    if (key !== _vuKey || _sidVoices(track) !== voices || !result || !result.vumr) return false;
    if (_vumr && _vumr !== streamVumr) return false;   // (another meter is up: the server's)
    // The final partial (done === frames) already painted the complete,
    // final-normalised meter, so only init here if it is not up (streaming
    // never fired — a very short tune finishing before the first emit — or a
    // replay put the spectrum up after the last one).
    if (!_vumr) {
      const parsed = _parseVUMR(result.vumr);
      if (!parsed || parsed.channels !== voices) return false;
      _initVU(parsed.channels, { useVUMR: true, vumr: parsed });
      _removeFallbackLabel();
    }
    // The render COMPLETED — the meter is whole, so the server poll is now
    // genuinely redundant for this key.  A one-chip sidecar is uploaded for
    // every later play; POST /vu takes no 2SID / 3SID meter (the server's
    // pass, already started, caches that one).
    _sidClientDone = key;
    if (voices === 3) _uploadVUMR(track.id, track.subsong || 0, result.vumr, result.tune);   // fire-and-forget cache fill
    return true;
  } catch (_) {
    return false;                                 // superseded / worker error → fallback
  }
}

// Eligibility for the per-voice meter: static tracker/SID/chip names PLUS the
// families whose format names can't live in a static set — the ~175 exotic
// uade Amiga players carry dynamic names ('Sonic Arranger', 'TFMX Pro', …; the
// genre pair is the reliable signal), Atari ST (SNDH/YM/SC68) and the PSF
// consoles.  They either have real per-voice sidecars (uade) or get the honest
// FFT spectrum (_handleVU) — the old gate stopped them BEFORE the sidecar was
// even tried, so a Sonic Arranger track showed nothing even though its VUMR
// sidecar existed.  Every other track gets the Retro needles instead.
function _vuEligible(track) {
  return vuEligible(track);                     // (vu/vumr.js)
}

async function _handleVU(track) {
  _vuLastTrack = track;                            // remembered for the viz re-gate
  const key = _vuKeyOf(track);
  const keyChanged = (key !== _vuKey);           // real track/subsong change?
  _vuKey = key;
  if (!track) { _stopVU(); _removeFallbackLabel(); _syncTiVuSlot(false); return; }
  // Now-playing viz gate — bail BEFORE the FFT-fallback branch so a disabled
  // meter doesn't leave an orphan "Spectrum — …" caption (in the well, or Retro's under the seek bar) or
  // kick off the background SID WASM render/poll for a meter that's hidden.
  // (_initVU is also gated, but that's only the meter BUILD; the label + SID
  // work are _handleVU's own siblings of that call.)
  if (!_nowPlayingVizOn()) { _stopVU(); _removeFallbackLabel(); _syncTiVuSlot(false); return; }
  const primary = String(track.format || '').split('/')[0].trim();
  if (!_vuEligible(track)) {
    _removeFallbackLabel();
    // (one ordinary track after another — a crossfade, a gapless album: the
    // stereo meter runs on, as what is heard does)
    if (_vuStereo && _wantStereoPulse(track)) { _placeVUContainer(); return; }
    _stopVU();
    if (!_startStereoPulse(track)) _syncTiVuSlot(false);   // (no meter now: Track Info's empty well goes too)
    return;
  }
  const fmtLabel = primary || 'this format';
  const trackChannels = Math.max(1, Math.min(32, Number(track.channels) || 4));

  // Try the real per-channel sidecar first.  Tracker formats:
  // ``/api/tracks/<id>/vu`` runs a lazy backfill against the source
  // file on cache miss (see _try_backfill_vu_sidecar in api/tracks.py),
  // so a 200 here means real per-channel data on the very first play.
  // SID: the browser (WASM) or the server renders the sidecar; until it
  // lands the server returns 204 and we render the honest fallback below.
  // Amiga, libgme chiptunes and AdLib (serverPassTrack): ask the cache only
  // (``start: false``) — a cached sidecar still paints at once, but a miss
  // leaves starting the per-voice pass to the re-ask ladder below, once the
  // track has really played.
  const fetched0 = await _fetchVUMR(track.id, track.subsong,
                                    { start: !serverPassTrack(track), voices: vuExpectedVoices(track) });
  // "None is coming" paints the spectrum like a miss, but arms no re-ask ladder.
  if (key !== _vuKey) return;          // (another track started meanwhile: its meter stands)
  const vuUnavailable = !!(fetched0 && fetched0.unavailable);
  const fetched = vuUnavailable ? null : fetched0;
  if (fetched) {
    // Pass the parsed sidecar through opts — _initVU() unconditionally
    // calls _stopVU() which would otherwise clear ``_vumr`` to null
    // before the per-column pan render reads it.  Assigning after
    // _stopVU runs preserves the pan data.
    _initVU(fetched.channels, { useVUMR: true, vumr: fetched });
    _removeFallbackLabel();
  } else {
    // Honest 32-bin FFT spectrum analyzer.  Channel count is fixed at
    // _FFT_FALLBACK_BARS irrespective of track.channels — the bars
    // are frequency bins, not voices.  Showing 3 bars for SID would
    // imply "voice 1 / 2 / 3 meters" while in fact each bar is a
    // slice of the post-mix stereo FFT spectrum (low / mid / high) —
    // visually plausible, factually misleading.
    _initVU(_FFT_FALLBACK_BARS, { useVUMR: false });
    // "loading…" while a per-voice sidecar may still arrive: SID always polls
    // (and may render it in-browser), Amiga unless the server said none is
    // coming.  The ladder turns it into "not available" when it gives up.
    const willPoll = primary === 'SID' || (serverPassTrack(track) && !vuUnavailable);
    _addFallbackLabel(fmtLabel, willPoll, vuUnavailable ? fetched0.reason : '');
    // SID gets a real 3-voice sidecar.  PRIMARY path: render it in-browser
    // (WASM) and upload — fast + offloads the server.  FALLBACK: poll the
    // server, which also renders on play, for WASM-incapable browsers or if
    // the client render fails.  Run whenever this play landed on FFT and no
    // ladder is already polling this key — so a SAME-TRACK REPLAY of a tune
    // whose sidecar isn't ready yet re-arms the poll (the old ``keyChanged``
    // gate skipped it, stranding the replay on FFT even as the sidecar landed
    // seconds later).  ``_sidPollActive`` stops a still-running ladder from
    // being duplicated; both are _vuKey-guarded so a stale result can't paint
    // over a track the user already left.
    // Amiga modules: the per-voice sidecar is built in the background right
    // after the first render (it no longer delays the audio) — poll for it the
    // same way so the meter switches from the spectrum to real voices mid-play.
    if (primary !== 'SID' && serverPassTrack(track) && _sidPollActive !== key && !vuUnavailable) {
      _scheduleSidVURetry(track, key);
    }
    if (primary === 'SID' && _sidPollActive !== key) {
      // Reaching this branch means /vu just answered 204, which PROVES any earlier
      // "the client already produced this key's sidecar" claim is stale (the
      // upload never landed, or the file is gone).  Clear it, or the poll below
      // would return at attempt 0 and leave this play stranded on FFT forever —
      // the exact failure on a revisit to a SID painted earlier this session.
      if (_sidClientDone === key) _sidClientDone = '';
      // Poll the server ``.vu`` sidecar in BOTH modes — it is the safety net that
      // paints the per-voice meter for a warm-hit, a WASM-incapable browser, or
      // a failed/superseded in-browser render.  It self-cancels via
      // ``_sidClientDone`` the moment the client paints, so it never double-work
      // when the flag-on background render (player.js → ``sidwasmvu``) succeeds.
      _scheduleSidVURetry(track, key);
    }
    // Flag off → the client renders the VU (offload).  A 2SID / 3SID tune
    // (6 / 9 voices) renders here with the flag on too: player.js's
    // background render makes a 3-voice meter and skips it.  Also while this
    // key's ladder still runs — the tune's chips learned late
    // (_sidChipsLearned) or the tune played again — unless a render for it is
    // under way already.
    if (primary === 'SID' && (!sidWasmPlaybackEnabled() || multiSidTrack(track))
        && !(_sidVuPending && _sidVuPending.key === key)) {
      _debouncedSidVU(track, key);
    }
    // flag on: player.js runs the in-browser render in the background and emits
    // ``sidwasmvu``; the poll above covers every case where it can't.
  }
}

// The Play key says what the player is doing: ▶ (paused / stopped), ❚❚
// (playing), or — while a track is still starting (Player.isStarting: a
// render, a conversion, a slow share) — ❚❚ with a turning ring (after a
// moment, so a quick start shows none) and "Starting…".  Play / Space leave
// such a start alone (Player.playPause).
// Two legends, as the other keys (index.html, css/app.css "one icon style"):
// the glyph in .key-gl (Retro hi-fi) and the .key-ico SVG (Modern) — the
// whole key is rewritten, so both always say the same.
const _PLAY_KEY_HTML = {
  play: '<span class="key-gl">&#9654;</span><svg class="key-ico" width="20" height="20" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path class="f" d="M8.5 5.5v13l10-6.5z"/></svg>',
  pause: '<span class="key-gl">&#9646;&#9646;</span><svg class="key-ico" width="20" height="20" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path class="f" d="M7.5 5.5h2.5v13H7.5zM14 5.5h2.5v13H14z"/></svg>',
};
// Optimistic Play: a click on ▶ turns the key to ❚❚ at once — Card et al.
// 1983: <100 ms gives the "I caused this" perception, and play() often takes
// longer; 'statechange' / 'startingchange' set it right when they come.  A
// start or resume that fails ('startfailed') turns it back, with a shake and a
// short "Playback failed" next to the title.  (A slow start is no failure:
// there is no timer.)
let _keyPlaying = false;           // the last state the key was painted for
function _paintPlayKey(playing) {
  const starting = !!Player.isStarting;
  _keyPlaying = !!playing;
  const on = starting || _keyPlaying;
  const glyph = on ? '❚❚' : '▶';
  if (btnPlay.dataset.glyph !== glyph) {
    btnPlay.innerHTML = on ? _PLAY_KEY_HTML.pause : _PLAY_KEY_HTML.play;
    btnPlay.dataset.glyph = glyph;
  }
  btnPlay.title = starting ? 'Starting…' : (_keyPlaying ? 'Pause' : 'Play');
  btnPlay.classList.toggle('is-starting', starting);
  if (starting) btnPlay.setAttribute('aria-busy', 'true');
  else btnPlay.removeAttribute('aria-busy');
  // (a screen reader hears the state too: the label, not only the title)
  const label = starting ? 'Starting…' : (_keyPlaying ? 'Pause' : 'Play');
  if (btnPlay.getAttribute('aria-label') !== label) btnPlay.setAttribute('aria-label', label);
}

function _snapPlayIconBack() {
  _paintPlayKey(false);
  // Shake — CSS may animate ``.shake``; we remove it after 500ms regardless.
  btnPlay.classList.add('shake');
  setTimeout(() => btnPlay.classList.remove('shake'), 500);
  // Inline error pill below the player title.
  const titleEl = document.getElementById('player-title');
  if (titleEl && !document.getElementById('play-error')) {
    const pill = document.createElement('span');
    pill.id = 'play-error';
    pill.textContent = 'Playback failed';
    pill.style.cssText = (
      'display:inline-block;margin-left:8px;padding:2px 8px;'
      + 'background:#7a1f1f;color:#fff;border-radius:999px;font-size:11px;'
      + 'opacity:0;transition:opacity 180ms;'
    );
    titleEl.insertAdjacentElement('afterend', pill);
    requestAnimationFrame(() => { pill.style.opacity = '1'; });
    setTimeout(() => {
      pill.style.opacity = '0';
      setTimeout(() => pill.remove(), 220);
    }, 2200);
  }
}
// A start the listener asked for (a pick, the Play key) — or a resume — that
// failed; a dealt track that fails moves on by itself, with its own toast.
Player.on('startfailed', ({ resume } = {}) => {
  if (resume || Player.explicitPick) _snapPlayIconBack();
});
Player.on('startingchange', () => _paintPlayKey(!!Player.playing && !!Player.audio?.src));

btnPlay.addEventListener('click', () => {
  // Pre-paint ❚❚ for a press on ▶ (not while starting: the press changes nothing then).
  if (!Player.isStarting && !_keyPlaying) {
    btnPlay.innerHTML = _PLAY_KEY_HTML.pause;
    btnPlay.dataset.glyph = '❚❚';
    btnPlay.title = 'Pause';
  }
  // (then the truth: a press with nothing to play leaves no ❚❚ behind)
  Promise.resolve(Player.playPause()).then(() => _paintPlayKey(!!Player.playing), () => _paintPlayKey(!!Player.playing));
});
// In radio mode ◄◄/►► surf the current station list instead of seeking tracks;
// works from any view, so the radio stays controllable after navigating away.
btnPrev.addEventListener('click',  () => {
  if (Player.stationMode && window.Stations) { window.Stations.surf(-1); return; }
  Player.prev();
});
btnNext.addEventListener('click',  () => {
  if (Player.stationMode && window.Stations) { window.Stations.surf(1); return; }
  Player.next();
});
volBar.addEventListener('input',   () => Player.setVolume(parseFloat(volBar.value)));

// 'change' fires on mouse-up after dragging — and also on plain clicks
// without a drag.  We also bind ``pointerup`` for the edge case where a
// browser doesn't fire ``change`` on a no-movement click, but we dedupe
// via ``_lastSeekPct`` so identical values don't double-fire Player.seek.
let _lastSeekPct = NaN;
function _commitSeek() {
  const pct = parseFloat(seekBar.value);
  if (pct === _lastSeekPct) return;   // dedupe — same value just arrived
  _lastSeekPct = pct;
  Player.seek(pct);
}
seekBar.addEventListener('change', _commitSeek);
seekBar.addEventListener('pointerup', _commitSeek);
// ← / → (the page's shortcuts): back / forward ``sec`` seconds in what plays —
// not in a live station, nor before its length is known (there is nothing to
// step through yet; a click on the bar is kept for the render — Player.seek).
function _seekBySec(sec) {
  const dur = _tuLatest && _tuLatest.duration;
  if (Player.stationMode || !(isFinite(dur) && dur > 0)) return;
  const to = Math.max(0, Math.min(dur, (Player.currentTime || 0) + sec));
  _tuLast.pct = -1;
  Player.seek((to / dur) * 100);
}

// The waveform's whole rectangle seeks by x (player/wave_seek.js; app.css makes
// it the pointer target while it shows): a press shows the place, a drag
// scrubs, the release seeks.  The playback position doesn't move the display
// meanwhile (_applyTimeUpdate).
function _paintScrub(pct) {
  seekBar.value = pct;
  seekBar.style.setProperty('--pct', pct + '%');
  const dur = _tuLatest && _tuLatest.duration;
  if (isFinite(dur) && dur > 0) { timeCur.textContent = Player.fmt((pct / 100) * dur); _tuLast.curStr = ''; }
  if (_waveformData) _drawWaveform(pct);
}
const _waveSeek = waveformHit ? bindWaveSeek(waveformHit, {
  paint: _paintScrub,
  // (the seek bar takes the focus, as a press on it would: ←/→ go on from there)
  commit: (pct) => { _lastSeekPct = pct; _tuLast.pct = -1; Player.seek(pct); try { seekBar.focus({ preventScroll: true }); } catch (_) {} },
  cancel: () => { _tuLast.pct = -1; _tuLast.curStr = ''; if (_tuLatest) _applyTimeUpdate(); },
}) : { active: () => false };

// Also paint right after the toggle: a page still running modules from before
// an upgrade (an older player.js that never emits 'shufflechange') keeps a
// correct button too.
function _toggleShuffleFromUi() {
  if (Player.radioActive) {                 // the player refuses the toggle; say why
    window.Toast?.info?.('Radio Mode picks the order — shuffle is available again when radio stops.');
    return;
  }
  Player.toggleShuffle();
  _paintShuffleBtn();
}
btnShuffle.addEventListener('click', _toggleShuffleFromUi);
// Paint from the player's own state, not from the click: "Shuffle all" and a
// queue restored after a reload also switch shuffle on, and the button used to
// stay dark while shuffle was actually active.
function _paintShuffleBtn() {
  btnShuffle.classList.toggle('on', !!Player.shuffle);
  btnShuffle.setAttribute('aria-pressed', Player.shuffle ? 'true' : 'false');
}
Player.on('shufflechange', _paintShuffleBtn);
// The queue ran dry because the next page could not be fetched (server or network
// gone): the player stays on the last track and retries on the next Next / Play.
Player.on('queuestall', () => {
  window.Toast?.error?.('Couldn’t load the next tracks — check the connection, then press Next.');
});
// Settings → "Tracks on unavailable drives" (Mark / Hide): everything left to
// play is on a drive or share that isn't connected — say so instead of silence.
Player.on('offlinequeue', (d) => {
  window.Toast?.info?.(nothingToPlayText(d && d.reasons));
});
// Playback problems: the one-time skip notice, "clear the broken mark?", the
// "Mark broken" action on a failed play (health.js).
Health.init();
// Which tracks can play changed (a drive / share went or came back, or the
// setting changed): the folder tree repaints its badges, the open view and the
// track count re-read (offline.js has re-flagged the queue already).
document.addEventListener('soniqboom:availability-changed', (e) => {
  const d = (e && e.detail) || {};
  try {
    window.__sbConfig = { ...window.__sbConfig, offline_tracks: d.mode,
                          unplayable_tracks: d.unplayable || 'mark' };
  } catch (_) {}
  try { FolderTree.refresh(); } catch (_) {}
  try { Library.refreshAvailability(d); } catch (_) {}
  try { Library.refreshBadges(); } catch (_) {}
});
_paintShuffleBtn();
// A key's own glyph (Retro hi-fi's legend): its .key-gl span — Modern draws
// the key's .key-ico SVG beside it instead (index.html, css/app.css "Modern:
// one icon style for the keys") — or the key itself when it has no span.
const _keyGlyph = (el) => el.querySelector(':scope > .key-gl') || el;
// Per-mode glyph + label so the user can read the repeat state at a
// glance.  Previously the icon stayed identical for all three modes and
// only the tooltip differed (UX/UI #1 #4).
const _REPEAT_GLYPHS = {
  none: '↻',   // ↻ unfilled circular arrow
  all:  '\u{1F501}',// 🔁 loop
  one:  '\u{1F502}',// 🔂 loop with "1" overlay
};
function _renderRepeatBtn(mode) {
  btnRepeat.classList.toggle('on', mode !== 'none');
  _keyGlyph(btnRepeat).textContent = _REPEAT_GLYPHS[mode] || _REPEAT_GLYPHS.none;
  btnRepeat.dataset.mode = _REPEAT_GLYPHS[mode] ? mode : 'none';   // (Modern's icon: the "1" for repeat one)
  btnRepeat.title = { none: 'Repeat off', all: 'Repeat all', one: 'Repeat one' }[mode];
  btnRepeat.setAttribute('aria-label',
    { none: 'Toggle repeat (currently off)',
      all:  'Toggle repeat (currently: repeat all)',
      one:  'Toggle repeat (currently: repeat one)' }[mode],
  );
}
btnRepeat.addEventListener('click', () => {
  _renderRepeatBtn(Player.toggleRepeat());
});
// Seed initial state from the player's saved value (next tick — the
// player module hasn't necessarily finished restoring localStorage by
// the time this script runs).
Promise.resolve().then(() => {
  try { _renderRepeatBtn(Player.repeatMode || 'none'); } catch {}
});

// ── Radio sessions, autoplay, ♥ (UX8) ───────────────────────────────────────
// One radio session per page (radio_session.js): an Instant Mix seeded from a
// track or a station of My radio.  It outlives its panel (radio.js is only its
// view): #btn-radio stays lit and the bar's chip "Radio: <label> · ×" shows
// while it runs; × (or the panel's Stop) ends it, and so does playing another
// list or a station.  Autoplay: when a finite queue runs out the player asks
// the session for more (Player.setQueueEndProvider); the notice says so, with
// Turn off (the ``autoplay`` pref; Settings › Playback has it too).
const RadioSession = initRadioSession({ player: Player });
window.RadioSession = RadioSession;            // (tests / debugging, as window.RadioMode)
RadioMode.attach(RadioSession);
Player.setQueueEndProvider?.(RadioSession.autoplayProvider);
RadioSession.loadPrefs();
let _radioBusy = false;
async function startRadio(seed) {
  if (!seed || !seed.id) { window.Toast?.info?.('Play a track first, then start radio.'); return; }
  if (_radioBusy) return;
  _radioBusy = true;
  btnRadio?.classList.add('on');
  const label = seed.title || seed.artist || 'this track';
  window.Toast?.info?.(`Starting radio from “${label}”…`);
  try {
    // (the seed plays at once; the mix lands behind it)
    const ok = await RadioSession.start({ kind: 'seed', seedTrack: seed });
    if (ok === null) return;                     // another start / a stop came first
    if (!ok) throw new Error('no mix');
    RadioMode.openOverlay();
  } catch (e) {
    window.Toast?.error?.('Could not start radio. Try again.');
  } finally {
    _radioBusy = false;
    _paintRadioState();
  }
}
// Another part of the page starts a radio (``sb:start-radio`` {kind, key,
// scope, q, label} — the row menu's "Radio from here" sends {kind: 'seed',
// seedTrack}; a header's Radio key {kind: 'library', q, label}): the session
// starts and its panel opens, as from the bar's key.
window.addEventListener('sb:start-radio', async (e) => {
  const d = (e && e.detail) || {};
  if (d.kind === 'seed') { startRadio(d.seedTrack || null); return; }
  if (_radioBusy) return;
  _radioBusy = true;
  btnRadio?.classList.add('on');
  window.Toast?.info?.(`Starting radio${d.label ? `: ${d.label}` : ''}…`);
  try {
    const ok = await RadioSession.start({ kind: d.kind, key: d.key, scope: d.scope, q: d.q, label: d.label });
    if (ok === null) return;                     // another start / a stop came first
    if (!ok) throw new Error('no station');
    RadioMode.openOverlay();
  } catch (_) {
    window.Toast?.error?.('Could not start radio. Try again.');
  } finally {
    _radioBusy = false;
    _paintRadioState();
  }
});
if (btnRadio) btnRadio.addEventListener('click', () => {
  // Active session → the key opens its panel again; otherwise it starts a
  // radio from the current track.
  if (RadioSession.active) RadioMode.openOverlay();
  else startRadio(Player.currentTrack);
});

// The bar's chip: "Radio: <label>" (opens the panel) and × (stops).
const radioChip = document.getElementById('radio-chip');
const radioChipLabel = document.getElementById('radio-chip-label');
function _paintRadioState() {
  const on = RadioSession.active;
  btnRadio?.classList.toggle('on', on || _radioBusy);
  btnRadio?.setAttribute('aria-pressed', on ? 'true' : 'false');
  if (btnRadio) {
    btnRadio.title = on ? `Radio: ${RadioSession.label} — open the radio view` : 'Start radio from this track';
    btnRadio.setAttribute('aria-label', on ? `Radio on: ${RadioSession.label}. Open the radio view`
                                           : 'Start an endless radio mix from the current track');
  }
  if (radioChip) {
    radioChip.hidden = !on;
    if (radioChipLabel) radioChipLabel.textContent = on ? `Radio: ${RadioSession.label}` : '';
  }
}
RadioSession.onChange(_paintRadioState);
radioChipLabel?.addEventListener('click', () => RadioMode.openOverlay());
document.getElementById('radio-chip-stop')?.addEventListener('click', () => {
  Player.holdAutoplay?.();       // (no autoplay at the queue's end until the listener plays again)
  RadioSession.stop();
  window.Toast?.info?.('Radio stopped — the queue keeps playing.');
});
_paintRadioState();

// Autoplay went on after the last track: say so, with Turn off (D9: also the
// unplayed autoplay rows go).
Player.on('queueend', (d) => {
  if (!d || !d.continued || RadioSession.desc?.origin !== 'autoplay') return;
  window.Toast?.action?.(`Autoplay: ${RadioSession.label}`, 'Turn off', () => {
    RadioSession.setAutoplay(false).then((ok) => {
      if (!ok) window.Toast?.error?.('Could not save the setting — autoplay is off on this page only.');
    });
    Player.clearAutoUpcoming?.();              // (before the stop: shuffle may take effect again)
    RadioSession.stop();
    window.Toast?.info?.('Autoplay is off. Turn it on again in Settings › Playback.');
    document.dispatchEvent(new CustomEvent('sb:autoplay-changed', { detail: { on: false } }));
  }, 12000);
});

// "Scene radio plays now" (Home / the empty library, D7): the first favourite
// station, else the scene pack's first.
window.addEventListener('sb:play-scene-radio', async () => {
  try {
    let list = [];
    try {
      const r = await fetch('/api/stations/favorites');
      if (r.ok) list = await r.json();
    } catch (_) { list = []; }
    if (!Array.isArray(list) || !list.length) {
      const r = await fetch('/api/stations/scene');
      list = r.ok ? await r.json() : [];
    }
    const st = Array.isArray(list) ? list[0] : null;
    if (!st) { window.Toast?.error?.('No scene radio station to play.'); return; }
    (await loadStations()).play(st);
  } catch (_) {
    window.Toast?.error?.('Could not start the scene radio.');
  }
});

// ♥ for the playing track — or the one cued after a reload, which the bar
// shows (the account's Subsonic star; stars.js).  Hidden for a station and
// while there is none.
const btnLike = document.getElementById('btn-like');
const _likeTrack = () => Player.currentTrack || Player.cuedTrack || null;
function _paintLike() {
  if (!btnLike) return;
  const t = _likeTrack();
  const show = !!(t && t.id) && !Player.stationMode;
  btnLike.hidden = !show;
  const on = show && Stars.has(t.id);
  btnLike.classList.toggle('on', on);
  btnLike.setAttribute('aria-pressed', on ? 'true' : 'false');
  // (the label stays put; aria-pressed says whether it is loved)
  btnLike.title = on ? 'Loved — click to remove the ♥' : 'Love this track (♥)';
}
btnLike?.addEventListener('click', async () => {
  const t = _likeTrack();
  if (!t || !t.id || Player.stationMode) return;
  const r = await Stars.toggle(t.id);
  if (r === null) window.Toast?.error?.('Could not save the ♥ — try again.');
});
Stars.onChange(_paintLike);
Player.on('trackchange', _paintLike);
Player.on('cue', _paintLike);
Player.on('queuechange', _paintLike);
Stars.load();
document.addEventListener('sb:user-changed', () => {
  Stars.clear();
  Stars.load();
  RadioSession.resetPrefs();
});
_paintLike();

// ── Smart playlists — save the current search as an auto-updating playlist ─────
const _searchInputEl = document.getElementById('search-input');
const btnSaveSmart   = document.getElementById('search-save-smart');
function _syncSaveSmart() {
  if (btnSaveSmart && _searchInputEl) btnSaveSmart.hidden = !_searchInputEl.value.trim();
}
if (_searchInputEl) {
  _searchInputEl.addEventListener('input', _syncSaveSmart);
  _searchInputEl.addEventListener('sb:search-set', _syncSaveSmart);
}
_syncSaveSmart();
if (btnSaveSmart) btnSaveSmart.addEventListener('click', async () => {
  const q = (_searchInputEl?.value || '').trim();
  if (!q) return;
  const name = window.prompt('Name this smart playlist', q);
  if (!name) return;
  try {
    const r = await fetch('/api/playlists', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: name.trim(), query: q }),
    });
    if (!r.ok) throw new Error('HTTP ' + r.status);
    (window.Toast?.ok || window.Toast?.info)?.(`Smart playlist “${name.trim()}” saved — it updates itself.`);
    try { Playlist.refresh(); } catch {}
  } catch (e) {
    window.Toast?.error?.('Could not save smart playlist.');
  }
});

// ── Offline downloads ─────────────────────────────────────────────────────────
// Save the playable stream into a stable Cache Storage bucket; the service
// worker then serves /api/stream/<id> from there — instant when online, and the
// only source when the network is gone. A localStorage index tracks what's kept.
// (offline_audio.js: the cache bucket, the index, download / remove.)
const btnDownload = document.getElementById('btn-download');
function _renderDownloadBtn() {
  if (!btnDownload) return;
  const t = Player.currentTrack;
  const dl = !!(t && isDownloaded(t.id));
  btnDownload.classList.toggle('on', dl);
  const lbl = !t ? 'Download for offline'
            : dl ? 'Downloaded — click to remove from offline'
                 : 'Download this track for offline';
  btnDownload.title = lbl;
  btnDownload.setAttribute('aria-label', lbl);
}
if (btnDownload) btnDownload.addEventListener('click', async () => {
  const t = Player.currentTrack;
  if (!t || !t.id) { window.Toast?.info?.('Play a track first to download it.'); return; }
  if (!('caches' in window)) { window.Toast?.error?.('Offline storage isn’t available in this browser.'); return; }
  if (isDownloaded(t.id)) {
    await removeDownload(t.id);
    window.Toast?.info?.('Removed from offline downloads.');
  } else {
    btnDownload.classList.add('busy');
    window.Toast?.info?.(`Downloading “${t.title || 'track'}” for offline…`);
    try {
      await downloadTrack(t);
      (window.Toast?.ok || window.Toast?.info)?.('Available offline.');
    } catch (e) {
      window.Toast?.error?.('Download failed — try again.');
    } finally {
      btnDownload.classList.remove('busy');
    }
  }
  _renderDownloadBtn();
});
Player.on('trackchange', () => _renderDownloadBtn());
_renderDownloadBtn();
// When the decoded WAV reveals a tune's true length, correct the AdLib/IMF
// "3:00" placeholder row in place (server persists the same value via backfill).
Player.on('durationknown', ({ id, seconds, subsong }) => Library.patchTrackDuration(id, seconds, subsong));

// ── Player callbacks ──────────────────────────────────────────────────────────
// timeupdate fires ~4Hz. We coalesce all DOM writes into a single rAF pass
// per tick and skip the write entirely when the tab is hidden (nothing to
// see). Also skip string/DOM churn when the user-visible value hasn't
// actually changed — seek-bar integer pct only changes a few times per track.
let _tuPending = false;
let _tuLast = { curStr: '', durStr: '', pct: -1 };
let _tuLatest = null;

function _applyTimeUpdate() {
  _tuPending = false;
  if (!_tuLatest) return;
  if (_waveSeek.active()) return;          // (a scrub on the waveform shows its own place)
  const { current, duration, endless } = _tuLatest;
  // A seek kept for the end of a growing render (Player.pendingSeekPct): the
  // bar stays at the place picked until the player goes there.
  const kept = Player.pendingSeekPct;
  const pct = (kept !== null && kept !== undefined) ? kept : _tuLatest.pct;
  const curStr = Player.fmt(current);
  // No length yet (a render still growing, a tune nobody has timed): a dash,
  // not a "0:00" that reads as an empty track.  A tune playing endlessly
  // (Repeat-One / "Play looping tunes endlessly"): ∞.
  const durKnown = isFinite(duration) && duration > 0;
  const durStr = endless ? '\u221e' : (durKnown ? Player.fmt(duration) : '–:––');
  const pctRounded = Math.round(pct * 10) / 10;  // 0.1% granularity — plenty

  if (curStr !== _tuLast.curStr) { timeCur.textContent = curStr; _tuLast.curStr = curStr; }
  if (durStr !== _tuLast.durStr) {
    if (endless) {
      timeDur.innerHTML = `<span aria-hidden="true">${durStr}</span><span class="sr-only">Plays endlessly</span>`;
    } else if (durKnown) timeDur.textContent = durStr;
    else timeDur.innerHTML = `<span aria-hidden="true">${durStr}</span><span class="sr-only">Length unknown</span>`;
    _tuLast.durStr = durStr;
  }
  const durTitle = endless ? 'Plays endlessly, through its own loop'
    : durKnown ? ''
    : (kept !== null && kept !== undefined) ? 'Length unknown \u2014 jumps to the place you picked once the tune is rendered'
    : 'Length unknown';
  if (timeDur.title !== durTitle) timeDur.title = durTitle;
  if (pctRounded !== _tuLast.pct) {
    seekBar.value = pct;
    // CSS rule on #seek-bar now uses ``linear-gradient(... var(--pct))``
    // so the JS side only needs to set the custom property each tick.
    // The browser re-evaluates the same gradient with the new variable
    // (no per-tick style-string churn).  See app.css ``#seek-bar``
    // background rule added in the same regression-fix pass.
    seekBar.style.setProperty('--pct', pct + '%');
    _tuLast.pct = pctRounded;
  }
  _drawWaveform(pct);  // internally skips when split-bar hasn't moved
}

// A seek kept (or let go) while a render's length is unknown: paint it now.
Player.on('seekpending', () => {
  if (!_tuLatest || _tuPending) return;
  _tuLast.pct = -1;
  _tuPending = true;
  requestAnimationFrame(_applyTimeUpdate);
});
Player.on('timeupdate', (payload) => {
  _tuLatest = payload;
  if (document.hidden) return;             // nothing to render
  if (_tuPending) return;                  // already queued for next frame
  _tuPending = true;
  requestAnimationFrame(_applyTimeUpdate);
});

Player.on('statechange', ({ playing }) => _paintPlayKey(playing));

// ── Build "Album Artist: X · Artist: Y" meta-tags line ──────────────────────
// Constructed via createElement + replaceChildren — skips the innerHTML
// parser round-trip (HTML string → tokenize → parse → DOM tree) and lets
// the browser go straight to layout.  Also lets us attach click handlers
// directly without a re-query.
function _buildMetaTags(track) {
  const aa = (track.album_artist || '').trim();
  const ar = (track.artist || '').trim();
  if (!aa && !ar) { playerMetaTags.replaceChildren(); return; }

  function _makeItem(labelText, type, name) {
    const span = document.createElement('span');
    span.className = 'meta-tags-item';
    const lab = document.createElement('span');
    lab.className = 'meta-tags-label';
    lab.textContent = labelText;
    const link = document.createElement('a');
    link.className = 'meta-link';
    link.href = '#';
    link.dataset.type = type;
    link.dataset.name = name;
    link.title = `Browse ${name}`;
    link.textContent = name;
    link.addEventListener('click', (e) => {
      e.preventDefault();
      // (the playing track may be one the View leaves out: what it opens is whole)
      Library.drillWhole(() => {
        if (type === 'album_artist') Library.showNameAlbums(name);
        else Library.showAlbums(name, null, 'artist');
      });
    });
    span.appendChild(lab);
    span.appendChild(document.createTextNode(' '));
    span.appendChild(link);
    return span;
  }
  function _makeSep() {
    const sep = document.createElement('span');
    sep.className = 'meta-tags-sep';
    sep.textContent = '·';
    return sep;
  }

  const children = [];
  if (aa) children.push(_makeItem('Album Artist:', 'album_artist', aa));
  if (ar && ar !== aa) {
    if (children.length) children.push(_makeSep());
    children.push(_makeItem('Artist:', 'artist', ar));
  }
  playerMetaTags.replaceChildren(...children);
}

// ── Build "Playing Now: <filename>" crumb ───────────────────────────────────
//
// Earlier revisions rendered the full breadcrumb chain
// (``Volumes › Music › Tracker_SID › … › <file>.sid``) here so users
// could click a parent folder to jump there.  That made the player bar
// noisy for deeply-nested paths — a SID three folders deep into HVSC
// would push the title off-screen on narrow viewports.  The full path
// is available in the track-info modal (#ti-path), so the player bar
// now shows just the filename and lets the modal carry the navigation
// affordance.
function _buildPathCrumb(track) {
  const raw = track.path || '';
  // Strip ZIP virtual path (outer.zip::member → show the inner file)
  const fsPath = raw.includes('::')
    ? raw.split('::').pop()      // member path inside the zip
    : raw;
  const parts = fsPath.split('/').filter(Boolean);
  if (!parts.length) { playerPathCrumb.replaceChildren(); return; }

  const filename = parts[parts.length - 1];

  const children = [];
  const label = document.createElement('span');
  label.className = 'crumb-label';
  label.textContent = _crumbLabelText();
  children.push(label);
  children.push(document.createTextNode(' '));

  const fileEl = document.createElement('span');
  fileEl.className = 'crumb-file';
  fileEl.textContent = filename;
  // Hover shows the full ORIGINAL path (including the ZIP parent for
  // archive members, e.g. ``/.../archive.zip::inner.mod``) so power
  // users still have one-glance access without opening the info
  // modal.  Using ``raw`` rather than ``fsPath`` preserves the
  // ``::`` separator on archive paths.
  fileEl.title = raw;
  children.push(fileEl);

  playerPathCrumb.replaceChildren(...children);
}

// The crumb's label: "Playing Now:", or "Couldn’t play:" once the start of the
// track failed (nothing plays — the toast says why); the bar dims with it.
function _crumbLabelText() {
  return Player.startFailed ? 'Couldn\u2019t play:' : 'Playing Now:';
}
Player.on('statechange', () => {
  const failed = !!Player.startFailed;
  const bar = document.getElementById('player-bar');
  if (bar && bar.classList.contains('is-failed') !== failed) bar.classList.toggle('is-failed', failed);
  const label = playerPathCrumb && playerPathCrumb.querySelector('.crumb-label');
  if (label && label.textContent !== _crumbLabelText()) label.textContent = _crumbLabelText();
});

// Defer meta-tags + path-crumb rendering to idle time — neither is on the
// critical audible path; the user hears audio before they read these.
// Falls back to setTimeout(…, 0) where requestIdleCallback is missing
// (Safari < 17, older Firefox forks).
const _ric = (cb) => {
  if (typeof window.requestIdleCallback === 'function') {
    return window.requestIdleCallback(cb, { timeout: 250 });
  }
  return setTimeout(cb, 0);
};

// Monotonic render token for the player-bar cover.  Stations all share the
// synthetic id ``''`` so the old ``currentTrack.id !== reqTrackId`` staleness
// guard couldn't tell two rapid radio renders apart — when the external station
// logo (slow) finished loading AFTER the song cover (fast, same-origin) it
// clobbered the cover.  Each render bumps this; an <img> only paints if its
// token is still the latest.  Works for real tracks too.
let _artRenderGen = 0;

// Multi-subsong files: the title plus "Tune N / total" — the tune's number,
// mapped from the wire subsong with the file's start song (utils.js).  Only
// when a specific tune is loaded — a plain file play (default tune, no subsong
// field) shows just the title.
function _barTitle(track) {
  const _subTotal = track.subsongTotal || track.subsongs;   // picker sets Total; playlist tracks carry subsongs
  const _tune = (Number.isInteger(track.subsong) && _subTotal > 1)
    ? ` · Tune ${subsongWireToTune(track.subsong, subsongStartOf(track), _subTotal)} / ${_subTotal}` : '';
  return (track.title || '—') + _tune;
}

// The bar's title, when it is cut short (…), shows in full as its tooltip —
// on every change of its text (a track, a station's song, a cued entry: its
// "Up next" hint stays, after the title) and of its width (the window).
function _syncTitleTip() {
  if (!playerTitle || !playerTitle.isConnected) return;
  const text = playerTitle.textContent || '';
  const cut = playerTitle.scrollWidth > playerTitle.clientWidth + 1;
  const cued = !!_playerBarEl && _playerBarEl.classList.contains('is-cued');
  const hint = cued ? 'Up next \u2014 press Play' : '';
  const tip = cut ? (hint ? `${text} \u00b7 ${hint}` : text) : hint;
  if (tip) { if (playerTitle.title !== tip) playerTitle.title = tip; }
  else if (playerTitle.hasAttribute('title')) playerTitle.removeAttribute('title');
}
let _titleTipQueued = false;
function _queueTitleTip() {
  if (_titleTipQueued) return;
  _titleTipQueued = true;
  requestAnimationFrame(() => { _titleTipQueued = false; _syncTitleTip(); });
}
if (playerTitle) {
  if (typeof MutationObserver === 'function') {
    new MutationObserver(_queueTitleTip).observe(playerTitle, { childList: true, characterData: true, subtree: true });
  }
  if (typeof ResizeObserver === 'function') new ResizeObserver(_queueTitleTip).observe(playerTitle);
}

Player.on('trackchange', (track) => {
  _cuedShownKey = null;                          // a real track owns the bar now
  if (_playerBarEl) _playerBarEl.classList.remove('is-cued', 'is-idle');
  playerTitle.textContent  = _barTitle(track);
  playerTitle.removeAttribute('title');
  document.title = `${track.title || 'SoniqBoom'} — SoniqBoom`;
  // Radio mode: a station swaps the seek row for a LIVE badge + ticker and
  // repurposes ◄◄/►► to surf the station list (see app.css .radio-mode +
  // stations.js _updateRadioBar).  Toggled here off the synthetic station track.
  if (_playerBarEl) _playerBarEl.classList.toggle('radio-mode', !!track.station);
  // Defer non-audible meta/crumb updates to idle time so they don't
  // compete with audio-pipeline work on the main thread.
  _ric(() => {
    _buildMetaTags(track);
    _buildPathCrumb(track);
  });

  _paintBarArt(track);

  // Waveform — fetch and render behind seek bar
  _fetchWaveform(track.id, track.subsong);
  if (track.defect === 'damaged') _damagedNotice(track.id, track.defect_detail);

  // VU meters — show for tracker/module formats
  _handleVU(track);
});

// Nothing loaded yet, but a queue waits (restored after a reload, or resumed
// from another device): the bar shows the track Play starts, at the position it
// starts from, instead of "—" — no audio is loaded.  The first real play's
// 'trackchange' repaints everything.  Repaints only when the cued entry
// changes, so a queue edit costs one comparison.
let _cuedShownKey = null;
function _paintCued() {
  if (Player.currentTrack || Player.stationMode) return;
  const t = Player.cuedTrack;
  const key = t ? `${t.id}~${Number.isInteger(t.subsong) ? t.subsong : ''}` : null;
  if (key === _cuedShownKey) return;
  const had = _cuedShownKey !== null;
  _cuedShownKey = key;
  if (_playerBarEl) _playerBarEl.classList.toggle('is-cued', !!t);
  // (.is-idle: the bar shows "—", nothing to play — set in index.html until a track shows)
  if (_playerBarEl) _playerBarEl.classList.toggle('is-idle', !t);
  if (!t) {
    if (!had) return;                            // never painted one: leave the bar as it is
    playerTitle.textContent = '—';
    playerTitle.removeAttribute('title');
    playerMetaTags.replaceChildren();
    playerPathCrumb.replaceChildren();
    ++_artRenderGen;
    barMedium.paint(null);
    barMedium.slot().innerHTML = '<span class="art-placeholder">&#128266;</span>';
    _tuLatest = { current: 0, duration: 0, pct: 0 };
    _applyTimeUpdate();
    timeDur.textContent = '0:00'; timeDur.title = ''; _tuLast.durStr = '0:00';
    return;
  }
  playerTitle.textContent = _barTitle(t);
  playerTitle.title = 'Up next — press Play';
  _ric(() => {
    if (_cuedShownKey !== key) return;
    _buildMetaTags(t);
    _buildPathCrumb(t);
  });
  _paintBarArt(t);
  const sec = Player.cuedSec || 0;
  const dur = Number(t.duration) || 0;
  _tuLatest = { current: sec, duration: dur, pct: dur > 0 ? Math.min(100, (sec / dur) * 100) : 0 };
  _applyTimeUpdate();
}
Player.on('cue', _paintCued);
Player.on('queuechange', _paintCued);

// The player-bar cover (+ the glows behind the bar, sidebar and header).
// ``bust`` re-asks past a cached "no art" answer: a remote (FTP / SMB) track's
// cover is fetched on its first play, so the bar's first request can come back
// empty — the server's art_ready for this track repaints it (connectWS).
let _barArtTrack = null;
function _paintBarArt(track, bust = false) {
  _barArtTrack = track;
  barMedium.paint(track);
  // Always try the art API — it extracts embedded + folder art lazily.
  // ``fallback=none`` tells the server to return a cacheable 204 (no
  // body) instead of the generic grey placeholder JPEG when the track
  // has no real art.  The browser's IMG.onerror then fires, and we
  // render the format-specific emoji (🕹️ SID, 💾 tracker, 🎼 MIDI…).
  // This restores the browser's image pipeline — bitmap-cache, image-
  // priority queue, lazy-loading — which the earlier fetch+blob+
  // ObjectURL "read the X-SoniqBoom-Art header" approach destroyed
  // (regression D14: folder-open latency went from ~50 ms to several
  // seconds for big SID/MOD directories).
  {
    const t = bust ? `_t=${Date.now()}` : '';
    const withT = (u) => (t && u ? `${u}${u.includes('?') ? '&' : '?'}${t}` : u);
    const artSrc = withT(staticArtUrl(track.cover_art) || `/api/art/${track.id}/sm.jpg?fallback=none`);
    // Glows use the placeholder branch (no fallback=none) so the
    // background-image URL the browser stores at cache key
    // ``/api/art/X?size=sm`` is the visible-grey JPEG.  If the IMG
    // path errors (204 — no art) we strip the glow classes; if it 200s we paint them.
    // (``fallback=placeholder``: not the plain URL, whose grey placeholder a
    // browser kept for a year before retro tracks had a drawn cover)
    const glowSrc = withT(staticArtUrl(track.cover_art) || `/api/art/${track.id}/sm.jpg?fallback=placeholder`);
    const reqGen = ++_artRenderGen;
    const _renderEmojiFallback = () => {
      barMedium.slot().innerHTML = `<span class="art-placeholder">${barMedium.glyph(track)}</span>`;
      const bg = document.getElementById('player-art-bg');
      if (bg) bg.classList.remove('active');
      const sg = document.getElementById('sidebar-glow');
      if (sg) sg.classList.remove('active');
      const hg = document.getElementById('header-glow');
      if (hg) hg.classList.remove('active');
    };
    const img = new Image();
    img.decoding = 'async';   // declarative async decode — no blocking img.decode()
    img.alt = 'cover';
    // Paint as soon as the bitmap loads.  We do NOT ``await img.decode()`` first:
    // for a cross-origin station logo that promise can reject or stall in some
    // engines (Firefox), and stalling here left the placeholder showing.
    // ``decoding="async"`` already keeps the decode off the paint path.
    img.onload = () => {
      if (reqGen !== _artRenderGen) return;   // a newer render superseded this one
      img.classList.add('loaded');            // (np-medium.css: a floppy's label with a cover)
      barMedium.slot().replaceChildren(img);
      const bg = document.getElementById('player-art-bg');
      if (bg) { bg.style.backgroundImage = `url("${glowSrc}")`; bg.classList.add('active'); }
      const sg = document.getElementById('sidebar-glow');
      if (sg) { sg.style.backgroundImage = `url("${glowSrc}")`; sg.classList.add('active'); }
      const hg = document.getElementById('header-glow');
      if (hg) { hg.style.backgroundImage = `url("${glowSrc}")`; hg.classList.add('active'); }
    };
    img.onerror = () => {
      if (reqGen !== _artRenderGen) return;
      _renderEmojiFallback();
    };
    // A station without a logo has neither art nor a track id — the
    // request (``/api/art//sm.jpg``) could only fail; same fallback, no 404.
    if (!track.cover_art && !track.id) { _renderEmojiFallback(); return; }
    img.src = artSrc;
  }
}
_paintCued();         // a queue restored before this module finished booting

// In-browser SID playback (flag-gated) renders audio + per-voice VU in one pass
// and pushes the VU here, so the meter lights up in sync with the audio without
// a server fetch or the offload cache.  Guarded by _vuKey so a late render for a
// track the user already left can't paint over the current one.
Player.on('sidwasmvu', ({ id, subsong, vumr }) => {
  const key = `${id}:${Number.isInteger(subsong) ? subsong : 0}`;
  if (key !== _vuKey || !vumr) return;
  if (multiSidTrack(Player.currentTrack)) return;     // (the flag-on render's meter has 3 voices: a 2SID / 3SID tune's 6 / 9 are _generateSidVUClient's)
  const parsed = _parseVUMR(vumr);
  if (!parsed) return;
  if (_vumr && _vumr.channels > parsed.channels) return;   // (never over a meter with more voices)
  _initVU(parsed.channels, { useVUMR: true, vumr: parsed });
  _removeFallbackLabel();
  _sidClientDone = key;
});

// The flag-gated in-browser SID render fell back to the server (unsupported
// browser, worker/WASM load failure, …).  sid-wasm-player.js fires this once
// per session with the reason; surface a single non-blocking toast so the
// "Play SID in browser" toggle never looks silently broken.
window.addEventListener('sb-sidwasm-unavailable', (e) => {
  try {
    console.warn('[sid-wasm] falling back to server SID render:', e && e.detail);
    Toast.info('In-browser SID isn’t available here — using the server render.');
  } catch (_) {}
});

// A play just crossed the record threshold and was POSTed to /played.  Live-
// refresh an open Listening-History / Most-Played view so the new play shows
// without a manual reload (there is no server push).  Fires for BOTH server-
// stream and in-browser-blob playback.
Player.on('playrecorded', () => {
  try { Library.refreshSmartOnPlay(); } catch (_) {}
});

// A SID was rendered in-browser — warm the server cache so the NEXT play (any
// client, cast, offline) streams it with ZERO render.  Best-effort, entirely
// off the playback path.  ORDER MATTERS: the WAV must land FIRST — the /vu
// endpoint 425s until the SID WAV cache slot exists.  The waveform is computed
// server-side lazily from the warmed WAV, so no client waveform upload here.
Player.on('sidwarm', async ({ id, subsong, dur, wav, vumr, tune }) => {
  try {
    const ok = await _uploadSidWav(id, subsong, dur, wav, tune);
    if (ok && vumr) await _uploadVUMR(id, subsong, vumr, tune);
  } catch (_) {}
});

// PERC-9: when a transcode finishes, the waveform we fetched at
// trackchange was computed off the partial in-flight WAV (which only
// had a few seconds of real PCM and silence-padding for the rest).
// Re-fetch from the now-cached complete WAV so the overlay matches
// what's actually playing.  Player.js fires this event the first time
// the transcode-status endpoint reports ``ready: true``.
Player.on('transcode-ready', ({ trackId }) => {
  const cur = Player.currentTrack || (Player.queue && Player.queue[Player.queueIdx]);
  // Guard against late events from a prior track (user already advanced).
  if (cur && cur.id === trackId) {
    _fetchWaveform(trackId, cur.subsong);
  }
});

// ── Now Playing large art display ────────────────────────────────────────
const npArt      = document.getElementById('now-playing-art');
const npArtImg   = document.getElementById('now-playing-art-img');
const npTitle    = document.getElementById('np-title');
const npArtistEl = document.getElementById('np-artist');
const npAlbum    = document.getElementById('np-album');

// Click small art thumbnail to open the full song overview (Track Info
// overlay) — same behaviour as the toolbar Track Info button.  Older
// builds toggled the large-art splash here; users found the splash less
// useful than the full metadata + lyrics view.
playerArt.style.cursor = 'pointer';
playerArt.title = 'Song overview';
playerArt.setAttribute('role', 'button');
playerArt.setAttribute('tabindex', '0');
playerArt.setAttribute('aria-label', 'Open song overview');
// Open details for whatever is playing now.  A live radio station shows
// STATION details (name, streams, now-playing ICY title) — not a track,
// and crucially not the stale queue track underneath it: station mode
// leaves the music queue intact so ``queue[queueIdx]`` is still the last
// song, which is what used to show.  Everything else opens Track Info.
function _openNowPlayingInfo() {
  if (Player.stationMode) {
    loadStations().then(S => S.showInfo(Player.station)).catch(() => {});
    return;
  }
  if (!Player.currentTrack) return;
  const q   = Player.queue;
  const idx = Player.queueIdx;
  // (true once Track Info is open; false when it couldn't load — told there)
  return loadTrackInfo().then(TrackInfo => {
    if (q.length > 0 && idx >= 0) TrackInfo.open(q, idx);
    else                          TrackInfo.openSingle(Player.currentTrack);
    return true;
  }).catch(() => false);
}
function _openSongOverview() { _openNowPlayingInfo(); }
// Track Info › Voices for the playing tune (the meter's key, X, the hint);
// ``voice``: the meter column clicked, focused there once its row is up.
function _openVoices(voice = -1) {
  const t = Player.currentTrack;
  if (Player.stationMode || !voicesOffered(t)) { Toast.info(VOICES_NONE_TEXT); return; }
  _openNowPlayingInfo()?.then((open) => {
    if (!open) return;
    const tab = document.getElementById('ti-tab-voices');
    const pane = document.getElementById('ti-voices-pane');
    if (!tab || tab.hidden) return;
    if (pane) { if (voice >= 0) pane.dataset.focusVoice = String(voice); else delete pane.dataset.focusVoice; }
    tab.click();
  });
}
if (vuContainer) {
  vuContainer.addEventListener('click', (e) => {
    if (!vuContainer.classList.contains('vu-voices-btn')) return;
    // (the column under the pointer is that voice — Modern's click lands on
    // the meter's foot, not a column; the FFT fallback's columns are bands)
    let voice = -1;
    if (_vuPulse) voice = _vuPulse.voiceAt(e.clientX, e.clientY);
    else if (vuContainer.dataset.source === 'vumr') {
      voice = _vuBars.findIndex((bar) => {
        const r = bar.parentElement.getBoundingClientRect();
        return e.clientX >= r.left && e.clientX < r.right;
      });
    }
    _openVoices(voice);
  });
  vuContainer.addEventListener('keydown', (e) => {
    if (!vuContainer.classList.contains('vu-voices-btn') || (e.key !== 'Enter' && e.key !== ' ')) return;
    e.preventDefault();
    _openVoices();
  });
}
// ── The bar's VOICES · PIANO / VOICES · PATTERN keys (js/player/voices_keys.js) ──
// Shown while a tune with voices is the bar's (the meter's own test, plus
// Piano for a SID or Pattern for a tracker module); a key is lit while its view
// is open on that tune; a click on a lit key closes Track Info.  They replace
// the once-per-browser meter hint (D20).
const _VK_PREDS = { voices: voicesOffered, piano: pianoOffered, pattern: patternOffered };
const _vkHost = document.getElementById('pb-voices-keys');
// Track Info › ``tab`` for the playing tune (Home's Start-here keys, the bar's
// PIANO); → a promise of true once that tab is showing.
function _openNowPlayingTab(tab) {
  return (_openNowPlayingInfo() || Promise.resolve(false)).then((open) => {
    if (!open) return false;
    if (!tab || tab === 'info') {
      const info = document.getElementById('ti-tab-info');
      if (info && info.getAttribute('aria-selected') !== 'true') info.click();
      return true;
    }
    const el = document.getElementById(`ti-tab-${tab}`);
    if (!el || el.hidden) {
      Toast.info(tab === 'piano' ? 'This tune has no piano roll — Track Info shows it.'
        : 'This tune has no voices to solo — Track Info shows it.');
      return false;
    }
    el.click();
    return true;
  });
}
// PATTERN: Track Info › Info at its pattern grid (read after the panel opens:
// up to ~3 s), else at the Module details' pattern count.  The key is lit
// only for a grid it opened (``_vkPatternFor``: that tune's id) — Track Info
// on Info by another way (ⓘ) shows the grid too, and leaves it dark.
let _vkPatternFor = null;
function _openPatternView() {
  const id = Player.currentTrack ? Player.currentTrack.id : null;
  _openNowPlayingTab('info').then((open) => {
    if (!open) return;
    let tries = 20;
    const go = () => {
      const grid = document.getElementById('ti-section-patterns');
      if (grid && !grid.hidden) { _vkPatternFor = id; grid.scrollIntoView({ block: 'start' }); _syncVoicesKeys(); return; }
      if (--tries > 0) { setTimeout(go, 150); return; }
      const f = document.getElementById('ti-field-patterns');
      if (f && f.style.display !== 'none') f.scrollIntoView({ block: 'center' });
    };
    go();
  });
}
function _vkEngaged() {
  const t = Player.currentTrack;
  const sel = (k) => document.getElementById(`ti-tab-${k}`)?.getAttribute('aria-selected') === 'true';
  const tab = sel('voices') ? 'voices' : sel('piano') ? 'piano' : sel('info') ? 'info' : '';
  const grid = document.getElementById('ti-section-patterns');
  return engagedKey({
    open: !!_tiOverlayEl && !_tiOverlayEl.classList.contains('hidden'),
    shownId: _modalDisplayedTrackId, trackId: t ? t.id : null,
    tab, patterns: !!grid && !grid.hidden && !!t && _vkPatternFor === t.id,
  });
}
function _onVoicesKey(key) {
  if (key === _vkEngaged()) { loadTrackInfo().then((TI) => TI.close()).catch(() => {}); return; }
  if (key === 'voices') _openVoices();
  else if (key === 'piano') _openNowPlayingTab('piano');
  else if (key === 'pattern') _openPatternView();
}
// Where the group fits, left of the transport keys: a row, one key over the
// other, or not at all (measured each time: the bar's columns move with the
// window, the look and the title's panel).
function _fitVoicesKeys() {
  if (!_vkHost || _vkHost.hidden) return;
  const ctrls = _vkHost.parentElement;
  const art = document.querySelector('#player-bar .player-art-info');
  if (!ctrls || !art) return;
  const GAP = 12;
  const room = ctrls.getBoundingClientRect().left - art.getBoundingClientRect().right - 2 * GAP;
  _vkHost.classList.remove('fit-stack', 'fit-none');
  const rowW = _vkHost.offsetWidth;
  _vkHost.classList.add('fit-stack');
  const stackW = _vkHost.offsetWidth;
  _vkHost.classList.remove('fit-stack');
  const mode = fitMode(room, rowW, stackW);
  if (mode !== 'row') _vkHost.classList.add(mode === 'stack' ? 'fit-stack' : 'fit-none');
}
function _syncVoicesKeys() {
  if (!_vkHost) return;
  const t = Player.stationMode ? null : Player.currentTrack;
  const shown = paintKeys(_vkHost, barKeys(t, _VK_PREDS), _vkEngaged(), _onVoicesKey);
  if (shown) _fitVoicesKeys();
}
Player.on('trackchange', () => setTimeout(_syncVoicesKeys, 0));
Player.on('statechange', () => _syncVoicesKeys());
window.addEventListener('resize', () => _fitVoicesKeys(), { passive: true });
onUiStyleChange(() => requestAnimationFrame(_fitVoicesKeys));
if (_tiOverlayEl) {
  for (const ev of ['trackinfo:open', 'trackinfo:close', 'trackinfo:render', 'trackinfo:tab']) {
    _tiOverlayEl.addEventListener(ev, (e) => {
      // (the grid PATTERN opened: until Track Info closes, changes tab or tune)
      if (ev === 'trackinfo:close' || ev === 'trackinfo:tab'
          || (ev === 'trackinfo:render' && e.detail && e.detail.trackId !== _vkPatternFor)) _vkPatternFor = null;
      setTimeout(_syncVoicesKeys, 0);
    });
  }
}
{
  const grid = document.getElementById('ti-section-patterns');
  if (grid && typeof MutationObserver === 'function') {
    new MutationObserver(() => _syncVoicesKeys()).observe(grid, { attributes: true, attributeFilter: ['hidden'] });
  }
}

// The first tune with voices an account plays opens its view once (Piano for
// a SID, else Voices) — the account's prefs ``voices_open_self`` (on unless
// "Don't open by itself") and ``voices_opened``; read when such a tune first
// plays on this page, once the server has said it mixes its voices — only on
// a play the listener started (Player.startedByUser), never on a track that
// autoplay, a radio refill or the queue's own advance brought in.  Not
// while the first start's steps show (they open it themselves) nor when Track
// Info is open already: then it only counts as opened.
let _vOnce = 'idle';                  // 'idle' | 'asking' | 'done' (this page)
function _putPrefs(patch) {
  return fetch('/api/me/prefs', {
    method: 'PUT', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch), credentials: 'same-origin',
  }).then((r) => r.ok).catch(() => false);
}
async function _maybeOpenVoicesOnce() {
  if (_vOnce !== 'idle') return;
  const t = Player.currentTrack;
  if (!Player.playing || Player.stationMode || !t || !Auth.user || !voicesConfirmed(t)) return;
  if (Player.startedByUser === false) return;           // (the next tune the listener starts asks)
  _vOnce = 'asking';
  let prefs = null;
  try {
    const r = await fetch('/api/me/prefs', { credentials: 'same-origin', cache: 'no-store' });
    if (r.ok) prefs = await r.json();
  } catch (_) { prefs = null; }
  if (!prefs) { _vOnce = 'done'; return; }               // (not asked again on this page)
  if (!openOnceDue(prefs)) { _vOnce = 'done'; return; }
  // (moved on meanwhile: the next tune with voices asks again)
  if (Player.currentTrack !== t || !Player.playing || Player.stationMode
      || Player.startedByUser === false) { _vOnce = 'idle'; return; }
  _vOnce = 'done';
  const firstRun = document.querySelector('.first-run:not([hidden])');
  const tiOpen = !!_tiOverlayEl && !_tiOverlayEl.classList.contains('hidden');
  _putPrefs({ voices_opened: true });
  if (tiOpen || (firstRun && firstRun.getClientRects().length)) return;
  const tab = openOnceTab(t, _VK_PREDS);
  const opened = tab === 'piano' ? _openNowPlayingTab('piano') : _openNowPlayingTab('voices');
  Promise.resolve(opened).then((shown) => {
    if (!shown) return;                  // (not opened: nothing to say)
    Toast.action(openOnceText(tab), DONT_OPEN_LABEL, () => {
      _putPrefs({ voices_open_self: false }).then((ok) => {
        if (ok) Toast.info('Voices and Piano won\u2019t open by themselves again.');
        else Toast.error('Couldn\u2019t save that — try again.');
      });
    }, 9000, { className: 'sb-toast-tip' });
  });
}
Player.on('statechange', ({ playing } = {}) => { if (playing) _maybeOpenVoicesOnce(); });
// The server's word on the playing tune came in: the meter's key and the bar's
// keys follow it.
window.addEventListener('sb:voices-offer', () => {
  if (vuContainer) syncVoicesButton(vuContainer, Player.currentTrack);
  _syncVoicesKeys();
  _maybeOpenVoicesOnce();
});
playerArt.addEventListener('click', _openSongOverview);
playerArt.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); _openSongOverview(); }
});

// The large art opens from the player bar's record button or N; a click on it closes it.
const npArtBtn = document.getElementById('btn-np-art');
function _paintNpArtBtn() {
  if (!npArtBtn) return;
  npArtBtn.classList.toggle('on', !npArt.hidden);
  npArtBtn.setAttribute('aria-pressed', String(!npArt.hidden));
}
// While it is up, what it covers in #content is inert (no Tab / Enter behind it).
function _setNpArtCovering(on) {
  for (const el of npArt.parentElement?.children || []) {
    if (el !== npArt && el.id !== 'visualizer-canvas') el.inert = on;
  }
}
function closeNowPlayingArt() {
  if (!npArt || npArt.hidden) return;
  npArt.hidden = true;
  _setNpArtCovering(false);
  _paintNpArtBtn();
}
function toggleNowPlayingArt() {
  if (!npArt) return;
  if (!npArt.hidden) { closeNowPlayingArt(); return; }
  _showNowPlayingArt(Player.currentTrack);
  if (!npArt.hidden) _setNpArtCovering(true);
  _paintNpArtBtn();
}
if (npArt) npArt.addEventListener('click', closeNowPlayingArt);
npArtBtn?.addEventListener('click', toggleNowPlayingArt);

// The player bar's icon row scrolls sideways when it doesn't fit (601–1024 px,
// phone width, and wider when it would reach the transport — player-styles.css): a
// plain wheel scrolls it, a focused button comes fully into view, and
// .more-l / .more-r fade the side with more.
{
  const row = document.querySelector('#player-bar .player-extra-controls');
  if (row) {
    const paint = () => {
      const max = row.scrollWidth - row.clientWidth;
      row.classList.toggle('more-l', max > 1 && row.scrollLeft > 1);
      row.classList.toggle('more-r', max > 1 && row.scrollLeft < max - 1);
    };
    row.addEventListener('wheel', (e) => {
      if (row.scrollWidth <= row.clientWidth || Math.abs(e.deltaX) > Math.abs(e.deltaY)) return;
      e.preventDefault();
      row.scrollLeft += e.deltaY;
    }, { passive: false });
    row.addEventListener('focusin', (e) => {
      if (row.scrollWidth > row.clientWidth) e.target.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
    });
    row.addEventListener('scroll', paint, { passive: true });
    new ResizeObserver(paint).observe(row);
    paint();
    // The transport (◄◄ ▶ ►► ◎) must stay clear of the icon row (>1024 px; at
    // 601–1024 px the row already keeps to its column).  The row may reach past
    // its column into the free space beside the transport; once its keys would
    // come within 4 px of it, .keys-capped holds the row 12 px short (--keys-room)
    // and it scrolls (player-styles.css) — Cast's device pill, or Retro's wider
    // keys at ≈1101 px, used to put it over ◎ or over ►►.  In radio mode the station names beside
    // ◄◄ / ►► give way first: one width for both (▶ stays put), up to 120 px,
    // what is free beside the transport — its column, and a flank or the keys
    // where they share its line — less 12 px; under 40 px, none (app.css).
    // Measured from the column's right edge and the keys' own span (first shown
    // key to last), never from the capped row's box, so capping it never changes
    // the answer; the keys themselves are observed too (Cast's pill comes and goes).
    const ctrls = document.querySelector('#player-bar .player-controls');
    const col = row.parentElement;
    const bar = document.getElementById('player-bar');
    const art = document.querySelector('#player-bar .player-art-info');
    const prevT = document.getElementById('radio-prev-target');
    const wide = window.matchMedia('(min-width: 1025px)');
    const keysWidth = () => {
      const shown = [...row.children].filter((k) => k.getClientRects().length);
      if (!shown.length) return 0;
      return shown[shown.length - 1].getBoundingClientRect().right - shown[0].getBoundingClientRect().left;
    };
    const fitRadio = (keysLeft) => {
      if (!bar.classList.contains('radio-mode')) { bar.style.removeProperty('--radio-target-w'); return; }
      const p = ctrls.getBoundingClientRect(), c = ctrls.parentElement.getBoundingClientRect();
      if (!c.width || !prevT) return;
      const level = (r) => r.width > 0 && r.top < p.bottom && r.bottom > p.top;   // on the transport's line
      let left = c.left, right = c.right;
      const a = art && art.getBoundingClientRect();
      if (a && level(a)) left = Math.max(left, a.right);
      const k = col.getBoundingClientRect();
      if (level(k)) right = Math.min(right, k.left, keysLeft);
      const cx = p.left + p.width / 2;                     // (the names widen it evenly about here)
      const half = Math.min(right - cx, cx - left) - 12;
      const w = Math.floor(half - (p.width - 2 * prevT.getBoundingClientRect().width) / 2);
      bar.style.setProperty('--radio-target-w', `${w >= 40 ? Math.min(120, w) : 0}px`);
    };
    const fit = () => {
      if (!ctrls || !col || !bar || !ctrls.getBoundingClientRect().width) return;
      const colRight = col.getBoundingClientRect().right;
      // (wide: where the keys would reach uncapped; narrower, the row keeps to its column)
      const keysLeft = wide.matches ? colRight - keysWidth() : row.getBoundingClientRect().left;
      fitRadio(keysLeft);
      const p = ctrls.getBoundingClientRect();
      row.style.setProperty('--keys-room', `${Math.max(0, Math.floor(colRight + 4 - p.right - 12))}px`);
      row.classList.toggle('keys-capped', wide.matches && keysLeft < p.right + 4);
    };
    const fitObs = new ResizeObserver(fit);
    for (const el of [col, ctrls, ctrls && ctrls.parentElement, row, bar, ...row.children]) if (el) fitObs.observe(el);
    fit();
  }
}
// Another view chosen (one of #content's views shown / hidden — not a badge): it closes.
const _NP_ART_VIEWS = new Set(['track-list-wrap', 'album-grid', 'stations-view', 'galaxy-view', 'home-view', 'browse-header']);
if (npArt?.parentElement) {
  new MutationObserver((recs) => {
    if (!npArt.hidden && recs.some(r => _NP_ART_VIEWS.has(r.target.id))) closeNowPlayingArt();
  }).observe(npArt.parentElement, { subtree: true, attributes: true, attributeFilter: ['hidden'] });
  // (list views reuse the same table — a pick in the sidebar closes it too)
  document.getElementById('sidebar')?.addEventListener('click', closeNowPlayingArt, true);
}

// ``/api/art/{id}[?…]`` asking for ``size`` (replacing a size it names); any other URL as is.
function _artUrlAtSize(u, size) {
  if (typeof u !== 'string' || !/\/api\/art\//.test(u)) return u;
  return /[?&]size=/.test(u) ? u.replace(/([?&])size=[^&#]*/, `$1size=${size}`)
                             : `${u}${u.includes('?') ? '&' : '?'}size=${size}`;
}

function _showNowPlayingArt(track) {
  if (!track) return;
  // The large size: a stored cover_art URL names the thumbnail (sm) unless asked.
  const src = staticArtUrl(_artUrlAtSize(track.cover_art, 'lg'))
    || (track.id ? `/api/art/${track.id}/lg.jpg?fallback=placeholder` : '');   // (see glowSrc)
  // Reset to placeholder state, fade in real art when it decodes, drop
  // the src on error so the browser's broken-image glyph never paints.
  // (Previously a 404 left the broken-image icon on the dialog
  // permanently until the next track loaded successfully.)
  npArtImg.classList.remove('loaded');
  npArtImg.onload  = () => npArtImg.classList.add('loaded');
  npArtImg.onerror = () => {
    npArtImg.removeAttribute('src');
    npArtImg.classList.remove('loaded');
  };
  if (src) npArtImg.src = src; else npArtImg.removeAttribute('src');
  if (track.station) {                       // the song on air, then the station (not its tags)
    npTitle.textContent = track.song || track.title || '';
    npArtistEl.textContent = track.songArtist || (track.song ? '' : track.artist) || '';
    npAlbum.textContent = track.song ? (track.stationName || '') : '';
  } else {
    npTitle.textContent = track.title || '';
    npArtistEl.textContent = track.album_artist || track.artist || '';
    npAlbum.textContent = track.album || '';
  }
  npArt.hidden = false;
}

// Update info when track changes (if art is visible)
Player.on('trackchange', (track) => {
  if (!npArt.hidden) _showNowPlayingArt(track);
});
// A played retro track's game box cover is looked up (art_intent.js).
watchPlays(Player);

// Retro hi-fi shows the art as a turntable (css/visualizer-styles.css): the
// record turns while it plays and the Now-playing visualizations are on.
function _syncNpArtState() {
  if (Player.currentTrack?.station && !Player.stationMode) closeNowPlayingArt();   // station stopped
  npArt.dataset.state = Player.playing ? 'playing' : 'paused';
  npArt.dataset.motion = _nowPlayingVizOn() ? 'on' : 'off';
}
Player.on('statechange', _syncNpArtState);
window.addEventListener('sb:viz-settings', _syncNpArtState);
_syncNpArtState();

volBar.value = parseFloat(localStorage.getItem('sb_volume') ?? '0.8');

// Restore the user's prior pre-mute volume across sessions — used by
// both the keyboard ``M`` shortcut and the glyph mute toggle below.
// Previously defined later; hoisted so the mute IIFE can read it.
let _prevVolume = parseFloat(localStorage.getItem('sb_prev_volume')) || 0.8;

// ── Volume: one UI for every way it changes ────────────────────────────────
// The slider, the speaker glyph (a mute key: 🔉 / 🔇), M and ↑ / ↓ all go
// through _applyVolume → _setVolumeUi, so the glyph, its tooltip, the slider,
// what a screen reader hears (aria-valuetext) and the bar's .is-muted (Retro
// prints "MUTE" for its VOL legend) always agree.  Unmute restores the volume
// from before the mute (_prevVolume).
const _volGlyph = volBar.previousElementSibling;
// (to the slider's 0.01 step: ↓ from 0.1 in 0.05 steps lands on 1e-17, not 0)
const _volStep = (v) => Math.round(Math.max(0, Math.min(1, Number(v) || 0)) * 100) / 100;
function _setVolumeUi(v) {
  const vol = _volStep(v);
  if (parseFloat(volBar.value) !== vol) volBar.value = vol;
  const muted = vol <= 0;
  if (_volGlyph) {
    // Only swap glyph when it's a speaker icon we recognise — preserves any
    // custom styled icon the CSS may have added.
    // (Modern draws its own speaker beside the glyph: the bar's .is-muted picks its wave or ×)
    if (_volGlyph.textContent === '🔉' || _volGlyph.textContent === '🔇') {
      (_volGlyph.querySelector?.(':scope > .key-gl') || _volGlyph).textContent = muted ? '🔇' : '🔉';
    }
    _volGlyph.title = muted ? `Unmute (${Math.round((_prevVolume > 0 ? _prevVolume : 0.8) * 100)}%)`
                            : `Mute (currently ${Math.round(vol * 100)}%)`;
    _volGlyph.setAttribute('aria-pressed', muted ? 'true' : 'false');
  }
  volBar.setAttribute('aria-valuetext', muted ? 'Muted' : `${Math.round(vol * 100)}%`);
  document.getElementById('player-bar')?.classList.toggle('is-muted', muted);
}
function _applyVolume(v) {
  const vol = _volStep(v);
  _setVolumeUi(vol);
  Player.setVolume(vol);
}
function _toggleMute() {
  const cur = parseFloat(volBar.value);
  if (cur > 0) {
    // Save current pre-mute volume so we restore precisely on unmute.
    _prevVolume = cur;
    try { localStorage.setItem('sb_prev_volume', String(cur)); } catch {}
    _applyVolume(0);
  } else {
    _applyVolume(_prevVolume > 0 ? _prevVolume : 0.8);
  }
}
(() => {
  const glyph = _volGlyph;
  if (!glyph) return;
  // Make it interactive without a CSS dependency.
  glyph.style.cursor = 'pointer';
  glyph.setAttribute('role', 'button');
  glyph.setAttribute('tabindex', '0');
  glyph.setAttribute('aria-label', 'Mute');   // (aria-pressed says whether it is)
  glyph.removeAttribute('aria-hidden');
  glyph.addEventListener('click', _toggleMute);
  glyph.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); _toggleMute(); }
  });
})();
// Keep the glyph and the rest in step as the slider moves (its own 'input'
// listener above sets the player's volume).
volBar.addEventListener('input', () => _setVolumeUi(parseFloat(volBar.value)));
_setVolumeUi(parseFloat(volBar.value));

// ── Sidebar navigation ────────────────────────────────────────────────────────
const views = {
  // Home (library.js showHome → js/home.js): the landing view.  Item 10's
  // #/home will call this one entry.
  home:          () => Library.showHome(),
  all:           () => Library.showAll(),
  folders:       () => { _cancelAncillaryFetches(); return Library.showFolders(); },
  artists:       () => Library.showArtists(),
  album_artists: () => Library.showAlbumArtists(),
  albums:        () => Library.showAlbums(),
  genres:        () => Library.showGenres(),
  years:         () => Library.showYears(),
  scene:         () => Library.showScene(),
  galaxy:        () => Library.showGalaxy(),
};

// Smart playlist views (fetched from /api/smart/* endpoints)
const smartViews = {
  'history':        () => Library.showSmart('history',        'Listening History'),
  'most-played':    () => Library.showSmart('most-played',    'Most Played'),
  'recently-added': () => Library.showSmart('recently-added', 'Recently Added'),
  'top-rated':      () => Library.showSmart('top-rated',      'Top Rated'),
  'unplayed':       () => Library.showSmart('unplayed',       'Unplayed'),
  'duplicates':     () => Library.showDuplicates(),
};

/** Deactivate all sidebar nav items across all sections (``keepTree``: not
 *  the folder tree's — a folder pick has just marked its row).  Every sidebar
 *  pick comes through here — a click, Enter/Space on a Library / Smart entry
 *  or a folder row — and so do the 1–6 / Alt+1–6 / H / D keys, so it also
 *  tells the Stations view to go ('sb:library-pick', heard at once, before the
 *  new view sets up the pane; on its own the view hid only on a click).  A
 *  view opened from elsewhere (a search, a player-bar link) doesn't pass here. */
function _deactivateAllNav(keepTree = false) {
  document.dispatchEvent(new CustomEvent('sb:library-pick'));
  // (aria-current goes with the highlight: a 1–6 key or a folder pick left the
  // entry before it — Home, since it is the landing — marked as the page)
  document.querySelectorAll('#nav-library li, #nav-smart li').forEach(x => { x.classList.remove('active'); x.removeAttribute('aria-current'); });
  if (!keepTree) document.querySelectorAll('.tree-node.active').forEach(n => n.classList.remove('active'));
}

// Keyboard activation for the role="link" sidebar entries — without this,
// Tab + Enter does nothing because the click handler bound here is the only
// activation path (no native <a href>).
function _bindNav(rootSel, viewMap) {
  document.querySelectorAll(`${rootSel} li`).forEach(li => {
    const activate = () => {
      _deactivateAllNav();
      li.classList.add('active');
      // ``aria-current="page"`` is the standard signal screen readers use
      // for the active nav item.  Clear it from every sibling first, then
      // set on the chosen one.
      document.querySelectorAll('#nav-library li, #nav-smart li').forEach(
        el => el.removeAttribute('aria-current'),
      );
      li.setAttribute('aria-current', 'page');
      const view = li.dataset.view;
      const _viewP = viewMap[view] ? viewMap[view]() : null;
      // During a boot view-restore, fall back to All Tracks if the restored
      // view's async render rejects (e.g. its /api fetch fails) — the default
      // boot showAll() was skipped, so without this the pane would be left on the
      // skeleton shimmer.  No-op for normal clicks (fire-and-forget as before).
      if (_restoringBootView && _viewP && typeof _viewP.catch === 'function') {
        _viewP.catch(() => {
          // Fall back to All Tracks THROUGH its nav item (not a bare
          // Library.showAll()) so the sidebar highlight, aria-current, and
          // sb_last_view all move to All Tracks too — otherwise they'd stay
          // pointing at the view whose fetch just failed.
          try { document.querySelector('#nav-library li[data-view="all"]')?.click(); } catch (_) {}
        });
      }
      // Remember the last-active view across reloads so power-users land
      // back where they were (UX/UI #1 #17).  Not for the boot landing's own
      // click: the view kept is the one the user last picked ("Open on: The
      // last view" — and D9's notice, read before it — would otherwise find
      // Home there after a page load that merely landed on it).
      if (!_restoringBootView) try {
        localStorage.setItem('sb_last_view', JSON.stringify({
          section: rootSel === '#nav-library' ? 'library' : 'smart',
          view,
        }));
      } catch {}
    };
    li.addEventListener('click', activate);
    li.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        // Stop the document keydown handler below from also seeing this —
        // otherwise Space here toggles playback and Enter triggers
        // Library.playFocused() in addition to switching the view.
        e.stopPropagation();
        activate();
      }
    });
  });
}

let _restoringBootView = false;   // true only while the boot view-restore click runs
_bindNav('#nav-library', views);
_bindNav('#nav-smart',   smartViews);

// Restore the last-active view (UX/UI #1 #17).  If the user was on a non-'all'
// view at last reload, restore it — and SKIP the boot Library.showAll() below.
// showAll() is async (count probe → windowed render); left to run it would race
// the restored view's own async render and, completing second, overwrite it with
// a track list — the "Scene-groups restore shows tracks" bug.  The nav <li>s are
// already wired (\_bindNav ran above), so we can resolve the target synchronously
// to decide whether to suppress showAll; only the click itself is deferred.
// The landing (open_on.js): Home, unless "Open on: The last view" is chosen
// in this browser (Settings › Appearance) and a known view was saved — then
// that view (All Tracks: the boot showAll() below).  Home is opened the same
// way, through its sidebar entry, so the highlight and sb_last_view follow.
let _bootRestoreView = false;
// The view the page's address names (``#/albums``, ``#/track/<id>`` …: routes.js);
// null for none — a Settings address, the first-run link, nothing.  Desktop only:
// the phone page (/m) reads no route (index.html keeps the hash through its
// redirect for the first-run link; mobile/app.js opens its own first view).
// A page reloaded with Settings open: the view under it, from its entry (sbRoute).
const _bootRoute = (() => {
  try {
    return parseRoute(location.hash)
      || (parseSettingsHash(location.hash) && history.state ? parseRoute(history.state.sbRoute || '') : null);
  } catch (_) { return null; }
})();
// D9: this browser had another landing before Home (a saved view, or an
// account with plays; no "Open on" choice yet) — Home says once where to
// change it.  Home asks with the account's play count once its reply lands.
let _homeNotice = false;
try {
  // (an unreadable saved view counts as none — index.html's boot prefetch
  // reads it the same way: both land on Home)
  let saved = null;
  try { saved = JSON.parse(localStorage.getItem('sb_last_view') || 'null'); } catch (_) { saved = null; }
  if (saved && typeof saved !== 'object') saved = null;
  // (Scene groups became a list of the Scene view)
  if (saved && saved.view === 'scene_groups') saved.view = 'scene';
  const navLi = (v) => (v && v.view ? document.querySelector(v.section === 'smart'
    ? `#nav-smart li[data-view="${v.view}"]`
    : `#nav-library li[data-view="${v.view}"]`) : null);
  _homeNotice = (plays) => homeNoticeDue(saved, undefined, { plays });
  const target = landing(readOpenOn(), saved, { known: (v) => !!navLi(v) });
  if (_bootRoute) {
    // A page opened at a view's address (routes.js) opens that view: it beats
    // "Open on" (D30).  (Library.openRoute marks its sidebar entry.)
    _bootRestoreView = true;   // synchronous → the boot showAll() below is skipped
    Promise.resolve().then(() => {
      _restoringBootView = true;      // (a sidebar entry's click: a failed view falls back to All Tracks)
      let p = null;
      try { p = Library.openRoute(_bootRoute); } catch (_) { p = null; }
      _restoringBootView = false;
      Promise.resolve(p).catch(() => {});
    });
  } else if (target && target.view && target.view !== 'all') {
    const li = navLi(target);
    if (li) {
      _bootRestoreView = true;   // synchronous → the boot showAll() below is skipped
      Promise.resolve().then(() => {
        _restoringBootView = true;    // activate() attaches a showAll fallback on reject
        li.click();                   // activate runs synchronously here
        _restoringBootView = false;
      });
    }
  }
} catch {}
// The page opens on All Tracks (the boot showAll() below): its entry takes the
// highlight index.html gives Home.
if (!_bootRestoreView) {
  document.querySelectorAll('#nav-library li[data-view="home"]').forEach((li) => { li.classList.remove('active'); li.removeAttribute('aria-current'); });
  const allLi = document.querySelector('#nav-library li[data-view="all"]');
  if (allLi) { allLi.classList.add('active'); allLi.setAttribute('aria-current', 'page'); }
}

// ── Home: what the page hands it, and the queue offer it takes ───────────────
// (library.js adds the library's own: the views a card opens, an album's rows.)
Library.setHomeDeps({
  homeNotice: _homeNotice,
  user: () => Auth.user || null,
  isAdmin: () => !!Auth.isAdmin,
  playStation: (station) => loadStations().then((S) => S.play(station)).catch(() => {}),
  openStations: (tab) => _openStationsView(tab || 'scene'),
  // Track Info for the tune just started, on ``tab`` (piano / voices; info
  // stays on Info).  A tab this tune doesn't offer: Info, and a word why.
  openTab: (tab) => { _openNowPlayingTab(!tab || tab === 'info' ? null : tab); },
});
// While Home is the view on screen, the "Resume the queue from …?" offer is
// its resume card, not a toast (player.js setOfferSurface: asked once the
// offer is due; anywhere else the toast, as before).
Player.setOfferSurface?.(() => !!Library.homeTakesOffer?.());

// Reveal the "Scene groups" browse facet only when the library actually carries
// Demozoo scene enrichment — it stays hidden (and out of the way) for a library
// with no demoscene music, and appears once an apply/scan has populated groups.
// Re-run after a scan completes too: the post-scan auto-apply may have landed
// the FIRST scene data, which the boot-time check (already run) couldn't see.
// (The sidebar counts carry the number of scene groups; Library reveals the
// facet from them — the group list itself is read only when the view opens.)
function _refreshSceneGroupsFacet() {
  if (typeof Library.refreshCounts !== 'function') return Promise.resolve(false);   // (older cached library.js)
  return Library.refreshCounts({ reuse: true })
    .then((c) => !!(c && c.scene_groups > 0))   // facet revealed — stop any poll
    .catch(() => false);
}
// Poll the facet after a scan until the (backgrounded) post-scan Demozoo
// auto-apply has landed its scene data, then stop.  The auto-apply settles ~10s
// after the scan and, on a large library / modest CPU (e.g. a 4-core box with
// 200K+ tracks), the first-ever apply can run well past any single fixed timer.
// So instead of two guessed timeouts we walk a backoff ladder (~4 min total),
// bailing the instant the facet reveals — or when the ladder is exhausted (a
// library with no demoscene music, where the facet correctly stays hidden).
function _pollSceneGroupsFacet(delays) {
  _refreshSceneGroupsFacet().then((revealed) => {
    if (revealed || !delays.length) return;
    setTimeout(() => _pollSceneGroupsFacet(delays.slice(1)), delays[0]);
  });
}
// (The boot-time check is Library's first counts request.)

// ── Remote-freshness helpers ──────────────────────────────────────────────────
//
// Toast on new tracks (rate-limited).  Folder-open trigger — when the
// user clicks into a remote folder we fire a freshness check for the
// owning share (debounced so rapid clicks coalesce).  Visibility
// trigger — when the tab returns to focus after >10 min idle, fire
// a freshness check on the last-viewed remote share.

const _MAX_TOASTS_PER_HOUR = 5;
const _TOAST_HISTORY = []; // timestamps

function _shareAliasForRoot(scanRoot) {
  // Show the user-friendly alias if configured; else the bare URL.
  const aliases = (window.__sbConfig && window.__sbConfig.folder_aliases) || {};
  return aliases[scanRoot] || scanRoot;
}

// The ``lib_gen`` of the last scan end frame (``running: false``) handled.
let _scanEndGen = null;

function _emitRemoteNewTracksToast(scanRoot, count, reread = true) {
  const now = Date.now();
  // Prune older-than-1-hour entries
  while (_TOAST_HISTORY.length && _TOAST_HISTORY[0] < now - 3600_000) {
    _TOAST_HISTORY.shift();
  }
  if (_TOAST_HISTORY.length >= _MAX_TOASTS_PER_HOUR) {
    console.info(`remote_new_tracks toast suppressed (rate limit): ${count} in ${scanRoot}`);
    return;
  }
  _TOAST_HISTORY.push(now);
  const alias = _shareAliasForRoot(scanRoot);
  const noun = count === 1 ? 'new track' : 'new tracks';
  Toast.info(`🎵 ${count} ${noun} in ${alias}`);
  // Refresh the counts + tree so the new entries are visible without a page
  // reload.  The counts (and the open view) only when the share check's end
  // frame didn't already re-read them (``reread``); that frame never touches
  // the tree, so new folders on the share show up through this refresh.
  if (reread) { try { Library.refreshBadges?.(); } catch {} }
  try { FolderTree.refresh?.(); } catch {}
}

// Debounce per scan_root so a rapid folder-open burst coalesces to one
// /check_now call.  Map: scan_root → last fire timestamp.
const _CHECK_NOW_DEBOUNCE_MS = 30_000;
const _checkNowLastFired = new Map();

async function _maybeFireFreshnessCheck(scanRoot, source) {
  if (!scanRoot || !/^(ftp|smb|https?|webdavs?):\/\//i.test(scanRoot)) return;
  const now = Date.now();
  const last = _checkNowLastFired.get(scanRoot) || 0;
  if (now - last < _CHECK_NOW_DEBOUNCE_MS) return;
  _checkNowLastFired.set(scanRoot, now);
  try {
    await fetch('/api/admin/freshness/check_now', {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ scan_root: scanRoot }),
    });
  } catch (err) {
    // Network failure is non-fatal — the next user action (or the
    // background tick) will retry.  Logged for diagnostics only.
    console.debug(`freshness check_now(${source}) for ${scanRoot} failed:`, err);
  }
}

function _resolveRemoteShareFromPath(path) {
  // The folder tree shows nested paths (e.g. "ftp://host/share:/Album").
  // We want the SHARE root for the freshness check.  ``parse_remote_path``
  // splits at the ':' separator on the backend; the frontend just keeps
  // everything up to the first ':' (which is part of the scheme).
  if (!path) return null;
  // Strip the colon-separated relative tail.
  // e.g. "ftp://host/share:/foo/bar" → "ftp://host/share"
  const sepIdx = path.indexOf(':/', 'ftp://'.length);
  if (sepIdx > 0) return path.slice(0, sepIdx);
  // For paths without the ':/' tail (the bare share root), return as-is.
  return path;
}

// On-app-focus trigger: when the tab returns to focus after >10 min of
// being hidden, fire a freshness check for the share whose folder the
// user was last viewing (if any).  Catches the "left it open
// overnight" case without burning API calls during active use.
let _lastHiddenAt = 0;
let _lastViewedShare = null;
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'hidden') {
    _lastHiddenAt = Date.now();
  } else if (document.visibilityState === 'visible' && _lastHiddenAt > 0) {
    const idleMs = Date.now() - _lastHiddenAt;
    _lastHiddenAt = 0;
    if (idleMs >= 10 * 60 * 1000 && _lastViewedShare) {
      _maybeFireFreshnessCheck(_lastViewedShare, 'app_focus');
    }
  }
});

// ── Folder tree → show tracks in directory ────────────────────────────────────
//
// onSelect overwrites the previous listener (FolderTree allows one),
// so the share-tracking + folder-open freshness trigger has to live in
// the SAME callback that drives Library.showFolder.
// The sidebar Folders heading's key opens the Folders view (as its Library
// entry does: highlight, aria-current and the remembered view follow).
document.getElementById('btn-folders-open')?.addEventListener('click', (e) => {
  e.stopPropagation();
  document.querySelector('#nav-library li[data-view="folders"]')?.click();
});

// What opening a folder does first, from the tree or the Folders view
// (library.js fires 'sb:folder-open' for each level it opens).
function _onFolderOpen(path) {
  // Free browser connection slots before the (potentially blocking) folder
  // listing fetch: abort the waveform + VUMR fetches and stop the
  // transcode-status poll/watchdog.  User-initiated navigation takes
  // priority over background metadata refreshes.  Never touches the
  // playing audio stream.
  _cancelAncillaryFetches();
  const share = _resolveRemoteShareFromPath(path);
  if (share && /^(ftp|smb|https?|webdavs?):\/\//i.test(share)) {
    // Track the last-viewed remote share so the visibility-change
    // handler above knows what to poll on app re-focus.
    _lastViewedShare = share;
    // On-folder-open freshness trigger — fire-and-forget background
    // check.  The library view loads concurrently; if new tracks
    // arrive, the remote_new_tracks toast lands a few seconds later.
    _maybeFireFreshnessCheck(share, 'folder_open');
  }
}
document.addEventListener('sb:folder-open', (e) => { if (e.detail && e.detail.path) _onFolderOpen(e.detail.path); });

FolderTree.onSelect(async (path) => {
  _onFolderOpen(path);
  _deactivateAllNav(true);
  await Library.showFolder(path);
});

// ── Scan badge (progress shown via WebSocket) ─────────────────────────────────
const scanBadge = document.getElementById('scan-badge');
// Its tooltip while scanning: Settings' progress line, with the rate and the
// time left (scan_eta.js — fed by the scan_progress frames).
const _BADGE_TITLE = 'Open Settings › Music folders';
const _badgeRate = createScanRate();
function _badgeEnd(processed, stopped) {
  _badgeRate.reset();
  scanBadge.title = _BADGE_TITLE;
  return stopped ? 'Scan stopped' : _doneLabel(processed);
}
// Clicking the visible "Scanning…" indicator opens Settings › Music folders so
// the user can see progress detail (UX/UI #1 #7).  Pointer-style + role
// so it announces as a button to assistive tech.
if (scanBadge) {
  scanBadge.style.cursor = 'pointer';
  scanBadge.setAttribute('role', 'button');
  scanBadge.setAttribute('tabindex', '0');
  scanBadge.setAttribute('title', _BADGE_TITLE);
  const _openAdminLibrary = () => {
    loadAdmin().then(Admin => Admin.open({ page: 'music-folders' })).catch(() => {});
  };
  scanBadge.addEventListener('click', _openAdminLibrary);
  scanBadge.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); _openAdminLibrary(); }
  });
}

// ── Sidebar drawer toggle (mobile / tablet) ────────────────────────────────
// The CSS hides #sidebar-toggle at desktop widths (>900px), so attaching the
// handler unconditionally is fine — clicks are only reachable when the drawer
// is active.  Sets a ``.sidebar-open`` class on <body> so both the sidebar
// transform and the scrim opacity toggle off the same flag.
// Compact layout (≤900 px): the player bar wraps into rows and grows (auto
// height), but the queue / playlist panels, the sidebar drawer and its scrim
// and the update prompt stand on ``--player-h`` (152 px — Modern 124 px above
// 900 px, css/app.css — ``auto`` ≤600 px) —
// they lay over the bar's title row.  There it carries the bar's real height;
// above it the stylesheet's value is back (the bar's own height is set from it).
(() => {
  const bar = document.getElementById('player-bar');
  if (!bar || typeof ResizeObserver !== 'function') return;
  const mq = window.matchMedia('(max-width: 900px)');
  const root = document.documentElement;
  const sync = () => {
    if (mq.matches) root.style.setProperty('--player-h', `${Math.round(bar.getBoundingClientRect().height)}px`);
    else root.style.removeProperty('--player-h');
  };
  new ResizeObserver(sync).observe(bar);
  mq.addEventListener?.('change', sync);
  sync();
})();

(() => {
  const toggleBtn = document.getElementById('sidebar-toggle');
  const sidebar   = document.getElementById('sidebar');
  const scrim     = document.getElementById('sidebar-scrim');
  if (!toggleBtn || !sidebar) return;
  // Off-canvas viewport: below this width the sidebar slides off-screen
  // and we need to suppress its tab order while collapsed.  Mirrors the
  // CSS breakpoint at app.css around the @media (max-width:900px) rule.
  const _narrowMQ = window.matchMedia('(max-width: 900px)');
  const _syncInert = () => {
    const collapsed = !sidebar.classList.contains('is-open');
    // ``inert`` strips the subtree from tab order + assistive-tech tree.
    // Only apply when we're in the drawer mode AND the drawer is closed —
    // at desktop widths the sidebar is permanently visible and should
    // remain interactive.
    sidebar.inert = _narrowMQ.matches && collapsed;
  };
  _narrowMQ.addEventListener?.('change', _syncInert);
  const _setOpen = (open) => {
    sidebar.classList.toggle('is-open', open);
    document.body.classList.toggle('sidebar-open', open);
    toggleBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
    _syncInert();
  };
  // Initial state at module load.
  _syncInert();
  toggleBtn.addEventListener('click', () => {
    _setOpen(!sidebar.classList.contains('is-open'));
  });
  if (scrim) scrim.addEventListener('click', () => _setOpen(false));
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && sidebar.classList.contains('is-open')) _setOpen(false);
  });
  // Close the drawer once the user picks something in it — otherwise the view
  // they opened stays hidden behind it.  A pick opens a view: a Library, Smart
  // or Stations entry ([data-view] / [data-sview]), a folder row, a playlist,
  // the Folders heading's "open in the main pane" key, or a link.  Not picks:
  // a folder's ▶ (it only expands), an offline drive's row (it only says so),
  // the Folders ▼ (.btn-section-toggle folds the drawer's own contents), the
  // Playlists + (it asks for a name first), the filter box and the splitters.
  // Heard in the capture phase, since several of these handlers stop the
  // event (the ▶, the open key, the rows' Enter/Space); closed after it, so
  // the pick's own handler runs first.  (An offline root's test is reveal()'s.)
  const _PICK = '[data-view], [data-sview], .tree-node, .sidebar-playlist-item, #btn-folders-open, a[href]';
  const _isPick = (t) => {
    if (!(t instanceof Element) || t.closest('.tree-chevron')) return false;
    const pick = t.closest(_PICK);
    if (!pick || !sidebar.contains(pick)) return false;
    const row = pick.classList.contains('tree-node') ? pick.parentElement : null;
    return !(row && row.classList.contains('tree-unavailable') && !row.classList.contains('tree-catalogue'));
  };
  const _closeAfterPick = (byKey) => setTimeout(() => {
    // The closed drawer goes inert, which drops the focus a keyboard pick
    // left in it: hand it to the content (the skip link's target) instead.
    // (Above 900 px the sidebar never goes inert: focus stays where it is.)
    const refocus = byKey && _narrowMQ.matches && sidebar.contains(document.activeElement);
    _setOpen(false);
    if (refocus) document.getElementById('content')?.focus({ preventScroll: true });
  }, 0);
  sidebar.addEventListener('click', (e) => {
    // (detail 0 on a trusted click: Enter on a <button> or link)
    if (sidebar.classList.contains('is-open') && _isPick(e.target)) _closeAfterPick(e.isTrusted && e.detail === 0);
  }, true);
  sidebar.addEventListener('keydown', (e) => {
    if ((e.key !== 'Enter' && e.key !== ' ') || !sidebar.classList.contains('is-open')) return;
    // (Enter on a <button> or link makes a click of its own, heard above)
    if (e.target instanceof Element && e.target.matches('button, a[href]')) return;
    if (_isPick(e.target)) _closeAfterPick(true);
  }, true);
})();

// ── Settings (the gear) ───────────────────────────────────────────────────────
// The gear opens Settings, or closes it.  Any module opens a page of it with
// ``sb:open-settings`` ({ detail: { page, anchor } } — settings_link.js), so
// only this module imports admin.js.
document.getElementById('btn-admin').addEventListener('click', () => loadAdmin().then(A => A.open()).catch(() => {}));
// (this page has Settings: links into it are drawn — settings_open.js; the
// phone page, which shares player.js / health.js, has none)
window.__sbSettingsHost = true;
document.addEventListener('sb:open-settings', (e) => {
  const d = (e && e.detail) || {};
  loadAdmin().then(A => A.open({ page: d.page || null, anchor: d.anchor || null })).catch(() => {});
});
// A page opened at #settings/<page>[/<anchor>] opens Settings there, once,
// after sign-in (the address is read only now: Settings never opens on
// hashchange / popstate — admin.js keeps it while open and drops it on close).
// (the first-run guide waits for another visit: _maybeShowFirstRunWelcome)
const _bootSettingsLink = parseSettingsHash(location.hash);
if (_bootSettingsLink) {
  loadAdmin().then(A => A.open({ page: _bootSettingsLink.page, anchor: _bootSettingsLink.anchor })).catch(() => {});
}
// Text that names a Settings page ("Settings › Music folders") is a link for
// an account that can open it (settings_open.js; plain words otherwise).
upgradeSettingsPaths(document, !!Auth.isAdmin);

// ── EQ button ─────────────────────────────────────────────────────────────────
document.getElementById('btn-eq').addEventListener('click', () => Equalizer.toggle());

// ── Queue / Playlist buttons — sync open-state so user can see which
// panel is currently visible (UX/UI #1 #5).
const _btnQueue    = document.getElementById('btn-queue');
const _btnPlaylist = document.getElementById('btn-playlist');
const _queuePanel  = document.getElementById('queue-panel');
const _playlistPnl = document.getElementById('playlist-panel');
function _syncPanelButtons() {
  if (_btnQueue && _queuePanel) {
    _btnQueue.classList.toggle('on', !_queuePanel.classList.contains('hidden'));
  }
  if (_btnPlaylist && _playlistPnl) {
    _btnPlaylist.classList.toggle('on', !_playlistPnl.classList.contains('hidden'));
  }
  _syncPanelDock();
}

// [panel-dock:begin] — tests/js/queue_feedback.test.mjs runs this region as is
// The queue / playlists panel docks beside the list (the list narrows, the
// header stays uncovered) when the list keeps at least DOCK_MIN_LIST px —
// windows of about 1,445 px and up (with the 224 px sidebar: 224 + 320 + 900);
// narrower, it floats over the list as before (the columns a narrow list hides
// go by the window's width, so a docked panel at 1,280–1,440 px would cram
// them).  A playlist opened in the docked panel widens it only as far as the
// list keeps its DOCK_MIN_LIST px (dockPanelWidth: 320–480 px — 480 from about
// 1,605 px), so opening one never flips docked → floating (D31).
const DOCK_MIN_LIST = 900;
const DOCK_PANEL_MIN = 320, DOCK_PANEL_OPEN = 480;
function dockFits(winW, listLeft, panelW) {
  return panelW > 0 && winW - listLeft - panelW >= DOCK_MIN_LIST;
}
function dockPanelWidth(winW, listLeft, want = DOCK_PANEL_OPEN) {
  return Math.max(DOCK_PANEL_MIN, Math.min(want, Math.floor(winW - listLeft - DOCK_MIN_LIST)));
}
// [panel-dock:end]
const _contentEl = document.getElementById('content');
let _dockW = -1;
function _syncPanelDock() {
  const open = [_queuePanel, _playlistPnl].find((p) => p && !p.classList.contains('hidden')) || null;
  const root = document.documentElement;
  // (the list's left edge: past the sidebar and its splitter; 0 with the drawer)
  const left = _contentEl ? _contentEl.getBoundingClientRect().left : 0;
  // An open playlist in a panel that docks at its narrow width: as wide as
  // the list leaves room for (dockPanelWidth), so it stays docked.
  if (_playlistPnl) {
    const clamp = open === _playlistPnl && _playlistPnl.classList.contains('plx-open')
      && dockFits(window.innerWidth, left, DOCK_PANEL_MIN);
    const w = clamp ? `${dockPanelWidth(window.innerWidth, left)}px` : '';
    if (_playlistPnl.style.width !== w) _playlistPnl.style.width = w;
  }
  const panelW = open ? open.offsetWidth : 0;
  const dock = !!open && dockFits(window.innerWidth, left, panelW);
  const w = dock ? panelW : 0;
  if (w === _dockW) return;
  _dockW = w;
  document.body.classList.toggle('panel-docked', dock);
  if (dock) root.style.setProperty('--dock-w', `${w}px`);
  else root.style.removeProperty('--dock-w');
}
window.addEventListener('resize', _syncPanelDock, { passive: true });
// (the playlists panel widens with a playlist open; the sidebar is dragged wider)
if (typeof ResizeObserver === 'function') {
  const ro = new ResizeObserver(() => _syncPanelDock());
  for (const el of [_queuePanel, _playlistPnl, document.getElementById('sidebar')]) if (el) ro.observe(el);
}
_btnQueue.addEventListener('click', () => {
  Queue.toggle();
  // Run after the toggle's classList mutation lands.
  setTimeout(_syncPanelButtons, 0);
});
_btnPlaylist.addEventListener('click', () => {
  Playlist.toggle();
  setTimeout(_syncPanelButtons, 0);
});
// Update when the panels themselves change visibility (e.g. close button
// inside the panel) — a MutationObserver on the .hidden class.
new MutationObserver(_syncPanelButtons).observe(
  _queuePanel, { attributes: true, attributeFilter: ['class'] },
);
new MutationObserver(_syncPanelButtons).observe(
  _playlistPnl, { attributes: true, attributeFilter: ['class'] },
);

// ── Add to Playlist from selection bar ───────────────────────────────────────
const selAddPlaylist = document.getElementById('sel-add-playlist');
if (selAddPlaylist) {
  selAddPlaylist.addEventListener('click', () => Playlist.showAddDropdown(selAddPlaylist));
}

// Keep queue panel in sync when queue state changes
Player.on('queuechange', () => Queue.refresh());

// [queue-badge:begin] — tests/js/queue_feedback.test.mjs runs this region as is
// The queue key's count: the entries after the playing one that will play
// (those the queue passes by not counted — the panel's "Up next"), plus, for a
// list the queue reads in pages, its rows not read yet (by its known total;
// unknown: "more").  → { text, label }: text '' = no badge, at most "99+" (the
// badge is one key wide); the label says the exact number.  ``cued``: nothing
// is loaded and the entry at ``at`` is what Play starts (the bar shows it as
// "Up next": after "End of this track", a queue restored after a reload) —
// it counts too.
function queueBadge(entries, at, src, skips = () => false, cued = false) {
  let n = 0;
  const q = entries || [];
  for (let i = cued ? Math.max(0, at) : Math.max(-1, at) + 1; i < q.length; i++) if (q[i] && !skips(q[i])) n++;
  let more = false;
  if (src && src.hasMore) {
    const next = src.mode === 'shuffled' ? src.shufNext : src.ordNext;
    if (typeof src.total === 'number' && Number.isFinite(next)) n += Math.max(0, src.total - next);
    else more = true;
  }
  if (!n && !more) return { text: '', label: 'Queue' };
  const text = n > 99 || (more && n >= 99) ? '99+' : more ? (n ? `${n}+` : '+') : String(n);
  const num = n.toLocaleString('en-US');
  const label = more ? (n ? `Queue: more than ${num} tracks up next` : 'Queue: more tracks to come')
    : `Queue: ${num} track${n === 1 ? '' : 's'} up next`;
  return { text, label };
}
// [queue-badge:end]
let _badgeRaf = 0;
function _paintQueueBadge() {
  _badgeRaf = 0;
  if (!_btnQueue) return;
  const b = queueBadge(Player.queue, Player.queueIdx, Player.queueSource, (t) => !!Player.skipReason?.(t),
    !!Player.cuedTrack);
  if (b.text) _btnQueue.dataset.count = b.text; else delete _btnQueue.dataset.count;
  if (_btnQueue.getAttribute('aria-label') !== b.label) _btnQueue.setAttribute('aria-label', b.label);
}
// (once a frame: a list played through emits a queuechange per page / track)
const _queueBadgeSoon = () => { if (!_badgeRaf) _badgeRaf = requestAnimationFrame(_paintQueueBadge); };
Player.on('queuechange', _queueBadgeSoon);
Player.on('trackchange', _queueBadgeSoon);
Player.on('cue', _queueBadgeSoon);
Player.on('statechange', _queueBadgeSoon);   // (a stop that lets go of the source: the cued entry counts)
_queueBadgeSoon();

// ── Track Info button (player bar) ────────────────────────────────────────────
document.getElementById('btn-track-info').addEventListener('click', _openNowPlayingInfo);

// ── Track Info via right-click on library rows ────────────────────────────────
Library.onInfo((tracks, idx) => loadTrackInfo().then(TI => TI.open(tracks, idx)).catch(() => {}));

// ── The logo opens Home (as its sidebar entry; index.html makes it a key) ────
(() => {
  const logo = document.querySelector('#header .logo');
  // (the focus moves to the pane only for a key press — §3.5; a mouse click
  // leaves it where it was, as on the sidebar entries)
  const goHome = (byKey) => {
    document.querySelector('#nav-library li[data-view="home"]')?.click();
    if (byKey) document.getElementById('content')?.focus({ preventScroll: true });
  };
  if (!logo) return;
  logo.addEventListener('click', (e) => goHome(e.detail === 0));
  logo.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    e.preventDefault();
    e.stopPropagation();          // (Space is not play / pause here)
    if (!e.repeat) goHome(true);
  });
})();

// ── Stations (internet radio) — lazy module on first sidebar click ───────────
// (each list has an address, ``#/stations/<list>``: Back / Forward and a reload open it)
function _openStationsView(sview) {
  Library.noteRoute('stations', { sview });
  return loadStations().then((S) => S.show(sview)).catch(() => {});
}
Library.setRouteDeps({ openStations: _openStationsView });
document.querySelectorAll('#nav-stations li').forEach(li => {
  const go = () => _openStationsView(li.dataset.sview);
  li.addEventListener('click', go);
  li.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); go(); }
  });
});

// ── Admin → main page sync ────────────────────────────────────────────────────
// Fired by admin.js after adding/removing/scanning folders so the tree and alias state stay in sync
// An admin action changed tags on the server (a retro-album toggle, "Read
// game names", a Modland or Demozoo apply / reset): refresh the view that
// shows them without moving the listener — the open folder in place, All
// Tracks, or a group list (Albums, Album Artists, Genres, …), a drill under
// one or a search, re-read in place with its scroll position and filter
// (Library.reloadCurrentView).  Smart views, the Galaxy and the stations view
// are left as they are.  (A scan completing keeps its own, quieter rule:
// folder / All Tracks only.)
document.addEventListener('soniqboom:library-changed', () => {
  try {
    if (Library.isInFolderView && Library.isInFolderView()) Library.refreshCurrentFolderInPlace();
    else if (Library.isInAllTracksView && Library.isInAllTracksView()) {
      if (typeof Library.refreshAllTracksInPlace === 'function') Library.refreshAllTracksInPlace();
      else Library.showAll();
    }
    else if (Library.reloadCurrentView) Library.reloadCurrentView();
  } catch (_) {}
});

// The server re-read one track (a catalogue tune's first play — its genre,
// length, tunes …): the player, the open list, the bar and the meter take the
// fields that changed, as if the track had been scanned (parity with local
// files).  The meter is rebuilt only when what picks it changed — a rebuild
// mid-play dropped a live per-voice meter for the spectrum.
const _refreshAsks = new Map();    // track id → its latest re-read
async function _refreshTrack(id) {
  // (Two notices close together — read, then rendered: only the later answer
  // counts, or an overtaken one put the placeholder length back.)
  const ask = {};
  _refreshAsks.set(id, ask);
  let row = null;
  try {
    const r = await fetch('/api/tracks/meta/batch', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ids: [id] }), credentials: 'same-origin',
    });
    if (r.ok) row = (await r.json()).find((t) => t && t.id === id) || null;
  } catch (_) { row = null; }
  if (_refreshAsks.get(id) !== ask) return;
  _refreshAsks.delete(id);
  if (!row) return;
  const fields = { ...row };
  delete fields.id;
  const changed = Player.patchTrackFields?.(id, fields);
  if (changed && !Object.keys(changed).length) return;     // nothing new for this page
  try { Library.patchTrack(id, changed || fields); } catch (_) {}
  const cur = Player.currentTrack;
  if (changed && cur && cur.id === id) {
    if ('title' in changed || 'subsongs' in changed) {
      playerTitle.textContent = _barTitle(cur);
      document.title = `${cur.title || 'SoniqBoom'} — SoniqBoom`;
    }
    _ric(() => { _buildMetaTags(cur); _buildPathCrumb(cur); });
    const vu = document.getElementById('vu-meters');
    const perVoice = !!vu && vu.dataset.source === 'vumr';
    // (a 2SID / 3SID tune's chips stored once its file is local: a meter of
    // its 6 / 9 voices, not the browser's 3-voice one)
    // (found damaged while it plays — the server checks a FLAC whose stored
    // waveform it served: the warning, and the waveform with its gaps)
    if (changed.defect === 'damaged') {
      _damagedNotice(id, changed.defect_detail || cur.defect_detail);
      _fetchWaveform(id);
    }
    if ('channels' in changed && multiSidTrack(cur)) _sidChipsLearned(cur);
    else if (!perVoice && ('format' in changed || 'genre' in changed)) _handleVU(cur);
  }
  document.dispatchEvent(new CustomEvent('soniqboom:track-refreshed',
    { detail: { id, fields: changed || fields } }));
  if (changed && typeof changed.path === 'string' && changed.path.includes('::')) {
    _queuePackageMembers(id);
  }
}

// A queued package of an online collection (Aminet, scene.org) opened — it
// played, was prepared as the next track or its Track Info was opened — and
// became its first tune: the package's other tunes follow it in the queue.
async function _queuePackageMembers(id) {
  try {
    if (!(Player.queue || []).some(t => t && t.id === id)) return;
    const r = await fetch(`/api/tracks/${encodeURIComponent(id)}/package-members`,
                          { credentials: 'same-origin' });
    if (!r.ok) return;
    const ids = ((await r.json()) || {}).ids || [];
    if (!ids.length) return;
    const m = await fetch('/api/tracks/meta/batch', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ids }), credentials: 'same-origin',
    });
    if (!m.ok) return;
    const byId = new Map(((await m.json()) || []).filter(Boolean).map(t => [t.id, t]));
    Player.insertAfterTrack?.(id, ids.map(i => byId.get(i)).filter(Boolean));
  } catch (_) {}
}

// A Track Info save (tags / info / year) changed one track: its row in the open
// track list takes the new values in place — no re-read, so the listener keeps
// their scroll position, sort and selection — and a group list it may regroup
// (Albums, Artists, …) is re-read in place (Library.patchTrack).
document.addEventListener('soniqboom:track-edited', (e) => {
  const d = (e && e.detail) || {};
  try { Library.patchTrack(d.id, d.fields); } catch (_) {}
});

document.addEventListener('soniqboom:dirs-changed', async () => {
  try {
    const cfg = await fetch('/api/ui-config').then(r => r.json());
    window.__sbConfig = { ...window.__sbConfig, ...cfg };
    Library.setAliasMap(cfg.folder_aliases || {});
    Library.setExposeLocalFiles(cfg.expose_local_files !== false);
  } catch (_) {}
  FolderTree.refresh();
});

// ── Sidebar resize drag handle ────────────────────────────────────────────────
const sidebar       = document.getElementById('sidebar');
const resizeHandle  = document.getElementById('sidebar-resize');

let _resizing = false;
let _startX   = 0;
let _startW   = 0;

resizeHandle.addEventListener('mousedown', (e) => {
  _resizing = true;
  _startX   = e.clientX;
  _startW   = sidebar.offsetWidth;
  resizeHandle.classList.add('dragging');
  document.body.style.cursor = 'col-resize';
  document.body.style.userSelect = 'none';
  e.preventDefault();
});

document.addEventListener('mousemove', (e) => {
  if (!_resizing) return;
  const delta = e.clientX - _startX;
  const newW  = Math.max(140, Math.min(480, _startW + delta));
  sidebar.style.width = `${newW}px`;
});

document.addEventListener('mouseup', () => {
  if (!_resizing) return;
  _resizing = false;
  resizeHandle.classList.remove('dragging');
  document.body.style.cursor = '';
  document.body.style.userSelect = '';
  localStorage.setItem('sb_sidebar_w', sidebar.offsetWidth);
});

// Restore saved sidebar width
const savedW = localStorage.getItem('sb_sidebar_w');
if (savedW) sidebar.style.width = `${savedW}px`;

// ── Sidebar horizontal splitters (resizable sections) ────────────────────────

/**
 * Wire up a horizontal splitter that resizes the sections above and below it.
 *
 * @param {string}  splitterId  – ID of the splitter div
 * @param {string}  aboveId     – ID of the section above the splitter
 * @param {string}  belowId     – ID of the section below the splitter
 * @param {string}  storageKey  – localStorage key for persisting the above-section height
 * @param {number}  minAbove    – minimum height (px) for the section above; a larger CSS
 *                                min-height on the section wins (read when a drag starts)
 * @param {number}  minBelow    – minimum height (px) for the section below; same rule
 * @param {boolean} pinBelow    – when false, only the above section gets an explicit height;
 *                                the below section stays flex:1 and fills remaining space.
 *                                Use false for the bottom-most splitter so the last panel
 *                                always fills the sidebar without leaving a dead gap.
 */
function _initHSplitter(splitterId, aboveId, belowId, storageKey,
                        minAbove = 40, minBelow = 40, pinBelow = true) {
  const splitter = document.getElementById(splitterId);
  const above    = document.getElementById(aboveId);
  const below    = document.getElementById(belowId);
  if (!splitter || !above || !below) return;

  let dragging = false, startY = 0, startAboveH = 0, startBelowH = 0;
  let loAbove = minAbove, loBelow = minBelow;
  // Folders/Playlists keep a CSS min-height above 40 px (header + a sliver of
  // rows); clamping the drag to less would let CSS hold the section at its
  // floor while the other one still grows, squeezing a third section instead.
  const cssMin = (el, floor) => Math.max(floor, parseFloat(getComputedStyle(el).minHeight) || 0);

  splitter.addEventListener('mousedown', (e) => {
    dragging    = true;
    startY      = e.clientY;
    startAboveH = above.offsetHeight;
    startBelowH = below.offsetHeight;
    loAbove     = cssMin(above, minAbove);
    loBelow     = cssMin(below, minBelow);
    splitter.classList.add('dragging');
    document.body.style.cursor     = 'row-resize';
    document.body.style.userSelect = 'none';
    e.preventDefault();
  });

  document.addEventListener('mousemove', (e) => {
    if (!dragging) return;
    const delta  = e.clientY - startY;
    const totalH = startAboveH + startBelowH;
    let newAbove = Math.max(loAbove, Math.min(totalH - loBelow, startAboveH + delta));

    above.style.height = `${newAbove}px`;
    above.style.flex   = 'none';

    if (pinBelow) {
      below.style.height = `${totalH - newAbove}px`;
      below.style.flex   = 'none';
    }
    // else: below keeps flex:1 and fills remaining space automatically
  });

  document.addEventListener('mouseup', () => {
    if (!dragging) return;
    dragging = false;
    splitter.classList.remove('dragging');
    document.body.style.cursor     = '';
    document.body.style.userSelect = '';
    localStorage.setItem(storageKey, above.offsetHeight);
    if (pinBelow) localStorage.setItem(storageKey + '_b', below.offsetHeight);
  });

  // Restore persisted heights.  Heights are clamped to the current sidebar
  // height — stale localStorage values from an earlier session (bigger
  // window, more monitors, etc.) used to leave sections taller than the
  // sidebar itself, which clipped the folder-tree scroll container and made
  // it look like scrolling was broken.
  const sidebarH = splitter.parentElement?.clientHeight || window.innerHeight;
  const maxSection = Math.max(minAbove + minBelow, Math.floor(sidebarH * 0.6));
  const clamp = (v) => Math.max(minAbove, Math.min(maxSection, parseInt(v, 10) || 0));

  const savedAbove = localStorage.getItem(storageKey);
  if (savedAbove) {
    above.style.height = `${clamp(savedAbove)}px`;
    above.style.flex   = 'none';
  }
  if (pinBelow) {
    const savedBelow = localStorage.getItem(storageKey + '_b');
    if (savedBelow) {
      below.style.height = `${clamp(savedBelow)}px`;
      below.style.flex   = 'none';
    }
  }
}

_initHSplitter('splitter-library-folders', 'section-library', 'section-folders',
               'sb_split_lib',   40, 40, true);
_initHSplitter('splitter-folders-smart',   'section-folders', 'section-smart',
               'sb_split_fold',  40, 40, true);
// pinBelow=false: Playlists is the last section and must always fill remaining space
_initHSplitter('sidebar-splitter',         'section-smart',   'section-playlists',
               'sb_split_smart', 40, 40, false);

// Post-restore sanity check: if the three persisted splitter heights still
// sum to more than the sidebar can display, the last (flex:1) section —
// Playlists — is pushed off the bottom and users see an empty strip instead
// of the playlist list.  This happens when localStorage carries over heights
// from a session with a taller sidebar (external monitor, resized window).
// Detect and reset once; the user gets the default flex layout back.
// Tested against the sidebar's bottom edge, not Playlists' own height: its
// CSS min-height keeps that up while it is pushed out of view (and a
// Playlists sitting at its floor in a short window is not a stale layout).
// (Run again after a section is unfolded: restored heights that fitted beside
// the folded section can push Playlists out once it is back.)
function _resetStaleSplits() {
  const plSec = document.getElementById('section-playlists');
  if (!plSec) return;
  const plBottom = plSec.getBoundingClientRect().bottom;
  if (plBottom > plSec.parentElement.getBoundingClientRect().bottom + 0.5) {
    ['sb_split_lib', 'sb_split_lib_b',
     'sb_split_fold', 'sb_split_fold_b',
     'sb_split_smart', 'sb_split_smart_b',
    ].forEach(k => localStorage.removeItem(k));
    // Wipe the inline styles the restore block applied so the default flex
    // rules from CSS take effect again.
    ['section-library', 'section-folders', 'section-smart'].forEach(id => {
      const el = document.getElementById(id);
      if (el) { el.style.height = ''; el.style.flex = ''; }
    });
  }
}
requestAnimationFrame(_resetStaleSplits);

// ── Sidebar folds ─────────────────────────────────────────────────────────────
// A section's title (Library, Stations, Smart) folds the section to its
// heading and unfolds it again — click, Enter or Space; the
// choice is kept per browser (``sb_fold_<section>``: "1" = folded; nothing
// stored = unfolded, the default layout).  The folded ones are listed in
// <html data-sb-fold>, which index.html sets from storage before first paint,
// so the stale-height check above already sees them; the CSS (app.css "Sidebar
// folds") does the folding.  (Folders and Playlists share what is left of the
// sidebar — folding them would only leave it empty — and Folders has its own
// ▼.)  A title is not a pick: it never closes the ≤ 900 px drawer.
// [sidebar-folds:begin] — tests/js/sidebar_folds.test.mjs runs this region as is
const FOLD_SECTIONS = ['library', 'stations', 'smart'];
function foldedSections(root) {
  return (root.getAttribute('data-sb-fold') || '').split(/\s+/).filter((n) => FOLD_SECTIONS.includes(n));
}
// Fold (or unfold) section ``name``: <html data-sb-fold> and ``store`` follow.
function setSectionFolded(root, store, name, folded) {
  if (!FOLD_SECTIONS.includes(name)) return foldedSections(root);
  const now = new Set(foldedSections(root));
  if (folded) now.add(name); else now.delete(name);
  const list = FOLD_SECTIONS.filter((n) => now.has(n));
  if (list.length) root.setAttribute('data-sb-fold', list.join(' '));
  else root.removeAttribute('data-sb-fold');
  try {
    if (folded) store.setItem(`sb_fold_${name}`, '1');
    else store.removeItem(`sb_fold_${name}`);
  } catch (_) { /* private mode: this page only */ }
  return list;
}
// [sidebar-folds:end]
(() => {
  const root = document.documentElement;
  const titles = [...document.querySelectorAll('#sidebar .sec-fold[data-fold]')];
  const paint = () => {
    const folded = foldedSections(root);
    for (const t of titles) t.setAttribute('aria-expanded', folded.includes(t.dataset.fold) ? 'false' : 'true');
  };
  const fold = (name, folded) => {
    setSectionFolded(root, localStorage, name, folded);
    paint();
    if (!folded) requestAnimationFrame(_resetStaleSplits);
  };
  const isFolded = (name) => foldedSections(root).includes(name);
  for (const t of titles) {
    const name = t.dataset.fold;
    (t.closest('h3') || t).addEventListener('click', () => fold(name, !isFolded(name)));
    t.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter' && e.key !== ' ' && e.key !== 'Spacebar') return;
      if (e.repeat) { e.preventDefault(); return; }
      e.preventDefault();
      fold(name, !isFolded(name));
    });
  }
  paint();
})();
// A section that scrolls inside fades at an edge with more beyond it
// (js/sidebar_fade.js; the fade: css/app.css, Modern).
initSidebarFades(document);

// ── Scan-badge stuck-at-99% watchdog ─────────────────────────────────────────
//
// Defensive safety-net for the scan_progress WebSocket: if the server
// emits a final ``running:true, processed >= total`` payload and then
// crashes / disconnects before the closing ``running:false`` message,
// the badge would stick on screen forever showing "Scanning N% (M/M)".
// The watchdog polls the HTTP /api/admin/scan/status endpoint every 3s
// once we've seen processed >= total; the moment the backend says the
// scan is not running we flip the badge to "Done" ourselves.  Cleared
// by any subsequent non-running scan_progress event.
// Decide how to refresh the main panel after a scan finishes, WITHOUT stealing
// the user's place.  A folder viewer whose folder was touched refreshes in
// place; the canonical All-Tracks list refreshes via showAll(); every OTHER view
// — a group list (Genres / Scene groups / …), a search result, a format filter —
// is left exactly as-is.  A re-index must never yank the user out of where they
// navigated.  Shared by the WS scan-complete handler, the WS embedding handler,
// AND the HTTP stuck-badge watchdog so the three can't drift (the watchdog is
// the fallback for a dropped final WS frame — the very case that most needs this
// guard).  `allowAllTracksRefresh` is false for silent background freshness
// scans, which must not reset the All-Tracks scroll position.
// ``allowAllTracksRefresh``: true, false, or 'in-place' (a silent scan's end:
// All Tracks only with its in-place refresh, never a reload to the top).
function _refreshMainAfterScan(finished, allowAllTracksRefresh = true) {
  if (Library.isInFolderView && Library.isInFolderView()) {
    if (Library.currentFolderAffectedBy && Library.currentFolderAffectedBy(finished)) {
      Library.refreshCurrentFolderInPlace();
    }
  } else if (allowAllTracksRefresh && Library.isInAllTracksView && Library.isInAllTracksView()) {
    // Same scroll offset, no loading rows.  (A first load after an update can
    // pair this app.js with a cached older library.js for one page view.)
    if (typeof Library.refreshAllTracksInPlace === 'function') Library.refreshAllTracksInPlace();
    else if (allowAllTracksRefresh !== 'in-place') Library.showAll();
  } else if (allowAllTracksRefresh && Library.isInSearchView && Library.isInSearchView()) {
    // Search results: read again in place — the place kept by track.
    Library.refreshSearchInPlace();
  }
}

// The scan badge's closing text: the track count when the scan reported one
// (a page that outlived a server restart mid-scan has none — plain "Done").
function _doneLabel(n) {
  const k = Number(n);
  return k > 0 ? `Done \u2014 ${k} tracks` : 'Done';
}

// A first load answered at another library generation than the one this page
// synced to (lib_sync.js watchBootLoads): re-read counts, the open view (in
// place) and the folder tree, as a library change does.
function _rereadLibrary() {
  try {
    Library.refreshBadges();
    document.dispatchEvent(new CustomEvent('soniqboom:library-changed'));
    FolderTree.refresh();
  } catch (_) { /* modules not ready */ }
}

// The WebSocket's connect snapshot with no scan running (embedding, or idle).
// Badge + tree spinner follow the server's state; the lists, counts and main
// view are re-read only for a ``lib_gen`` this page has not synced to — never
// on the first connect (the page is loading its data now) and never when
// nothing changed (a reconnect after sleep / a network blip keeps the All
// Tracks scroll position and costs no requests).
function _onScanSnapshot(msg) {
  // A scan this page showed as running ended (or reached embedding) while it
  // was disconnected: re-read even when no token was synced before (a page
  // whose first snapshot was a running scan) — see snapshotPlan.
  const wasScanning = !scanBadge.hidden && /^(Scanning|Computing|Stopping)/.test(scanBadge.textContent || '');
  const plan = snapshotPlan(LibSync.snapshot(msg.lib_gen), { wasScanning, embedding: !!msg.embedding });
  _disarmStuckBadgeWatchdog();
  if (msg.embedding) {
    scanBadge.hidden = false;
    scanBadge.textContent = 'Computing embeddings…';
    FolderTree.setScanActive(true);
    if (plan.reread) _rereadLibrary();
    return;
  }
  if (plan.showDone) {
    scanBadge.textContent = _badgeEnd(msg.processed, msg.stopped);
    setTimeout(() => { scanBadge.hidden = true; }, 4000);
    FolderTree.setScanActive(false);
  }
  if (!plan.reread) return;
  if (plan.pollFacet) _pollSceneGroupsFacet([8000, 12000, 20000, 40000, 60000, 90000]);
  // The generation just recorded is the server's: everything on screen is
  // re-read (in place) — the counts, the open view whatever it is, the tree.
  _rereadLibrary();
}

let _stuckBadgeTimer = null;
function _armStuckBadgeWatchdog() {
  if (_stuckBadgeTimer) return;
  _stuckBadgeTimer = setInterval(async () => {
    try {
      const res = await fetch('/api/admin/scan/status', { credentials: 'same-origin' });
      if (!res.ok) return;  // auth not ready or transient — try again next tick
      const st = await res.json();
      if (!st.running && !st.embedding) {
        scanBadge.textContent = _badgeEnd(st.processed != null ? st.processed : st.total,
                                          st.stopped);
        setTimeout(() => { scanBadge.hidden = true; }, 4000);
        _disarmStuckBadgeWatchdog();
        try {
          Library.refreshBadges();
          FolderTree.setScanActive(false);
          // Same in-place rule as the WS completion handler: don't reset a
          // folder viewer to root (the HTTP status carries last_dirs too).
          const finished = Array.isArray(st.last_dirs) ? st.last_dirs : [];
          // Same "don't steal the user's place" rule as the WS handler — and
          // crucially the watchdog (a dropped-final-frame fallback) must honor it
          // too, or a group/search view is still yanked to All Tracks here.
          _refreshMainAfterScan(finished);
          FolderTree.refresh();
        } catch (_) { /* defensive — module may not be ready */ }
      }
    } catch (_) {
      // network blip — keep polling
    }
  }, 3000);
}
function _disarmStuckBadgeWatchdog() {
  if (_stuckBadgeTimer) {
    clearInterval(_stuckBadgeTimer);
    _stuckBadgeTimer = null;
  }
}

// ── WebSocket — scan progress ─────────────────────────────────────────────────
// Cache-bust every in-DOM <img> for one track so it refetches the now-cached
// cover (defeats a cached placeholder/no-art 204 by giving the URL a fresh _t).
// A list row told "no cover" (cover_status.js) holds its URL in ``data-src``
// and no ``src``: it asks now — ``id`` given, only that track's rows.
function _askSkippedArt(trackId, token) {
  try {
    const sel = trackId
      ? `img.row-cover-img[data-tid="${(window.CSS && CSS.escape) ? CSS.escape(trackId) : trackId}"]`
      : 'img.row-cover-img[data-src]';
    document.querySelectorAll(sel).forEach((img) => {
      if (img.getAttribute('src') || !img.dataset.src) return;
      let u;
      try { u = new URL(img.dataset.src, location.href); } catch (_) { return; }
      u.searchParams.set('_t', token || Date.now());
      img.src = u.pathname + u.search;
    });
  } catch (_) { /* ignore */ }
}

function _bustArtImg(trackId) {
  forgetCover(trackId);
  _askSkippedArt(trackId);
  try {
    const want = `/api/art/${trackId}`;
    document.querySelectorAll('img[src*="/api/art/"]').forEach((img) => {
      let u;
      try { u = new URL(img.src, location.href); } catch (_) { return; }
      if (u.pathname !== want && !u.pathname.startsWith(`${want}/`)) return;   // /api/art/{id}[/sm.jpg]
      u.searchParams.set('_t', Date.now());
      img.src = u.pathname + u.search;
    });
  } catch (_) { /* ignore */ }
}

// Bust EVERY on-screen cover (loaded or not) — used when a library-wide art
// setting changes (e.g. Use Folder Art), so covers re-resolve under the new
// rule immediately: folder art appears when it's turned on, and already-shown
// folder art disappears when it's turned off.
function _bustAllArt() {
  forgetAllCovers();
  _askSkippedArt(null, window.__sbArtEpoch || Date.now());
  try {
    // Reuse the library-wide epoch so an on-screen bust and a later recycle-time
    // re-fill (library.js _fillTrackRow) share ONE cache key — no double-fetch.
    const t = window.__sbArtEpoch || Date.now();
    document.querySelectorAll('img[src*="/api/art/"]').forEach((img) => {
      let u;
      try { u = new URL(img.src, location.href); } catch (_) { return; }
      u.searchParams.set('_t', t);
      img.classList.remove('loaded');
      img.src = u.pathname + u.search;
    });
  } catch (_) { /* ignore */ }
}

// On WS re-connect we may have missed art_ready events while the socket was
// down (e.g. a 403 after a server restart) — re-fetch covers still showing the
// placeholder so the list recovers without a manual reload.  Only touches
// images that aren't already showing real art (no ``.loaded``), to avoid
// re-fetching/flickering covers that are fine.
function _rebustMissingArt() {
  forgetAllCovers();                 // (an art_ready may have been missed)
  _askSkippedArt(null);
  try {
    document.querySelectorAll('img[src*="/api/art/"]').forEach((img) => {
      if (img.classList.contains('loaded')) return;
      let u;
      try { u = new URL(img.src, location.href); } catch (_) { return; }
      u.searchParams.set('_t', Date.now());
      img.src = u.pathname + u.search;
    });
    // (the player bar keeps no <img> once it shows the placeholder)
    if (_barArtTrack && playerArt.querySelector('.art-placeholder')) _paintBarArt(_barArtTrack, true);
  } catch (_) { /* ignore */ }
}

// ``plays_changed`` (connectWS's library socket): one re-read per burst of them.
let _playsChangedTimer = null;

function connectWS() {
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  const ws = new WebSocket(`${proto}://${location.host}/api/library/ws`);

  ws.onmessage = (e) => {
    const msg = JSON.parse(e.data);
    if (msg.event === 'art_ready' && msg.track_id) {
      // The server cached a track's cover after the page first requested it
      // (on play, on-demand extract, or background backfill).  Refresh any
      // in-DOM <img> for that track now, AND remember the id so a virtual-
      // scroll row that recycles back into view later (library.js
      // _fillTrackRow) also busts its cached placeholder URL instead of
      // reusing it forever.
      const pending = (window.__sbArtPending ||= new Set());
      pending.add(msg.track_id);
      if (pending.size > 8000) pending.clear();   // bound it
      _bustArtImg(msg.track_id);
      document.dispatchEvent(new CustomEvent('sb:art-ready', { detail: { id: msg.track_id } }));   // (Home's cards)
      // The player bar dropped its <img> for the placeholder: paint it again.
      if (_barArtTrack && _barArtTrack.id === msg.track_id && playerArt.querySelector('.art-placeholder')) {
        _paintBarArt(_barArtTrack, true);
      }
      return;
    }
    if (msg.event === 'art_refresh') {
      // A library-wide art setting changed (Use Folder Art) and the server
      // purged the art cache.  Bump a library-wide epoch so BOTH on-screen
      // covers (via _bustAllArt) AND off-screen virtual-scroll rows that recycle
      // back later (library.js _fillTrackRow appends this epoch) re-request under
      // the new rule — otherwise recycled rows would reuse the immutable-cached
      // (24h) old cover via the bare URL.
      window.__sbArtEpoch = Date.now();
      _bustAllArt();
      document.dispatchEvent(new CustomEvent('sb:art-refresh'));   // (Home's cards)
      return;
    }
    if (msg.event === 'scan_progress') {
      // (Home's scan line, and its re-read when a scan ends)
      document.dispatchEvent(new CustomEvent('sb:scan-progress', { detail: msg }));
      // The state on (re)connect is not an event: a ``running:false`` snapshot
      // is not "a scan just finished".  Data is re-read only when the library
      // changed since this page last synced (lib_sync.js); a scan still running
      // falls through to the progress branch below.
      if (msg.snapshot && !msg.running) { _onScanSnapshot(msg); return; }
      // A scan that ended without changing the library (its ``lib_gen`` is the
      // one this page already synced to): nothing on the page is read again.
      let unchanged = false;
      if (!msg.running && !msg.snapshot) {
        // (the share check's ``remote_new_tracks`` that follows this frame at
        // the same generation doesn't re-read the counts again — see there)
        _scanEndGen = msg.lib_gen;
        // A silent scan's end (folder watcher, freshness poll, drill-down
        // refresh) re-reads only the counts and the open folder / All Tracks
        // in place — not a sync point: the next connect snapshot compares
        // with the last full sync.  Changed nothing (a page was shown it
        // running): only the folder tree's spinner goes.
        const moved = msg.silent ? msg.lib_gen !== LibSync.gen : LibSync.note(msg.lib_gen);
        if (msg.silent && !msg.embedding && !moved) { FolderTree.setScanActive(false); return; }
        unchanged = !moved && !msg.embedding;
      }
      if (msg.running) {
        // Phase 1: metadata scan in progress.  Server can emit a
        // ``pct:0, total:0`` payload while it walks the FS to *count*
        // files — at that point "0% (0/0)" reads as broken to users.
        // Show a friendlier "counting" label until totals are known.
        // Silent freshness scans (drill-down refresh) never show the badge or
        // the tree spinner — they update the open folder in place on
        // completion, so navigation stays quiet until new files appear.
        if (!msg.silent) {
          scanBadge.hidden = false;
          const now = Date.now();
          feedScan(_badgeRate, msg, now);
          if (msg.stopping) {
            scanBadge.textContent = 'Stopping…';
          } else if (!msg.total) {
            scanBadge.textContent = 'Scanning… (counting files)';
          } else {
            scanBadge.textContent = `Scanning ${msg.pct}% (${msg.processed}/${msg.total})`;
          }
          scanBadge.title = msg.total ? scanLine(msg, _badgeRate, now) : _BADGE_TITLE;
          FolderTree.setScanActive(true);
          // Safety net for the badge-stuck-at-99% bug: post-scan work (dedup,
          // aggregation cache, sort-index rebuild) can keep running:true for
          // 5–20 s.  Poll the HTTP status so we flip to "Done" even if the
          // final WS frame is missed.  Cleared by any non-running event.
          if (msg.total && msg.processed >= msg.total) {
            _armStuckBadgeWatchdog();
          } else {
            _disarmStuckBadgeWatchdog();
          }
        }
      } else if (msg.embedding) {
        // Phase 1 done, phase 2 embedding in background.  Distinct label
        // so users know the library is already usable.
        scanBadge.hidden = false;
        scanBadge.textContent = 'Computing embeddings…';
        scanBadge.title = _BADGE_TITLE;
        _disarmStuckBadgeWatchdog();
        // Library is already usable — refresh All Tracks (or search results) in
        // place if that's where the user is, but never yank a folder / group view
        // just because phase-2 embeddings started.
        _refreshMainAfterScan([], !msg.silent);
        // Don't rebuild the sidebar tree here — embeddings add no folders, and
        // FolderTree.refresh() collapses every expanded node back to root.
        FolderTree.setScanActive(true);
      } else {
        // Both phases complete.  Silent freshness scans skip the "Done" badge
        // but still update the open folder in place.
        if (!msg.silent) {
          scanBadge.textContent = _badgeEnd(msg.processed, msg.stopped);
          setTimeout(() => { scanBadge.hidden = true; }, 4000);
        }
        _disarmStuckBadgeWatchdog();
        FolderTree.setScanActive(false);
        // Nothing changed (a re-index that found the library as it was): no
        // counts, list, folder tree or Scene-groups poll to read again — the
        // user's place, selection and keyboard focus stay as they are.
        if (unchanged) return;
        Library.refreshBadges();
        // (not for a silent end: the post-scan passes follow a full scan)
        // The post-scan Demozoo auto-apply runs a few seconds AFTER scan
        // completion (backgrounded), so poll the Scene-groups facet on a backoff
        // ladder until it lands — a library gaining its first scene data reveals
        // the facet without a page reload, even when the apply outlasts a single
        // fixed timer on a big library / slow box.
        if (!msg.silent) _pollSceneGroupsFacet([8000, 12000, 20000, 40000, 60000, 90000]);
        // Refresh the MAIN panel by what the user is actually looking at.
        // The old unconditional Library.showAll() reset the view to root on
        // EVERY scan completion \u2014 the "re-index finishes and I lose my place"
        // bug.  Now: a folder viewer whose folder the scan touched gets an
        // in-place refresh (scroll kept); an untouched folder is left alone;
        // only a NON-silent (explicit re-index) completion with no open folder
        // falls back to showAll().  The in-place refresh runs for silent +
        // visible scans alike, so drill-down freshness updates quietly.
        // Refresh the main panel without stealing the user's place: All Tracks in
        // place, a touched folder in place, search results re-read in place, every
        // other view (group list, format filter) left alone.  Silent freshness scans don't
        // refresh All Tracks (would reset scroll for a background poll).  This is
        // also what made a boot-time scan-complete overwrite a just-restored
        // Scene-groups view with a track list (the WS event fires seconds after a
        // server restart).
        const finished = Array.isArray(msg.last_dirs) ? msg.last_dirs : [];
        // (a silent scan's end — the folder watcher, a share's freshness poll,
        // a folder's drill-down refresh — refreshes All Tracks in place only)
        _refreshMainAfterScan(finished, msg.silent ? 'in-place' : true);
        // Only rebuild the sidebar tree on an EXPLICIT re-index (which may add
        // or remove roots).  A silent drill-down / freshness completion must
        // NOT \u2014 FolderTree.refresh() rebuilds from root and would collapse the
        // tree the user is browsing (the "tree jumps back to root randomly"
        // bug).  refresh() itself now preserves expansion as a backstop.
        if (!msg.silent) FolderTree.refresh();
      }
    } else if (msg.event === 'availability_changed') {
      // A drive / share went offline or came back (or the setting changed):
      // offline.js re-reads the state and fires soniqboom:availability-changed.
      Offline.refresh();
    } else if (msg.event === 'update_available' || msg.event === 'update_progress'
               || msg.event === 'players_update') {
      // (admins only: the server sends these to admin pages alone)
      import('./update_notice.js').then((m) => m.onUpdateEvent(msg)).catch(() => {});
    } else if (msg.event === 'server_restarting') {
      // The server restarts now: a play that fails while it is away is
      // waited out (the player plays it again once the server is back).
      try { Player.noteServerRestart(); } catch (_) { /* older player */ }
    } else if (msg.event === 'track_updated' && msg.id) {
      _refreshTrack(msg.id);
    } else if (msg.event === 'plays_changed') {
      // This account played something elsewhere (a Subsonic app): an open
      // Listening-History / Most-Played view re-reads (sent to its own pages
      // only) — once per burst (an offline client's batch of scrobbles).
      clearTimeout(_playsChangedTimer);
      _playsChangedTimer = setTimeout(() => {
        try { Library.refreshSmartOnPlay(); } catch (_) {}
      }, 1000);
    } else if (msg.event === 'catalogue_folder_changed') {
      // A package of an online collection opened into its tunes: the open
      // folder showing it re-reads in place; the folder tree stays as it is.
      try {
        if (msg.folder && Library.currentFolderAffectedBy
            && Library.currentFolderAffectedBy([msg.folder])) Library.refreshCurrentFolderInPlace();
      } catch (_) {}
    } else if (msg.event === 'catalogue_tracks_left') {
      // Rows of an online collection left the library (a package with no
      // tune in it): the open list and the counts re-read in place (the
      // folder tree stays as it is), and a copy this page still holds — the
      // queue, the player, Track Info — shows why (health.js "no tunes").
      const ids = Array.isArray(msg.ids) ? msg.ids.filter((x) => typeof x === 'string') : [];
      const reasons = (msg.reasons && typeof msg.reasons === 'object') ? msg.reasons : {};
      if (ids.length) {
        try { Player.markGone?.(ids, reasons); } catch (_) {}
        for (const id of ids) {
          const fields = { defect: 'empty', defect_detail: String(reasons[id] || '') };
          document.dispatchEvent(new CustomEvent('soniqboom:health-changed', { detail: { ids: [id], fields } }));
        }
        document.dispatchEvent(new CustomEvent('soniqboom:library-changed'));
        Library.refreshBadges();
      }
    } else if (msg.event === 'catalogue_changed') {
      // (also a backup import: the whole library replaced) — a sync point,
      // everything below is re-read.
      LibSync.note(msg.lib_gen);
      // A catalogue (Settings → Online collections) was built, refreshed or
      // removed: the folder tree gains / loses its root, the open view
      // re-reads in place.
      document.dispatchEvent(new CustomEvent('soniqboom:dirs-changed'));
      document.dispatchEvent(new CustomEvent('soniqboom:library-changed'));
      Library.refreshBadges();
    } else if (msg.event === 'repair_progress') {
      // The metadata repair task (admin > Library > Repair Garbled
      // Metadata) emits progress via the same WS.  We don't render
      // anything in the main shell — admin.js binds its own handler
      // via a custom DOM event so the badge UI stays self-contained.
      window.dispatchEvent(new CustomEvent('soniqboom:repair-progress', { detail: msg }));
    } else if (msg.event === 'transcode_progress') {
      // Push-based transcode progress over the shared library WebSocket —
      // replaces the old 600 ms HTTP poll on /api/stream/{id}/transcode-status
      // (which consumed a browser connection slot per poll per tab and
      // starved folder navigation).  Schema:
      //   {event:"transcode_progress", track_id, percent, eta_seconds, ready, error}
      // Filter by the currently-playing track so a message for one track
      // can't drive another track's badge (multi-track / multi-tab safe).
      // player.js owns the badge + the PERC-9 ``transcode-ready`` emit; we
      // just forward the sample so that dual duty stays in one place.
      try {
        const tid = msg.track_id;
        if (tid !== undefined && tid !== null && tid === Player.currentTrackId) {
          const isError = msg.error === true;
          const percent = (typeof msg.percent === 'number') ? msg.percent : 0;
          const eta     = (msg.eta_seconds !== undefined) ? msg.eta_seconds : null;
          const ready   = msg.ready === true;
          // player.js applies the dual duty: in-progress drives
          // _updateConvertBadgeProgress; ready snaps to 100%, hides the
          // badge AND emits ``transcode-ready`` (waveform re-fetch off the
          // now-complete file); error tears the badge down (no emit).
          Player.onTranscodeProgress(tid, percent, eta, ready, isError);
        }
      } catch (err) {
        console.warn('[WS] transcode_progress handler failed:', err);
      }
    } else if (msg.event === 'remote_new_tracks') {
      // Adaptive remote-freshness scanner discovered new tracks in a
      // remote share.  Show ONE toast per share per coalesce window
      // ("3 new tracks in <share alias>").  Tap to refresh the library
      // view so the new tracks are visible immediately.
      //
      // Rate limit: never more than _MAX_TOASTS_PER_HOUR per session
      // to handle the bulk-import-of-10000-files case gracefully.
      try {
        const count = Number(msg.count || 0);
        if (count > 0) {
          // The share check's end frame came first and already re-read the
          // counts and the open view at this generation: not again.
          const reread = !(typeof msg.lib_gen === 'string' && msg.lib_gen
                           && msg.lib_gen === _scanEndGen);
          _emitRemoteNewTracksToast(msg.scan_root, count, reread);
        }
      } catch (err) {
        console.warn('remote_new_tracks toast failed', err);
      }
    } else if (msg.event === 'radio_meta') {
      // Live-radio now-playing title pushed by the station relay.  The
      // stations module is lazy, so hand it off via a DOM event instead
      // of a direct import.
      window.dispatchEvent(new CustomEvent('sb:radio-meta', { detail: msg }));
    } else if (msg.event === 'radio_art') {
      // Now-playing cover + metadata resolved (library/Discogs/MusicBrainz).
      window.dispatchEvent(new CustomEvent('sb:radio-art', { detail: msg }));
    } else if (msg.event === 'hvsc_configured') {
      // A scan auto-detected the HVSC DOCUMENTS folder and enabled it.  SID
      // tracks pick up accurate per-tune durations + STIL on their next play
      // (or via Admin → Renderers → Re-extract SID metadata for the whole
      // library at once).  Coalesce so a multi-root scan can't double-toast.
      const _now = Date.now();
      if (_now - (window.__sbHvscToastTs || 0) > 3000) {
        window.__sbHvscToastTs = _now;
        try { Toast.info('🎼 HVSC database detected — SID song lengths enabled'); } catch {}
      }
    }
  };

  // Exponential backoff with jitter — a fixed 2s reconnect produced a
  // 5-user reconnect-storm against a flaky server.  Starts at 1s, doubles
  // up to 30s, with ±25% jitter.
  ws.onclose = async (ev) => {
    // Known-logged-out — we can see there's no session (or the server sent its
    // explicit 4401 "auth required" close on a mid-stream revocation).  Park
    // until the login overlay signs us back in: ``Auth.ready`` is pending
    // whenever logged out and re-arms on expiry, so this wakes exactly once,
    // on the next successful sign-in, and reconnects with the fresh session.
    if ((ev && ev.code === 4401) || !Auth.user) {
      window.__sbWsFailures = 0;
      try { await Auth.ready; } catch { /* if Auth not yet defined */ }
      window.__sbWsBackoff = 1000;
      setTimeout(connectWS, 500);
      return;
    }
    // We still BELIEVE we're signed in, but the socket dropped.  That's usually
    // a transient network blip — but it's also exactly what a stale session
    // looks like after the server was restarted and no longer honours our
    // cookie, before any other /api call has 401'd to trip the re-auth overlay.
    // A rejected handshake reaches the browser as a generic 1006 (uvicorn
    // answers a pre-accept close with HTTP 403 and discards our 4401 code), so
    // we can't tell the two apart from the close event.  Distinguish by probing
    // a protected endpoint after two failures in a row: a dead session 401s,
    // which pops the login overlay (nulling Auth.user + re-arming Auth.ready) so
    // the NEXT close parks above and prompts re-login; a live session is a
    // harmless 200 and we keep backing off until the network recovers.  This
    // stops a restart-orphaned tab from silently retrying a dead cookie forever.
    // 1012: the server is restarting — the new process answers within
    // seconds; reconnect at the base delay rather than backing off.
    if (ev && ev.code === 1012) {
      window.__sbWsBackoff = 1000;
      setTimeout(connectWS, 1000);
      return;
    }
    const fails = (window.__sbWsFailures = (window.__sbWsFailures || 0) + 1);
    if (fails >= 2) {
      try { await fetch('/api/library/scan/status', { credentials: 'same-origin' }); } catch { /* offline */ }
      if (!Auth.user) {           // the probe revealed a dead session → park now
        window.__sbWsFailures = 0;
        try { await Auth.ready; } catch { /* if Auth not yet defined */ }
        window.__sbWsBackoff = 1000;
        setTimeout(connectWS, 500);
        return;
      }
    }
    // Genuine network blip / brief server bounce: exponential backoff with
    // jitter, capped at 30s.
    const last = window.__sbWsBackoff || 1000;
    const next = Math.min(30000, last * 2);
    window.__sbWsBackoff = next;
    const jitter = next * (0.75 + Math.random() * 0.5);
    setTimeout(connectWS, Math.round(jitter));
  };
  ws.onopen = () => {
    window.__sbWsBackoff = 1000;
    window.__sbWsFailures = 0;   // healthy again — reset the stale-probe counter
    // On RE-connect (not the first connect) recover any covers whose art_ready
    // we missed while disconnected.
    if (window.__sbWsConnectedBefore) _rebustMissingArt();
    window.__sbWsConnectedBefore = true;
    // A station's song is told only when it changes: the stations module asks
    // for the one playing (a change may have passed while the socket was away).
    window.dispatchEvent(new CustomEvent('sb:socket-open'));
  };
}

// ── Keyboard shortcuts ────────────────────────────────────────────────────────
// A modal dialog: opening it puts focus on its ×, Tab stays inside (trapFocus),
// and closing it (×, Escape, ?, a click beside it) puts focus back where it was.
const _shortcutsOverlay = document.getElementById('shortcuts-overlay');
const _shortcutsClose = document.getElementById('shortcuts-close');
let _shortcutsRelease = null, _shortcutsPrevFocus = null;
function _openShortcuts() {
  if (!_shortcutsOverlay.classList.contains('hidden')) return;
  const a = document.activeElement;
  // (not one that is about to vanish — the guide's link, as the guide closes)
  _shortcutsPrevFocus = (a && a !== document.body && a.getClientRects().length) ? a : null;
  _shortcutsOverlay.classList.remove('hidden');
  _shortcutsRelease = trapFocus(_shortcutsOverlay);
  try { _shortcutsClose.focus({ preventScroll: true }); } catch (_) {}
}
function _closeShortcuts() {
  if (_shortcutsOverlay.classList.contains('hidden')) return;
  const inside = _shortcutsOverlay.contains(document.activeElement) || document.activeElement === document.body;
  _shortcutsOverlay.classList.add('hidden');
  if (_shortcutsRelease) { _shortcutsRelease(); _shortcutsRelease = null; }
  const back = _shortcutsPrevFocus;
  _shortcutsPrevFocus = null;
  if (inside && back && back.isConnected) { try { back.focus({ preventScroll: true }); } catch (_) {} }
}
_shortcutsClose.addEventListener('click', _closeShortcuts);
_shortcutsOverlay.addEventListener('click', (e) => { if (e.target === _shortcutsOverlay) _closeShortcuts(); });
// With focus inside, the page's handler leaves the dialog's keys alone: Escape
// and ? close it here.
_shortcutsOverlay.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' || (e.key === '?' && !e.metaKey && !e.ctrlKey && !e.altKey)) {
    e.preventDefault(); e.stopPropagation(); _closeShortcuts();
  }
});

// ── Find-music (archives & demoscene) overlay ────────────────────────────────
// Top-bar globe button → a focused popup of external archive links, available
// to every user (not buried in the admin-only Settings panel).
const _linksOverlay = document.getElementById('links-overlay');
const _btnLinks     = document.getElementById('btn-links');
if (_btnLinks && _linksOverlay) {
  const _linksClose = document.getElementById('links-close');
  // Opening puts focus in the dialog; closing it (×, Escape, a click beside
  // it) puts focus back on the button that opened it.
  const closeLinks = () => {
    if (_linksOverlay.classList.contains('hidden')) return;
    _linksOverlay.classList.add('hidden');
    if (_linksOverlay.contains(document.activeElement) || document.activeElement === document.body) {
      // (in a narrow window the globe is folded into the header's ⋯ menu)
      const back = _btnLinks.getClientRects().length ? _btnLinks : document.getElementById('btn-more');
      try { back?.focus({ preventScroll: true }); } catch (_) {}
    }
  };
  _btnLinks.addEventListener('click', () => {
    _linksOverlay.classList.remove('hidden');
    if (_linksClose) { try { _linksClose.focus({ preventScroll: true }); } catch (_) {} }
  });
  if (_linksClose) _linksClose.addEventListener('click', closeLinks);
  _linksOverlay.addEventListener('click', (e) => { if (e.target === _linksOverlay) closeLinks(); });
  // (a Settings link in it: the dialog closes, Settings opens over the page)
  _linksOverlay.addEventListener('click', (e) => {
    if (e.target instanceof Element && e.target.closest('.settings-link')) closeLinks();
  });
  // Escape closes it with focus inside too (the page's shortcut handler leaves
  // a focused dialog's keys alone).
  _linksOverlay.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closeLinks(); return; }
    // A modal dialog: Tab / Shift+Tab stay among its controls (wrapping).
    if (e.key !== 'Tab') return;
    const list = [..._linksOverlay.querySelectorAll('a[href], button:not([disabled]), [tabindex]:not([tabindex="-1"])')]
      .filter((el) => el.getClientRects().length > 0);
    if (!list.length) return;
    const i = list.indexOf(document.activeElement);
    const next = i < 0 ? list[e.shiftKey ? list.length - 1 : 0]
      : list[(i + (e.shiftKey ? list.length - 1 : 1)) % list.length];
    e.preventDefault();
    next.focus();
  });
}

// ── Welcome / onboarding overlay ─────────────────────────────────────────────
// One-time first-run guide (gated on localStorage ``sb_onboarded_v1``), and
// re-openable any time via the header "?" button.  Mirrors the links/shortcuts
// overlay idiom plus the auth modal's focus-trap + restore (WCAG 2.4.3).  The
// first-run trigger lives in the startup-intro IIFE so the guide appears AFTER
// the splash (or immediately when the splash is disabled / config fetch fails).
const ONBOARDED_KEY   = 'sb_onboarded_v1';
const _welcomeOverlay = document.getElementById('welcome-overlay');
let _welcomeRelease   = null;   // trapFocus release callback
let _welcomePrevFocus = null;   // element to restore focus to on close

// The guide's lead key fits the library (welcome_lead.js): "Add your music"
// for an empty one, "Start listening" (then "Add more music") once it has
// music.  Painted at once from the sidebar's All Tracks count when it is
// known, then from /api/library/counts (the sidebar's request, shared).
function _paintWelcomeLead(tracks) {
  const add = document.getElementById('welcome-add-music');
  const dismiss = document.getElementById('welcome-dismiss');
  if (!add || !dismiss || !add.parentNode) return;
  const focused = document.activeElement;
  // (only an administrator can add a music folder: the others are told who can)
  const w = welcomeLead(tracks, { canAdd: Auth.isAdmin });
  add.hidden = !w.add;
  if (w.add) add.textContent = w.add;
  const ask = document.getElementById('welcome-ask-admin');
  if (ask) { ask.hidden = !w.ask; if (w.ask) ask.textContent = w.ask; }
  dismiss.textContent = w.dismiss;
  const first = w.lead === 'dismiss' ? dismiss : add;
  const second = first === add ? dismiss : add;
  first.className = 'btn-primary';
  second.className = 'btn-secondary';
  if (first.nextElementSibling !== second || first.parentNode.firstElementChild !== first) {
    first.parentNode.insertBefore(first, first.parentNode.firstElementChild);
    first.after(second);
    if ((focused === add || focused === dismiss) && document.activeElement !== focused) focused.focus();
  }
}
function _openWelcome() {
  // Idempotent — never stack a second instance (the splash IIFE and the header
  // "?" button can both ask).
  if (!_welcomeOverlay || !_welcomeOverlay.classList.contains('hidden')) return;
  const known = parseInt((document.querySelector('#nav-library li[data-view="all"] .nav-count')?.textContent || '').replace(/\D/g, ''), 10);
  _paintWelcomeLead(Number.isFinite(known) ? known : null);
  try {
    const c = Library.refreshCounts && Library.refreshCounts({ reuse: true });
    if (c && typeof c.then === 'function') {
      c.then((r) => { if (r) _paintWelcomeLead(r.tracks ?? r.visible); }).catch(() => {});
    }
  } catch (_) { /* the guide as written */ }
  _welcomePrevFocus = document.activeElement;
  // Hide the app from AT and the tab order while the modal is up — matches the
  // auth/cast-picker pattern.  The overlay is a sibling of #app, so inert on
  // #app doesn't disable the dialog; the Tab-trap blocks tabbing out and inert
  // also removes the background from the AT virtual cursor.
  const _app = document.getElementById('app');
  if (_app) { _app.setAttribute('inert', ''); _app.setAttribute('aria-hidden', 'true'); }
  _welcomeOverlay.classList.remove('hidden');
  document.getElementById('btn-welcome')?.setAttribute('aria-expanded', 'true');
  _welcomeRelease = trapFocus(_welcomeOverlay);
  // Focus the panel (tabindex=-1), NOT the destructive "Add your music" CTA, so
  // the dialog title + description are announced on entry and the first
  // Enter/Space can't accidentally dismiss onboarding + open admin.
  document.getElementById('welcome-panel')?.focus();
}
function _closeWelcome() {
  if (!_welcomeOverlay || _welcomeOverlay.classList.contains('hidden')) return;
  _welcomeOverlay.classList.add('hidden');
  const _app = document.getElementById('app');
  if (_app) { _app.removeAttribute('inert'); _app.removeAttribute('aria-hidden'); }
  document.getElementById('btn-welcome')?.setAttribute('aria-expanded', 'false');
  // Once seen, never auto-show again — manual re-open via "?" still works.
  try { localStorage.setItem(ONBOARDED_KEY, '1'); } catch (_) {}
  if (_welcomeRelease) { try { _welcomeRelease(); } catch (_) {} _welcomeRelease = null; }
  if (_welcomePrevFocus && typeof _welcomePrevFocus.focus === 'function') {
    try { _welcomePrevFocus.focus(); } catch (_) {}
  }
  _welcomePrevFocus = null;
  document.dispatchEvent(new CustomEvent('sb:welcome-closed'));
}
// The page's opening is over once the startup logo has gone and the first-run
// guide (when it shows) is closed: the "Resume the queue from …?" offer waits
// for it (Player.setOfferGate), so it never covers the guide's keys.
let _bootGuideDone = null;
const _bootGuide = new Promise((res) => { _bootGuideDone = res; });
Player.setOfferGate?.(() => _bootGuide);
// Called from the startup-intro IIFE (after the splash, or immediately when the
// splash is disabled) so first-run users see the guide exactly once.
// The first start lives on Home: a page that landed elsewhere ("Open on: The
// last view") opens Home for it — whenever the server reports ``first_run``
// (first_run.js firstRunWanted), even in a browser that has seen the guide.
function _homeForFirstRun() {
  const home = document.querySelector('#nav-library li[data-view="home"]');
  if (!_bootSettingsLink && home && !home.classList.contains('active')) home.click();
}
function _maybeShowFirstRunWelcome(cfg = null) {
  // (a server's first start — first_run.js on Home — replaces the guide; the
  // page's opening is over all the same: the resume-offer gate opens)
  if (cfg && cfg.first_run === true) { _bootGuideDone(); _homeForFirstRun(); return; }
  let seen = true;
  try { seen = !!localStorage.getItem(ONBOARDED_KEY); } catch (_) { /* storage blocked */ }
  if (!seen && !_bootSettingsLink) _openWelcome();
  if (_welcomeOverlay && !_welcomeOverlay.classList.contains('hidden')) {
    document.addEventListener('sb:welcome-closed', () => _bootGuideDone(), { once: true });
  } else {
    _bootGuideDone();
  }
}
if (_welcomeOverlay) {
  document.getElementById('welcome-close')?.addEventListener('click', _closeWelcome);
  document.getElementById('welcome-dismiss')?.addEventListener('click', _closeWelcome);
  document.getElementById('welcome-add-music')?.addEventListener('click', () => {
    _closeWelcome();
    loadAdmin().then(A => A.open({ page: 'music-folders' })).catch(() => {});
  });
  // Connect the two "help" surfaces: this guide links to the keyboard-shortcuts
  // overlay (keyboard "?" opens shortcuts; header "?" opens this guide — the
  // link makes the relationship discoverable instead of two colliding "?"s).
  document.getElementById('welcome-shortcuts-link')?.addEventListener('click', () => {
    _closeWelcome();                  // (focus back where it was before the guide…)
    _openShortcuts();                 // (…which is where the sheet hands it back)
  });
  // Backdrop click (not the panel) closes.
  _welcomeOverlay.addEventListener('click', (e) => { if (e.target === _welcomeOverlay) _closeWelcome(); });
  // Escape closes while the dialog is open.
  _welcomeOverlay.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') { e.stopPropagation(); _closeWelcome(); }
  });
}
// Header "?" re-opens the guide any time — a persistent discoverability entry.
document.getElementById('btn-welcome')?.addEventListener('click', _openWelcome);

// ── The Retro hi-fi / Modern switch at the top ──────────────────────────────
// One press switches the shared style (ui_style.js) — the same choice as
// Settings › Appearance › Style, which follows it (admin.js), as it follows the
// Settings one.  The icon shows the style in use (app.css), the name and the
// tooltip say what a press switches to (ui_style_switch.js).  At ≤600 px it
// folds into the ⋯ menu.
{
  const btn = document.getElementById('btn-ui-style');
  const itemLabel = document.getElementById('hdr-more-style-label');
  const paint = (style) => {
    const t = styleSwitchText(style);
    if (btn) { btn.setAttribute('aria-label', t.label); btn.title = t.title; btn.dataset.state = style; }
    if (itemLabel) itemLabel.textContent = t.item;
  };
  btn?.addEventListener('click', () => setUiStyle(getUiStyle() === 'retro' ? 'modern' : 'retro'));
  onUiStyleChange(paint);
  paint(getUiStyle());
}

// ── ⋯ menus of folded keys (narrow window) ──────────────────────────────────
// Keys that don't fit fold into a ⋯ menu (app.css): the header's user chip, "?",
// 📖 and 🌐 at ≤900 px (Save search too at ≤600 px), the player bar's radio,
// download, now-playing view and Cast at ≤1100 px.  Each item presses its
// folded key (data-press), so the behaviour stays the key's own; focus goes back
// to ⋯ first, so a dialog the item opens hands focus back to ⋯ when it closes.
// ``beforeOpen`` brings the items up to date; ``place`` positions the menu.
// ``onItem(item)`` (optional) answers an item first: true keeps the menu open
// (it showed other items — a submenu in place); ``onKey(e)`` sees the menu's
// keys first: true when it handled one (← / Esc back out of a submenu).
function _bindFoldMenu(btn, menu, { beforeOpen, place, onItem, onKey } = {}) {
  // (shown, usable items only: [hidden] ones, ones the width leaves out and
  // disabled ones are out; menuitemradio ones count)
  const items = () => [...menu.querySelectorAll('[role^="menuitem"]')]
    .filter((el) => !el.hidden && !el.disabled && el.getClientRects().length > 0);
  const outside = (e) => {
    if (!menu.contains(e.target) && !btn.contains(e.target)) close();
  };
  // (a wider window shows the keys again; the menu goes with ⋯)
  const onResize = () => { if (!btn.getClientRects().length) close(); else place?.(); };
  function close(focusBtn = false) {
    if (menu.hidden) return;
    menu.hidden = true;
    btn.setAttribute('aria-expanded', 'false');
    document.removeEventListener('pointerdown', outside, true);
    window.removeEventListener('resize', onResize);
    if (focusBtn) btn.focus();
  }
  function open(focusLast = false) {
    beforeOpen?.();
    menu.hidden = false;
    place?.();
    btn.setAttribute('aria-expanded', 'true');
    document.addEventListener('pointerdown', outside, true);
    window.addEventListener('resize', onResize);
    const list = items();
    (focusLast ? list[list.length - 1] : list[0])?.focus();
  }
  btn.addEventListener('click', () => (menu.hidden ? open() : close(true)));
  // A menu button's keys: Space / Enter / ↓ open on the first item, ↑ on the
  // last (stopped here — the page's Space plays and its arrows are the volume).
  btn.addEventListener('keydown', (e) => {
    if (e.altKey || e.ctrlKey || e.metaKey) return;
    if (![' ', 'Enter', 'ArrowDown', 'ArrowUp'].includes(e.key)) return;
    e.preventDefault(); e.stopPropagation();
    if (menu.hidden) open(e.key === 'ArrowUp');
    else close(true);
  });
  menu.addEventListener('click', (e) => {
    const item = e.target.closest('[role^="menuitem"]');
    if (!item || item.disabled || item.getAttribute('aria-disabled') === 'true') return;
    if (onItem && onItem(item) === true) return;
    close(true);
    if (item.dataset.press) document.getElementById(item.dataset.press)?.click();
  });
  menu.addEventListener('keydown', (e) => {
    if (onKey && onKey(e) === true) { e.preventDefault(); e.stopPropagation(); return; }
    const list = items();
    const i = list.indexOf(document.activeElement);
    // (The keys the menu owns stop here: the page's shortcuts — arrows are the
    // volume, Space plays — must not act on them too.)
    let to = null;
    if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(true); return; }
    if (e.key === 'ArrowDown') to = list[(i + 1) % list.length];
    else if (e.key === 'ArrowUp') to = list[(i - 1 + list.length) % list.length];
    else if (e.key === 'Home') to = list[0];
    else if (e.key === 'End') to = list[list.length - 1];
    else if (e.key === ' ' || e.key === 'Enter') {
      e.stopPropagation();
      // (a link doesn't take Space; the User guide item is one)
      if (e.key === ' ' && document.activeElement?.tagName === 'A') { e.preventDefault(); document.activeElement.click(); }
      return;
    }
    // Any other key (Tab, a shortcut letter) closes the menu onto ⋯ and goes on
    // from there — the item it leaves is about to be hidden.
    else {
      if (!['Shift', 'Control', 'Alt', 'Meta', 'CapsLock'].includes(e.key)) close(true);
      return;
    }
    e.preventDefault(); e.stopPropagation();
    to?.focus();
  });
}
{
  const btn = document.getElementById('btn-more');
  const menu = document.getElementById('hdr-more-menu');
  if (btn && menu) _bindFoldMenu(btn, menu, {
    beforeOpen() {
      const chip = document.getElementById('user-chip');
      const name = document.getElementById('user-chip-name')?.textContent || '';
      const signedIn = !!chip && !chip.hidden;
      const who = document.getElementById('hdr-more-who');
      const out = document.getElementById('hdr-more-logout');
      who.hidden = !signedIn;
      who.textContent = signedIn ? `Signed in as ${name}` : '';
      out.hidden = !signedIn;
      if (signedIn) out.setAttribute('aria-label', `Sign out ${name}`);
      // Save search: there while a search is typed (as its key is)
      const save = document.getElementById('hdr-more-save');
      if (save) save.hidden = !!document.getElementById('search-save-smart')?.hidden;
    },
  });
}
{
  const btn = document.getElementById('btn-bar-more');
  const menu = document.getElementById('bar-more-menu');
  // At body level: inside #app (its own stacking context) the side panels —
  // queue, playlists, at body level — covered it.
  if (menu) document.body.appendChild(menu);
  // Sleep timer + Visualizer: two items at every width, each showing its
  // choices in place of the list (data-view; ‹, ← or Esc go back).  Their
  // modules come in at once (small); until then the items show no value.
  let Sleep = null, VM = null, SL = null, EN = null;
  const groupOf = (name) => menu?.querySelector(`.bar-more-group[data-group="${name}"]`);
  // (``why``: unavailable but reachable by keyboard — aria-disabled, the
  // reason in its name and title)
  const radio = (label, checked, data, { disabled = false, why = '' } = {}) => {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'hdr-more-item bar-more-radio';
    b.setAttribute('role', 'menuitemradio');
    b.setAttribute('aria-checked', checked ? 'true' : 'false');
    for (const [k, v] of Object.entries(data)) b.dataset[k] = v;
    b.disabled = !!disabled;
    if (why) {
      b.setAttribute('aria-disabled', 'true');
      b.title = why;
      b.setAttribute('aria-label', `${label} \u2014 ${why}`);
    }
    b.innerHTML = '<span class="hdr-more-ico" aria-hidden="true"></span>';
    b.firstChild.textContent = checked ? '\u2713' : '';
    b.append(label);
    return b;
  };
  const backItem = (label) => {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'hdr-more-item bar-more-back';
    b.setAttribute('role', 'menuitem');
    b.dataset.back = '1';
    b.innerHTML = '<span class="hdr-more-ico" aria-hidden="true">\u2039</span>';
    b.append(label);
    b.setAttribute('aria-label', `Back \u2014 ${label}`);
    return b;
  };
  const sep = () => { const d = document.createElement('div'); d.className = 'bar-more-sep'; d.setAttribute('role', 'separator'); return d; };
  const visSaved = () => { try { return localStorage.getItem(VM.VIS_MODE_KEY) || 'oscilloscope'; } catch (_) { return 'oscilloscope'; } };
  const visOff = () => { try { return localStorage.getItem(VM.VIS_OFF_KEY) === '1'; } catch (_) { return false; } };
  // (Settings › Appearance › Visualizations: the Now-playing group)
  const vizGate = () => (EN ? EN.vizGroupEnabled('nowPlaying') : true);
  function paintValues() {
    const sv = document.getElementById('bar-more-sleep-val');
    if (sv && Sleep) sv.textContent = Sleep.status().short;
    const vv = document.getElementById('bar-more-vis-val');
    if (vv && VM) vv.textContent = (visOff() || !vizGate()) ? 'Off' : VM.visLabel(VM.effectiveMode(visSaved(), getUiStyle()));
  }
  function fillSleep(g) {
    g.replaceChildren(backItem('Sleep timer'));
    const st = Sleep.state, word = Sleep.status();
    // (the status, read with the group: the note line isn't an item)
    g.setAttribute('aria-label', word.on ? `Sleep timer \u2014 ${word.long}` : 'Sleep timer');
    if (word.on) {
      const note = document.createElement('div');
      note.className = 'bar-more-note';
      note.setAttribute('aria-hidden', 'true');
      note.textContent = word.long;
      g.append(note);
    }
    for (const c of SL.SLEEP_CHOICES) {
      const off = c.id === 'end' && !Sleep.endOffered;
      g.append(radio(c.label, st.choice === c.id, { sleep: c.id }, {
        why: off ? (Player.stationMode ? 'A station has no track end'
          : 'Not while casting (Beta): the device plays one track') : '' }));
    }
  }
  function fillVis(g) {
    g.replaceChildren(backItem('Visualizer'));
    g.setAttribute('aria-label', 'Visualizer');
    const gate = vizGate(), off = visOff();
    const eff = VM.effectiveMode(visSaved(), getUiStyle());
    for (const m of VM.modesFor(getUiStyle())) {
      g.append(radio(VM.visLabel(m), gate && !off && m === eff, { vis: m }, { disabled: !gate }));
    }
    g.append(sep(), radio('Off', !gate || off, { vis: 'off' }, { disabled: !gate }));
    if (!gate) {
      const go = document.createElement('button');
      go.type = 'button';
      go.className = 'hdr-more-item bar-more-settings';
      go.setAttribute('role', 'menuitem');
      go.dataset.settings = 'appearance';
      go.textContent = 'Visualizations are off \u2014 Settings \u203a Appearance';
      g.append(go);
    }
  }
  function showView(name, focus = true) {
    if (!menu) return;
    // (a repaint while open keeps the focus in the menu)
    if (focus === false && !menu.hidden && menu.contains(document.activeElement)
        && name && document.activeElement.closest('.bar-more-group')) focus = true;
    for (const g of menu.querySelectorAll('.bar-more-group')) g.hidden = g.dataset.group !== name;
    if (name) {
      const g = groupOf(name);
      if (name === 'sleep' && Sleep && SL) fillSleep(g);
      else if (name === 'vis' && VM) fillVis(g);
      menu.dataset.view = name;
    } else delete menu.dataset.view;
    if (!focus) return;
    const scope = name ? groupOf(name) : menu;
    const list = [...scope.querySelectorAll('[role^="menuitem"]')]
      .filter((el) => !el.disabled && el.getClientRects().length > 0);
    const want = name ? (list.find((el) => el.getAttribute('aria-checked') === 'true') || list[1] || list[0])
      : (menu.querySelector(`.bar-more-sub[data-sub="${focus}"]`) || list[0]);
    want?.focus();
  }
  function paintSleepKey() {
    if (!btn || !Sleep) return;
    const w = Sleep.status();
    btn.classList.toggle('on', w.on);
    _keyGlyph(btn).textContent = w.on ? '\u263E' : '\u22EF';   // (Modern: the .on class swaps its ⋯ / moon icons)
    btn.title = w.on ? `More \u2014 ${w.long}` : 'More';
    btn.setAttribute('aria-label', w.on ? `More player keys \u2014 ${w.long}` : 'More player keys');
    paintValues();
  }
  let _sleepTick = 0;
  Promise.all([import('./player/sleep_timer.js'), import('./viz/vis_modes.js'), import('./viz/engine.js')])
    .then(([sl, vm, en]) => {
      SL = sl; VM = vm; EN = en;
      Sleep = sl.attachSleepTimer({
        Player, toast: Toast,
        isStation: () => !!Player.stationMode,
        // a station stops (its relay closes), not pauses
        stopStation: () => { if (window.Stations?.stop) window.Stations.stop(); else Player.stopStation(); },
        isCasting: () => !!(window.SoniqBoomCastPicker?.casting
          || document.getElementById('btn-cast')?.classList.contains('is-casting')),
        castPause: () => window.SoniqBoomCastPicker?.pause?.(),
        // the restart overlay (restart.js, loaded with Settings) and the volume
        restartBusy: () => !!window.SoniqBoomRestart?.busy?.(),
        volumeHeld: () => !!window.SoniqBoomRestart?.holdsVolume?.(),
      });
      Sleep.on((st) => {
        paintSleepKey();
        clearInterval(_sleepTick);
        // (the minutes left, in the key's title, while a timed stop is set)
        if (st.deadline) _sleepTick = setInterval(paintSleepKey, 15000);
        if (!menu.hidden && menu.dataset.view === 'sleep') showView('sleep', false);
      });
      paintSleepKey();
    }).catch(() => { /* the items stay without their choices */ });
  if (btn && menu) _bindFoldMenu(btn, menu, {
    // Each item carries its key's icon and state: a lamp while the key is on,
    // unavailable while the key is.
    beforeOpen() {
      let folded = 0;
      for (const item of menu.querySelectorAll('[data-press]')) {
        const key = document.getElementById(item.dataset.press);
        // (only the keys this width folds away: a key in the bar stays there)
        item.hidden = !key || key.hidden || key.getClientRects().length > 0;
        if (!item.hidden) folded++;
        if (!key) continue;
        item.disabled = key.disabled || key.classList.contains('disabled');
        const ico = item.querySelector('.hdr-more-ico');
        if (ico) ico.innerHTML = key.innerHTML;
        const on = key.classList.contains('on') || key.classList.contains('is-casting')
          || key.getAttribute('aria-pressed') === 'true';
        item.classList.toggle('on', on);
      }
      // (the line between the folded keys and Sleep timer / Visualizer)
      const line = menu.querySelector(':scope > .bar-more-sep');
      if (line) line.hidden = !folded;
      const sl = document.getElementById('bar-more-sleep');
      if (sl) sl.classList.toggle('on', !!Sleep && Sleep.status().on);
      paintValues();
      showView(null, false);
    },
    onItem(item) {
      if (item.dataset.sub) { showView(item.dataset.sub); return true; }
      if (item.dataset.back) { showView(null, menu.dataset.view || true); return true; }
      if (item.dataset.sleep && Sleep) { Sleep.arm(item.dataset.sleep); return false; }
      if (item.dataset.vis) {
        const v = item.dataset.vis;
        loadVisualizer().then((V) => (v === 'off' ? V.setOff(true) : V.setMode(v))).catch(() => {});
        return false;
      }
      if (item.dataset.settings) {
        document.dispatchEvent(new CustomEvent('sb:open-settings',
          { detail: { page: item.dataset.settings, anchor: 'setting-viz-enabled' } }));
        return false;
      }
      return false;
    },
    onKey(e) {
      if (e.altKey || e.ctrlKey || e.metaKey) return false;
      const view = menu.dataset.view;
      if (!view) {
        // → on Sleep timer / Visualizer opens its choices; ← / → elsewhere
        // do nothing (not "any other key", which closes the menu)
        const sub = document.activeElement?.closest?.('.bar-more-sub');
        if (e.key === 'ArrowRight' && sub) { showView(sub.dataset.sub); return true; }
        return e.key === 'ArrowLeft' || e.key === 'ArrowRight';
      }
      if (e.key === 'Escape' || e.key === 'ArrowLeft') { showView(null, view); return true; }
      return e.key === 'ArrowRight';
    },
    // Above the ⋯ key, its right edge on the key's (the bar clips overflow).
    place() {
      const r = btn.getBoundingClientRect();
      menu.style.right = `${Math.max(8, window.innerWidth - r.right)}px`;
      menu.style.bottom = `${window.innerHeight - r.top + 6}px`;
      // (a short window: the list scrolls rather than run off the top)
      menu.style.maxHeight = `${Math.max(120, r.top - 6 - 8)}px`;
    },
  });
}
// Empty-state CTA → jump straight to Settings › Music folders to add a folder.  Delegate
// on the stable #track-empty container, NOT the button directly: renderTracks
// rebuilds the empty state via ``emptyEl.innerHTML = …``, which would recreate a
// listener-less button.  Delegation survives every rebuild.
document.getElementById('track-empty')?.addEventListener('click', (e) => {
  if (e.target.closest('#empty-open-library')) {
    loadAdmin().then(A => A.open({ page: 'music-folders' })).catch(() => {});
  }
});

// ``_prevVolume`` is declared earlier (near the volume bar init) so the
// glyph mute toggle and this keyboard handler share the same restore
// value across the lifetime of the page.

// Something other than the queue / playlists panel that an Esc closes is on
// screen (a menu, a dialog, a playlist prompt or picker, the equalizer, the
// sidebar drawer): read as the key goes down (capture, before any handler
// closes it), so the same Esc never also closes the panel.
// (a menu inside a panel counts too: the panel waits until it is closed)
const _ESC_OWNERS = '[role="dialog"], [role="alertdialog"], [role="menu"], [role="listbox"], .ctx-menu, '
  + '.pl-modal-backdrop, .playlist-add-dropdown, #eq-overlay, #st-info-overlay.open';
const _drawerMq = window.matchMedia ? window.matchMedia('(max-width: 900px)') : null;
function _escOwnerShown() {
  if (document.body.classList.contains('ti-open')) return true;   // (Track Info: its own Esc)
  // (the drawer only where it is one: its class can outlive a window made wider)
  if (_drawerMq && _drawerMq.matches && document.getElementById('sidebar')?.classList.contains('is-open')) return true;
  for (const el of document.querySelectorAll(_ESC_OWNERS)) {
    if (el.getClientRects().length) return true;
  }
  return false;
}
let _escTakenElsewhere = false;
window.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') _escTakenElsewhere = _escOwnerShown();
}, true);

// Widgets whose arrow keys are their own (the ← / → shortcuts leave them be).
const _ARROW_OWNERS = '[role="slider"], [role="tablist"], [role="tab"], [role="radiogroup"], [role="radio"], '
  + '[role="tree"], [role="treeitem"], [role="listbox"], [role="option"], [role="grid"], [role="menu"], '
  + '[role="menubar"], [role="menuitem"], [role="menuitemradio"], [role="toolbar"], [role="spinbutton"], '
  + '[role="scrollbar"], [role="separator"]';
document.addEventListener('keydown', (e) => {
  // Don't intercept when typing in an input or interacting with a
  // composite widget.  The check is intentionally broad:
  //   * INPUT / TEXTAREA / SELECT — text typing; a focused <select> owns
  //     its arrows (↑/↓ change the option, not the volume) and type-ahead.
  //   * isContentEditable — rich-text fields, lyrics editor, anywhere a
  //     contenteditable host swallows printable keys.
  //   * role=button / tab / radio — focused composite widgets handle their
  //     own key bindings (Space activates, Arrow moves selection).
  //   * focused dialog — if any modal we know about is visible and has
  //     focus inside, treat the dialog as owning all keystrokes.
  const t = e.target;
  if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT')) return;
  if (t && t.isContentEditable) return;
  // …but only for the keys the composite widget actually owns (Space/Enter
  // activate, arrows move selection).  Letter shortcuts (V=visualizer, E=EQ, …)
  // must still reach the global handler even when a station row / button is
  // focused — otherwise pressing "v" right after clicking a station to play it
  // does nothing (the focused role=button row swallowed every key).
  if (t && typeof t.matches === 'function'
      && t.matches('[role="button"], [role="tab"], [role="radio"]')
      && [' ', 'Spacebar', 'Enter', 'ArrowUp', 'ArrowDown', 'ArrowLeft',
          'ArrowRight', 'Home', 'End'].includes(e.key)) return;
  // If any visible dialog has focus inside it, let the dialog own the keys.
  if (document.querySelector(
    '.dialog.visible:focus-within, .modal.visible:focus-within, '
    + '[role="dialog"]:not(.hidden):focus-within',
  )) return;
  // Settings (or a confirm dialog on its overlay) is open: it is modal, so no
  // global shortcut fires behind it — wherever focus is.  Looked up per key
  // (the overlay need not exist yet); same visibility test as library.js
  // _modalOpen().
  const adminOverlay = document.getElementById('admin-overlay');
  if (adminOverlay && adminOverlay.getClientRects().length) return;
  // The restart overlay (restart.js, role="alertdialog") is modal too.
  if (document.getElementById('restart-overlay')?.classList?.contains('visible')) return;
  // Space on a focused native button / summary / link is that control's key
  // (presses the button, opens the <details>), not play/pause — as Enter below.
  if (e.code === 'Space' && t && typeof t.closest === 'function'
      && t.closest('button, a[href], summary')) return;
  // Don't hijack modifier combos: Cmd+S (Save), Cmd+R (Reload), Cmd+E,
  // Cmd+Q etc. — the previous handlers fired regardless of modifier so
  // Cmd+S was toggling shuffle while also opening Save.
  if (e.metaKey || e.ctrlKey || e.altKey) {
    // Alt+digit shortcuts are wired below intentionally; let those through.
    const isAltDigit = e.altKey && !e.metaKey && !e.ctrlKey
      && /^Digit[1-9]$/.test(e.code);
    if (!isAltDigit) return;
  }

  // ? — toggle shortcuts overlay
  if (e.key === '?') {
    e.preventDefault();
    if (_shortcutsOverlay.classList.contains('hidden')) _openShortcuts(); else _closeShortcuts();
    return;
  }

  // Escape — close any open overlay
  if (e.code === 'Escape') {
    if (!_shortcutsOverlay.classList.contains('hidden')) {
      _closeShortcuts();
      return;
    }
    if (_linksOverlay && !_linksOverlay.classList.contains('hidden')) {
      _linksOverlay.classList.add('hidden');
      return;
    }
    if (npArt && !npArt.hidden && !document.body.classList.contains('ti-open')) {
      closeNowPlayingArt();
      return;
    }
    // The queue / playlists panel — last: a menu, a dialog, the drawer, the
    // equalizer or Track Info that was open when the key went down takes this
    // Esc (_escOwnerShown, read before their own handlers closed them).
    if (!e.defaultPrevented && !_escTakenElsewhere && !document.body.classList.contains('ti-open')) {
      const panel = [[_queuePanel, Queue, _btnQueue], [_playlistPnl, Playlist, _btnPlaylist]]
        .find(([el]) => el && !el.classList.contains('hidden'));
      if (panel) {
        const [el, mod, btn] = panel;
        const inside = el.contains(document.activeElement);
        mod.close();
        if (inside && btn) btn.focus({ preventScroll: true });
        return;
      }
    }
    return; // let other handlers handle their own Escape
  }

  // Space — play/pause
  if (e.code === 'Space') { e.preventDefault(); Player.playPause(); return; }

  // ← / → — 10 s back / forward; Shift+← / → — previous / next track (the
  // player bar's ◄◄ / ►►, which surf the stations in radio mode).  Not where
  // something else owns the arrows: a control that handled the key already, a
  // composite widget (slider, tabs, tree, list box, menu…), Track Info (its
  // arrows step through the tracks).
  if (e.code === 'ArrowLeft' || e.code === 'ArrowRight') {
    if (e.defaultPrevented || document.body.classList.contains('ti-open')) return;
    if (t && typeof t.closest === 'function' && t.closest(_ARROW_OWNERS)) return;
    e.preventDefault();
    const fwd = e.code === 'ArrowRight';
    if (e.shiftKey) { if (!e.repeat) (fwd ? btnNext : btnPrev).click(); }   // (held: one track, not thirty)
    else _seekBySec(fwd ? 10 : -10);
    return;
  }

  // ArrowUp / ArrowDown — volume
  if (e.code === 'ArrowUp' && !e.metaKey) {
    e.preventDefault();
    _applyVolume(Math.min(1, parseFloat(volBar.value) + 0.05));
    return;
  }
  if (e.code === 'ArrowDown' && !e.metaKey) {
    e.preventDefault();
    _applyVolume(Math.max(0, parseFloat(volBar.value) - 0.05));
    return;
  }

  // M — mute/unmute (as the speaker glyph)
  if (e.code === 'KeyM') {
    _toggleMute();
    return;
  }

  // S — toggle shuffle
  if (e.code === 'KeyS') {
    _toggleShuffleFromUi();
    return;
  }

  // R — cycle repeat
  if (e.code === 'KeyR') {
    _renderRepeatBtn(Player.toggleRepeat());
    return;
  }

  // / — focus search
  if (e.key === '/') {
    e.preventDefault();
    document.getElementById('search-input').focus();
    return;
  }

  // V / Shift+V — the next / previous visualizer (from Off: on again); its
  // name shows for a moment at the foot of the view
  if (e.code === 'KeyV') {
    const back = !!e.shiftKey;
    loadVisualizer().then(V => (back ? V.prevMode() : V.toggleMode())).catch(() => {});
    return;
  }

  // N — show / hide the large now-playing art
  if (e.code === 'KeyN') {
    // Not under Track Info or the shortcut sheet (it would open unseen)
    if (!document.body.classList.contains('ti-open') && _shortcutsOverlay.classList.contains('hidden')) toggleNowPlayingArt();
    return;
  }

  // E — toggle EQ
  if (e.code === 'KeyE') { Equalizer.toggle(); return; }

  // Q — toggle queue
  if (e.code === 'KeyQ') { Queue.toggle(); return; }

  // I — track info
  if (e.code === 'KeyI') {
    _openNowPlayingInfo();
    return;
  }

  // X — Voices (Mute / Solo) of the playing tune
  if (e.code === 'KeyX') { _openVoices(); return; }

  // Enter — play focused track (when not in a text input).  A focused native
  // button or link keeps Enter: it activates that control (preventing it here
  // made every <button> — player bar, sidebar, the search operator chips —
  // unusable from the keyboard).
  if (e.code === 'Enter') {
    if (t && typeof t.closest === 'function' && t.closest('button, a[href], summary')) return;
    e.preventDefault();
    Library.playFocused();
    return;
  }

  // J / K — navigate tracks down / up in library.  A button still focused
  // from an earlier click lets go, so the Enter that follows plays the track
  // (Enter on a focused button activates the button — see above).
  if (e.code === 'KeyJ' || e.code === 'KeyK') {
    if (t && typeof t.closest === 'function' && t.closest('button, a[href], summary')) t.blur();
    Library.navigateTrack(e.code === 'KeyJ' ? 1 : -1);
    return;
  }

  // A — add focused track to queue
  if (e.code === 'KeyA') { Library.addFocusedToQueue(); return; }

  // H — toggle history view
  if (e.code === 'KeyH') {
    _deactivateAllNav();
    const li = document.querySelector('#nav-smart li[data-view="history"]');
    if (li) li.classList.add('active');
    smartViews['history']();
    return;
  }

  // D — toggle duplicates view
  if (e.code === 'KeyD') {
    _deactivateAllNav();
    const li = document.querySelector('#nav-smart li[data-view="duplicates"]');
    if (li) li.classList.add('active');
    smartViews['duplicates']();
    return;
  }

  // 0 — Home, 1-6 — Library views.  Alt+1..6 — Smart views (overlap-free with the
  // numeric Library shortcuts above; the Alt-namespace was empty).
  const viewKeys = { 'Digit0': 'home', 'Digit1': 'all', 'Digit2': 'artists', 'Digit3': 'album_artists', 'Digit4': 'albums', 'Digit5': 'genres', 'Digit6': 'years' };
  if (!e.altKey && viewKeys[e.code]) {
    const view = viewKeys[e.code];
    const li = document.querySelector(`#nav-library li[data-view="${view}"]`);
    // (through its entry, as a click: the highlight, aria-current and
    // sb_last_view follow — "Open on: The last view" restores it; Home's
    // keyboard lands in the pane — PLAN §3.5)
    if (li) {
      li.click();
      if (view === 'home') document.getElementById('content')?.focus({ preventScroll: true });
      return;
    }
    _deactivateAllNav();
    if (views[view]) views[view]();
    return;
  }
  const smartKeys = {
    'Digit1': 'history',        // Alt+1
    'Digit2': 'most-played',    // Alt+2
    'Digit3': 'recently-added', // Alt+3
    'Digit4': 'top-rated',      // Alt+4
    'Digit5': 'unplayed',       // Alt+5
    'Digit6': 'duplicates',     // Alt+6
  };
  if (e.altKey && !e.metaKey && !e.ctrlKey && smartKeys[e.code]) {
    const view = smartKeys[e.code];
    e.preventDefault();
    const li = document.querySelector(`#nav-smart li[data-view="${view}"]`);
    if (li) { li.click(); return; }       // (as a click: sb_last_view follows)
    _deactivateAllNav();
    if (smartViews[view]) smartViews[view]();
    return;
  }
});

// ── Startup: fetch UI config, distribute alias map & toggle ────────────────────
// (the boot's one ui-config answer: window.__sbConfigP, asked for after sign-in)
(async () => {
  try {
    const cfg = await window.__sbConfigP;
    window.__sbConfig = { ...window.__sbConfig, ...cfg };
    // Multi-room's ⋯ menu item, while this run serves it
    paintMultiroomEntries(multiroomOn(cfg), [document.getElementById('hdr-more-multiroom')]);
    // The Cast key (player bar, ⋯ fold menu), while this run serves Cast
    paintCastEntries(castOn(cfg));

    // Distribute alias map & expose toggle to Library module
    Library.setAliasMap(cfg.folder_aliases || {});
    Library.setExposeLocalFiles(cfg.expose_local_files !== false);
  } catch (_) { /* Store not ready — ignore */ }
  // "Tracks on unavailable drives": the player skips from the first track.
  Offline.init({ mode: (window.__sbConfig || {}).offline_tracks,
                 unplayable: (window.__sbConfig || {}).unplayable_tracks,
                 skipShort: (window.__sbConfig || {}).skip_short_tunes,
                 placeholders: (window.__sbConfig || {}).tune_placeholders });
})();

// ── Startup intro animation ───────────────────────────────────────────────────
// Settings › Library options "Show the logo when the page opens"; never under reduced
// motion; any key, pointer press or wheel ends it at once (startup_intro.js).
(async () => {
  // (no ui-config answer within 8 s: no logo, and the guide is not held up)
  let cfg = null;
  try {
    cfg = await Promise.race([window.__sbConfigP,
      new Promise((_, rej) => setTimeout(() => rej(new Error('timeout')), 8000))]);
  } catch (_) { /* no logo */ }
  // (a page opened at a Settings address goes straight to Settings)
  if (_bootSettingsLink || !introWanted(cfg, window)) { _maybeShowFirstRunWelcome(cfg); return; }

  const overlay = document.createElement('div');
  overlay.id = 'sb-intro-overlay';
  overlay.innerHTML = `
    <div id="sb-intro-logo">
      <span class="sb-intro-icon">
        <span class="sb-intro-icon-glow">🔊</span><span class="sb-intro-icon-top">🔊</span>
      </span>
      <div class="sb-intro-title-wrap">
        <span class="sb-intro-text">SoniqBoom</span>
        <span class="sb-intro-byline">by S.F.Cyris</span>
        <canvas class="sb-intro-electric"></canvas>
      </div>
    </div>`;
  document.body.appendChild(overlay);

  // Ends the logo — at the end of its run, or early on the first input.  The
  // pauses below return at once then, and the run stops after each.
  let ended = false;
  let _elecRaf = 0;
  const _wakers = new Set();
  const pause = (ms) => new Promise((res) => {
    const wake = () => { clearTimeout(t); _wakers.delete(wake); res(); };
    const t = setTimeout(wake, ms);
    _wakers.add(wake);
  });
  let disarm = () => {};
  const end = () => {
    if (ended) return;
    ended = true;
    disarm();
    cancelAnimationFrame(_elecRaf);
    for (const wake of [..._wakers]) wake();
    overlay.remove();
    // (the guide opens in the next task: a click that ended the logo has its
    // mousedown focus handling still to come, which would take the focus off it)
    setTimeout(_maybeShowFirstRunWelcome, 0);
  };
  disarm = armIntroDismiss(window, end);

  const logo = overlay.querySelector('#sb-intro-logo');
  const titleWrap = overlay.querySelector('.sb-intro-title-wrap');
  const elCanvas  = overlay.querySelector('.sb-intro-electric');

  // ── Electric arc animation ──────────────────────────────────────────────
  function _initElectric() {
    const dpr = window.devicePixelRatio || 1;
    const rect = titleWrap.getBoundingClientRect();
    elCanvas.width  = rect.width  * dpr;
    elCanvas.height = rect.height * dpr;
    elCanvas.style.width  = rect.width  + 'px';
    elCanvas.style.height = rect.height + 'px';
    const ctx = elCanvas.getContext('2d');
    ctx.scale(dpr, dpr);

    const W = rect.width, H = rect.height;
    const arcs = [];          // active arcs

    function spawnArc() {
      // Start from a random point along the text area
      const x = Math.random() * W;
      const y = Math.random() * H * 0.75;    // bias toward the title text
      const len = 20 + Math.random() * 60;   // arc length in px
      const angle = (Math.random() - 0.5) * 1.2;  // mostly horizontal
      const segs = 4 + Math.floor(Math.random() * 6);
      const points = [{ x, y }];
      for (let i = 1; i <= segs; i++) {
        const t = i / segs;
        const px = x + Math.cos(angle) * len * t + (Math.random() - 0.5) * 14;
        const py = y + Math.sin(angle) * len * t + (Math.random() - 0.5) * 14;
        points.push({ x: px, y: py });
      }
      arcs.push({
        points,
        life: 1.0,
        decay: 0.03 + Math.random() * 0.06,
        width: 0.5 + Math.random() * 1.5,
      });
    }

    function draw() {
      ctx.clearRect(0, 0, W, H);
      // Spawn new arcs randomly
      if (Math.random() < 0.4) spawnArc();
      if (Math.random() < 0.15) spawnArc();   // occasional double

      for (let i = arcs.length - 1; i >= 0; i--) {
        const a = arcs[i];
        a.life -= a.decay;
        if (a.life <= 0) { arcs.splice(i, 1); continue; }

        // Jitter the points slightly each frame for sizzle
        for (let j = 1; j < a.points.length - 1; j++) {
          a.points[j].x += (Math.random() - 0.5) * 3;
          a.points[j].y += (Math.random() - 0.5) * 3;
        }

        ctx.save();
        ctx.globalAlpha = a.life;
        // Outer glow
        ctx.strokeStyle = 'rgba(107,200,240,0.6)';
        ctx.lineWidth = a.width + 3;
        ctx.shadowColor = 'rgba(107,200,240,0.8)';
        ctx.shadowBlur = 12;
        ctx.beginPath();
        ctx.moveTo(a.points[0].x, a.points[0].y);
        for (let j = 1; j < a.points.length; j++) ctx.lineTo(a.points[j].x, a.points[j].y);
        ctx.stroke();
        // Bright white core
        ctx.strokeStyle = 'rgba(255,255,255,0.9)';
        ctx.lineWidth = a.width;
        ctx.shadowColor = '#fff';
        ctx.shadowBlur = 4;
        ctx.beginPath();
        ctx.moveTo(a.points[0].x, a.points[0].y);
        for (let j = 1; j < a.points.length; j++) ctx.lineTo(a.points[j].x, a.points[j].y);
        ctx.stroke();
        ctx.restore();
      }
    }
    return draw;
  }

  try {
    // Blurred backdrop from the start
    overlay.style.backdropFilter = 'blur(18px)';
    overlay.style.webkitBackdropFilter = 'blur(18px)';

    // Fade in
    await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
    if (ended) return;
    logo.style.transition = 'opacity 0.25s ease';
    logo.style.opacity = '1';
    await pause(300);
    if (ended) return;

    // Start electric arcs once visible
    const drawElectric = _initElectric();
    const _elecLoop = () => { if (ended) return; drawElectric(); _elecRaf = requestAnimationFrame(_elecLoop); };
    _elecLoop();

    // Hold for 2 s with electricity
    await pause(2000);
    if (ended) return;

    // Enlarge to 400% + fade out in 1 s, while blur dissolves to 0
    overlay.style.transition = 'backdrop-filter 1s ease-out, -webkit-backdrop-filter 1s ease-out';
    overlay.style.backdropFilter = 'blur(0px)';
    overlay.style.webkitBackdropFilter = 'blur(0px)';
    logo.style.transition = 'transform 1s cubic-bezier(0.2,0,0.8,1), opacity 1s ease-out';
    logo.style.transform = 'scale(4)';
    logo.style.opacity = '0';
    await pause(1000);
  } catch (_) { /* (the page as it is) */ }
  end();
})();

// ── Init ──────────────────────────────────────────────────────────────────────
// Skip the default All-Tracks render when a non-'all' view is being restored
// above — otherwise showAll()'s async windowed render races and overwrites the
// restored view (e.g. Scene groups) with a track list.
if (!_bootRestoreView) Library.showAll();
FolderTree.refresh();
// Populate the sidebar playlist list on startup.  Without this, the sidebar
// only rendered once the user opened the right-hand playlist panel (which
// calls Playlist.refresh() internally).
Playlist.refresh();
connectWS();
// One-shot check: if a scan was already running when the page opened,
// the WebSocket will deliver progress events to keep the UI in sync.
fetch('/api/library/scan/status').then(r => r.json()).then(s => {
  // (not for a scan that sends no progress — the folder watcher's, a share's
  // freshness poll: no frame of it would turn the spinner off)
  if ((s.running && !s.silent) || s.embedding) FolderTree.setScanActive(true);
}).catch(() => {});

// Warm the visualizer module off the critical path.  Its module body owns
// the Player hooks that auto-start the canvas with playback, so it must be
// resident before (or shortly after) the first play — the reconcile call
// covers the race where playback began while the import was in flight.
_ric(() => {
  loadVisualizer({ quiet: true }).then(V => { if (Player.playing) V.start(); }).catch(() => {});
});

// Belt-and-suspenders for a RADIO-ONLY session: the visualizer's own
// statechange/trackchange auto-start hooks live INSIDE the lazy module, so they
// only fire once it has loaded.  The deferred warm above may not have run yet
// (idle starvation under a big library) and — unlike the library views — the
// stations view has no local-track play to trigger the import.  So load + start
// on the FIRST play of any kind; the lazy import is cached, and V.start() is
// idempotent with the module's own hook.  This makes a station rendered the
// visualizer without a library track having been played first.
Player.on('statechange', ({ playing }) => {
  if (playing) loadVisualizer({ quiet: true }).then(V => V.start()).catch(() => {});
});

