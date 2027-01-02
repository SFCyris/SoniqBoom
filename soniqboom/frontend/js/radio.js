// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * radio.js — Radio mode: the view of the page's radio session.
 *
 * The session itself (radio_session.js) keeps the queue going and outlives
 * this view: ×, Esc and the backdrop only close the view, while the 📻 key
 * stays lit and the bar's chip shows the session (app.js).  The view: the
 * cover art large on the left with a live oscilloscope playing over it, the
 * session's label, the track info and what's coming next beside it, and the
 * keys Not this (the account hears the track less; on to the next), Save as
 * playlist and Stop radio (ends the session; the queued tracks keep playing).
 * It closes by itself when the session ends.
 */
import { Player } from './player.js';
import { Playlist } from './playlist.js';
import { Toast, artPlaceholderEmoji } from './utils.js';
import { esc } from './utils.js';
import { vizGroupEnabled } from './viz/engine.js';
import { radioSession } from './radio_session.js';

const $ = (id) => document.getElementById(id);

let _active = false;      // the session runs (painted from radio_session.js)
let _raf = null;
let _scopeBuf = null;
let _focusReturn = null;

// ── Overlay rendering ─────────────────────────────────────────────────────────

function _overlayOpen() {
  return !$('radio-overlay')?.classList.contains('hidden');
}

// Covers sit over the track's format icon (🕹️ SID, 💾 tracker, 🔊 MP3 …): the
// <img> shows once it has loaded (.loaded) and keeps its src when there is no
// art, so app.js's art_ready handler re-asks it when the cover arrives later —
// a network-share track's cover is read on its first play.  A track whose
// art_ready already came (app.js __sbArtPending) asks past the browser's
// cached "no art" answer (60 s) with a token of its own.
function _artSrc(t, size) {
  const id = encodeURIComponent(t.id);
  const base = size === 'lg' ? `/api/art/${id}/lg.jpg?fallback=none` : `/api/art/${id}/sm.jpg?fallback=none`;
  return window.__sbArtPending?.has(t.id) ? `${base}&_t=ready` : base;
}
function _watchArt(img) {
  img.onload = () => img.classList.add('loaded');
  img.onerror = () => img.classList.remove('loaded');
}

function _renderNow() {
  const t = Player.currentTrack;
  if (!t) return;
  const img = $('radio-art');
  // Only on a new track: a play / pause re-render must not put back the bare
  // URL over a cover art_ready has just re-asked.
  if (img && img.dataset.tid !== t.id) {
    img.dataset.tid = t.id;
    img.classList.remove('loaded');
    _watchArt(img);
    img.src = _artSrc(t, 'lg');
    const ph = $('radio-art-ph');
    if (ph) ph.textContent = artPlaceholderEmoji(t);
  }
  const set = (id, v) => { const el = $(id); if (el) el.textContent = v || ''; };
  set('radio-title', t.title || '—');
  set('radio-artist', [t.artist, t.album].filter(Boolean).join(' · '));
  set('radio-seed-label', radioSession()?.label || '');
  const play = $('radio-play');
  if (play) play.textContent = Player.playing ? '⏸' : '▶';
  _renderUpNext();
}

function _renderUpNext() {
  const ul = $('radio-upnext-list');
  if (!ul) return;
  ul.innerHTML = '';
  const next = Player.autoUpcoming.slice(0, 12);      // the mix, not the queue behind it
  if (!next.length) {
    ul.innerHTML = '<li class="radio-upnext-empty">Fetching more similar tracks…</li>';
    return;
  }
  next.forEach((t, i) => {
    const li = document.createElement('li');
    li.innerHTML =
      `<span class="radio-upnext-thumb" aria-hidden="true">${esc(artPlaceholderEmoji(t))}` +
      `<img class="radio-upnext-art" alt="" loading="lazy" decoding="async" src="${_artSrc(t, 'sm')}"></span>` +
      `<span class="radio-upnext-title">${esc(t.title || '—')}</span>` +
      `<span class="radio-upnext-artist">${esc(t.artist || '')}</span>`;
    _watchArt(li.querySelector('img'));
    li.title = 'Play now';
    // Jump to THIS row: the mix need not be contiguous (a hand-queued track may
    // sit among it), so find the row instead of computing an index.
    li.addEventListener('click', () => {
      const at = Player.queue.indexOf(t);
      if (at >= 0) Player.setQueue(Player.queue, at);
    });
    ul.appendChild(li);
  });
}

