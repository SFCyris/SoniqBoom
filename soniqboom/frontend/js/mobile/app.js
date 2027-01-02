// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * app.js — Mobile shell entry: view router, tab bar, mini-player, action sheet.
 */
import { Player } from '../player.js';
import { Auth }   from '../auth.js';
import { artPlaceholderEmoji, Toast, staticArtUrl } from '../utils.js';
import { Offline } from '../offline.js';
import { Health, nothingToPlayText } from '../health.js';
// The phone page is always Retro hi-fi: mobile.html fixes <html data-ui-style>
// (data-ui-style-fixed — js/ui_style.js, should a shared module load it, keeps
// it and never writes the desktop page's Style).
// UX-3 P0: mobile shell exposes the same globals desktop does so the
// classic-script cast_picker.js can read currentTrackId + emit toasts.
window.SoniqBoom = window.SoniqBoom || {};
window.SoniqBoom.player = Player;
// Names this client in the synced play queue ("Resume the queue from …").
window.__sbClientLabel = 'SoniqBoom Mobile';
// …and where its Play control is, for "Queue resumed — … ".
window.__sbPlayHint = 'Tap \u25B6 in the mini player.';
window.Toast = Toast;

// Codec capability handshake (WIN 5) — same as desktop app.js: probe what this
// browser can decode and hand it to the server in ``sb_caps`` so ALAC/AAC/Opus
// direct-serve is driven by real capability, not UA-sniffing.  Best-effort.
(function setCodecCaps() {
  try {
    const a = document.createElement('audio');
    const can = (t) => { const r = a.canPlayType(t); return r === 'probably' || r === 'maybe'; };
    const caps = [];
    if (can('audio/mp4; codecs="alac"'))      caps.push('alac');
    if (can('audio/mp4; codecs="mp4a.40.2"')) caps.push('aac');
    if (can('audio/ogg; codecs="opus"'))      caps.push('opus');
    if (can('audio/ogg; codecs="vorbis"'))    caps.push('vorbis');
    if (can('audio/flac'))                    caps.push('flac');
    document.cookie = 'sb_caps=' + caps.join('.')
      + '; path=/; max-age=31536000; SameSite=Lax';
  } catch (_) { /* server falls back to UA detection */ }
})();

import { MobileRadio, paintStationArt, forgetStationArt } from './radio-player.js';
import { freshArt, reaskArt, noteArtChanged, noteArtMissed } from './views/_common.js';
import { forgetCover, forgetAllCovers } from '../cover_status.js';
import { watchPlays } from '../art_intent.js';
// A cover changed (art_ready: that track; art_refresh or a reconnect: any —
// _common.js sends 'soniqboom:art-changed' for each): forget what the batched
// cover status (cover_status.js) said, so list rows told "no cover" ask again.
document.addEventListener('soniqboom:art-changed', (e) => {
  const d = (e && e.detail) || {};
  if (d.id && !d.missing) forgetCover(String(d.id)); else forgetAllCovers();
});
import { mountLibrary, libraryLanding } from './views/library.js';
import { mountSearch }     from './views/search.js';
import { mountRadio }      from './views/radio.js';
import { mountQueue }      from './views/queue.js';
import { mountNowPlaying } from './views/nowplaying.js';
import { mountSettings }   from './views/settings.js';
import { viewStep, adoptViewEntry, keepScreenOn, KEEP_SCREEN_KEY } from './nav.js';
import { castOn, paintCastEntries } from '../cast_entry.js';
import { registerPhoneWorker, OfflineBanner } from './offline_shell.js';
import { initRadioSession } from '../radio_session.js';
import { Stars } from '../stars.js';
import { createViewScope } from '../scope_key.js';
import { watchInstallPrompt, maybeShowInstallHint } from './install_hint.js';

// [m-install] The browser's own "install this app" offer (Chromium's
// ``beforeinstallprompt``) can come at any time after the load: held from
// here for the one-time install hint (install_hint.js).
watchInstallPrompt(window);

// [m-config] The page's one /api/ui-config answer, asked for once signed in:
// ``window.__sbConfigP`` resolves to it (rejects when the request failed).
// It is promised here, before the first await, so cast_picker.js (a deferred
// classic script that runs while this module waits for the sign-in) finds it
// and asks for no Cast session while this run has Cast off (ui-config
// ``cast``) — nor while signed out (a 401); share_link.js reads the sharing
// flag from it.  (The desktop page's app.js does the same.)
let _cfgSettle = null;
window.__sbConfigP = new Promise((res, rej) => { _cfgSettle = { res, rej }; });
window.__sbConfigP.catch(() => {});

// ── DOM refs ──────────────────────────────────────────────────────────────
const tabs        = document.querySelectorAll('.m-tab');
const views       = document.querySelectorAll('.m-view');
const topbarTitle = document.getElementById('m-topbar-title');

const mini        = document.getElementById('m-miniplayer');
const miniArt     = document.getElementById('m-mp-art');
const miniTitle   = document.getElementById('m-mp-title');
const miniArtist  = document.getElementById('m-mp-artist');
const miniPlay    = document.getElementById('m-mp-play');
const miniNext    = document.getElementById('m-mp-next');
const miniProg    = document.getElementById('m-mp-progress-fill');

const sheet       = document.getElementById('m-sheet');
const sheetBg     = document.getElementById('m-sheet-backdrop');
const sheetTitle  = document.getElementById('m-sheet-title');
const sheetList   = document.getElementById('m-sheet-actions');
const sheetCancel = document.getElementById('m-sheet-cancel');
const sheetText   = document.getElementById('m-sheet-text');
const sheetBody   = document.getElementById('m-sheet-body');


