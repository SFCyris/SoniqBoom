// SPDX-FileCopyrightText: 2026 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * voices/voices_tab.js — the Track Info panel's Voices tab: one row per voice
 * of the tune that is playing — its name, its oscilloscope, Mute and Solo.
 * The audio and the scope data: voices/mixer.js.
 *
 * The tab shows for a C64 SID, a libgme chiptune and an AdLib / OPL tune
 * (mute, solo and scopes — each family's note says how it mutes).  It works
 * on the playing tune; for another tune it says to play it.
 *
 * Scopes are a now-playing visualization: registered with the viz engine
 * (viz/engine.js, group ``nowPlaying``) — drawn only while the tab shows, the
 * page is visible and the switches are on; with them off the scopes are
 * hidden (Mute and Solo stay); with reduced motion they freeze on one frame.
 * The scope data is fetched only while they draw.
 */
import { Player } from '../player.js';
import { registerViz, vizGroupEnabled, prefersReducedMotion } from '../viz/engine.js';
import { createVoiceMixer, allMask, audibleMask } from './mixer.js';
import { voicesKind, readVoices, warmVoices, setWarmGuard, tuneKey, sameTune } from './warm.js';

const POLL_MS = 3000;
const POLL_MAX = 60;                 // ~3 minutes of "Reading the voices…" at most
const SCOPE_MS = 26;                 // the time a scope shows
const STILL_STEP_MS = 400;           // reduced motion: how often the still frame looks for its data
const STILL_MAX_MS = 900000;         // … and for how long, the page visible (then what is in stays)

export const mixer = createVoiceMixer({ player: Player });

export { voicesKind };

const _FAMILY_NOTE = {
  gme: 'Console chip (libgme): Mute and Solo play the tune again with those voices switched off inside the emulation.',
  adlib: 'AdLib / OPL (AdPlug, Nuked OPL3): Mute and Solo play the tune again without those FM channels in the mix.',
  sid: 'C64 SID (sidplayfp): Mute and Solo play the tune again with those voices switched off; the SID’s filter and mixer act on the voices left. The muted render picks up where the tune plays and lines up with the saved one, unless the server’s sidplayfp can’t fix the C64’s power-on delay: then it can sit a few milliseconds from it. A tune for two or three SID chips has three voices per chip.',
};

export function mountVoicesTab({ overlay, tabBtn, pane, tabInfo }) {
  if (!overlay || !tabBtn || !pane) return null;
  pane.setAttribute('role', 'tabpanel');
  pane.setAttribute('aria-labelledby', tabBtn.id);
  pane.tabIndex = 0;
  pane.innerHTML = `
    <div class="ti-voices">
      <div class="ti-voices-head">
        <span class="ti-voices-status" aria-live="polite"></span>
        <button type="button" class="ti-voices-reset" hidden>All voices</button>
      </div>
      <div class="ti-voices-list" role="group" aria-label="Voices"></div>
      <p class="ti-voices-note"></p>
    </div>`;
  const statusEl = pane.querySelector('.ti-voices-status');
  const resetBtn = pane.querySelector('.ti-voices-reset');
  const listEl = pane.querySelector('.ti-voices-list');
  const noteEl = pane.querySelector('.ti-voices-note');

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

  function setStatus(t) { statusEl.textContent = t || ''; }

  function syncTab() {
    const kind = voicesKind(shownTrack);
    tabBtn.hidden = !kind;
    if (!kind && active && tabInfo) tabInfo.click();
  }

  async function loadInfo() {
    clearTimeout(pollTimer); pollTimer = null;
    const my = ++loadGen;
    const t = shownTrack;
    if (!active || !t) return;
    if (!sameTune(t, playing())) {
      render(null, 'Play this tune to mute, solo and watch its voices.');
      return;
    }
    const key = keyOf(t);
    if (key !== pollKey) { pollKey = key; polls = 0; }      // (the "not ready" count is per tune)
    if (mixer.track && keyOf(mixer.track) === key && mixer.info && infoKey === key) {
      // (a redraw of the panel: rows already up for this tune stay — the
      // scopes keep drawing, Mute / Solo keep their state)
      if (info === mixer.info && rows.length) { paintButtons(); paintState(); showScopes(); }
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
      muted = 0; soloed = 0;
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
      const why = res.reason === 'not-playing' ? 'Play this tune to mute, solo and watch its voices.'
        : res.reason === 'skipped' ? 'Voice mixing is not available for this tune.'
        : 'Voice mixing is not available on this server for this tune.';
      render(null, why);
      return;
    }
    if (!sameTune(t, playing())) { render(null, 'Play this tune to mute, solo and watch its voices.'); return; }
    infoKey = key;
    muted = 0; soloed = 0;
    mixer.attach(playing(), res);
    render(res, '');
  }

  const sameNames = (a, b) => !!a && !!b && a.length === b.length && a.every((x, i) => x === b[i]);

  function render(inf, message) {
    info = inf;
    listEl.textContent = '';
    rows = [];
    resetBtn.hidden = true;
    noteEl.textContent = inf ? (_FAMILY_NOTE[inf.family] || '') + ' The saved render is never changed.' : '';
    if (!inf) { setStatus(message); showScopes(); return; }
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
        <button type="button" class="ti-voice-btn ti-voice-s" aria-pressed="false">S</button>`;
      row.querySelector('.ti-voice-name').textContent = name;
      const m = row.querySelector('.ti-voice-m');
      const s = row.querySelector('.ti-voice-s');
      m.title = `Mute ${name}`; m.setAttribute('aria-label', `Mute ${name}`);
      s.title = `Solo ${name}`; s.setAttribute('aria-label', `Solo ${name}`);
      m.addEventListener('click', () => { muted ^= (1 << v); apply(); });
      s.addEventListener('click', () => { soloed ^= (1 << v); apply(); });
      frag.appendChild(row);
      rows.push({ row, m, s, canvas: row.querySelector('.ti-voice-scope') });
      peaks[v] = 0.05;
    });
    listEl.appendChild(frag);
    paintButtons();
    paintState();
    showScopes();
  }

  function apply() {
    mixer.setAudible(audibleMask(rows.length, muted, soloed));
    paintButtons();
  }

  // ── a tune's mixer, warmed (voices/warm.js): the panel showing the playing
  // tune on another tab reads its voices ahead too; not while this tab
  // shows (it reads them itself).
  setWarmGuard(() => active);
  const warm = (t) => warmVoices(t);

  function paintButtons() {
    const heard = audibleMask(rows.length, muted, soloed);
    rows.forEach(({ row, m, s }, v) => {
      m.setAttribute('aria-pressed', muted & (1 << v) ? 'true' : 'false');
      s.setAttribute('aria-pressed', soloed & (1 << v) ? 'true' : 'false');
      row.classList.toggle('ti-voice-off', !(heard & (1 << v)));
    });
    resetBtn.hidden = !(muted || soloed);
  }

  function paintState() {
    if (!info) return;
    const st = mixer.state;
    setStatus(st === 'preparing' && mixer.audible !== allMask(rows.length)
      ? (Player.playing ? 'Preparing the mix…' : 'Muted voices play when the tune plays')
      : st === 'error' ? 'The mix could not be played — all voices are heard.'
      : st === 'on' ? 'Playing with voices muted'
      : `${rows.length} voices`);
  }

  resetBtn.addEventListener('click', () => { muted = 0; soloed = 0; apply(); });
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
  window.addEventListener('resize', () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(freshStill, 300); });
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
    shownTrack = t;
    syncTab();
    if (active) loadInfo();
    else warm(t);
  });
  overlay.addEventListener('trackinfo:tab', (e) => {
    active = e?.detail?.tab === 'voices';
    if (!active) { mixer.wantScopes(false); clearTimeout(pollTimer); }
    else { polls = 0; stillRows = null; loadInfo(); }               // (shown again: a new still frame)
    showScopes();
  });
  overlay.addEventListener('trackinfo:close', () => {
    active = false;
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
