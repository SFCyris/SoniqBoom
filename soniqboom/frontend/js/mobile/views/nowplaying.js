// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * nowplaying.js — Mobile Now Playing view: artwork, scrubber, transport, and
 * the tune list of a multi-tune file (SID, Amiga modules, console rips …).
 */
import { Player } from '../../player.js';
import { MobileRadio, paintStationArt, forgetStationArt } from '../radio-player.js';
import { Toast, artPlaceholderEmoji, subsongStart, subsongStartOf, subsongWireToTune,
         subsongTuneToWire, staticArtUrl } from '../../utils.js';
import { subsongVirtualTrack, TUNE_CHIP_FORMAT_NAMES } from '../../tunes.js';
import { fmtDur, freshArt, reaskArt, trackActions } from './_common.js';
import { healthBadge } from '../../health.js';
import { mountNpVisuals } from './np_visuals.js';
import { vuExpectedVoices } from '../../vu/vumr.js';
import { attachSeekGesture } from '../seek_gesture.js';
import { mediumFor, mediumMarkup, mediumArtBox, mediumGlyph, CASSETTE } from '../np_medium.js';
import { attachSleepTimer, SLEEP_CHOICES } from '../../player/sleep_timer.js';
import { Stars } from '../../stars.js';
import { radioSession } from '../../radio_session.js';
import { openVoicesSheet, voicesKeyShown, voicesEngaged, onVoicesChange } from '../voices_sheet.js';