// ── View routing ──────────────────────────────────────────────────────────
const VIEWS = {
  library:    { title: 'Library',     mount: mountLibrary,    el: document.getElementById('m-view-library') },
  search:     { title: 'Search',      mount: mountSearch,     el: document.getElementById('m-view-search') },
  radio:      { title: 'Radio',       mount: mountRadio,      el: document.getElementById('m-view-radio') },
  queue:      { title: 'Queue',       mount: mountQueue,      el: document.getElementById('m-view-queue') },
  nowplaying: { title: 'Now Playing', mount: mountNowPlaying, el: document.getElementById('m-view-nowplaying') },
  settings:   { title: 'Settings',    mount: mountSettings,   el: document.getElementById('m-view-settings') },
};

// Settings lives behind the top-bar gear rather than a bottom tab (5 tabs max).
const settingsBtn = document.getElementById('m-settings-btn');
if (settingsBtn) settingsBtn.addEventListener('click', () => activate('settings'));

const _mounted = {};
let _current = null;

// [m-home-surface] Home (the Library's first chip, views/home.js) is the
// queue offer's place while it shows: its resume card says "Resume the queue
// from …" and the floating toast stays away (Player.setOfferSurface).  Asked
// when an offer is due — at once after the sign-in, before the Library may
// have mounted: then the Library's own landing rule answers
// (views/library.js libraryLanding — the chip it will open on).
let _libHome = null;          // the Library says (setHomeShown) once mounted
function _homeOnScreen() {
  if ((_current || initialView()) !== 'library') return false;
  if (_libHome !== null) return _libHome;
  let store = null;
  try { store = localStorage; } catch (_) { /* storage off: Home */ }
  return libraryLanding(store) === 'home';
}
Player.setOfferSurface?.(() => _homeOnScreen());

// [m-view-history] Opening Now Playing or Settings from another view puts one
// entry in the history, so the system Back returns there (nav.js viewStep —
// the rules).  ``_navToken``: this page load's (an entry left by an earlier
// load is not ours); ``_viewConsume``: a Back this page started to go over its
// own entry (the view it leads to is already shown) — that popstate is no
// one's to act on; ``_viewBackWanted``: that Back waits for the action
// sheet's own Back to end; ``_viewThen``: what runs once it has.  A switch
// asked while the sheet's Back is under way waits for it (``_navDeferred``).
// Every popstate answered here carries ``sbView``, so the Library's handler
// (views/library.js) leaves it alone.
const _navToken = Math.random().toString(36).slice(2, 10);
let _viewConsume = false, _viewBackWanted = false, _viewThen = null, _viewThenTimer = 0;
let _navDeferred = null;

function _runThen(fn) {
  if (typeof fn !== 'function') return;
  try { fn(); } catch (err) { console.error(err); }
}

// ``push``: false for a switch the history made (Back / Forward); ``then``:
// runs once the history is settled (a view that opens something in another
// — the Now Playing sheet's "Go to artist").
function activate(viewName, { push = true, then = null, late = false } = {}) {
  const v = VIEWS[viewName];
  if (!v) return;
  // (the action sheet is taking its own entry out: after that — or a moment,
  // should its Back not come)
  if (push && _sheetBack && !late) {
    const d = _navDeferred = { viewName, then };
    setTimeout(() => { if (_navDeferred === d) { _navDeferred = null; activate(d.viewName, { then: d.then, late: true }); } }, 1500);
    return;
  }
  const prev = _current;
  // The shown view's key pressed again (the Library: back to the top of its list).
  const again = _current === viewName && !!_mounted[viewName];
  _current = viewName;

  // The history first (a view's own entries — the Library's — follow it).
  let step = { op: 'replace' };
  if (location.hash !== `#${viewName}`) {
    step = viewStep({ prev, next: viewName, state: history.state, token: _navToken, push });
    try {
      if (step.op === 'push') history.pushState(step.state, '', `#${viewName}`);
      else if (step.op === 'back') {
        _viewConsume = true;
        if (_sheetBack) _viewBackWanted = true; else history.back();
      } else history.replaceState(history.state, '', `#${viewName}`);
    } catch (_) { step = { op: 'replace' }; _viewConsume = false; _viewBackWanted = false; }
  }

  // (the view left: 'viewinactive' — Settings takes a shown app password out)
  if (prev && prev !== viewName && VIEWS[prev]) {
    try { VIEWS[prev].el.dispatchEvent(new CustomEvent('viewinactive')); } catch (_) { /* its own */ }
  }
  views.forEach(el => el.classList.toggle('active', el === v.el));
  tabs.forEach(t => {
    const on = t.dataset.view === viewName;
    t.classList.toggle('active', on);
    // (a navigation bar, not a tab list: the section shown is "current")
    if (on) t.setAttribute('aria-current', 'page'); else t.removeAttribute('aria-current');
  });
  topbarTitle.textContent = v.title;
  // (Settings has no tab key: the gear shows it pressed)
  if (settingsBtn) {
    settingsBtn.classList.toggle('active', viewName === 'settings');
    if (viewName === 'settings') settingsBtn.setAttribute('aria-current', 'page'); else settingsBtn.removeAttribute('aria-current');
  }

  // Notify view it's been re-shown — useful for queue/nowplaying refresh.
  // (After a Back over a view's entry, once it is over: the Library puts in
  // or takes out its own entry then — before, it would stack one on the
  // entry being left.)
  let notify = null;
  if (!_mounted[viewName]) {
    v.mount(v.el, { showSheet, hideSheet, sheetOpen: () => !sheet.classList.contains('hidden'),
                    toast: showToast, navigate: (name, then) => activate(name, { then }),
                    viewScope: ViewScope,
                    // (the Library: "HOME" over its Home chip, its own name over the others)
                    setTitle: (t) => { if (_current === viewName) topbarTitle.textContent = t || v.title; },
                    setHomeShown: (on) => { if (viewName === 'library') _libHome = !!on; } });
    _mounted[viewName] = true;
    // (the Library, mounted while the entry it goes back to was not the
    // current one yet — a reload on Now Playing, then its tab: it looks at
    // its entry again once there, and takes out one of its own left over)
    if (step.op === 'back' && viewName === 'library') notify = () => v.el.dispatchEvent(new CustomEvent('viewactive'));
  } else {
    notify = () => {
      v.el.dispatchEvent(new CustomEvent('viewactive'));
      if (again) v.el.dispatchEvent(new CustomEvent('viewreselect'));
    };
  }
  // The screen stays on while music plays only as Settings › Playback says
  // (by default while Now Playing shows): asked again at every switch.
  try { Player.refreshWake?.(); } catch (_) { /* older player */ }

  if (step.op === 'back') {
    // (after the Back went over the entry — or a moment, should it not come)
    clearTimeout(_viewThenTimer);
    _viewThen = () => { _runThen(notify); _runThen(then); };
    _viewThenTimer = setTimeout(() => { const t = _viewThen; _viewThen = null; _viewConsume = false; _viewBackWanted = false; _runThen(t); }, 1500);
  } else { _runThen(notify); _runThen(then); }
}