// ── Oscilloscope over the art ────────────────────────────────────────────────

function _sizeScope() {
  const cv = $('radio-scope'), wrap = $('radio-art-wrap');
  if (!cv || !wrap) return;
  const dpr = window.devicePixelRatio || 1;
  const r = wrap.getBoundingClientRect();
  cv.width = Math.max(2, Math.round(r.width * dpr));
  cv.height = Math.max(2, Math.round(r.height * dpr));
}

/** Clear the scope canvas to blank (used when the viz gate turns off). */
function _clearScope() {
  const cv = $('radio-scope');
  if (cv) { const g = cv.getContext('2d'); g.clearRect(0, 0, cv.width, cv.height); }
}

function _drawScope() {
  _raf = null;
  if (!_overlayOpen()) return;
  // Now-playing viz gate: master / now-playing off → clear + stop the loop.
  if (!vizGroupEnabled('nowPlaying')) { _clearScope(); return; }
  const cv = $('radio-scope');
  const an = Player.analyser;
  if (cv) {
    const g = cv.getContext('2d');
    const W = cv.width, H = cv.height;
    g.clearRect(0, 0, W, H);
    g.lineWidth = Math.max(2, H / 220);
    g.strokeStyle = 'rgba(80,255,140,0.9)';        // phosphor green
    g.shadowColor = 'rgba(80,255,140,0.55)';
    g.shadowBlur = Math.max(6, H / 60);
    g.beginPath();
    if (an) {
      if (!_scopeBuf || _scopeBuf.length !== an.fftSize) {
        _scopeBuf = new Uint8Array(an.fftSize);
      }
      an.getByteTimeDomainData(_scopeBuf);
      const n = _scopeBuf.length;
      for (let i = 0; i < n; i++) {
        const x = (i / (n - 1)) * W;
        const y = H / 2 + ((_scopeBuf[i] - 128) / 128) * (H * 0.38);
        if (i === 0) g.moveTo(x, y); else g.lineTo(x, y);
      }
    } else {
      g.moveTo(0, H / 2); g.lineTo(W, H / 2);      // no audio chain yet
    }
    g.stroke();
  }
  if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  _raf = requestAnimationFrame(_drawScope);
}

function _startScope() {
  if (_raf) cancelAnimationFrame(_raf);
  if (!vizGroupEnabled('nowPlaying')) { _clearScope(); return; }   // viz off → don't animate
  _sizeScope();
  _raf = requestAnimationFrame(_drawScope);
}

function _stopScope() {
  if (_raf) { cancelAnimationFrame(_raf); _raf = null; }
}

// Live re-gate on a viz-settings change: turning now-playing OFF stops + blanks
// the station oscilloscope immediately; turning it ON resumes it if the radio
// overlay is open.
window.addEventListener('sb:viz-settings', () => {
  if (!vizGroupEnabled('nowPlaying')) { _stopScope(); _clearScope(); }
  else if (_overlayOpen()) _startScope();
});

// Radio owns the play order, so the shuffle toggle is refused meanwhile — show
// that BEFORE the click (dimmed, and named as unavailable; still clickable so the
// refusal toast can explain).
function _markShuffleUnavailable(on) {
  const b = $('btn-shuffle');
  if (!b) return;
  b.classList.toggle('is-unavailable', on);
  // NOT aria-disabled: the button still answers (it explains itself), and assistive
  // tech would tell its users not to bother.  The state goes into the name instead.
  b.setAttribute('aria-label', on ? 'Shuffle \u2014 unavailable while Radio Mode is running' : 'Shuffle');
  b.title = on ? 'Shuffle is unavailable while Radio Mode picks the order' : 'Shuffle (S)';
}

// ── Public API ────────────────────────────────────────────────────────────────

