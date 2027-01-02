// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * player/bar_medium.js — the Retro hi-fi player bar's medium: in Retro
 * (ui_style.js) the cover in the bar's corner (#player-art) is printed on the
 * medium the phone's Now Playing shows (mobile/np_medium.js): a cassette for
 * ordinary music, radio and nothing loaded; for retro music its machine's 5¼"
 * or 3½" floppy, 3" disk, cartridge or CD.  Modern keeps the plain cover.
 *
 * One drawing for both pages: np_medium.js draws it, css/np-medium.css styles
 * and animates it (the host is .np-medium-host, round #player-art); the bar
 * sizes it (css/player-styles.css).  In Retro the host gets the phone's deck
 * structure — .m-np (the state: data-state, data-src, data-medium,
 * data-variant, --np-pos, --npd-head) round .m-np-cassette (the stage: the
 * label .m-np-art, the reel window, the medium's drawing .m-npd) — and what
 * app.js paints (the cover <img> or the format glyph) goes on the label:
 * ``slot()`` is the label in Retro, the host itself in Modern.  A style
 * switch moves what is painted between the two, so no cover is asked again.
 *
 * No per-frame work: the CSS animates (paused unless it plays, still under
 * reduced motion); the player's timeupdate (a few a second) sets the tape's
 * position, a disk's head, a CD's rate and the reels' rates.
 *
 *   createBarMedium({ host, player }) → { slot(), paint(track), glyph(track), state(), get on(), get shown() }
 *     host    #player-art (keeps its role, tabindex, label and listeners)
 *     player  Player (currentTrack, cuedTrack, cuedSec, currentTime, playing,
 *             stationMode, on('statechange' | 'timeupdate'))
 *   paint(track)  what the bar shows now (null: nothing; a station: the cassette);
 *                 another track's cover leaves the label at once (its glyph
 *                 until the new cover loads, as on the phone)
 *   glyph(track)  the format glyph for the label (Retro: the medium's — a
 *                 floppy on a disk …, np_medium.js mediumGlyph)
 *   state()       the play state again (it follows the player's statechange)
 */
import { getUiStyle, onUiStyleChange } from '../ui_style.js';
import { artPlaceholderEmoji } from '../utils.js';
import { mediumFor, mediumMarkup, mediumArtBox, mediumCounter, mediumGlyph, reelRates, createDiscSpin,
         CASSETTE } from '../mobile/np_medium.js';

const _rm = typeof window !== 'undefined' && window.matchMedia
  ? window.matchMedia('(prefers-reduced-motion: reduce)') : null;

export function createBarMedium({ host, player }) {
  let on = false;
  let stage = null, label = null, npd = null, reels = [];
  let track = null;            // what the bar shows (paint)
  let trackKey = '';
  let shown = null;            // the medium drawn (one frozen object per kind)
  let pos = -1, head = -1, reelRate = [NaN, NaN];
  const disc = createDiscSpin(host, '.m-npd-spin, .m-np-art');

  const slot = () => (on && label) || host;
  const _medOf = (t) => ((!t || t.station) ? CASSETTE : mediumFor(t));
  const _key = (t) => (!t ? '' : t.station ? `st:${t.id || ''}:${t.title || ''}` : `${t.id || ''}~${t.subsong ?? ''}`);
  const glyph = (t) => {
    const g = t ? artPlaceholderEmoji(t) : '\u{1F50A}';
    return on ? mediumGlyph(_medOf(t).medium, g) : g;
  };

  const _el = (tag, cls) => { const e = document.createElement(tag); if (cls) e.className = cls; return e; };

  // The phone's deck (nowplaying.js): the label, the reel window, the medium.
  function _build() {
    stage = _el('div', 'm-np-cassette');
    label = _el('div', 'm-np-art');
    const tape = _el('div', 'm-np-tape');
    reels = [0, 1].map(() => { const r = _el('span', 'm-np-reel'), i = _el('i'); r.append(i); tape.append(r); return i; });
    npd = _el('div', 'm-npd');
    for (const e of [tape, npd]) e.setAttribute('aria-hidden', 'true');
    stage.append(label, tape, npd);
    label.append(...host.childNodes);          // (the cover or the glyph app.js painted)
    host.append(stage);
    host.classList.add('m-np');
    shown = null; pos = -1; head = -1; reelRate = [NaN, NaN]; disc.reset();
    on = true;
    paint(track);
  }

  function _teardown() {
    on = false;
    if (label) host.replaceChildren(...label.childNodes);
    stage = label = npd = null; reels = [];
    host.classList.remove('m-np');
    for (const k of ['medium', 'variant', 'state', 'src']) delete host.dataset[k];
    for (const p of ['--np-pos', '--npd-head']) host.style.removeProperty(p);
    shown = null;
  }

  function _apply(style) {
    if ((style === 'retro') === on) return;
    if (style === 'retro') _build(); else _teardown();
    // A placeholder glyph follows the style too (Retro: the medium's).
    const ph = slot().querySelector(':scope > .art-placeholder');
    if (ph) ph.textContent = glyph(track);
  }

  // The tape's (or the head's) place: 0…1 of the track; a station's reels sit
  // in the middle (the CSS, data-src="radio").
  function _where() {
    if (!track || track.station) return 0;
    const dur = Number(track.duration) || 0;
    const live = player.currentTrack === track;
    const sec = live ? (Number(player.currentTime) || 0) : (player.cuedTrack === track ? Number(player.cuedSec) || 0 : 0);
    return dur > 0 ? Math.min(1, Math.max(0, sec / dur)) : 0;
  }

  // The playing element's speed (the Piano tab's slow play): the reels and the
  // disc turn that much slower.  Read at every position update (timeupdate,
  // ~4/s), so a change shows within a quarter second.
  const _speed = () => {
    const r = Number(player.audio && player.audio.playbackRate);
    return r > 0 && Number.isFinite(r) ? r : 1;
  };

  function _position(p) {
    if (!on) return;
    p = Math.round(p * 1000) / 1000;
    if (p !== pos) { pos = p; host.style.setProperty('--np-pos', String(p)); }
    const m = shown || CASSETTE;
    if (m.medium === 'cassette') { _reels(); return; }
    const mc = mediumCounter(m.medium, m.variant, p);
    const h = mc && mc.unit === 'TRK' ? mc.head : -1;          // (a disk's head, a CD's pickup; a cartridge has none)
    if (h !== head) {
      head = h;
      if (h >= 0) host.style.setProperty('--npd-head', h.toFixed(4)); else host.style.removeProperty('--npd-head');
    }
    if (mc && mc.spin) disc.spin(mc.spin * _speed());
  }

  function _reels() {
    const k = host.dataset.src === 'radio' ? 1 : _speed();
    const rates = reelRates(host.dataset.src === 'radio' ? 0.5 : Math.max(0, pos)).map((r) => r * k);
    reels.forEach((el, i) => {
      if (Math.abs(rates[i] - reelRate[i]) < 0.02) return;
      const anims = el.getAnimations ? el.getAnimations() : [];
      for (const a of anims) { try { a.playbackRate = rates[i]; } catch (_) {} }
      if (anims.length) reelRate[i] = rates[i];
    });
  }

  function state() {
    if (!on) return;
    const loaded = !!(player.currentTrack || player.cuedTrack || track);
    const s = player.playing ? 'playing' : loaded ? 'paused' : 'stop';
    if (host.dataset.state !== s) host.dataset.state = s;
    const radio = !!(track && track.station) || !!player.stationMode;
    if (radio) host.dataset.src = 'radio'; else delete host.dataset.src;
  }

  function paint(t) {
    const prevKey = trackKey;
    track = t || null;
    trackKey = _key(track);
    if (!on) return;
    const m = _medOf(track);
    // another track: the last one's cover leaves the label now, not when the
    // new one has loaded (it would sit on the wrong medium meanwhile)
    if (trackKey !== prevKey && track && label.querySelector('img')) {
      const ph = _el('span', 'art-placeholder');
      ph.textContent = glyph(track);
      label.replaceChildren(ph);
    }
    if (m !== shown) {
      shown = m;
      npd.innerHTML = mediumMarkup(m);
      const b = mediumArtBox(m);
      for (const [k, v] of [['--npd-al', b && b.left], ['--npd-at', b && b.top], ['--npd-aw', b && b.width],
                            ['--npd-ah', b && b.height], ['--npd-op', b && b.op], ['--npd-gs', b && b.gs]]) {
        if (v) stage.style.setProperty(k, v); else stage.style.removeProperty(k);
      }
      if (m.medium === 'cassette') { delete host.dataset.medium; delete host.dataset.variant; }
      else { host.dataset.medium = m.medium; host.dataset.variant = m.variant; }
      // (the reels or the disc: new animations, at rate 1)
      head = -1; host.style.removeProperty('--npd-head'); reelRate = [NaN, NaN]; disc.reset();
    }
    // a floppy's label and a CD have the title written on them
    const title = npd.querySelector('.m-npd-title');
    if (title) {
      const txt = (track && !track.station && track.title) || '';
      if (title.textContent !== txt) title.textContent = txt;
    }
    state();
    _position(_where());
  }

  // Waiting for sound — the playing element says ``waiting`` / ``stalled``
  // (a track buffering, a station tuning or reconnecting) for longer than
  // WAIT_MS: data-wait, and the reels / discs stop (np-medium.css) until it
  // plays again, or a seek moves the time.  (The element is looked up each
  // time — cheap — should the player ever hand out another.)
  const WAIT_MS = 300;
  let watched = null, waitTimer = 0, waitAt = 0;
  const _setWait = (w) => {
    clearTimeout(waitTimer); waitTimer = 0;
    if (w) { host.dataset.wait = ''; waitAt = Number(player.currentTime) || 0; }
    else delete host.dataset.wait;
  };
  const _onWait = () => { if (!waitTimer && !('wait' in host.dataset)) waitTimer = setTimeout(() => _setWait(true), WAIT_MS); };
  const _onFlow = () => _setWait(false);
  const _watch = () => {
    const a = player.audio || null;
    if (a === watched) return;
    if (watched && watched.removeEventListener) {
      for (const ev of ['waiting', 'stalled']) watched.removeEventListener(ev, _onWait);
      for (const ev of ['playing', 'pause', 'ended', 'emptied', 'seeked']) watched.removeEventListener(ev, _onFlow);
    }
    watched = a;
    _setWait(false);
    if (a && a.addEventListener) {
      for (const ev of ['waiting', 'stalled']) a.addEventListener(ev, _onWait);
      for (const ev of ['playing', 'pause', 'ended', 'emptied', 'seeked']) a.addEventListener(ev, _onFlow);
    }
  };

  player.on('statechange', () => { _watch(); state(); if (on && (shown || CASSETTE).medium === 'cassette') _reels(); });
  player.on('trackchange', () => _watch());
  player.on('timeupdate', ({ current, duration } = {}) => {
    // (sound again: the time has moved on from where it stopped — a time
    // update at the stop itself, as some engines send, is no sound)
    if ('wait' in host.dataset && Math.abs((Number(current) || 0) - waitAt) > 0.1) _setWait(false);
    if (!on || !track || track.station || player.currentTrack !== track) return;
    const d = Number(duration) || Number(track.duration) || 0;
    _position(d > 0 ? Math.min(1, Math.max(0, (Number(current) || 0) / d)) : 0);
  });
  if (_rm) {
    const onRm = () => { if (!on) return; reelRate = [NaN, NaN]; disc.reset(); head = -1; _position(Math.max(0, pos)); };
    if (_rm.addEventListener) _rm.addEventListener('change', onRm);
    else if (_rm.addListener) _rm.addListener(onRm);
  }
  onUiStyleChange(_apply);
  _apply(getUiStyle());
  _watch();

  return {
    slot, paint, glyph, state,
    get on() { return on; },
    get shown() { return on ? (shown || CASSETTE) : null; },
  };
}