// Settings › Playback "Keep the screen on" (nav.js keepScreenOn).
Player.setWakePolicy?.(() => {
  let choice = null;
  try { choice = localStorage.getItem(KEEP_SCREEN_KEY); } catch (_) { /* storage off: the default */ }
  return keepScreenOn(choice, _current);
});

tabs.forEach(t => t.addEventListener('click', () => activate(t.dataset.view)));

// Initial route — accept #view fragment, /m/<view> path, or default to library.
// A desktop route (``#/album/…``, ``#/track/…`` — the desktop's addresses,
// kept through the redirect to /m) is none of the phone's views: the
// Library opens, on its own landing (Home, or the list kept).
// [m-initial-view:begin] — tests/js/m_install_hint.test.mjs runs this region as is
function initialViewOf(hash, pathname, views) {
  const h = String(hash || '').replace(/^#/, '');
  if (!h.startsWith('/') && Object.prototype.hasOwnProperty.call(views, h)) return h;
  const p = String(pathname || '').replace(/^\/m\/?/, '').split('/')[0];
  if (Object.prototype.hasOwnProperty.call(views, p)) return p;
  return 'library';
}
// [m-initial-view:end]
function initialView() {
  return initialViewOf(location.hash, location.pathname, VIEWS);
}

// ── Mini-player wiring ────────────────────────────────────────────────────
// (U+FE0E: drawn as text in the key's legend colour — iOS shows ⏸ as an emoji)
const PLAY_GLYPH = '\u25B6\uFE0E', PAUSE_GLYPH = '\u23F8\uFE0E';
function renderMini(track) {
  // Radio takes precedence: while a station plays it's the active source.
  if (MobileRadio.active) { renderMiniStation(MobileRadio.station); return; }
  // A loaded track shows while the element holds it (a track whose element
  // lost its source can't be resumed: no dead ▶) — or while it starts (a
  // render or a conversion: the element gets its source later).
  const resumable = track && (Player.playing || Player.isStarting === true
                              || (Player.audio && Player.audio.getAttribute('src')));
  // Nothing loaded, but a queue waits (restored after a reload, resumed from
  // another device, or parked when a station took the output — player.js
  // _parkForExternalAudio): show the track ▶ starts — playPause starts exactly
  // this one, at Player.cuedSec.  Neither: hidden.
  const cued = resumable ? null : (Player.cuedTrack || null);
  _miniCuedKey = cued ? `${cued.id}~${cued.subsong ?? ''}` : null;
  if (!resumable && !cued) {
    mini.classList.add('hidden');
    miniArt.__artSrc = null;
    return;
  }
  if (cued) {
    track = cued;
    miniPlay.textContent = PLAY_GLYPH;
    mini.dataset.state = 'stop';
    const dur = Number(cued.duration) || 0;
    miniProg.style.width = `${dur > 0 ? Math.min(100, ((Player.cuedSec || 0) / dur) * 100) : 0}%`;
  }
  else paintMiniPlay();
  mini.classList.remove('hidden');
  delete mini.dataset.src;
  forgetStationArt(miniArt);
  miniTitle.textContent  = track.title  || '—';
  miniArtist.textContent = track.artist || track.album_artist || '';

  // Artwork: glowing-blue format-emoji placeholder behind a faded <img>.
  // The .loaded class triggers the CSS opacity fade-in; onerror removes
  // the img so the placeholder stays visible (no broken-image glyph).
  miniArt.innerHTML = '';
  const span = document.createElement('span');
  span.className = 'm-mp-art-ph';
  span.textContent = artPlaceholderEmoji(track);
  miniArt.appendChild(span);
  const artSrc = freshArt(staticArtUrl(track.cover_art) || (track.id ? `/api/art/${track.id}/sm.jpg?fallback=none` : null));
  miniArt.__artSrc = artSrc;   // (asked again when the cover changes — _common.js)
  if (artSrc) {
    const img = new Image();
    img.alt = '';
    img.decoding = 'async';   // decode off the main thread on track change
    img.onload  = () => img.classList.add('loaded');
    img.onerror = () => img.remove();
    miniArt.appendChild(img);
    img.src = artSrc;
  }
}

// A station: its name and logo — and, while it says what it plays
// (MobileRadio.now), the song with the artist and the station under it, and
// the song's cover over the logo once one was found.
function renderMiniStation(st) {
  const now = MobileRadio.now;
  const lines = MobileRadio.lines;
  mini.classList.remove('hidden');
  mini.dataset.src = 'radio';
  miniArt.__artSrc = null;
  miniTitle.textContent  = lines.title;
  miniArtist.textContent = lines.sub;
  miniProg.style.width = '0%';   // live stream — no meaningful progress
  paintStationArt(miniArt, { logo: (st && st.favicon) || '', cover: (now && now.cover) || '',
                             phClass: 'm-mp-art-ph' });
}

Player.on('trackchange', renderMini);
watchPlays(Player);              // a played retro track's game box cover (art_intent.js)
// The shown track's cover changed (art_ready / art_refresh — _common.js).
document.addEventListener('soniqboom:art-changed', (e) => {
  if (!MobileRadio.active) reaskArt(miniArt, miniArt, e.detail && e.detail.id, e.detail && e.detail.missing);
});

// A tune of an online collection not read yet — a package (Aminet, scene.org)
// that opens into its first tune on this play, a catalogue file read on its
// first play: the server rewrites its row a moment after the play starts.
// The library socket says so (``track_updated``, below); in case it is away,
// the row is read again a few times too.  A package's other tunes follow it
// in the queue once it opened.
let _rowRefreshGen = 0;
const _REMOTE_RE = /^[a-z][a-z0-9+.-]*:\/\//i;
Player.on('trackchange', (t) => {
  const gen = ++_rowRefreshGen;
  if (!t || !t.id || (t.mtime || 0) > 0 || !_REMOTE_RE.test(String(t.path || ''))) return;
  const id = t.id;
  [2000, 5000, 10000, 20000].forEach((ms) => setTimeout(() => {
    if (gen === _rowRefreshGen) _rereadTrack(id, () => gen === _rowRefreshGen);
  }, ms));
});
const _rereads = new Map();       // track id → its latest re-read (an overtaken answer is dropped)
async function _rereadTrack(id, wanted = () => true) {
  const ask = {};
  _rereads.set(id, ask);
  try {
    const r = await fetch('/api/tracks/meta/batch', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ids: [id] }), credentials: 'same-origin',
    });
    const row = r.ok ? ((await r.json()) || []).find((x) => x && x.id === id) : null;
    if (!row || !wanted() || _rereads.get(id) !== ask) return;
    const fields = { ...row }; delete fields.id;
    const changed = Player.patchTrackFields?.(id, fields);
    if (!changed || !Object.keys(changed).length) return;
    const cur = Player.currentTrack;
    if (cur && cur.id === id) renderMini(cur);
    document.dispatchEvent(new CustomEvent('soniqboom:track-refreshed',
      { detail: { id, fields: changed } }));
    if (typeof changed.path === 'string' && changed.path.includes('::')) {
      const m = await fetch(`/api/tracks/${encodeURIComponent(id)}/package-members`,
                            { credentials: 'same-origin' });
      const ids = m.ok ? (((await m.json()) || {}).ids || []) : [];
      if (!ids.length) return;
      const b = await fetch('/api/tracks/meta/batch', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ids }), credentials: 'same-origin',
      });
      if (!b.ok) return;
      const byId = new Map(((await b.json()) || []).filter(Boolean).map((x) => [x.id, x]));
      Player.insertAfterTrack?.(id, ids.map((i) => byId.get(i)).filter(Boolean));
    }
  } catch (_) { /* the next notice or play reads it */ } finally {
    if (_rereads.get(id) === ask) _rereads.delete(id);
  }
}
// The server stored new fields of a track (``track_updated``: read on its
// first play, or rendered — also ahead of its turn — which tells its length).
function _trackUpdated(id) {
  const cur = Player.currentTrack;
  if ((cur && cur.id === id) || (Player.queue || []).some((t) => t && t.id === id)) _rereadTrack(id);
}
// [m-restart:begin] — tests/js/mobile_restart.test.mjs runs this region as is
// The server says it restarts (the library socket's "server_restarting", as
// the desktop page hears it): a play that fails while it is away — also while
// the new process doesn't answer at all yet — is waited out and played again
// (Player.noteServerRestart), instead of being reported as a failure.  Also
// read: rows of an online collection that left the library
// (``catalogue_tracks_left`` → ``left``, see _tracksLeft), and which tracks
// can play changed (``availability_changed`` → ``avail``: offline.js re-reads
// the state, and the open view and the settings follow), tracks that took
// fields without a scan (``catalogue_changed`` → ``changed``, see
// _catalogueChanged), and what a relayed station plays (``radio_meta`` /
// ``radio_art`` → ``radio``; ``opened`` at every connect: a title said while
// the socket was away is asked for), and a queued track's new fields
// (``track_updated`` → ``track``).  The socket comes back after a pause
// that grows to 30 s (1 s after the server's own restart close, 1012) and
// rests while the page is hidden.
function _listenForRestart({ WS = globalThis.WebSocket, doc = globalThis.document,
                             loc = globalThis.location, wait = (fn, ms) => setTimeout(fn, ms),
                             note = () => Player.noteServerRestart(),
                             left = (m) => _tracksLeft(m),
                             avail = () => Offline.refresh(),
                             changed = (m) => _catalogueChanged(m),
                             radio = (m) => _radioSaid(m),
                             art = (id) => noteArtChanged(id),
                             track = (id) => _trackUpdated(id),
                             opened = (again) => _socketOpened(again) } = {}) {
  let backoff = 2000;
  let again = false;          // the socket was open before (this is a reconnect)
  const connect = () => {
    if (doc.visibilityState === 'hidden') { doc.addEventListener('visibilitychange', connect, { once: true }); return; }
    let ws;
    try { ws = new WS(`${loc.protocol === 'https:' ? 'wss' : 'ws'}://${loc.host}/api/library/ws`); } catch (_) { return; }
    ws.onmessage = (e) => {
      let m = null;
      try { m = JSON.parse(e.data); } catch (_) { return; }
      if (m && m.event === 'server_restarting') { try { note(); } catch (_) { /* older player */ } }
      else if (m && m.event === 'catalogue_tracks_left') { try { left(m); } catch (_) { /* isolation */ } }
      else if (m && m.event === 'availability_changed') { try { avail(m); } catch (_) { /* isolation */ } }
      else if (m && m.event === 'catalogue_changed') { try { changed(m); } catch (_) { /* isolation */ } }
      else if (m && (m.event === 'radio_meta' || m.event === 'radio_art')) { try { radio(m); } catch (_) { /* isolation */ } }
      // A track's cover arrived after its row was painted (a network share's,
      // one looked up online) / a cover setting changed: the slots ask again.
      else if (m && m.event === 'art_ready' && m.track_id) { try { art(String(m.track_id)); } catch (_) { /* isolation */ } }
      else if (m && m.event === 'track_updated' && m.id) { try { track(String(m.id)); } catch (_) { /* isolation */ } }
      else if (m && m.event === 'art_refresh') { try { art(null); } catch (_) { /* isolation */ } }
    };
    ws.onopen = () => {
      backoff = 2000;
      const was = again;
      again = true;
      try { opened(was); } catch (_) { /* isolation */ }
    };
    ws.onclose = (ev) => {
      const ms = ev && ev.code === 1012 ? 1000 : backoff;
      backoff = Math.min(30000, backoff * 2);
      wait(connect, ms);
    };
  };
  connect();
}
// [m-restart:end]

