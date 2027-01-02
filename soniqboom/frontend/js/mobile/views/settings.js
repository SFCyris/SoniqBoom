// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * settings.js — Mobile settings: server health, scan dirs (read-only) and the
 * browser-local playback preferences.  Use the desktop UI at `/` for admin
 * actions.  (The phone page is always Retro hi-fi: no Style switch here.)
 */
import { esc } from './_common.js';
import { Player } from '../../player.js';
import { Auth } from '../../auth.js';
import { Offline } from '../../offline.js';
import { multiroomOn, paintMultiroomEntries, MULTIROOM_URL } from '../../multiroom_entry.js';
import { KEEP_SCREEN_KEY, keepScreenChoice } from '../nav.js';
import { readOpenOn, writeOpenOn } from '../../open_on.js';
import { radioSession } from '../../radio_session.js';
import { phoneAppAddress, phoneTarget, renderPhoneCard } from '../../phone_card.js';
import { generateAppPassword, setAppPassword } from '../../app_password.js';

// One availability listener for whichever settings view is mounted now (a
// view mounted again replaces it, never adds another).
let _paintOffline = null;
document.addEventListener('soniqboom:availability-changed', () => { if (_paintOffline) _paintOffline(); });

export function mountSettings(root, ctx) {
  root.innerHTML = `
    <div class="m-settings">
      <div class="m-settings-section">
        <h3>Server</h3>
        <div class="m-settings-card" id="m-set-server">
          <div class="m-settings-row"><span class="label">Status</span><span class="value m-set-lamp" id="set-status" data-state="wait">Loading…</span></div>
          <div class="m-settings-row"><span class="label">Version</span><span class="value m-set-vfd" id="set-version">—</span></div>
          <div class="m-settings-row"><span class="label">Tracks</span><span class="value m-set-vfd" id="set-tracks">—</span></div>
        </div>
      </div>

      <div class="m-settings-section">
        <h3>Music Folders</h3>
        <div class="m-settings-card" id="m-set-dirs">
          <div class="m-settings-row"><span class="label">Loading…</span></div>
        </div>
      </div>

      <div class="m-settings-section">
        <h3>Library</h3>
        <div class="m-settings-card">
          <label class="m-settings-row" for="set-open-on">
            <span class="label"><span id="set-open-on-name">Open on</span>
              <small id="set-open-on-hint">What the Library shows when the app opens: Home, or the list you had open last (this browser, also on the desktop page).</small></span>
            <select id="set-open-on" class="m-settings-select"
                    aria-labelledby="set-open-on-name" aria-describedby="set-open-on-hint">
              <option value="home">Home</option>
              <option value="last">The last list</option>
            </select>
          </label>
          <label class="m-settings-row" for="set-offline-tracks">
            <span class="label"><span id="set-offline-name">Tracks on unavailable drives</span>
              <small id="set-offline-hint">Tracks whose drive or share isn’t connected. Mark: dimmed, with an “offline” badge. Hide: left out of searches and lists (playlists still show them). Show: as usual. Shuffle and the next track skip them in Mark and Hide.</small></span>
            <select id="set-offline-tracks" class="m-settings-select"
                    aria-labelledby="set-offline-name" aria-describedby="set-offline-hint">
              <option value="mark">Mark</option>
              <option value="hide">Hide</option>
              <option value="show">Show</option>
            </select>
          </label>
          <label class="m-settings-row" for="set-unplayable-tracks">
            <span class="label"><span id="set-unplayable-name">Tracks that can’t be played</span>
              <small id="set-unplayable-hint">Tracks marked “can’t play”, “corrupt” or Broken (glitched ones still play). Mark: listed with their badge. Hide: left out of searches and lists (playlists and folders still show them). Shuffle and the next track skip them either way.</small></span>
            <select id="set-unplayable-tracks" class="m-settings-select"
                    aria-labelledby="set-unplayable-name" aria-describedby="set-unplayable-hint">
              <option value="mark">Mark</option>
              <option value="hide">Hide</option>
            </select>
          </label>
        </div>
      </div>

      <div class="m-settings-section">
        <h3>Playback</h3>
        <div class="m-settings-card">
          <label class="m-settings-row" for="set-stream-quality">
            <span class="label"><span id="set-quality-name">Streaming quality</span>
              <small id="set-quality-hint">Less data on mobile data. Music files only — retro tunes and radio play as they are. From the next track.</small></span>
            <select id="set-stream-quality" class="m-settings-select"
                    aria-labelledby="set-quality-name" aria-describedby="set-quality-hint">
              <option value="">Original</option><option value="320">High · 320 kbps</option><option value="192">Normal · 192 kbps</option><option value="128">Low · 128 kbps</option><option value="96">Data saver · 96 kbps</option>
            </select>
          </label>
          <label class="m-settings-row" for="set-keep-screen">
            <span class="label"><span id="set-keep-screen-name">Keep the screen on</span>
              <small id="set-keep-screen-hint">While music plays. Otherwise the screen turns off on its own timer, and the music plays on. This browser only.</small></span>
            <select id="set-keep-screen" class="m-settings-select"
                    aria-labelledby="set-keep-screen-name" aria-describedby="set-keep-screen-hint">
              <option value="np">While Now Playing shows</option><option value="always">Always</option><option value="never">Never</option>
            </select>
          </label>
          <label class="m-settings-row" for="set-leveling">
            <span class="label"><span id="set-leveling-name">Volume leveling</span>
              <small id="set-leveling-hint">Evens out loudness between tracks: by their loudness tags, else by the loudness the server measured (SID, modules, chip tunes, untagged files). Auto: per album while an album plays in order, else per track. This browser only.</small></span>
            <select id="set-leveling" class="m-settings-select"
                    aria-labelledby="set-leveling-name" aria-describedby="set-leveling-hint">
              <option value="off">Off</option><option value="track">Per track</option><option value="album">Per album</option><option value="auto">Auto</option>
            </select>
          </label>
          <label class="m-settings-row" for="set-level-tags">
            <span class="label">Use loudness tags
              <small>Leveling by the files' ReplayGain, R128 or iTunes Sound Check tags. Off: by the loudness the server measured alone — local folders, from a file's next play; not network shares. This browser only.</small></span>
            <input type="checkbox" id="set-level-tags">
          </label>
          <label class="m-settings-row" for="set-stereo-width">
            <span class="label"><span id="set-width-name">Stereo width of retro tunes</span>
              <small id="set-width-hint">Chip, tracker and Amiga tunes. Headphones: easier on the ears. This browser only.</small></span>
            <select id="set-stereo-width" class="m-settings-select"
                    aria-labelledby="set-width-name" aria-describedby="set-width-hint">
              <option value="">Same as server</option><option value="0">Mono · 0 %</option><option value="25">25 %</option><option value="50">50 %</option><option value="60">Headphones · 60 %</option><option value="75">75 %</option><option value="100">As rendered · 100 %</option><option value="125">Wider · 125 %</option><option value="150">Wider · 150 %</option>
            </select>
          </label>
          <label class="m-settings-row" for="set-endless">
            <span class="label">Play looping tunes endlessly
              <small>Tracker, console and Amiga tunes go on through their own loop until you skip (Repeat One does this either way). This browser only.</small></span>
            <input type="checkbox" id="set-endless">
          </label>
          <label class="m-settings-row" for="set-shuffle-replay">
            <span class="label">Let shuffle repeat tracks you’ve heard
              <small>Off: each track plays once per shuffle. This browser only; takes effect the next time you turn shuffle on.</small></span>
            <input type="checkbox" id="set-shuffle-replay">
          </label>
          <label class="m-settings-row" for="set-queue-sync" id="set-queue-sync-row"${Player.queueSyncSupported === false ? ' style="display:none"' : ''}>
            <span class="label">Sync the play queue across devices
              <small>Keeps this browser’s queue on the server for your other devices and Subsonic apps, and offers to resume a newer queue saved elsewhere.</small></span>
            <input type="checkbox" id="set-queue-sync">
          </label>
          <label class="m-settings-row" for="set-autoplay">
            <span class="label">Autoplay
              <small>When the queue runs out, a radio of similar music goes on from the last track. Saved for your account: your other devices follow it.</small></span>
            <input type="checkbox" id="set-autoplay" checked>
          </label>
          <a class="m-settings-row m-set-link" id="set-multiroom" href="${MULTIROOM_URL}" style="display:none">
            <span class="label">Multi-room <small>Play in step on several devices</small></span>
            <span class="value" aria-hidden="true">›</span>
          </a>
        </div>
      </div>

      <div class="m-settings-section">
        <h3>Apps on this phone</h3>
        <div class="m-settings-card m-set-apps">
          <div class="m-set-phone-card" id="m-set-phone-card"></div>
          <form class="m-set-pw" id="m-set-pw" hidden novalidate>
            <label class="m-set-pw-field" for="set-pw-login">
              <span class="label">Your login password</span>
              <input type="password" id="set-pw-login" class="m-search-input" autocomplete="current-password" aria-describedby="set-pw-hint">
            </label>
            <small id="set-pw-hint">The apps sign in with your user name and an app password, never your login password. A new app password replaces the one before: apps signed in with it need the new one.</small>
            <div class="m-set-pw-keys">
              <button type="submit" class="m-key" id="set-pw-create">Create</button>
              <button type="button" class="m-key" id="set-pw-cancel">Cancel</button>
            </div>
            <p class="m-set-pw-msg" id="set-pw-msg" role="alert" hidden></p>
          </form>
          <div class="m-set-pw-done" id="m-set-pw-done" hidden>
            <p class="m-set-pw-lead" id="set-pw-lead" tabindex="-1">Your app password — shown only now. Enter it in the app with:</p>
            <div class="m-set-pw-row"><span class="label">Server</span><code id="set-pw-server"></code></div>
            <div class="m-set-pw-row"><span class="label">User</span><code id="set-pw-user"></code></div>
            <div class="m-set-pw-row"><span class="label">Password</span><code id="set-pw-value"></code></div>
            <div class="m-set-pw-keys">
              <button type="button" class="m-key" id="set-pw-copy">Copy password</button>
              <button type="button" class="m-key" id="set-pw-hide">Done</button>
            </div>
          </div>
        </div>
      </div>

      <div class="m-settings-section">
        <h3>About</h3>
        <div class="m-settings-card">
          <div class="m-settings-row column">
            <span class="label">Mobile UI</span>
            <span class="value">Touch-first SoniqBoom for phones and iPads. On an iPad or another large display, the Desktop site key in the top bar opens the desktop interface (admin actions, equalizer, visualizer); there, the &#128241; Phone &amp; iPad interface button in the header comes back here.</span>
          </div>
          <div class="m-settings-row column">
            <span class="label">License</span>
            <span class="value">AGPL-3.0-or-later &mdash; &copy; 2026, 2027 S.F. Cyris. SoniqBoom is intended for streaming music you already own or have the right to use.</span>
          </div>
          <div class="m-settings-row column">
            <span class="label">Source</span>
            <span class="value"><a href="https://github.com/SFCyris/SoniqBoom" target="_blank" rel="noopener noreferrer">github.com/SFCyris/SoniqBoom</a>
              <br><a id="set-source" href="https://github.com/SFCyris/SoniqBoom/releases" target="_blank" rel="noopener noreferrer">Source code of this version</a></span>
          </div>
        </div>
      </div>
    </div>
  `;

  const statusEl  = root.querySelector('#set-status');
  const versionEl = root.querySelector('#set-version');
  const tracksEl  = root.querySelector('#set-tracks');
  const dirsCard  = root.querySelector('#m-set-dirs');
  // Same browser-local preference the desktop Settings page edits; the player
  // reads it at the next shuffle deal.
  const shufReplay = root.querySelector('#set-shuffle-replay');
  shufReplay.checked = Player.shuffleReplaysPlayed;
  shufReplay.addEventListener('change', () => Player.setShuffleReplaysPlayed(shufReplay.checked));
  // Stereo width of retro tunes and endless play (browser-local, as on the
  // desktop's Settings).
  const widthSel = root.querySelector('#set-stereo-width');
  const own = Player.stereoWidthOwn;
  if (own !== null && ![...widthSel.options].some((o) => o.value === String(own))) {
    const o = document.createElement('option');
    o.value = String(own); o.textContent = `${own} %`;
    widthSel.appendChild(o);
  }
  widthSel.value = own === null ? '' : String(own);
  widthSel.addEventListener('change', () =>
    Player.setStereoWidth(widthSel.value === '' ? null : Number(widthSel.value)));
  const endless = root.querySelector('#set-endless');
  endless.checked = Player.endlessPref;
  endless.addEventListener('change', () => Player.setEndlessPref(endless.checked));
  const quality = root.querySelector('#set-stream-quality');
  quality.value = Player.streamQuality;
  quality.addEventListener('change', () => {
    Player.setStreamQuality(quality.value);
    ctx.toast(quality.value ? `Streaming at up to ${quality.value} kbps from the next track.`
                            : 'Streaming the original files from the next track.');
  });
  // Keep the screen on while music plays: while Now Playing shows (default),
  // always, never — app.js hands it to the player (Player.setWakePolicy).
  const keepScreen = root.querySelector('#set-keep-screen');
  const readKeep = () => { try { return keepScreenChoice(localStorage.getItem(KEEP_SCREEN_KEY)); } catch (_) { return 'np'; } };
  keepScreen.value = readKeep();
  keepScreen.addEventListener('change', () => {
    try { localStorage.setItem(KEEP_SCREEN_KEY, keepScreenChoice(keepScreen.value)); } catch (_) { /* storage off */ }
    try { Player.refreshWake?.(); } catch (_) { /* older player */ }
  });
  // Volume leveling — the same browser-local mode as the desktop equalizer's.
  const leveling = root.querySelector('#set-leveling');
  leveling.value = Player.replayGainMode || 'album';
  leveling.addEventListener('change', () => Player.setReplayGainMode(leveling.value));
  const levelTags = root.querySelector('#set-level-tags');
  levelTags.checked = Player.levelTags !== false;
  levelTags.addEventListener('change', () => Player.setLevelTags?.(levelTags.checked));
  // Open on: Home / The last list (open_on.js — the browser-local
  // ``sb_open_on``, the same key the desktop page reads).
  const openOn = root.querySelector('#set-open-on');
  openOn.value = readOpenOn();
  openOn.addEventListener('change', () => { openOn.value = writeOpenOn(openOn.value); });
  const qsync = root.querySelector('#set-queue-sync');
  const qsyncRow = root.querySelector('#set-queue-sync-row');
  qsync.checked = Player.queueSync;
  qsync.addEventListener('change', () => Player.setQueueSync(qsync.checked));
  // "Tracks on unavailable drives" — a server setting (every user, like "Hide
  // duplicates"): an admin changes it here or in the desktop Settings; anyone
  // else sees what it is.
  const offSel  = root.querySelector('#set-offline-tracks');
  const offHint = root.querySelector('#set-offline-hint');
  const offHintText = offHint.textContent;
  function paintOffline() {
    const admin = !!Auth.isAdmin;
    if (Offline.mode) offSel.value = Offline.mode;
    offSel.disabled = !admin;
    offHint.textContent = admin ? offHintText : `${offHintText} Set by an admin for every user.`;
  }
  offSel.addEventListener('change', async () => {
    const want = offSel.value;
    try {
      const r = await fetch('/api/admin/settings', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ offline_tracks: want }),
      });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      await Offline.refresh();
      ctx.toast(want === 'hide' ? 'Tracks on unavailable drives are hidden.'
        : want === 'show' ? 'Tracks on unavailable drives are listed as usual.'
        : 'Tracks on unavailable drives are marked.');
    } catch (_) {
      ctx.toast('Couldn’t save the setting.', 'error');
    }
    paintOffline();
  });
  // "Tracks that can't be played" — a server setting too, beside it.
  const unSel  = root.querySelector('#set-unplayable-tracks');
  const unHint = root.querySelector('#set-unplayable-hint');
  const unHintText = unHint.textContent;
  function paintUnplayable() {
    const admin = !!Auth.isAdmin;
    if (Offline.unplayable) unSel.value = Offline.unplayable;
    unSel.disabled = !admin;
    unHint.textContent = admin ? unHintText : `${unHintText} Set by an admin for every user.`;
  }
  unSel.addEventListener('change', async () => {
    const want = unSel.value;
    try {
      const r = await fetch('/api/admin/settings', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ unplayable_tracks: want }),
      });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      await Offline.refresh();
      ctx.toast(want === 'hide' ? 'Tracks that can’t be played are hidden.'
        : 'Tracks that can’t be played are marked.');
    } catch (_) {
      ctx.toast('Couldn’t save the setting.', 'error');
    }
    paintUnplayable();
  });
  _paintOffline = () => { paintOffline(); paintUnplayable(); };
  paintOffline();
  paintUnplayable();
  Offline.refresh().finally(_paintOffline);

  // The player learns whether the server keeps a queue a few seconds after load:
  // this view may already be up by then.
  Player.on('queuesync', ({ supported }) => { qsyncRow.style.display = supported === false ? 'none' : ''; });

  // Multi-room (its own page): the row only while this server run serves it.
  const mrRow = root.querySelector('#set-multiroom');
  fetch('/api/ui-config').then((r) => (r.ok ? r.json() : null)).catch(() => null)
    .then((cfg) => paintMultiroomEntries(multiroomOn(cfg), [mrRow]));

  // Autoplay (the account's ``autoplay`` pref, through radio_session.js — the
  // desktop's Settings › Playback has the same box; the notice's Turn off
  // unticks it: ``sb:autoplay-changed``).
  const autoplay = root.querySelector('#set-autoplay');
  const paintAutoplay = () => { const RS = radioSession(); if (RS) autoplay.checked = RS.autoplay !== false; };
  autoplay.addEventListener('change', async () => {
    const RS = radioSession();
    if (!RS) return;
    const want = autoplay.checked;
    const ok = await RS.setAutoplay(want);
    if (!ok) ctx.toast('Not saved: no connection. Autoplay follows it on this page only.', 'error');
    else ctx.toast(want ? 'Autoplay on: similar music goes on when the queue runs out.'
                        : 'Autoplay off: the music stops when the queue runs out.');
  });
  document.addEventListener('sb:autoplay-changed', paintAutoplay);
  paintAutoplay();
  radioSession()?.loadPrefs?.().then(paintAutoplay, () => {});

  // Apps on this phone (phone_card.js): the server address to type into an
  // app (phoneAppAddress: the Public address, else this page's own — no QR
  // code, the card is on the phone), the Subsonic apps, and "Create an app password"
  // (app_password.js: the login password asked, the new one shown once).
  const cardEl = root.querySelector('#m-set-phone-card');
  const pwForm = root.querySelector('#m-set-pw');
  const pwLogin = root.querySelector('#set-pw-login');
  const pwMsg = root.querySelector('#set-pw-msg');
  const pwCreate = root.querySelector('#set-pw-create');
  const pwDone = root.querySelector('#m-set-pw-done');
  const pwValue = root.querySelector('#set-pw-value');
  let _target = { url: null };
  let _addr = null;
  let _pwOpener = null;
  function paintCard(cfg) {
    _target = phoneTarget({ publicUrl: cfg && cfg.public_url, origin: location.origin, isAdmin: !!Auth.isAdmin });
    _addr = phoneAppAddress({ publicUrl: cfg && cfg.public_url, origin: location.origin });
    renderPhoneCard(cardEl, {
      target: _target,
      appAddress: _addr,
      canCreatePassword: !(cfg && cfg.can_create_app_password === false),
      onCreatePassword: (btn) => {
        _pwOpener = btn;
        hidePassword();
        pwMsg.hidden = true;
        pwForm.hidden = false;
        pwLogin.value = '';
        pwLogin.focus();
      },
    });
  }
  function hidePassword() {
    pwValue.textContent = '';
    pwDone.hidden = true;
  }
  function closeForm() {
    pwLogin.value = '';
    pwForm.hidden = true;
    pwMsg.hidden = true;
    try { _pwOpener?.focus?.(); } catch (_) { /* gone */ }
  }
  pwForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (pwCreate.disabled) return;
    const login = pwLogin.value;
    if (!login) {
      pwMsg.textContent = 'Enter your login password first.';
      pwMsg.hidden = false;
      pwLogin.focus();
      return;
    }
    const pw = generateAppPassword();
    pwCreate.disabled = true;
    pwCreate.setAttribute('aria-busy', 'true');
    const r = await setAppPassword(pw, login);
    pwCreate.disabled = false;
    pwCreate.removeAttribute('aria-busy');
    if (!r.ok) {
      pwMsg.textContent = r.status === 403 ? 'That login password is not right.' : (r.error || 'Could not save the app password.');
      pwMsg.hidden = false;
      pwLogin.select?.();
      return;
    }
    pwLogin.value = '';
    pwForm.hidden = true;
    pwMsg.hidden = true;
    root.querySelector('#set-pw-server').textContent = _addr || _target.url || location.origin;
    // (the reply's ``user``: the account — its name)
    const who = (r.user && typeof r.user === 'object') ? r.user.username : r.user;
    root.querySelector('#set-pw-user').textContent = who || (Auth.user && Auth.user.username) || '';
    pwValue.textContent = pw;
    pwDone.hidden = false;
    root.querySelector('#set-pw-lead').focus();
  });
  root.querySelector('#set-pw-cancel').addEventListener('click', closeForm);
  root.querySelector('#set-pw-hide').addEventListener('click', () => {
    hidePassword();
    try { _pwOpener?.focus?.(); } catch (_) { /* gone */ }
  });
  root.querySelector('#set-pw-copy').addEventListener('click', async () => {
    const v = pwValue.textContent;
    if (!v) return;
    try {
      await navigator.clipboard.writeText(v);
      ctx.toast('App password copied.');
    } catch (_) {
      // (no clipboard here — an http page: the text selected instead)
      try {
        const range = document.createRange();
        range.selectNodeContents(pwValue);
        const sel = getSelection();
        sel.removeAllRanges();
        sel.addRange(range);
      } catch (__) { /* nothing more */ }
      ctx.toast('Copy the selected password by hand.');
    }
  });
  paintCard(null);
  (window.__sbConfigP || Promise.reject()).catch(() => null).then(paintCard);
  // An app password is shown once: out of the page as soon as Settings is
  // left (views stay mounted, only hidden), and with the login password typed.
  function forgetPassword() {
    hidePassword();
    pwLogin.value = '';
    pwForm.hidden = true;
    pwMsg.hidden = true;
  }
  root.addEventListener('viewinactive', forgetPassword);
  // Another account signed in on this page: nothing of the last one's, and the
  // card as this account's ui-config has it (its own "can create" flag).
  document.addEventListener('sb:user-changed', () => {
    forgetPassword();
    paintCard(null);
    fetch('/api/ui-config').then((r) => (r.ok ? r.json() : null)).catch(() => null).then((cfg) => {
      if (cfg) paintCard(cfg);
    });
  });

  async function refresh() {
    try {
      const [hRes, cRes, dRes] = await Promise.all([
        fetch('/api/health'),
        fetch('/api/tracks/count'),
        fetch('/api/library/dirs'),
      ]);
      const h = await hRes.json();
      const c = await cRes.json();
      const d = await dRes.json();

      statusEl.textContent  = h.status === 'ok' ? 'Online' : 'Offline';
      statusEl.dataset.state = h.status === 'ok' ? 'ok' : 'off';      // (its lamp)
      versionEl.textContent = h.version || '—';
      if (h.version) {   // AGPL-3.0 §13: the source of the version that is running
        root.querySelector('#set-source').href =
          `https://github.com/SFCyris/SoniqBoom/releases/tag/v${encodeURIComponent(h.version)}`;
      }
      tracksEl.textContent  = (c.visible ?? c.count ?? 0).toLocaleString();   // same number as the desktop badge

      const dirs = (d && Array.isArray(d.dirs)) ? d.dirs : [];
      if (!dirs.length) {
        dirsCard.innerHTML = `<div class="m-settings-row"><span class="label">No folders configured</span></div>`;
      } else {
        dirsCard.innerHTML = dirs.map(dir => {
          // A catalogue root (Settings → Online collections) shows its name.
          const path  = dir.catalogue ? `${dir.label || dir.catalogue} catalogue` : (dir.path || '');
          const stat  = dir.status || 'ok';
          return `
            <div class="m-settings-row column">
              <span class="value m-set-path">${esc(path)}</span>
              <span class="label m-set-lamp" data-state="${stat === 'ok' ? 'ok' : 'off'}">${esc(stat)}</span>
            </div>
          `;
        }).join('');
      }
    } catch (err) {
      statusEl.textContent = 'Unreachable';
      statusEl.dataset.state = 'off';
      console.error('Settings refresh failed', err);
    }
  }

  root.addEventListener('viewactive', () => {
    keepScreen.value = readKeep();
    paintAutoplay();
    Offline.refresh().finally(paintOffline);
    shufReplay.checked = Player.shuffleReplaysPlayed;
    qsync.checked = Player.queueSync;
    // The server has no queue to sync with: no row (mobile.css has no [hidden] rule).
    qsyncRow.style.display = Player.queueSyncSupported === false ? 'none' : '';
    refresh();
  });
  refresh();
}