export function mountNowPlaying(root, ctx) {
  // A portable cassette player's face (Retro hi-fi, the phone's only look —
  // css/mobile.css): the cover as the cassette's label with the reels in its
  // window, title / artist on a VFD strip, time windows round a ribbed seek
  // slot, keys with lamps.  .m-np carries the state the CSS needs: data-state
  // (playing | paused | stop), data-src="radio", data-shuffle, data-repeat,
  // --np-pos (0…1, how far the tape has run).  The meter display (.m-npm), the
  // waveform in the seek slot (.m-npw), the tape counter and the reels' speed:
  // np_visuals.js (css/mobile-visuals.css).  The cast key (#m-np-cast) shows
  // only where the mini player — which has the other one — steps aside while
  // Now Playing is open (a phone, css/mobile.css); it works the mini player's
  // (#btn-cast, cast_picker.js) and mirrors its state.  Retro music shows
  // its machine's medium in the cassette's place (np_medium.js: a 5¼" or a
  // 3½" floppy, a 3" disk, a cartridge, a CD — .m-npd, data-medium on .m-np).
  root.innerHTML = `
    <div class="m-np" data-state="stop">
      <div class="m-np-deck">
        <div class="m-np-cassette">
          <div class="m-np-art" id="m-np-art"><span></span></div>
          <div class="m-np-tape" aria-hidden="true">
            <span class="m-np-reel"><i></i></span>
            <span class="m-np-reel"><i></i></span>
          </div>
          <div class="m-npd" id="m-npd" aria-hidden="true"></div>
        </div>
        <div class="m-np-strip" id="m-np-strip" hidden>
          <button type="button" class="m-np-btn m-np-voices" id="m-np-voices" aria-haspopup="dialog" data-engaged="off" hidden>VOICES</button>
          <div class="m-np-radio" id="m-np-radio" hidden>
            <span class="m-np-radio-label" id="m-np-radio-label"></span>
            <button type="button" class="m-np-btn m-np-radio-stop" id="m-np-radio-stop">STOP</button>
          </div>
        </div>
        <div class="m-npm" id="m-npm" data-mode="meter" data-viz="on">
          <div class="m-npm-legend" role="group" aria-label="Meter display picker">
            <button type="button" class="m-npm-mode" data-mode="meter" aria-pressed="false">METER</button>
            <button type="button" class="m-npm-mode" data-mode="spectrum" aria-pressed="false">SPECTRUM</button>
            <button type="button" class="m-npm-mode" data-mode="scope" aria-pressed="false">SCOPE</button>
            <span class="m-npm-peak" id="m-npm-peak" aria-hidden="true">PEAK</span>
            <span class="m-npm-count" id="m-npm-count" aria-hidden="true"><i>0</i><i>0</i><i>0</i></span>
          </div>
          <button type="button" class="m-npm-glass" id="m-npm-glass" aria-label="Meter display" aria-describedby="m-npm-desc">
            <span class="m-npm-leds" id="m-npm-leds"></span>
            <canvas class="m-npm-cvs" id="m-npm-cvs"></canvas>
            <span class="m-npm-note" id="m-npm-note"></span>
          </button>
          <button type="button" class="m-npm-off" id="m-npm-off" hidden>Meters off · tap to turn them on</button>
          <span class="m-npm-said" id="m-npm-desc" hidden></span>
          <span class="m-npm-said" id="m-npm-said" role="status" aria-live="polite"></span>
        </div>
        <div class="m-np-vfd">
          <div class="m-np-ann" aria-hidden="true">
            <span class="m-np-ann-state" id="m-np-ann-state">STOP</span>
            <span class="m-np-ann-src" id="m-np-ann-src"></span>
            <span class="m-np-ann-flag" data-ann="shuffle">SHUF</span>
            <span class="m-np-ann-flag" data-ann="repeat">RPT</span>
            <span class="m-np-ann-flag" data-ann="sleep">SLEEP</span>
          </div>
          <div class="m-np-meta">
            <div class="m-np-title"  id="m-np-title">No track playing</div>
            <div class="m-np-artist" id="m-np-artist"></div>
          </div>
          <button type="button" class="m-np-like" id="m-np-like" aria-pressed="false" aria-label="Love" hidden>♥︎</button>
        </div>
        <div class="m-np-scrubber-wrap">
          <div class="m-npw" id="m-npw" aria-hidden="true" hidden><canvas></canvas><canvas></canvas></div>
          <input class="m-np-scrubber" id="m-np-scrubber" type="range" min="0" max="100" value="0" step="0.1" aria-label="Position">
          <div class="m-np-seek" id="m-np-seek" aria-hidden="true"></div>
          <div class="m-np-times">
            <span id="m-np-cur">0:00</span>
            <span id="m-np-dur">0:00</span>
          </div>
        </div>
        <div class="m-np-transport">
          <button class="m-np-btn"         id="m-np-prev"    aria-label="Previous">⏮&#xFE0E;</button>
          <button class="m-np-btn primary" id="m-np-play"    aria-label="Play/Pause">▶&#xFE0E;</button>
          <button class="m-np-btn"         id="m-np-next"    aria-label="Next">⏭&#xFE0E;</button>
        </div>
        <div class="m-np-transport m-np-modes">
          <button class="m-np-btn" id="m-np-shuffle" aria-label="Shuffle" aria-pressed="false">⇄</button>
          <button class="m-np-btn" id="m-np-repeat"  aria-label="Repeat" aria-pressed="false">↻</button>
          <button class="m-np-btn m-np-more" id="m-np-more" aria-label="More for this track" aria-haspopup="dialog">⋯</button>
          <button class="m-np-btn m-np-cast" id="m-np-cast" aria-label="Cast to device (Beta)" aria-haspopup="dialog" aria-expanded="false" data-casting="off"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 16.1A5 5 0 0 1 5.9 20M2 12.05A9 9 0 0 1 9.95 20M2 8V6a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-6"/><line x1="2" y1="20" x2="2.01" y2="20"/></svg></button>
        </div>
      </div>
      <section class="m-np-tunes" id="m-np-tunes" aria-labelledby="m-np-tunes-hdr" hidden>
        <div class="m-np-tunes-hdr" id="m-np-tunes-hdr">Tunes <span class="m-np-tunes-count" id="m-np-tunes-count"></span></div>
        <div class="m-np-tune-list" id="m-np-tune-list" role="list"></div>
      </section>
    </div>
  `;

  const np       = root.querySelector('.m-np');
  const annState = root.querySelector('#m-np-ann-state');
  const annSrc   = root.querySelector('#m-np-ann-src');
  const art      = root.querySelector('#m-np-art');
  const titleEl  = root.querySelector('#m-np-title');
  const artistEl = root.querySelector('#m-np-artist');
  const scrub    = root.querySelector('#m-np-scrubber');
  const seekEl   = root.querySelector('#m-np-seek');
  const curEl    = root.querySelector('#m-np-cur');
  const durEl    = root.querySelector('#m-np-dur');
  const playBtn  = root.querySelector('#m-np-play');
  const prevBtn  = root.querySelector('#m-np-prev');
  const nextBtn  = root.querySelector('#m-np-next');
  const shufBtn  = root.querySelector('#m-np-shuffle');
  const repBtn   = root.querySelector('#m-np-repeat');
  const tunesEl  = root.querySelector('#m-np-tunes');
  const tuneCountEl = root.querySelector('#m-np-tunes-count');
  const tuneList = root.querySelector('#m-np-tune-list');
  const stage    = root.querySelector('.m-np-cassette');
  const npd      = root.querySelector('#m-npd');

  let _scrubbing = false;
  const _onAir = () => MobileRadio.status === 'live' || MobileRadio.status === 'paused';
  let _showingStation = false;      // the times say "● LIVE" (renderStation)

  // The scrubber's position also fills the played part of its track (--np-pct)
  // and, in Retro, sets how much tape sits on each reel (--np-pos on .m-np).
  function setScrub(v) {
    const pct = Math.min(100, Math.max(0, Number(v) || 0));
    scrub.value = String(pct);
    scrub.style.setProperty('--np-pct', `${pct}%`);
    np.style.setProperty('--np-pos', String(pct / 100));
    if (visuals) visuals.position(pct / 100);
  }
  let visuals = null;

  // The VFD's source annunciator: the format (a tracker's voice count after
  // it — a SID's 3 per chip, as the meter shows them), LIVE for a station;
  // empty with nothing loaded.
  function paintSource(t) {
    let txt = '';
    if (MobileRadio.active) txt = _onAir() ? 'LIVE' : '';
    else if (t) {
      // a long player name ("Sonic Arranger") gives way to the file's type
      const f = String(t.format || '').split('/')[0].trim().toUpperCase();
      const ext = (String(t.path || '').split('::').pop().match(/\.([a-z0-9]{1,5})$/i) || [])[1] || '';
      txt = f.length <= 8 ? f : (ext ? ext.toUpperCase() : f.split(/\s+/)[0].slice(0, 8));
      // (a SID's channels are its chips — known once the scan has read them)
      const ch = Number(t.channels) > 0 ? (vuExpectedVoices(t) || Number(t.channels)) : 0;
      if (txt && ch > 2 && ch <= 64) txt += ` ${ch}CH`;
    }
    if (annSrc.textContent !== txt) annSrc.textContent = txt;
  }

  // (U+FE0E: drawn as text in the key's legend colour — iOS shows ⏸ / ▶ as emoji)
  const PLAY_GLYPH = '\u25B6\uFE0E', PAUSE_GLYPH = '\u23F8\uFE0E';

  // What the transport does: the play key's glyph; for the CSS the play lamp
  // and the reels (data-state), the VFD's PLAY / PAUSE / STOP, the radio source.
  // ``playing`` = the Player's statechange value (read from the source otherwise).
  // A station that comes up or recovers keeps the pause key (a tap stops the
  // attempt) but no reels turn: TUNING / BUFFER / RECONNECT on the VFD.
  // A track still starting (a render or a conversion — Player.isStarting)
  // reads the same way: the pause key, STARTING on the VFD, the play lamp
  // blinking (data-starting, mobile.css); a press leaves the start alone, as
  // the desktop's bar does.
  const RADIO_ANN = { tuning: 'TUNING', buffering: 'BUFFER', reconnecting: 'RECONNECT' };
  function paintState(playing) {
    const radio = MobileRadio.active;
    if (radio) playing = MobileRadio.playing;
    else if (typeof playing !== 'boolean') playing = Player.playing;
    const starting = !radio && Player.isStarting === true;
    if (starting) playing = true;
    const loaded = radio || !!Player.currentTrack || !!Player.cuedTrack;
    const waitWord = (radio && playing && RADIO_ANN[MobileRadio.status]) || (starting ? 'STARTING' : '');
    const state = playing && !waitWord ? 'playing' : (loaded ? 'paused' : 'stop');
    playBtn.textContent = playing ? PAUSE_GLYPH : PLAY_GLYPH;
    np.dataset.state = state;
    if (starting) {
      np.dataset.starting = 'on';
      playBtn.setAttribute('aria-busy', 'true');
      playBtn.setAttribute('aria-label', 'Starting\u2026');
    } else {
      delete np.dataset.starting;
      playBtn.removeAttribute('aria-busy');
      playBtn.setAttribute('aria-label', 'Play/Pause');
    }
    annState.textContent = waitWord ? `\u25CC ${waitWord}`
      : state === 'playing' ? `${PLAY_GLYPH} PLAY` : state === 'paused' ? '❚❚ PAUSE' : '■ STOP';
    if (radio) np.dataset.src = 'radio'; else delete np.dataset.src;
  }

  // The medium in the deck (np_medium.js): the cassette for a station, for
  // nothing loaded and for ordinary music; for retro music its machine's —
  // drawn once per kind, the cover moved onto its label, the deck's caption
  // and counter its (mobile-visuals.css, np_visuals.js).  A floppy's label
  // has the title written on it.
  let _medShown = CASSETTE;           // (one frozen object per kind: np_medium.js)
  function paintMedium(t) {
    const m = (MobileRadio.active || !t) ? CASSETTE : mediumFor(t);
    if (m !== _medShown) {
      _medShown = m;
      npd.innerHTML = mediumMarkup(m);
      const b = mediumArtBox(m);
      for (const [k, v] of [['--npd-al', b && b.left], ['--npd-at', b && b.top], ['--npd-aw', b && b.width],
                            ['--npd-ah', b && b.height], ['--npd-op', b && b.op], ['--npd-gs', b && b.gs]]) {
        if (v) stage.style.setProperty(k, v); else stage.style.removeProperty(k);
      }
      if (m.medium === 'cassette') { delete np.dataset.medium; delete np.dataset.variant; }
      else { np.dataset.medium = m.medium; np.dataset.variant = m.variant; }
      if (visuals) visuals.position(Number(scrub.value) / 100);     // (its counter)
    }
    const label = npd.querySelector('.m-npd-title');
    if (label) {
      const txt = (t && t.title) || '';
      if (label.textContent !== txt) label.textContent = txt;
    }
    return m;
  }

  // A station: its name and its logo on the cassette label — and, while it
  // says what it plays (MobileRadio.now: a station played through the relay),
  // the song with the artist and the station under it, and the song's cover
  // on the label once one was found (the logo stays under it, and is back for
  // a song without a cover).
  function renderStation(st) {
    const now = MobileRadio.now;
    const lines = MobileRadio.lines;
    titleEl.textContent  = lines.title;
    artistEl.textContent = lines.sub;
    art.__artSrc = null;
    paintMedium(null);
    paintStationArt(art, { logo: (st && st.favicon) || '', cover: (now && now.cover) || '' });
    // Live stream — no seekable position.  "● LIVE" only while it is on the
    // air (or paused there): tuning in / recovering shows no live signal.
    setScrub(0); scrub.disabled = true;
    curEl.textContent = _onAir() ? '● LIVE' : '--:--'; durEl.textContent = '';
    _showingStation = true;
    paintSource(null);
  }

  function renderTrack(t) {
    paintState();
    // Radio is the active source while a station plays.
    if (MobileRadio.active) { renderStation(MobileRadio.station); return; }
    scrub.disabled = false;
    // A station stopped: its "● LIVE" goes (the next timeupdate fills the times in).
    if (_showingStation) {
      _showingStation = false;
      setScrub(0);
      curEl.textContent = '0:00';
      durEl.textContent = fmtDur(Number(t && t.duration) || 0) || '0:00';
    }
    // Nothing loaded, but a queue waits for ▶ (restored after a reload, or
    // resumed from another device): show that track at the position ▶ starts.
    const cued = t ? null : (Player.cuedTrack || null);
    if (cued) {
      t = cued;
      const sec = Player.cuedSec || 0;
      const dur = Number(cued.duration) || 0;
      setScrub(dur > 0 ? (sec / dur) * 100 : 0);
      curEl.textContent = fmtDur(sec) || '0:00';
      durEl.textContent = fmtDur(dur);
    }
    _shownCuedKey = cued ? `${cued.id}~${cued.subsong ?? ''}` : null;
    paintSource(t);
    const medium = paintMedium(t).medium;
    if (!t) {
      titleEl.textContent  = 'No track playing';
      artistEl.textContent = '';
      // Layered placeholder with the default 🔊 glyph (no track to ask
      // ``artPlaceholderEmoji`` about format).
      forgetStationArt(art);
      art.__artSrc = null;
      art.innerHTML = '<span>\u{1F50A}</span>';
      setScrub(0); curEl.textContent = '0:00'; durEl.textContent = '0:00';
      return;
    }
    // A picked tune of a multi-tune file: its number after the title (the
    // wire maps to it with the file's start song — utils.js).
    const _subTotal = t.subsongTotal || t.subsongs;
    const _tune = (Number.isInteger(t.subsong) && _subTotal > 1)
      ? ` · Tune ${subsongWireToTune(t.subsong, subsongStartOf(t), _subTotal)} / ${_subTotal}` : '';
    titleEl.textContent  = (t.title  || '—') + _tune;   // wipes any prior badge
    const _health = healthBadge(t);     // a playback problem (health.js)
    if (_health) titleEl.appendChild(_health);
    artistEl.textContent = [t.artist || t.album_artist, t.album].filter(Boolean).join(' — ');
    // Layered placeholder + cover img (same pattern as mobile mini-player
    // and the desktop row covers).  The img fades in via the ``.loaded``
    // class on successful decode; onerror removes it so the format
    // glyph stays put — no broken-image glyph ever paints.
    forgetStationArt(art);
    art.innerHTML = '';
    const span = document.createElement('span');
    // (on a disk or a cartridge the generic glyphs give way to its medium's — np_medium.js)
    span.textContent = mediumGlyph(medium, artPlaceholderEmoji(t));
    art.appendChild(span);
    const artSrc = freshArt(t.id ? `/api/art/${t.id}/lg.jpg?fallback=none` : staticArtUrl(t.cover_art));
    art.__artSrc = artSrc;     // (asked again when the cover changes — _common.js)
    if (artSrc) {
      const img = new Image();
      img.alt = '';
      img.decoding = 'async';   // lg art decode off the main thread
      img.onload  = () => img.classList.add('loaded');
      img.onerror = () => img.remove();
      art.appendChild(img);
      img.src = artSrc;
    }
  }

  // ── Tunes of a multi-tune file ─────────────────────────────────────────
  // The playing file's tunes, in tune order; a tap plays that tune (the
  // queue becomes that one tune, like the desktop Track Info picker).  The
  // count, the start song (SID / SNDH: it moves the wires) and the default
  // tune — the one a plain play plays, marked "default" — come from
  // /extended.  For an Amiga module or a console rip the server learns the
  // default on the first play (its first tune that isn't empty): while it is
  // unknown, or /extended failed, the list asks again a few times.
  let _tunes = null;          // { id, count, start, def, lengths, base, settled }
  let _tunesAbort = null;
  let _tunesRetry = null;
  const _TUNES_RETRY_MS = [1500, 4000, 10000];

  function _tuneRows() {
    const st = _tunes;
    const rows = [];
    for (let n = 1; n <= st.count; n++) {
      const wire = subsongTuneToWire(n, st.start, st.count);
      const isDef = n === st.def;
      const len = Array.isArray(st.lengths) ? fmtDur(Number(st.lengths[n - 1]) || 0) : '';
      rows.push(`<div class="m-np-tune-item" role="listitem">`
        + `<button type="button" class="m-np-tune" data-wire="${wire}"`
        + ` aria-label="Play tune ${n}${isDef ? ' (default)' : ''}">`
        + `<span class="m-np-tune-name">Tune ${n}</span>`
        + (isDef ? '<span class="m-np-tune-def">default</span>' : '')
        + `<span class="m-np-tune-len">${len}</span></button></div>`);
    }
    tuneList.innerHTML = rows.join('');
  }

  function _markPlayingTune() {
    const st = _tunes;
    if (!st) return;
    const cur = Player.currentTrack;
    // A plain play of the file (no ``subsong``) plays its default tune.
    const wire = (cur && cur.id === st.id)
      ? (Number.isInteger(cur.subsong) ? cur.subsong : subsongTuneToWire(st.def, st.start, st.count))
      : -1;
    for (const b of tuneList.querySelectorAll('.m-np-tune')) {
      const on = Number(b.dataset.wire) === wire;
      b.classList.toggle('playing', on);
      if (on) b.setAttribute('aria-current', 'true'); else b.removeAttribute('aria-current');
    }
  }

  function _hideTunes() {
    _tunes = null;
    if (_tunesRetry) { clearTimeout(_tunesRetry); _tunesRetry = null; }
    tunesEl.hidden = true;
    tuneList.innerHTML = '';
  }

  async function renderTunes(t, attempt = 0) {
    if (MobileRadio.active || !t || !t.id) { _hideTunes(); return; }
    if (_tunes && _tunes.id === t.id && (_tunes.settled || attempt === 0)) {
      _markPlayingTune();
      return;
    }
    const known = Number(t.subsongTotal || t.subsongs) || 0;
    if (!(known > 1) && !TUNE_CHIP_FORMAT_NAMES.has(t.format)) { _hideTunes(); return; }
    if (_tunesRetry) { clearTimeout(_tunesRetry); _tunesRetry = null; }
    if (_tunesAbort) { try { _tunesAbort.abort(); } catch (_) {} }
    const ctl = (typeof AbortController === 'function') ? new AbortController() : null;
    _tunesAbort = ctl;
    let data = null;
    try {
      const res = await fetch(`/api/tracks/${encodeURIComponent(t.id)}/extended`,
                              ctl ? { signal: ctl.signal } : undefined);
      if (res.ok) data = await res.json();
    } catch (e) {
      if (e && e.name === 'AbortError') return;      // a newer track owns the list
    } finally {
      if (_tunesAbort === ctl) _tunesAbort = null;
    }
    const cur = Player.currentTrack;
    if (!cur || cur.id !== t.id || MobileRadio.active) return;
    const count = (data && Number(data.subsongs) > 1) ? Number(data.subsongs) : known;
    if (!(count > 1)) {
      if (data || attempt >= _TUNES_RETRY_MS.length) { _hideTunes(); return; }
    } else {
      // The file itself (a picked tune's entry carries that tune's length).
      const base = { ...t };
      if (Number.isInteger(t.subsong)) base.duration = 0;
      for (const k of ['subsong', 'subsongTotal', 'subsongStart', 'subsongLabel']) delete base[k];
      const start = subsongStart((data && data.default_track) ?? subsongStartOf(t), count);
      const defTune = data && data.default_tune;
      _tunes = { id: t.id, count, start,
                 def: subsongStart(defTune ?? start, count),
                 lengths: (data && Array.isArray(data.hvsc_lengths)) ? data.hvsc_lengths : null,
                 base, settled: !!data && defTune != null && !data.default_tune_pending };
      tuneCountEl.textContent = `· ${count}`;
      _tuneRows();
      tunesEl.hidden = false;
      _markPlayingTune();
      if (_tunes.settled) return;
    }
    // Not known yet (or the request failed): ask again while this track plays.
    if (attempt < _TUNES_RETRY_MS.length) {
      _tunesRetry = setTimeout(() => {
        _tunesRetry = null;
        const now = Player.currentTrack;
        if (now && now.id === t.id) renderTunes(now, attempt + 1);
      }, _TUNES_RETRY_MS[attempt]);
    }
  }

  tuneList.addEventListener('click', (e) => {
    const b = e.target.closest('.m-np-tune');
    const st = _tunes;
    if (!b || !st) return;
    const wire = parseInt(b.dataset.wire, 10);
    if (!(wire >= 0)) return;
    Player.setQueue([subsongVirtualTrack(st.base, wire,
                     { count: st.count, start: st.start, lengths: st.lengths, def: st.def })], 0, { oneOff: true });
  });

  Player.on('trackchange', renderTrack);
  // The shown track's cover changed (art_ready / art_refresh — _common.js).
  document.addEventListener('soniqboom:art-changed', (e) => {
    if (!MobileRadio.active) reaskArt(art, art, e.detail && e.detail.id, e.detail && e.detail.missing);
  });
  Player.on('trackchange', (t) => { renderTunes(t); });
  // The playing track's row was re-read (an online collection's package
  // opened into its first tune, a catalogue tune's first-play read).
  document.addEventListener('soniqboom:track-refreshed', (e) => {
    const cur = Player.currentTrack;
    if (cur && e && e.detail && e.detail.id === cur.id) { renderTrack(cur); renderTunes(cur); }
  });
  // A playback problem reported / cleared for the playing track: its badge follows.
  document.addEventListener('soniqboom:health-changed', (e) => {
    const d = (e && e.detail) || {};
    const cur = Player.currentTrack;
    if (cur && Array.isArray(d.ids) && d.ids.includes(cur.id)) renderTrack(cur);
  });
  // The cued track (see renderTrack) appears, changes or goes: the resume /
  // restore, a queue edit, a clear.  Nothing to do while a track is loaded.
  let _shownCuedKey = null;
  const _renderCued = () => {
    if (MobileRadio.active || Player.currentTrack) return;
    const c = Player.cuedTrack || null;
    if ((c ? `${c.id}~${c.subsong ?? ''}` : null) === _shownCuedKey) return;
    renderTrack(null);
  };
  Player.on('cue', _renderCued);
  Player.on('queuechange', _renderCued);

  Player.on('statechange', ({ playing }) => {
    if (MobileRadio.active) return;         // radio owns the transport while active
    paintState(playing);
  });
  Player.on('startingchange', () => {
    if (!MobileRadio.active) paintState();
  });

  // The last position playback told (a gesture that ends without a seek, or
  // a seek that can't happen yet, shows it again).
  let _last = { current: 0, duration: 0, pct: 0 };
  Player.on('timeupdate', ({ current, duration, pct }) => {
    if (MobileRadio.active) return;
    _last = { current, duration, pct };
    if (!_scrubbing) {
      setScrub(pct);
      curEl.textContent = fmtDur(current);
    }
    durEl.textContent = fmtDur(duration);
  });
  Player.on('trackchange', () => { _last = { current: 0, duration: 0, pct: 0 }; });

  // Radio drives the view + play button while a station is the active source.
  MobileRadio.on('change', () => { renderTrack(Player.currentTrack); renderTunes(Player.currentTrack); });
  MobileRadio.on('state',  () => {
    if (MobileRadio.active) paintState();
  });
  // The station said another song, or the song's cover was found.
  MobileRadio.on('meta', () => { if (MobileRadio.active) renderStation(MobileRadio.station); });

  // Seeking.  A finger or a mouse anywhere on the slot (the groove and the
  // waveform in it, #m-np-seek over the input): a tap seeks to that spot, a
  // drag previews and seeks where it is lifted; a cancelled gesture seeks
  // nowhere (seek_gesture.js).  The range input under it is the keyboard's
  // and the screen reader's: input previews, change commits.
  const _lenNow = () => _last.duration || Number(Player.currentTrack?.duration) || 0;
  function previewAt(pct) {
    setScrub(pct);                          // the fill / tape / waveform follow the finger
    curEl.textContent = fmtDur((pct / 100) * _lenNow()) || '0:00';
  }
  // Back to what playback says (the clock follows it again).
  function showPlayback() {
    if (MobileRadio.active) return;
    if (!Player.currentTrack) {                  // a cued track: its place (or nothing)
      const c = Player.cuedTrack, dur = Number(c && c.duration) || 0, sec = c ? (Player.cuedSec || 0) : 0;
      setScrub(dur > 0 ? (sec / dur) * 100 : 0);
      curEl.textContent = fmtDur(sec) || '0:00';
      return;
    }
    setScrub(_last.pct);
    curEl.textContent = fmtDur(_last.current) || '0:00';
  }
  function seekTo(pct) {
    _scrubbing = false;
    // Nothing to seek in yet (no length known, or only a cued track): the
    // clock shows playback again instead of a place nothing went to.
    if (!Player.currentTrack || !(_last.duration > 0)) { showPlayback(); return; }
    previewAt(pct);
    Player.seek(pct);
  }
  attachSeekGesture(seekEl, {
    enabled: () => !scrub.disabled && !MobileRadio.active,
    preview: (pct) => { _scrubbing = true; previewAt(pct); },
    commit: seekTo,
    cancel: () => { _scrubbing = false; showPlayback(); },
  });
  scrub.addEventListener('input', () => { previewAt(parseFloat(scrub.value)); });
  scrub.addEventListener('change', () => { seekTo(parseFloat(scrub.value)); });

  playBtn.addEventListener('click', async () => {
    if (MobileRadio.active) { MobileRadio.toggle(); return; }
    if (!Player.currentTrack && Player.queue.length === 0) {
      ctx.toast('Tap a song to start playing');
      return;
    }
    Player.playPause();
  });
  prevBtn.addEventListener('click', () => { if (!MobileRadio.active) Player.prev(); });
  nextBtn.addEventListener('click', () => { if (!MobileRadio.active) Player.next(); });
  // On = aria-pressed (the CSS colours the key / lights its lamp) and the
  // VFD's SHUF / RPT annunciators (data-shuffle / data-repeat on .m-np).
  const paintShuffle = () => {
    shufBtn.setAttribute('aria-pressed', Player.shuffle ? 'true' : 'false');
    np.dataset.shuffle = Player.shuffle ? 'on' : 'off';
  };
  const paintRepeat = (mode = Player.repeatMode || 'none') => {
    repBtn.setAttribute('aria-pressed', mode === 'none' ? 'false' : 'true');
    repBtn.textContent = (mode === 'one') ? '↻¹' : '↻';
    np.dataset.repeat = mode;
  };
  Player.on('shufflechange', paintShuffle);
  paintShuffle();      // a restored queue may already have shuffle on
  shufBtn.addEventListener('click', () => {
    if (Player.radioActive) { ctx.toast('Radio Mode picks the order \u2014 shuffle is available again when radio stops.'); return; }
    ctx.toast(Player.toggleShuffle() ? 'Shuffle on' : 'Shuffle off');
  });
  repBtn.addEventListener('click', () => {
    const mode = Player.toggleRepeat();
    paintRepeat(mode);
    ctx.toast(`Repeat: ${mode}`);
  });

  // ⋯ (MORE): the playing track's sheet — Play next, Add to the queue, Add to
  // Playlist, Share, Report a problem (_common.js trackActions, without "Play
  // now": it plays) — and Go to its artist / its album: the Library opens it
  // (views/library.js 'sb:m-open-group'), its Back to that list.  The album
  // is the track's own (``of``: not every album of that name — the desktop's
  // "Go to album" rule).
  const moreBtn = root.querySelector('#m-np-more');
  const gctx = { player: Player, toast: ctx.toast, showSheet: ctx.showSheet };
  function openIn(kind, value, extra = {}) {
    ctx.navigate('library', () => {
      document.dispatchEvent(new CustomEvent('sb:m-open-group', { detail: { kind, value, ...extra } }));
    });
  }
  // The sleep timer (js/player/sleep_timer.js — one per page, the desktop's
  // rules): "Sleep timer" in this sheet, a station's included; SLEEP lit on
  // the VFD while it is set.  A station stops (MobileRadio.stop); iOS ignores
  // the volume, so there the timed stop doesn't fade (it stops at its end).
  const Sleep = attachSleepTimer({
    Player, toast: Toast,
    isStation: () => MobileRadio.active || !!Player.stationMode,
    stopStation: () => { if (MobileRadio.active) MobileRadio.stop(); else Player.stopStation(); },
    isCasting: () => !!window.SoniqBoomCastPicker?.casting,
    castPause: () => window.SoniqBoomCastPicker?.pause?.(),
    // (the station plays on its own element: that one fades)
    fadeElement: () => (MobileRadio.active ? MobileRadio.el : Player.audio),
  });
  // A station: its element steps the timer too (the Player's is parked and
  // silent, and a locked phone's timers run late), and "End of this track"
  // set before it doesn't apply to it (the Player says no 'trackchange').
  const _ticking = new WeakSet();
  MobileRadio.on('change', () => {
    const el = MobileRadio.el;
    if (el && !_ticking.has(el)) { _ticking.add(el); el.addEventListener('timeupdate', () => Sleep.tick()); }
    if (MobileRadio.active) Sleep.stationStarted();
  });
  const paintSleep = () => {
    const w = Sleep.status();
    np.dataset.sleep = w.on ? 'on' : 'off';
    moreBtn.setAttribute('aria-label', w.on ? `More for this track \u2014 ${w.long}` : 'More for this track');
  };
  Sleep.on(paintSleep);
  function sleepSheet() {
    const st = Sleep.state;
    const actions = SLEEP_CHOICES
      .filter((c) => c.id !== 'end' || Sleep.endOffered)
      .map((c) => ({ label: `${st.choice === c.id ? '\u2713 ' : ''}${c.label}`, onSelect: () => Sleep.arm(c.id) }));
    ctx.showSheet({ title: 'Sleep timer', text: Sleep.status().long, actions });
  }
  const sleepAction = () => ({ label: `\u263E Sleep timer \u00b7 ${Sleep.status().short}`, onSelect: sleepSheet });
  moreBtn.addEventListener('click', () => {
    if (MobileRadio.active) {          // (a station: no track actions — the sleep timer)
      ctx.showSheet({ title: MobileRadio.station?.name || 'Station', actions: [sleepAction()] });
      return;
    }
    const t = Player.currentTrack || Player.cuedTrack || null;
    if (!t || !t.id) {
      ctx.toast('Tap a song to start playing');
      return;
    }
    const actions = trackActions(t, gctx, { nowPlaying: true });
    const artist = String(t.artist || '').trim();
    const album = String(t.album || '').trim();
    if (artist) actions.push({ label: `\u2192 Go to artist \u00b7 ${artist}`, onSelect: () => openIn('artist', artist) });
    if (album) {
      const of = { id: t.id, artist: t.artist || '', album: t.album, album_artist: t.album_artist || '',
                   path: t.path || '' };
      actions.push({ label: `\u2192 Go to album \u00b7 ${album}`, onSelect: () => openIn('album', album, { of }) });
    }
    actions.push(sleepAction());
    ctx.showSheet({ title: t.title || 'Track', actions });
  });

  // The deck's cast key: the mini player's (#btn-cast) does the work — the
  // picker opens, its focus returns here — and its state shows here too.
  const castBtn = root.querySelector('#m-np-cast');
  const miniCast = document.getElementById('btn-cast');
  if (castBtn && miniCast) {
    castBtn.addEventListener('click', () => miniCast.click());
    const mirror = () => {
      castBtn.setAttribute('aria-expanded', miniCast.getAttribute('aria-expanded') === 'true' ? 'true' : 'false');
      castBtn.dataset.casting = miniCast.classList.contains('is-casting') ? 'on' : 'off';
      if (miniCast.title) castBtn.title = miniCast.title; else castBtn.removeAttribute('title');
    };
    new MutationObserver(mirror).observe(miniCast, { attributes: true, attributeFilter: ['class', 'aria-expanded', 'title'] });
    mirror();
  } else if (castBtn) castBtn.remove();

  // ── Under the medium: VOICES (mute / solo the playing tune's voices:
  // ../voices_sheet.js — its lamp amber while a voice is muted or soloed) and
  // the radio session's line, "Radio: <label>" with STOP, while an Instant
  // Mix or Autoplay runs (radio_session.js; a station of the Radio tab is no
  // session).  The strip shows only with one of them (data-strip: the
  // cassette gives way for it, css/mobile.css).  ♥ on the VFD: the playing
  // (or cued) track's Loved (stars.js), not for a station.
  const strip = root.querySelector('#m-np-strip');
  const voicesBtn = root.querySelector('#m-np-voices');
  const radioBox = root.querySelector('#m-np-radio');
  const radioLabel = root.querySelector('#m-np-radio-label');
  const radioStop = root.querySelector('#m-np-radio-stop');
  const likeBtn = root.querySelector('#m-np-like');
  const _likeTrack = () => (MobileRadio.active ? null : (Player.currentTrack || Player.cuedTrack || null));
  function paintExtras() {
    const t = MobileRadio.active ? null : Player.currentTrack;
    const vOn = !!t && voicesKeyShown(t);
    const engaged = vOn && voicesEngaged();
    voicesBtn.hidden = !vOn;
    voicesBtn.dataset.engaged = engaged ? 'on' : 'off';
    voicesBtn.setAttribute('aria-label', engaged ? 'Voices — some muted or soloed' : 'Voices — mute or solo');
    const RS = radioSession();
    const rOn = !!(RS && RS.active) && !MobileRadio.active;
    radioBox.hidden = !rOn;
    const lbl = rOn ? `Radio: ${RS.label || 'Instant Mix'}` : '';
    if (radioLabel.textContent !== lbl) radioLabel.textContent = lbl;
    radioStop.setAttribute('aria-label', rOn ? `Stop ${lbl}` : 'Stop the radio');
    strip.hidden = !(vOn || rOn);
    np.dataset.strip = strip.hidden ? 'off' : 'on';
    const lt = _likeTrack();
    const likeOn = !!(lt && lt.id && !lt.station && !Player.stationMode);
    likeBtn.hidden = !likeOn;
    const loved = likeOn && Stars.has(lt.id);
    likeBtn.setAttribute('aria-pressed', loved ? 'true' : 'false');
  }
  voicesBtn.addEventListener('click', () => {
    if (!Player.currentTrack) return;
    openVoicesSheet({ showSheet: ctx.showSheet, track: Player.currentTrack });
  });
  radioStop.addEventListener('click', () => {
    const RS = radioSession();
    if (!RS || !RS.active) return;
    Player.holdAutoplay?.();       // (no autoplay at the queue's end until the listener plays again)
    RS.stop();
    ctx.toast('Radio stopped — the queue keeps playing.');
  });
  likeBtn.addEventListener('click', async () => {
    const t = _likeTrack();
    if (!t || !t.id) return;
    const r = await Stars.toggle(t.id);
    if (r === null) Toast.error('Could not save the ♥ — try again.');
  });
  onVoicesChange(paintExtras);
  Stars.onChange(paintExtras);
  radioSession()?.onChange?.(paintExtras);
  for (const ev of ['trackchange', 'cue', 'queuechange']) Player.on(ev, paintExtras);
  MobileRadio.on('change', paintExtras);
  // (the server's word on a tune's voices came: the key follows it)
  window.addEventListener('sb:voices-offer', paintExtras);

  visuals = mountNpVisuals({ root, np, ctx });

  // Initial paint
  paintSleep();
  paintExtras();
  renderTrack(Player.currentTrack);
  renderTunes(Player.currentTrack);
  paintRepeat();
  paintState();
}