// Rows of an online collection left the library (a package with no tune in
// it): the player's copies show why (health.js "no tunes"), the rows built
// here repaint their badge, and the open list drops them.
function _tracksLeft(m) {
  const ids = Array.isArray(m && m.ids) ? m.ids.filter((x) => typeof x === 'string') : [];
  if (!ids.length) return;
  const reasons = (m.reasons && typeof m.reasons === 'object') ? m.reasons : {};
  try { Player.markGone?.(ids, reasons); } catch (_) { /* older player */ }
  for (const id of ids) {
    document.dispatchEvent(new CustomEvent('soniqboom:health-changed',
      { detail: { ids: [id], fields: { defect: 'empty', defect_detail: String(reasons[id] || '') } } }));
  }
  document.dispatchEvent(new CustomEvent('soniqboom:tracks-left', { detail: { ids } }));
}

// Tracks took fields without a scan (an online collection's unplayed tunes
// filled from the song database, an enrichment pass that ended): the open
// list reads its rows again in place (views/library.js).
function _catalogueChanged() {
  document.dispatchEvent(new CustomEvent('soniqboom:catalogue-changed'));
}

// What a relayed station plays, and the cover found for that song: the radio
// player keeps it when it is of the station playing here.
function _radioSaid(m) {
  if (m.event === 'radio_meta') MobileRadio.noteMeta(m); else MobileRadio.noteArt(m);
}
// The socket (re)opened.  What it tells only once may have passed while it
// was away: the station's song is asked, and — on a reconnect — the covers
// that are not showing (an ``art_ready`` may have been missed).
function _socketOpened(again) {
  MobileRadio.refreshNow();
  if (again) noteArtMissed();
}

