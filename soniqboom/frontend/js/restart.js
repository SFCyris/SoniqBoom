// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * restart.js — Client-side UX for the /api/admin/restart endpoint.
 *
 * Flow:
 *   1.  Show a full-screen overlay and set document.title so the Dock /
 *       window wrapper shows "Restarting…".
 *   2.  Decide whether to keep playing:
 *        - If the audio buffer has > FADE_THRESHOLD seconds of lead time,
 *          let playback continue silently; the browser will coast across
 *          the outage from its own buffer.
 *        - Otherwise fade audio out, park the element with its src intact,
 *          and surface "Restarting — will continue playing when restart
 *          completed." in the overlay.
 *   3.  Poll /api/health until the NEW server answers (``_pollUntilHealthy``):
 *       the old one keeps answering for a while after the restart's reply
 *       (0.4 s, plus a journal drain of up to 15 s, plus the stop), so an
 *       answer counts only when its ``started`` differs from the old run's
 *       (``since``, from the restart's reply), after the server was seen down,
 *       or (an upgrade) when it reports the new ``version``.  Meanwhile the
 *       overlay shows the phase, the seconds so far and — with ``expectMs``,
 *       the last start's duration — a bar (capped at 95 %).  No give-up of
 *       its own: past 3× the estimate (or 3 min) it says it keeps trying and
 *       offers Reload; the old run answering 30 s with no sign of stopping
 *       is "The server didn't restart".
 *   4.  Restore document.title, dismiss the overlay; if playback was
 *       paused/faded, resume streaming (the <audio> element re-requests
 *       byte ranges automatically) and blend back in — unless playback was
 *       stopped meanwhile (``_watchStops``: the sleep timer, "End of this
 *       track", a media-key pause, the queue cleared): then it stays
 *       stopped and only the volume the fade took goes back.
 *   While the flow faded and parked playback it owns the volume
 *   (``restartFlowHoldsVolume``): the sleep timer neither fades it nor reads
 *   the flow's writes as the listener's.
 */

import { Player } from './player.js';

const FADE_THRESHOLD = 1.0;   // seconds of remaining buffer required to avoid the fade
const FADE_MS        = 500;
const TICK_MS        = 250;   // overlay clock

let _originalTitle = '';
let _inFlight = false;

// [restart-core:begin] — no DOM, no globals but the ``env`` it is given
// (tests/js/restart_flow.test.mjs runs this region as is).
const HEALTH_URL         = '/api/health';
const POLL_INITIAL       = 500;     // ms, let the server breathe before first poll
const POLL_INTERVAL      = 750;     // ms between health probes
const POLL_SLOW_AFTER    = 180000;  // past 3 min: a probe every …
const POLL_SLOW_INTERVAL = 2000;    // … 2 s
const PROBE_TIMEOUT      = 5000;    // a probe that hangs counts as unknown (neither up nor down)
const NOT_RESTARTED_MS   = 30000;   // the old run still answering this long: it didn't restart
const START_EXTRA_MS     = 2000;    // the estimate: the last start + loading the code (measured ~2 s)
const STILL_MIN_MS       = 30000;   // "still starting" no sooner than this …
const STILL_MAX_MS       = 180000;  // … and no later

// When the overlay says "still starting" (3× the estimate, within 30 s–3 min).
function _stillAfter(expectMs) {
  if (!(expectMs > 0)) return STILL_MAX_MS;
  return Math.min(STILL_MAX_MS, Math.max(STILL_MIN_MS, 3 * (expectMs + START_EXTRA_MS)));
}

// The bar's share (0–95 %) ``elapsed`` ms into the start (from when the
// server was first seen down); null: no estimate.
function _progressPct(elapsed, expectMs) {
  if (!(expectMs > 0)) return null;
  return Math.min(95, Math.max(0, 100 * elapsed / (expectMs + START_EXTRA_MS)));
}

// One probe: { up: false } (refused, or an error answer: the restart's 503),
// { up: true, started, version } (a 200 with its body), or { up: null } —
// unknown: no answer within PROBE_TIMEOUT, or a 200 whose body didn't arrive
// whole (a busy or stopping server is not a server seen down).
async function _probe(env) {
  const ctl = typeof AbortController === 'function' ? new AbortController() : null;
  let timedOut = false;
  const timer = ctl ? env.setTimer(() => { timedOut = true; ctl.abort(); }, PROBE_TIMEOUT) : null;
  try {
    const res = await env.fetch(HEALTH_URL, { cache: 'no-store', credentials: 'same-origin',
                                              ...(ctl ? { signal: ctl.signal } : {}) });
    if (!res.ok) return { up: false };
    const body = await res.json().catch(() => null);
    if (!body || typeof body !== 'object') return { up: null };
    return { up: true, started: body.started ?? null, version: body.version ?? null };
  } catch {
    return { up: timedOut ? null : false };
  } finally {
    if (timer != null) env.clearTimer(timer);
  }
}

// Poll until the restarted server answers.  ``since``: the old run's
// ``started`` (the restart's reply; without one, the first ``started``
// answered before the server was seen down — the old run's, since a start
// takes seconds); ``version``: the version an upgrade brings; ``timeoutMs``
// > 0: give up after that long (the upgrade's 15 min), else never.  An
// answer counts as "back" with a ``started`` other than ``since``, or —
// for a caller not shown ``started`` — after the server was seen down or
// with ``version``.  ``requireDown`` is accepted for the older callers (the
// old run's answers never count).  ``onState({phase, elapsed})`` on every
// probe — phase "stopping" (the old run answers), "starting" (refused) —
// and a final one with the outcome.  Resolves to "back", "timeout" or —
// without ``timeoutMs`` — "not-restarted": the old run still answering
// ``NOT_RESTARTED_MS`` after its first answer (its stop takes 18 s at most:
// 0.4 s + telling the pages 2.5 s + the journal drain 15 s).
async function _pollUntilHealthy({ since = null, version = null, timeoutMs = 0,
                                   onState = null } = {}, env) {
  const t0 = env.now();
  const deadline = timeoutMs > 0 ? t0 + timeoutMs : Infinity;
  let sawDown = false;
  let oldSince = null;   // when the old run first answered (``since`` seen)
  let phase = 'stopping';
  const tell = (p) => { try { onState?.({ phase: p, elapsed: env.now() - t0 }); } catch { /* UI only */ } };
  tell(phase);
  await env.sleep(POLL_INITIAL);
  while (env.now() < deadline) {
    const r = await _probe(env);
    if (r.up === false) {
      sawDown = true;
      phase = 'starting';
    } else if (r.up) {
      if (since == null && r.started != null && !sawDown) since = r.started;
      if (since != null && r.started != null) {
        // This caller sees ``started``: it alone tells the runs apart.
        if (r.started !== since) { tell('back'); return 'back'; }
        phase = 'stopping';
        if (oldSince == null) oldSince = env.now();
        if (!(timeoutMs > 0) && env.now() - oldSince >= NOT_RESTARTED_MS) {
          tell('not-restarted');
          return 'not-restarted';
        }
      } else if (sawDown || (version && r.version === version)) {
        tell('back');
        return 'back';
      }
    }
    tell(phase);
    const elapsed = env.now() - t0;
    await env.sleep(elapsed >= POLL_SLOW_AFTER ? POLL_SLOW_INTERVAL : POLL_INTERVAL);
  }
  tell('timeout');
  return 'timeout';
}

// After a restart that faded playback out: what becomes of the parked
// element.  ``before``: { trackId, src } when it was parked; ``now``:
// { trackId, src, paused, stopped } once the server is back.  'reopen': the
// same track is still parked there — its source is opened again where it
// was; 'volume': playback was stopped during the outage (``stopped``: the
// sleep timer, "End of this track"), another track was chosen meanwhile
// (Next, a media key), the queue was cleared (no source), or something plays
// already — only the volume goes back.
function _fadedResume(before, now) {
  if (!before || !before.src || !now) return 'volume';
  if (now.stopped) return 'volume';
  if (!now.paused) return 'volume';
  if ((now.trackId || '') !== (before.trackId || '')) return 'volume';
  if ((now.src || '') !== before.src) return 'volume';
  return 'reopen';
}

// The volume the fade took, once the server is back and the parked track is
// not opened again: ``saved`` (the volume before the fade) — unless someone
// else set it since the fade left it at ``own`` (the sleep timer, stopping
// during the outage, put the listener's volume back): then it stays.
function _volumeBack(saved, own, current) {
  return Math.abs((Number(current) || 0) - own) < 0.002 ? saved : current;
}
// [restart-core:end]

// [restart-stops:begin] — what stops playback while the server is away:
// the flow does not start it again then.  Watched from the flow's start to
// its end: the element pausing — not at a track's natural end ('stopatend'
// says when "End of this track" stopped there) and not the flow's own park
// (``skipNext()`` right before it), nor the pause of a switch to another
// track (Next from the media keys: the Player names the new track before
// the 'pause' event) — and the Player's 'stopatend' and 'pausenow' (the
// sleep timer's stop: on the element the flow parked there is no 'pause' to
// see).  ``onStop``: told once.  ``end()`` ends the watch.
// (tests/js/restart_stops.test.mjs runs the flow with it.)
function _watchStops(audio, player, onStop = null) {
  const w = { stopped: false };
  let live = true, skip = false;
  let track = player.currentTrackId || null;
  const stop = () => {
    if (!live || w.stopped) return;
    w.stopped = true;
    try { onStop?.(); } catch { /* UI only */ }
  };
  const onPause = () => {
    if (skip) { skip = false; return; }
    if (audio.ended) return;
    const now = player.currentTrackId || null;
    if (now && now !== track) { track = now; return; }    // (another track starts)
    stop();
  };
  audio.addEventListener('pause', onPause);
  // (Player.on has no off: these stay, inert, once the watch ends)
  player.on('stopatend', stop);
  player.on('pausenow', stop);
  w.skipNext = () => { skip = true; };
  w.end = () => { live = false; audio.removeEventListener('pause', onPause); };
  return w;
}
// [restart-stops:end]

const _env = {
  fetch: (...a) => fetch(...a),
  now: () => Date.now(),
  sleep: (ms) => new Promise((r) => setTimeout(r, ms)),
  setTimer: (fn, ms) => setTimeout(fn, ms),
  clearTimer: (id) => clearTimeout(id),
};

// ── DOM ─────────────────────────────────────────────────────────────────────

// [restart-keys:begin] — the overlay owns the keyboard while it is up
// (role="alertdialog", aria-modal): no key reaches the page behind it —
// Settings' Escape, the player's and the lists' shortcuts.  Tab stays in the
// card; Enter / Space press its own button (Reload / Close); Escape presses
// Close once the restart failed.  Browser keys (with ⌘ / Ctrl / Alt, F5) keep
// their default.  A dialog shown above it (the sign-in card, the password
// dialog) keeps its own keys.  Heard first: on the window, in the capture
// phase.  (tests/js/restart_seam.test.mjs runs this region as is.)
const _OVERLAY_SWALLOW = new Set([' ', 'Spacebar', 'Enter', 'Escape', 'ArrowUp', 'ArrowDown',
  'ArrowLeft', 'ArrowRight', 'PageUp', 'PageDown', 'Home', 'End', 'Backspace', 'Delete']);
function _overlayKeyGuard(e, overlay) {
  if (!overlay || !overlay.classList.contains('visible')) return false;
  const t = e.target;
  if (t && typeof t.closest === 'function' && !overlay.contains?.(t)
      && t.closest('#auth-overlay, #password-dialog')) return false;
  e.stopImmediatePropagation();
  const action = overlay.querySelector('#restart-actions:not([hidden]) .restart-action');
  if (e.key === 'Tab') {
    e.preventDefault();
    try { (action || overlay.querySelector('.restart-card'))?.focus({ preventScroll: true }); } catch { /* ignore */ }
    return true;
  }
  if (e.metaKey || e.ctrlKey || e.altKey) return true;
  if (e.key === 'Escape') {
    e.preventDefault();
    if (action && overlay.classList.contains('is-failed')) action.click();
    return true;
  }
  if (action && e.target === action && (e.key === 'Enter' || e.key === ' ')) return true;
  if (_OVERLAY_SWALLOW.has(e.key)) e.preventDefault();
  return true;
}
// [restart-keys:end]

function _ensureOverlay() {
  let el = document.getElementById('restart-overlay');
  if (el) return el;

  el = document.createElement('div');
  el.id = 'restart-overlay';
  el.setAttribute('role', 'alertdialog');
  el.setAttribute('aria-modal', 'true');
  el.setAttribute('aria-labelledby', 'restart-title');
  el.setAttribute('aria-describedby', 'restart-phase');
  el.innerHTML = `
    <div class="restart-card" tabindex="-1">
      <div class="restart-spinner" aria-hidden="true"></div>
      <div class="restart-title" id="restart-title">Restarting SoniqBoom…</div>
      <div class="restart-phase" id="restart-phase" role="status" aria-live="polite"></div>
      <div class="restart-clock" id="restart-clock" aria-hidden="true"></div>
      <div class="restart-bar" id="restart-bar" role="progressbar" aria-label="Restart progress"
           aria-valuemin="0" aria-valuemax="100"><div class="restart-bar-fill"></div></div>
      <div class="restart-subtitle" id="restart-subtitle" role="status" aria-live="polite">
        The server is coming back online.
      </div>
      <div class="restart-actions" id="restart-actions" hidden></div>
    </div>
  `;
  document.body.appendChild(el);
  window.addEventListener('keydown', (e) => { _overlayKeyGuard(e, el); }, true);
  return el;
}

function _setSubtitle(text) {
  const s = document.getElementById('restart-subtitle');
  if (s) s.textContent = text;
}

function _setText(id, text) {
  const el = document.getElementById(id);
  if (el && el.textContent !== text) el.textContent = text;
}

// The bar: ``pct`` 0–95, or null (no estimate: an indeterminate sweep).
function _setBar(pct, failed = false) {
  const bar = document.getElementById('restart-bar');
  if (!bar) return;
  bar.classList.toggle('is-indeterminate', pct == null && !failed);
  bar.classList.toggle('is-failed', failed);
  // (a failed restart's red bar is decoration: the title says it)
  if (failed) bar.setAttribute('aria-hidden', 'true'); else bar.removeAttribute('aria-hidden');
  const fill = bar.firstElementChild;
  if (pct == null) {
    bar.removeAttribute('aria-valuenow');
    if (fill) fill.style.width = failed ? '100%' : '';
  } else {
    bar.setAttribute('aria-valuenow', String(Math.round(pct)));
    if (fill) fill.style.width = `${pct.toFixed(1)}%`;
  }
}

// One button in the card's action row (Reload / Close); focused.
function _setAction(label, onClick) {
  const row = document.getElementById('restart-actions');
  if (!row) return;
  row.replaceChildren();
  const b = document.createElement('button');
  b.type = 'button';
  b.className = 'restart-action';
  b.textContent = label;
  b.addEventListener('click', onClick);
  row.appendChild(b);
  row.hidden = false;
  try { b.focus({ preventScroll: true }); } catch { /* ignore */ }
}

function _resetOverlay(overlay, expectMs) {
  overlay.classList.remove('is-failed');
  _setText('restart-title', 'Restarting SoniqBoom…');
  _setText('restart-phase', '');
  _setText('restart-clock', '');
  _setBar(expectMs ? 0 : null);
  const row = document.getElementById('restart-actions');
  if (row) { row.replaceChildren(); row.hidden = true; }
}

// ── Audio helpers ───────────────────────────────────────────────────────────

function _bufferedAhead(audio) {
  try {
    const b = audio.buffered;
    const t = audio.currentTime;
    for (let i = 0; i < b.length; i++) {
      if (t >= b.start(i) && t <= b.end(i)) return b.end(i) - t;
    }
  } catch { /* ignore */ }
  return 0;
}

// Resolves true once at ``to``; false when another writer set the volume
// meanwhile (the sleep timer's stop putting the listener's volume back): the
// fade stops there and leaves it.
function _fadeVolume(audio, to, ms) {
  return new Promise(resolve => {
    const from = audio.volume;
    const steps = Math.max(1, Math.round(ms / 16));
    let i = 0, last = from;
    const id = setInterval(() => {
      if (Math.abs(audio.volume - last) >= 0.002) { clearInterval(id); resolve(false); return; }
      i++;
      last = from + (to - from) * (i / steps);
      audio.volume = last;
      if (i >= steps) { clearInterval(id); resolve(true); }
    }, 16);
  });
}

// ── Public entry point ──────────────────────────────────────────────────────

/** Is a restart flow (its overlay) running now? */
export function restartFlowBusy() { return _inFlight; }

/** Does the restart flow own the volume now (it faded playback out, parked
 *  it, and puts the volume back when it ends)?  The sleep timer neither
 *  fades nor reads the volume then. */
export function restartFlowHoldsVolume() { return _inFlight && _holdsVolume; }
let _holdsVolume = false;

// (app.js's sleep timer asks without loading this module: window.SoniqBoomRestart)
if (typeof window !== 'undefined') {
  window.SoniqBoomRestart = { busy: restartFlowBusy, holdsVolume: restartFlowHoldsVolume };
}

/**
 * Begin the restart flow.  Call *after* you have already POSTed to
 * /api/admin/restart — the overlay is decoupled from the HTTP request so
 * the caller can surface request errors separately.
 *
 * @param {{since?: number|null, expectMs?: number|null, timeoutMs?: number,
 *          requireDown?: boolean, version?: string|null, resume?: boolean}} [opts]
 *   ``since`` / ``expectMs``: the restart reply's ``started`` and
 *   ``last_start_ms``; ``version``: the version an upgrade brings;
 *   ``timeoutMs`` > 0: give up (and reload) after that long — see
 *   ``_pollUntilHealthy``; ``resume`` false: leave playback paused when back
 *   (the caller reloads the page).
 * @returns {Promise<boolean>}  true once the restarted server answers; false
 *   when it didn't restart, on a timeout, or while another flow runs.
 */
export async function runRestartFlow(opts = {}) {
  if (_inFlight) return false;
  _inFlight = true;

  const expectMs = opts.expectMs > 0 ? opts.expectMs : null;
  const overlay = _ensureOverlay();
  _resetOverlay(overlay, expectMs);
  overlay.classList.add('visible');
  // The dialog takes the focus (given back by Close).
  const focusBefore = document.activeElement;
  try { overlay.querySelector('.restart-card')?.focus({ preventScroll: true }); } catch { /* ignore */ }

  _originalTitle = document.title;
  document.title = 'Restarting — SoniqBoom';

  const audio = Player.audio;
  const wasPlaying = !audio.paused;
  const aheadAtStart = _bufferedAhead(audio);
  // Stopped while the server is away (the sleep timer, "End of this track",
  // a pause from the media keys, the queue cleared): it stays stopped.
  const stops = _watchStops(audio, Player,
    () => { if (wasPlaying) _setSubtitle('Playback stopped. The server is coming back online.'); });

  let faded = false;
  let volumeTaken = false;   // another writer set the volume during the flow's fade
  let savedVolume = audio.volume;
  let resumeSrc = null;
  let resumeTime = 0;
  let resumeTrack = null;

  // The phase line, the clock, the bar and the tab title — from the poll's
  // state and a 250 ms clock between probes.
  const t0 = Date.now();
  let phase = 'stopping';
  let tDown = null;      // when the server was first seen down: the start's clock
  let still = false;
  const stillAt = _stillAfter(expectMs);
  const render = () => {
    const ms = Date.now() - t0;
    const secs = Math.floor(ms / 1000);
    _setText('restart-phase', phase === 'stopping' ? 'Stopping the server…' : 'Starting the server…');
    _setText('restart-clock', expectMs
      ? `${secs} s (the last start took about ${Math.max(1, Math.round(expectMs / 1000))} s)`
      : `${secs} s`);
    _setBar(tDown == null ? (expectMs ? 0 : null) : _progressPct(Date.now() - tDown, expectMs));
    document.title = `Restarting… ${secs} s — SoniqBoom`;
    if (!still && ms >= stillAt) {
      still = true;
      _setSubtitle('Still starting — this page reconnects by itself.');
      _setAction('Reload', () => window.location.reload());
    }
  };
  render();
  const clock = setInterval(render, TICK_MS);

  if (wasPlaying && aheadAtStart < FADE_THRESHOLD) {
    // Not enough buffer to coast — fade out, remember where we were, and
    // park the <audio> element so it doesn't spam failing requests while
    // the server is down.
    _setSubtitle('Restarting — will continue playing when restart completed.');
    savedVolume = audio.volume;
    resumeSrc = audio.currentSrc || audio.src || null;
    resumeTime = audio.currentTime || 0;
    resumeTrack = Player.currentTrackId || null;
    _holdsVolume = true;
    volumeTaken = !(await _fadeVolume(audio, 0, FADE_MS));
    if ((Player.currentTrackId || null) === resumeTrack && (audio.currentSrc || audio.src || null) === resumeSrc) {
      if (!audio.paused) { stops.skipNext(); try { audio.pause(); } catch { /* ignore */ } }
      faded = true;
    } else {
      // The track ended during the fade and the next one began (or playback
      // stopped there): nothing to park — what plays goes on, at its volume.
      if (!volumeTaken) audio.volume = savedVolume;
      _holdsVolume = false;
    }
  } else if (wasPlaying) {
    _setSubtitle(`Playback will continue (${aheadAtStart.toFixed(1)} s buffered).`);
  } else {
    _setSubtitle('The server is coming back online.');
  }

  const outcome = await _pollUntilHealthy({
    since: opts.since ?? null, version: opts.version ?? null, timeoutMs: opts.timeoutMs || 0,
    onState: (st) => {
      if (st.phase !== 'stopping' && st.phase !== 'starting') return;
      phase = st.phase;
      if (phase === 'starting' && tDown == null) tDown = Date.now();
    },
  }, _env);
  clearInterval(clock);

  if (outcome === 'timeout') {
    stops.end();
    _setSubtitle('Restart is taking longer than expected — reloading.');
    document.title = _originalTitle || document.title;
    setTimeout(() => window.location.reload(), 1500);
    _holdsVolume = false;
    _inFlight = false;
    return false;
  }

  if (opts.resume === false && outcome === 'back') {
    /* the caller reloads the page */
  } else if (faded && _fadedResume(
    { trackId: resumeTrack, src: resumeSrc },
    { trackId: Player.currentTrackId || null, src: audio.currentSrc || audio.src || '',
      paused: audio.paused, stopped: stops.stopped }) === 'reopen') {
    try {
      // Re-assigning src forces the element to re-open the connection.
      audio.src = resumeSrc;
      audio.currentTime = resumeTime;
      audio.volume = 0;
      await audio.play().catch(() => {});
      await _fadeVolume(audio, savedVolume, FADE_MS);
    } catch { /* fall through — user can tap play */ }
  } else if (faded) {
    // Stopped meanwhile, another track chosen, or the queue cleared: that is
    // left as it is — only the volume the fade took goes back (unless the
    // sleep timer's stop already put the listener's back).
    if (!volumeTaken) audio.volume = _volumeBack(savedVolume, 0, audio.volume);
  } else if (wasPlaying && !stops.stopped && !(audio.ended && !audio.error)
             && (typeof audio.getAttribute === 'function' ? audio.getAttribute('src') : audio.src)) {
    // Buffer carried us through — nothing to do, but nudge playback just in
    // case the element stalled during the outage.  (Not an element that
    // reached its end — the queue ran out meanwhile: play() would start it
    // over — nor one with no source.  Firefox ends a stream cut by the
    // outage with a network error: that one is nudged.)
    try { await audio.play().catch(() => {}); } catch { /* ignore */ }
  }
  stops.end();
  _holdsVolume = false;

  document.title = _originalTitle || document.title;

  if (outcome === 'not-restarted') {
    // The old run kept answering: say so; Close puts the page back.
    overlay.classList.add('is-failed');
    _setText('restart-title', "The server didn't restart");
    _setText('restart-phase', 'It is still running. Try the restart again, or restart it on the server.');
    _setText('restart-clock', '');
    _setBar(null, true);
    _setSubtitle('');
    _setAction('Close', () => {
      overlay.classList.remove('visible');
      try { focusBefore?.focus?.({ preventScroll: true }); } catch { /* ignore */ }
    });
    _inFlight = false;
    return false;
  }

  overlay.classList.remove('visible');
  try { focusBefore?.focus?.({ preventScroll: true }); } catch { /* ignore */ }
  _inFlight = false;
  return true;
}