// The session started or ended (radio_session.js onChange): the shuffle key
// says it is refused meanwhile, the view follows; an ended session closes it.
function _onSession(desc) {
  const on = !!desc;
  const was = _active;
  _active = on;
  _markShuffleUnavailable(on);
  if (on && _overlayOpen()) _renderNow();
  if (!on && was) closeOverlay();
}

/** End the session (the view's Stop). */
function stop() {
  const s = radioSession();
  if (s && s.active) Player.holdAutoplay?.();   // (no autoplay at the queue's end until the listener plays again)
  if (s && s.stop()) Toast?.info?.('Radio stopped — the queue keeps playing.');
  closeOverlay();
}

/** "Not this" for the playing track. */
function notThis() {
  const s = radioSession();
  if (!s || !s.notThis()) return false;
  Toast?.info?.('Got it — you’ll hear that one less.');
  return true;
}

function openOverlay() {
  const ov = $('radio-overlay');
  if (!ov) return;
  _focusReturn = document.activeElement;
  ov.classList.remove('hidden');
  _renderNow();
  _startScope();
  $('radio-close')?.focus();
}

function closeOverlay() {
  const ov = $('radio-overlay');
  if (!ov || ov.classList.contains('hidden')) return;
  ov.classList.add('hidden');
  _stopScope();
  try { _focusReturn?.focus?.(); } catch (_) {}
}

function _playlistName() {
  const label = radioSession()?.label || 'Radio';
  return `Radio · ${label.replace(/^like\s+/, '').replace(/^[\u201c"]|[\u201d"]$/g, '')}`;
}

async function saveAsPlaylist() {
  const ids = [Player.currentTrack, ...Player.autoUpcoming].map(t => t && t.id).filter(Boolean);
  if (!ids.length) { Toast?.info?.('Nothing to save yet.'); return; }
  try {
    const r = await fetch('/api/playlists', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: _playlistName(), track_ids: ids }),
    });
    if (!r.ok) {
      let msg = 'Could not save the playlist.';
      try { msg = (await r.json()).detail || msg; } catch (_) {}
      throw new Error(msg);
    }
    (Toast?.ok || Toast?.info)?.(`Saved as “${_playlistName()}” (${ids.length} track${ids.length === 1 ? '' : 's'}).`);
    try { Playlist.refresh(); } catch (_) {}
  } catch (e) {
    Toast?.error?.(e.message || 'Could not save the playlist.');
  }
}

// ── Wiring ────────────────────────────────────────────────────────────────────

function _bind() {
  // ×, the backdrop and Esc close the view only: the session plays on.
  $('radio-close')?.addEventListener('click', closeOverlay);
  $('radio-overlay')?.addEventListener('click', (e) => {
    if (e.target === $('radio-overlay')) closeOverlay();
  });
  $('radio-stop')?.addEventListener('click', stop);
  $('radio-notthis')?.addEventListener('click', notThis);
  $('radio-save')?.addEventListener('click', saveAsPlaylist);
  $('radio-prev')?.addEventListener('click', () => Player.prev());
  $('radio-next')?.addEventListener('click', () => Player.next());
  $('radio-play')?.addEventListener('click', () => { Player.playPause(); _renderNow(); });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && _overlayOpen()) { e.stopPropagation(); closeOverlay(); }
  }, true);
  window.addEventListener('resize', () => { if (_overlayOpen()) _sizeScope(); });
  Player.on('trackchange', () => { if (_overlayOpen()) _renderNow(); });
  Player.on('statechange', () => { if (_overlayOpen()) _renderNow(); });
  Player.on('queuechange', () => { if (_overlayOpen()) _renderUpNext(); });
}
// app.js hands the session over once it made it (after the sign-in).
let _attached = null;
function attach(session) {
  if (!session || _attached === session) return;
  _attached = session;
  session.onChange(_onSession);
  _onSession(session.desc);
}
_bind();

export const RadioMode = {
  get active() { return _active; },
  attach, stop, notThis, openOverlay, closeOverlay, saveAsPlaylist,
  maybeRefill: (force) => radioSession()?.maybeRefill(force) ?? Promise.resolve(0),
};
// Test/debug escape hatch — same pattern as window.Toast.
window.RadioMode = RadioMode;