// A queue cued for ▶ (see renderMini): repaint when the cued entry changes —
// the resume / restore itself, a queue edit or a clear.  While a track is
// loaded this is one test and nothing else.
let _miniCuedKey = null;
function _renderMiniCued() {
  if (MobileRadio.active) return;
  if (Player.playing || (Player.audio && Player.audio.getAttribute('src'))) return;
  const c = Player.cuedTrack || null;
  const key = c ? `${c.id}~${c.subsong ?? ''}` : null;
  if (key === _miniCuedKey) return;
  renderMini(Player.currentTrack);
}
Player.on('cue', _renderMiniCued);
Player.on('queuechange', _renderMiniCued);
// The play key: ▶ / ❚❚ and its lamp (mobile.css) — lit while playing, and
// blinking amber while a track is still starting (Player.isStarting: a render
// or a conversion under way; a press then leaves the start alone, as on the
// desktop's bar).  ``playing``: the statechange's value.
function paintMiniPlay(playing = Player.playing) {
  const starting = Player.isStarting === true;
  miniPlay.textContent = playing || starting ? PAUSE_GLYPH : PLAY_GLYPH;
  mini.dataset.state = starting ? 'starting' : playing ? 'playing' : 'paused';
  if (starting) {
    miniPlay.setAttribute('aria-busy', 'true');
    miniPlay.setAttribute('aria-label', 'Starting\u2026');
  } else {
    miniPlay.removeAttribute('aria-busy');
    miniPlay.setAttribute('aria-label', 'Play/Pause');
  }
}
Player.on('startingchange', ({ starting } = {}) => {
  if (MobileRadio.active) return;
  // (the first start of a session: the mini player shows from here)
  if (starting && mini.classList.contains('hidden') && Player.currentTrack) renderMini(Player.currentTrack);
  else paintMiniPlay();
});
Player.on('statechange', ({ playing }) => {
  if (MobileRadio.active) return;         // radio owns the transport while active
  paintMiniPlay(playing);
  // 'trackchange' fires before the source is on the element, so the very first
  // play of a session found nothing resumable and left the mini hidden: show
  // it once playback has actually started.
  if (playing && mini.classList.contains('hidden') && Player.currentTrack) renderMini(Player.currentTrack);
  // A start that failed (the toast says why, and "Press Next to move on"):
  // the mini-player shows the track, not playing, so Next is there to press.
  else if (!playing && Player.startFailed && mini.classList.contains('hidden') && Player.currentTrack) {
    renderMini(Player.currentTrack);
  }
});
Player.on('timeupdate', ({ pct }) => {
  if (MobileRadio.active) return;
  miniProg.style.width = `${Math.min(100, Math.max(0, pct))}%`;
});

// [m-radio-session] One radio session per page (radio_session.js): an
// Instant Mix, or Autoplay going on after a finite queue (the player asks the
// session for more: Player.setQueueEndProvider).  Now Playing says it ("Radio:
// <label>" and Stop); Settings › Playback has Autoplay.  A station played here
// (MobileRadio, outside the player) ends the session: its mix would otherwise
// go on behind the station once the station stops.
const RadioSession = initRadioSession({ player: Player });
Player.setQueueEndProvider?.(RadioSession.autoplayProvider);
// Autoplay went on after the last track: say so, with Turn off (its unplayed
// rows go too), as the desktop does.
Player.on('queueend', (d) => {
  if (!d || !d.continued || RadioSession.desc?.origin !== 'autoplay') return;
  Toast.action(`Autoplay: ${RadioSession.label}`, 'Turn off', () => {
    RadioSession.setAutoplay(false).then((ok) => {
      if (!ok) Toast.error('Could not save the setting \u2014 autoplay is off on this page only.');
    });
    Player.clearAutoUpcoming?.();          // (before the stop: shuffle may take effect again)
    RadioSession.stop();
    Toast.info('Autoplay is off. Turn it on again in Settings \u203a Playback.');
    document.dispatchEvent(new CustomEvent('sb:autoplay-changed', { detail: { on: false } }));
  }, 12000);
});
// The View key of the lists (All / My music / Online: scope_key.js) — one for
// the page; the Library and Search read it (their mount's ``viewScope``).
const ViewScope = createViewScope({
  fetchImpl: (...a) => fetch(...a), doc: document,
  signedIn: () => !!Auth.user, authReady: () => Auth.ready,
});

// The account's own settings and ♥ (another account signing in on this page:
// its own).
document.addEventListener('sb:user-changed', () => {
  Stars.clear();
  Stars.load();
  RadioSession.resetPrefs();
  // (its prefs read: 'sb:m-prefs-read' — the Library's genres follow its
  // "Games, groups, parties"; a changed View is announced by scope_key.js)
  Promise.resolve(ViewScope.reset()).catch(() => {}).finally(() => {
    document.dispatchEvent(new CustomEvent('sb:m-prefs-read'));
  });
});
// The View's two sizes read again when the library changed (a drive came or
// went, a collection was built or removed): the key shows or goes as on the
// desktop (scope_key.js refreshKinds; it announces a changed scope itself).
for (const evt of ['soniqboom:availability-changed', 'soniqboom:catalogue-changed']) {
  document.addEventListener(evt, () => { ViewScope.refreshKinds().catch(() => {}); });
}

// Radio drives the mini-player when a station is the active source.
MobileRadio.on('change', () => {
  if (MobileRadio.active && RadioSession.active) RadioSession.stop();
  renderMini(Player.currentTrack);
});
MobileRadio.on('meta',   () => { if (MobileRadio.active) renderMiniStation(MobileRadio.station); });
MobileRadio.on('state',  () => {
  if (MobileRadio.active) {
    miniPlay.textContent = MobileRadio.playing ? PAUSE_GLYPH : PLAY_GLYPH;
    mini.dataset.state = MobileRadio.playing ? 'playing' : 'paused';
    miniPlay.removeAttribute('aria-busy');
    miniPlay.setAttribute('aria-label', 'Play/Pause');
  }
});

miniPlay.addEventListener('click', (e) => {
  e.stopPropagation();
  if (MobileRadio.active) MobileRadio.toggle(); else Player.playPause();
});
miniNext.addEventListener('click', (e) => {
  e.stopPropagation();
  if (MobileRadio.active) return;         // a single live station has no "next"
  Player.next();
});
// The cast button (#btn-cast, cast_picker.js) opens its picker in place.
mini.addEventListener('click', (e) => {
  if (e.target && e.target.closest && e.target.closest('#btn-cast')) return;
  activate('nowplaying');
});

// ── Action sheet ──────────────────────────────────────────────────────────
// ``text``: a note under the title (a sheet of no actions: only Cancel).
// ``body``: an element of keys of its own under it (the VOICES sheet) — its
// keys don't close the sheet; ``onHide``: runs once when this sheet closes
// (or another takes its place); ``cancel``: the bottom key's word.
let _sheetOnHide = null;
function _sheetHidden() {
  const fn = _sheetOnHide;
  _sheetOnHide = null;
  if (sheetBody) { sheetBody.replaceChildren(); sheetBody.hidden = true; }
  if (typeof fn === 'function') { try { fn(); } catch (err) { console.error(err); } }
}
function showSheet({ title = 'Actions', text = '', actions = [], body = null, onHide = null, cancel = 'Cancel' }) {
  _sheetHidden();                            // (the sheet it replaces: its own end)
  sheetTitle.textContent = title;
  sheetCancel.textContent = cancel;
  if (sheetBody && body) { sheetBody.appendChild(body); sheetBody.hidden = false; }
  _sheetOnHide = onHide;
  if (sheetText) {
    sheetText.textContent = text || '';
    sheetText.hidden = !text;
    if (text) sheet.setAttribute('aria-describedby', 'm-sheet-text');
    else sheet.removeAttribute('aria-describedby');
  }
  sheetList.innerHTML = '';

  actions.forEach(a => {
    const li = document.createElement('li');
    li.textContent = a.label;
    li.setAttribute('role', 'button');       // it IS one: announce it, focus it, Enter/Space it
    li.tabIndex = 0;
    if (a.danger) li.classList.add('danger');
    const choose = () => {
      hideSheet();
      try { a.onSelect(); } catch (err) { console.error(err); }
    };
    li.addEventListener('click', choose);
    li.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); choose(); }
    });
    sheetList.appendChild(li);
  });

  // (a sheet opened from another one's action: the focus goes back to what
  // opened the first)
  if (sheet.classList.contains('hidden')) _sheetOpener = document.activeElement;
  _swallowClick = _pressDown;                // (opened while a finger is still down: a long-press)
  sheet.classList.remove('hidden');
  sheetBg.classList.remove('hidden');
  (sheetList.firstElementChild || (body && body.querySelector('button:not([hidden])')) || sheet.querySelector('#m-sheet-cancel'))?.focus?.();
  // While it is open the sheet has a history entry of its own: the system Back
  // (Android's, Safari's edge swipe) closes it instead of leaving the page.  (A
  // sheet that opens from another one's action: its entry follows once the
  // other's is out.)
  if (!_sheetEntry) {
    if (_sheetBack) _sheetWant = true;
    else _pushSheetEntry();
  }
}
// [m-sheet-history] ``_sheetEntry``: the open sheet's entry is the current one;
// ``_sheetBack``: a Back this page started to take it out (the sheet closed by
// a tap) — that popstate is no one's to act on; ``_sheetWant``: a sheet opened
// meanwhile, its entry goes in after.  Every popstate the sheet answered
// carries ``sbSheet`` ('closed' / 'consumed'), so the views' own handlers
// (views/library.js) leave it alone.  Registered before any view mounts: it
// runs first.
let _sheetEntry = false, _sheetBack = false, _sheetPopping = false, _sheetWant = false;
function _pushSheetEntry() {
  try { history.pushState(Object.assign({}, history.state, { sbSheet: true }), ''); _sheetEntry = true; } catch (_) { /* no history */ }
}
window.addEventListener('popstate', (e) => {
  if (_sheetBack) {
    _sheetBack = false;
    e.sbSheet = 'consumed';
    if (_sheetWant) { _sheetWant = false; if (!sheet.classList.contains('hidden')) _pushSheetEntry(); }
    return;
  }
  if (_sheetEntry) {
    _sheetEntry = false;
    _sheetPopping = true;
    try { hideSheet(); } finally { _sheetPopping = false; }
    e.sbSheet = 'closed';
  }
});
// [m-view-history] (registered after the sheet's handler: it runs second)
window.addEventListener('popstate', (e) => {
  if (e.sbSheet) {
    // The sheet's Back ended: a Back over a view entry (or a switch) waits no more.
    if (e.sbSheet === 'consumed') {
      if (_viewBackWanted) { _viewBackWanted = false; try { history.back(); } catch (_) { _viewConsume = false; } }
      else if (_navDeferred) { const d = _navDeferred; _navDeferred = null; activate(d.viewName, { then: d.then }); }
    }
    return;
  }
  if (_viewConsume) {
    _viewConsume = false;
    e.sbView = 'consumed';
    clearTimeout(_viewThenTimer);
    const t = _viewThen; _viewThen = null;
    _runThen(t);
    return;
  }
  // Back / Forward to an entry of another view: that view shows.
  const hash = (location.hash || '').replace(/^#/, '');
  if (VIEWS[hash] && hash !== _current) {
    e.sbView = 'shown';
    activate(hash, { push: false });
  }
});

// (a reload while a sheet was open: its entry is left over — taken out)
try {
  if (history.state && history.state.sbSheet) { _sheetBack = true; history.back(); }
} catch (_) { _sheetBack = false; }
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && !sheet.classList.contains('hidden')) hideSheet();
});

let _sheetOpener = null;
function hideSheet() {
  const was = !sheet.classList.contains('hidden');
  if (was) { try { _sheetOpener?.focus?.({ preventScroll: true }); } catch (_) {} _sheetOpener = null; }
  sheet.classList.add('hidden');
  sheetBg.classList.add('hidden');
  if (was) _sheetHidden();
  // Closed by a tap (Cancel, the backdrop, an action): its entry goes too.
  if (was && !_sheetPopping) {
    if (_sheetEntry) {
      _sheetEntry = false;
      _sheetBack = true;
      try { history.back(); } catch (_) { _sheetBack = false; }
    } else {
      _sheetWant = false;                    // (its entry never went in)
    }
  }
}

sheetBg.addEventListener('click',     hideSheet);
// A sheet opened by a long-press: the release of that press can arrive as a
// click on whatever now lies under the finger — the backdrop (the sheet closed
// at once) or one of the actions (Chromium's touch emulation does this).  That
// one click is dropped; the next press is the user's.
let _pressDown = false, _swallowClick = false, _swallowTimer = 0;
document.addEventListener('pointerdown', () => {
  _pressDown = true;
  _swallowClick = false;                 // (a new press: its click is the user's)
}, true);
window.addEventListener('pointerup', () => {
  _pressDown = false;
  // No click came after the release (a real phone usually sends none after a
  // long-press): stop waiting for it.
  if (_swallowClick) { clearTimeout(_swallowTimer); _swallowTimer = setTimeout(() => { _swallowClick = false; }, 400); }
}, true);
window.addEventListener('pointercancel', () => { _pressDown = false; _swallowClick = false; }, true);
for (const el of [sheet, sheetBg]) {
  el.addEventListener('click', (e) => {
    if (!_swallowClick) return;
    _swallowClick = false;
    e.stopPropagation(); e.preventDefault();
  }, true);
}
sheetCancel.addEventListener('click', hideSheet);

// ── Toast ─────────────────────────────────────────────────────────────────
// ONE toast surface on the phone: the shared Toast (docked under the top bar by
// mobile.css, taps pass through, identical messages coalesce, screen readers hear
// it).  The old bottom pill put "Shuffle on" over the shuffle button it confirmed
// while errors appeared at the other end of the screen.
function showToast(message, kind = 'info') {
  (Toast[kind] || Toast.info)(String(message));   // 'error' → red, announced at once, stays 5 s
}
// The play queue ran dry because the next page could not be fetched — mobile
// queues are view-backed too, and silence here reads as a crash.
Player.on('queuestall', () => {
  Toast.error('Couldn\u2019t load the next tracks \u2014 check the connection, then press Next.');
});
// Settings → "Tracks on unavailable drives": nothing left to play can play now.
Player.on('offlinequeue', (d) => {
  Toast.info(nothingToPlayText(d && d.reasons));
});
// Playback problems: the one-time skip notice, "clear the broken mark?", the
// "Mark broken" action on a failed play (health.js).
Health.init();

// ── Boot ──────────────────────────────────────────────────────────────────
window.addEventListener('hashchange', () => {
  // (Back / Forward was answered at its popstate: the view shows already)
  const hash = (location.hash || '').replace(/^#/, '');
  if (VIEWS[hash] && hash !== _current) activate(hash, { push: false });
});

// Gate the app on a valid session.  Without this the mobile UI mounts over a
// wall of 401s with no way to authenticate: Auth.boot() shows the login overlay
// when there's no valid session cookie.  Importing auth.js also installs the
// global 401 → re-login fetch interceptor, so a mid-session expiry re-prompts.
//
// We POLL ``Auth.user`` rather than ``await Auth.ready`` (which the desktop
// shell does): on mobile a stray /api 401 during boot (cast_picker.js once
// probed /api/cast/sessions before the user signed in; it now waits for
// ``window.__sbConfigP``, above) trips auth.js's re-auth flow,
// which REPLACES the ready promise.  A single ``await Auth.ready`` would then
// wait on an orphaned promise and hang forever after a successful login (the
// app never mounts).  ``Auth.user`` is set synchronously on sign-in, so polling
// it is immune to that promise swap.
//
// [m-offline] On a secure context (https, localhost) the phone page registers
// the service worker, which keeps this page and its files: a start without the
// server still shows the page.  A start that can't reach the server shows the
// "Can't reach SoniqBoom" banner with Retry — not the sign-in card; once the
// server answers, the page loads again (the one shown may be a kept copy of an
// older version) (js/mobile/offline_shell.js).
registerPhoneWorker({ busy: () => MobileRadio.playing });
async function _bootReachable() {
  let unreachable = false, waited = false, reloading = false;
  Auth.setUnreachableHandler(() => { unreachable = true; });
  try {
    for (;;) {
      unreachable = false;
      await Auth.boot();
      if (!unreachable) break;
      waited = true;
      await OfflineBanner.wait();
    }
    reloading = waited && !!Auth.user;
  } finally {
    Auth.setUnreachableHandler(null);
    if (!reloading) OfflineBanner.hide();
  }
  if (reloading) { location.reload(); await new Promise(() => {}); }
}
await _bootReachable();
while (!Auth.user) {
  await new Promise(r => setTimeout(r, 120));
}
// [m-config] (signed in: the answer has the account's own settings)
fetch('/api/ui-config', { credentials: 'same-origin' }).then((r) => {
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return r.json();
}).then(_cfgSettle.res, _cfgSettle.rej);

// The Cast keys (mini player, Now Playing deck), while this run serves Cast
// (from the [m-config] answer; no answer leaves them as the page has them)
window.__sbConfigP.catch(() => null).then((cfg) => paintCastEntries(castOn(cfg)));

// (a reload on a view's entry — Now Playing or Settings opened from another
// view: the entry is this page load's now, so its tab's Back goes over it)
try {
  const own = adoptViewEntry(history.state, (location.hash || '').replace(/^#/, ''), _navToken);
  if (own) history.replaceState(own, '');
} catch (_) { /* no history */ }

activate(initialView());
renderMini(Player.currentTrack);
_listenForRestart();
// (signed in: the account's Autoplay setting, its ♥ and its View)
RadioSession.loadPrefs();
Stars.load();
ViewScope.ready().catch(() => {});
// "Add SoniqBoom to your Home Screen", once (install_hint.js): from the third
// time the page opens in a browser tab.
// (only while the page is on screen: a tab switched away from at once keeps
// it for when it is looked at again — the one showing is not spent unseen)
setTimeout(function hintWhenSeen() {
  if (document.visibilityState === 'hidden') {
    document.addEventListener('visibilitychange', () => setTimeout(hintWhenSeen, 1500), { once: true });
    return;
  }
  maybeShowInstallHint({ toast: Toast });
}, 4000);
// Follow "Tracks on unavailable drives" and "Tracks that can't be played"
// (marks, hidden rows, auto-play skipping); the views re-read their lists on
// 'soniqboom:availability-changed' (the socket's availability_changed asks).
Offline.init();
