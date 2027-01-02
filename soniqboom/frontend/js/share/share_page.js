// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * share/share_page.js — the player of a share link's page (/s/<token>) and of
 * its embed (/s/<token>/embed): share.html loads this module and nothing else
 * of the app but the medium (player/bar_medium.js → mobile/np_medium.js,
 * ui_style.js, utils.js).  No sign-in, no service worker, no other request
 * than the share's own: /s/<token>/data, …/stream/<i>[?tune=<wire>],
 * …/cover/<i>, …/download/<i>.
 *
 * The page comes in the link's look (api/shares.py fills <html
 * data-ui-style-fixed>, chosen in the share dialog): Retro hi-fi — the medium
 * the music came on (a cassette, a floppy, a 3" disk, a cartridge or a CD)
 * with the cover printed on it, a VFD with the title (css/share.css) — or
 * Modern — the plain cover, the desktop's palette and transport
 * (css/share-modern.css).  The same elements in both: the cover, the title
 * block, the keys (previous / play-pause / next, download when the share
 * allows it), the seek strip and a list — the share's tracks, or for one
 * multi-tune file its tunes.  One <audio> element plays; the medium follows it through a
 * small stand-in of the app's Player (createBarMedium's contract:
 * currentTrack / cuedTrack / cuedSec / currentTime / playing / stationMode /
 * on('statechange' | 'timeupdate')).
 */
import { createBarMedium } from '../player/bar_medium.js';
import { mediumFor } from '../mobile/np_medium.js';

const m = /^\/s\/([A-Za-z0-9_-]{43})(\/embed)?\/?$/.exec(location.pathname);
const TOKEN = m ? m[1] : '';
const EMBED = !!(m && m[2]);
const BASE = `/s/${TOKEN}`;
const root = document.getElementById('sh-root');
// The link's look (the medium draws itself in Retro only: bar_medium.js reads
// the same attribute through ui_style.js)
const MODERN = document.documentElement.dataset.uiStyleFixed === 'modern';

const ICON = {
  play: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 4.5v15l13-7.5z"/></svg>',
  pause: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 4h4.5v16H6zM13.5 4H18v16h-4.5z"/></svg>',
  prev: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 4h2.5v16H5zM20 4.5v15L8.5 12z"/></svg>',
  next: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M16.5 4H19v16h-2.5zM4 4.5v15L15.5 12z"/></svg>',
};

// The project's home page, linked from the share page's footer.
export const PROJECT_URL = 'https://github.com/SFCyris/SoniqBoom';

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

export function fmtTime(s) {
  s = Math.max(0, Math.floor(Number(s) || 0));
  const h = Math.floor(s / 3600), mm = Math.floor((s % 3600) / 60), ss = s % 60;
  const p = (n) => String(n).padStart(2, '0');
  return h ? `${h}:${p(mm)}:${p(ss)}` : `${mm}:${p(ss)}`;
}

function fail(msg) {
  root.setAttribute('aria-busy', 'false');
  root.replaceChildren(el('p', 'sh-loading', msg));
}

/** The entries the list shows and the keys step through: the share's items,
 *  or — one multi-tune file shared whole — its tunes. */
export function entriesOf(data) {
  const items = (data && data.items) || [];
  if (items.length === 1 && Array.isArray(items[0].tunes) && items[0].tunes.length > 1) {
    const it = items[0];
    return it.tunes.map((t) => ({
      item: it, i: it.i, wire: t.wire, n: t.n, of: it.tunes.length,
      title: `${it.title} (Tune ${t.n}/${it.tunes.length})`, label: `Tune ${t.n}`,
      duration: t.duration || 0,
    }));
  }
  return items.map((it, k) => ({
    item: it, i: it.i, wire: null, n: k + 1, of: items.length,
    title: it.title, label: it.title, duration: it.duration || 0,
  }));
}

/** The track object the medium reads (np_medium.js mediumFor: format, genre,
 *  a path whose suffix is all it looks at). */
function mediumTrack(e) {
  const it = e.item;
  return { id: `${it.i}~${e.wire ?? ''}`, title: e.title, format: it.format || '',
           genre: it.genre || [], path: it.ext ? `x.${it.ext}` : '', duration: e.duration };
}

function makePlayer(audio) {
  const subs = { statechange: new Set(), timeupdate: new Set() };
  const p = {
    currentTrack: null, cuedTrack: null, cuedSec: 0, stationMode: false,
    get audio() { return audio; },          // (the medium's reels stop while it waits for data)
    get currentTime() { return audio.currentTime || 0; },
    get playing() { return !audio.paused && !audio.ended; },
    on(ev, cb) { (subs[ev] || (subs[ev] = new Set())).add(cb); },
    emit(ev, arg) { for (const cb of subs[ev] || []) { try { cb(arg); } catch (_) { /* a listener */ } } },
  };
  for (const ev of ['play', 'playing', 'pause', 'ended', 'emptied']) {
    audio.addEventListener(ev, () => p.emit('statechange'));
  }
  return p;
}

async function main() {
  if (!TOKEN) { fail('This link is not valid.'); return; }
  let data;
  try {
    const r = await fetch(`${BASE}/data`, { credentials: 'omit', cache: 'no-store' });
    if (r.status === 410) { fail('This share link has expired.'); return; }
    if (r.status === 429) { fail('Too many requests — try again in a moment.'); return; }
    if (!r.ok) { fail('This share link doesn’t exist or was revoked.'); return; }
    data = await r.json();
  } catch (_) {
    fail('Could not reach the server.');
    return;
  }
  const entries = entriesOf(data);
  if (!entries.length) { fail('Nothing to play here.'); return; }

  const audio = new Audio();
  audio.preload = 'none';
  const player = makePlayer(audio);

  // ── Layout ────────────────────────────────────────────────────────────────
  const deck = el('section', 'sh-deck');
  deck.setAttribute('aria-label', 'Player');
  const top = el('div', 'sh-top');
  const medWrap = el('div', 'sh-medium np-medium-host');
  const art = el('div', 'sh-art');
  art.setAttribute('role', 'img');
  medWrap.append(art);
  const panel = el('div', 'sh-panel');
  const vfd = el('div', 'sh-vfd');
  const title = el('h1', 'sh-title');
  const sub = el('div', 'sh-sub');
  const fmt = el('div', 'sh-fmt');
  vfd.append(title, sub, fmt);
  const seek = el('div', 'sh-seek');
  const cur = el('span', null, '0:00');
  const range = el('input');
  range.type = 'range';
  range.min = '0'; range.max = '1000'; range.step = '1'; range.value = '0';
  range.setAttribute('aria-label', 'Position');
  const dur = el('span', null, '0:00');
  seek.append(cur, range, dur);
  const keys = el('div', 'sh-keys');
  const many = entries.length > 1;
  const btn = (cls, label, html) => {
    const b = el('button', `sh-key ${cls}`);
    b.type = 'button';
    b.setAttribute('aria-label', label);
    b.title = label;
    b.innerHTML = html;
    return b;
  };
  const prev = btn('sh-prev', 'Previous', ICON.prev);
  const play = btn('sh-play', 'Play', ICON.play);
  play.setAttribute('aria-pressed', 'false');
  const next = btn('sh-next', 'Next', ICON.next);
  if (many) keys.append(prev, play, next); else keys.append(play);
  let dl = null;
  if (data.allow_download) {
    dl = el('a', 'sh-key sh-dl', MODERN ? 'Download' : 'DOWNLOAD');
    dl.setAttribute('download', '');
    keys.append(dl);
  }
  const status = el('p', 'sh-status');
  status.setAttribute('role', 'status');
  status.setAttribute('aria-live', 'polite');
  panel.append(vfd, seek, keys, status);
  top.append(medWrap, panel);
  deck.append(top);
  if (EMBED) {
    const brand = el('a', 'sh-brand', MODERN ? 'SoniqBoom' : 'SONIQBOOM');
    brand.href = BASE;
    brand.target = '_blank';
    brand.rel = 'noopener';
    brand.setAttribute('aria-label', 'Open this share in a new tab');
    deck.append(brand);
  }
  const list = el('ol', 'sh-list');
  list.setAttribute('aria-label', entries[0].wire != null ? 'Tunes' : 'Tracks');
  const rows = entries.map((e, k) => {
    const li = el('li');
    const b = el('button', 'sh-row');
    b.type = 'button';
    const avail = e.item.available !== false;
    b.disabled = !avail;
    const t = el('span', 'sh-row-t', e.wire != null ? e.label : e.title);
    if (e.wire == null && e.item.artist) t.append(el('small', null, e.item.artist));
    b.append(el('span', 'sh-led'), el('span', 'sh-row-n', String(e.n)), t,
             el('span', 'sh-row-d', e.duration ? fmtTime(e.duration) : ''));
    b.setAttribute('aria-label', `${e.wire != null ? e.label : e.title}${e.item.artist && e.wire == null ? ', ' + e.item.artist : ''}${e.duration ? ', ' + fmtTime(e.duration) : ''}`);
    b.addEventListener('click', () => { select(k, true); });
    li.append(b);
    list.append(li);
    return b;
  });
  const foot = el('footer', 'sh-foot');
  if (data.description) foot.append(el('p', 'sh-desc', data.description));
  const line = [];
  if (data.shared_by) line.push(`Shared by ${data.shared_by}`);
  if (data.expires) line.push(`Link expires ${new Date(data.expires * 1000).toLocaleDateString()}`);
  if (line.length) foot.append(el('p', null, line.join(' · ')));
  const made = el('p', null, 'Played by ');
  const home = el('a', 'sh-home', 'SoniqBoom');
  home.href = PROJECT_URL;
  home.target = '_blank';
  home.rel = 'noopener noreferrer';
  made.append(home);
  foot.append(made);
  root.replaceChildren(deck);
  if (many) root.append(list);
  root.append(foot);
  root.setAttribute('aria-busy', 'false');

  const medium = createBarMedium({ host: art, player });

  // ── State ─────────────────────────────────────────────────────────────────
  let idx = -1, shown = null, knownDur = 0, dragging = false, resumed = false;
  let goTo = null;                          // the place wanted once the new source is known

  function paintCover(e, mt) {
    const slot = medium.slot();
    const it = e.item;
    const ph = el('span', 'art-placeholder', medium.glyph(mt));
    slot.replaceChildren(ph);
    if (it.available === false) return;
    const img = new Image();
    img.alt = '';
    img.decoding = 'async';
    img.addEventListener('load', () => {
      if (shown !== e) return;
      medium.slot().replaceChildren(img);
    });
    img.src = `${BASE}/cover/${it.i}?size=${EMBED ? 'sm' : 'lg'}`;
  }

  function select(k, autoplay) {
    if (k < 0 || k >= entries.length) return;
    const e = entries[k];
    if (e.item.available === false) return;
    const same = idx === k;
    idx = k;
    shown = e;
    const mt = mediumTrack(e);
    player.currentTrack = mt;
    knownDur = e.duration || 0;
    title.textContent = e.title;
    const it = e.item;
    sub.textContent = [it.artist, it.album, it.year].filter(Boolean).join(' · ');
    art.setAttribute('aria-label', `Cover: ${e.title}`);
    if (!same) {
      resumed = false; goTo = null;
      audio.src = `${BASE}/stream/${it.i}${e.wire != null ? `?tune=${e.wire}` : ''}`;
      cur.textContent = '0:00';
      dur.textContent = knownDur ? fmtTime(knownDur) : '0:00';
      range.value = '0';
      range.style.setProperty('--pct', '0%');
      medium.paint(mt);
      paintCover(e, mt);
      // (the platform needs the medium drawn first)
      const plat = ((medium.shown || mediumFor(mt)) || {}).platform || '';
      fmt.textContent = [it.format, plat && plat !== String(it.format).toUpperCase() ? plat : '',
                         it.composer && it.composer !== it.artist ? `Composer: ${it.composer}` : '']
        .filter(Boolean).join(' · ');
      if (dl) {
        // (not for one tune of a multi-tune file: the file holds the others)
        dl.hidden = !it.download;
        dl.href = `${BASE}/download/${it.i}`;
        dl.setAttribute('aria-label', `Download ${it.title}`);
      }
    }
    rows.forEach((b, j) => b.setAttribute('aria-current', j === k ? 'true' : 'false'));
    prev.disabled = k <= 0;
    next.disabled = k >= entries.length - 1;
    setStatus('');
    if (autoplay) start();
  }

  function setStatus(msg, err = false) {
    status.textContent = msg;
    status.classList.toggle('is-err', !!err);
  }

  function start() {
    setStatus('Preparing…');
    const pr = audio.play();
    if (pr && pr.catch) pr.catch((err) => {
      if (err && err.name === 'NotAllowedError') setStatus('Press play to listen.');
      else if (err && err.name !== 'AbortError') setStatus('This track can’t be played here.', true);
    });
  }

  // A tune heard while it is still rendered may come without its length, under
  // a "read to the end" WAV header: the element then claims hours, or Infinity.
  // (3.1 h for a tracker module's 32-bit float at 48 kHz)
  const openEnded = () => audio.duration > 11000 && audio.duration > 2 * knownDur;
  function durationNow() {
    const d = audio.duration;
    return Number.isFinite(d) && d > 0 && !openEnded() ? d : knownDur;
  }

  // Go on from ``t`` in the finished file (the server waits for its render).
  function playWhole(t, on = player.playing) {
    const u = new URL(audio.src);
    resumed = true; goTo = t;
    u.searchParams.set('whole', '1');
    audio.src = u.href;
    if (on) start(); else audio.load();
  }
  const place = () => (goTo != null ? goTo : audio.currentTime || 0);
  function seekTo(t) {
    if (goTo != null) goTo = t;             // (the finished file is on its way)
    else if (openEnded()) playWhole(t);
    else try { audio.currentTime = t; } catch (_) { /* not seekable yet */ }
  }

  function syncPlay() {
    const on = player.playing;
    play.setAttribute('aria-pressed', on ? 'true' : 'false');
    play.setAttribute('aria-label', on ? 'Pause' : 'Play');
    play.title = on ? 'Pause' : 'Play';
    play.innerHTML = on ? ICON.pause : ICON.play;
  }

  play.addEventListener('click', () => {
    if (idx < 0) select(0, false);
    if (player.playing) audio.pause();
    else if (audio.ended && openEnded()) playWhole(0, true);
    else start();
  });
  prev.addEventListener('click', () => {
    if (place() > 3 || idx <= 0) { seekTo(0); return; }
    select(idx - 1, true);
  });
  next.addEventListener('click', () => select(idx + 1, true));
  audio.addEventListener('playing', () => setStatus(''));
  audio.addEventListener('waiting', () => setStatus('Buffering…'));
  audio.addEventListener('play', syncPlay);
  audio.addEventListener('pause', syncPlay);
  audio.addEventListener('ended', () => {
    syncPlay();
    if (idx < entries.length - 1) select(idx + 1, true);
  });
  audio.addEventListener('error', () => {
    // The stream broke off part-way (the network, a render that failed):
    // once per tune, take it up again from here.
    if (audio.src && audio.currentTime > 1 && !resumed) { playWhole(audio.currentTime, true); return; }
    syncPlay();
    if (audio.src) setStatus('This track can’t be played right now.', true);
  });
  audio.addEventListener('loadedmetadata', () => {
    const d = durationNow();
    dur.textContent = fmtTime(d);
    if (goTo != null) { const t = goTo; goTo = null; seekTo(t); }
  });
  audio.addEventListener('timeupdate', () => {
    const d = durationNow();
    const t = place();
    if (!dragging) {
      cur.textContent = fmtTime(t);
      const v = d > 0 ? Math.min(1000, Math.round((t / d) * 1000)) : 0;
      range.value = String(v);
      range.style.setProperty('--pct', `${v / 10}%`);
      range.setAttribute('aria-valuetext', `${fmtTime(t)} of ${fmtTime(d)}`);
    }
    player.emit('timeupdate', { current: t, duration: d });
  });
  range.addEventListener('input', () => {
    dragging = true;
    const d = durationNow();
    const t = (Number(range.value) / 1000) * d;
    cur.textContent = fmtTime(t);
    range.style.setProperty('--pct', `${Number(range.value) / 10}%`);
  });
  range.addEventListener('change', () => {
    dragging = false;
    const d = durationNow();
    if (idx < 0 || !(d > 0)) return;
    seekTo((Number(range.value) / 1000) * d);
  });
  // Space toggles play (outside the controls, which have their own keys).
  document.addEventListener('keydown', (ev) => {
    if (ev.key !== ' ' || ev.target.closest('button, input, a')) return;
    ev.preventDefault();
    play.click();
  });
  if ('mediaSession' in navigator) {
    try {
      navigator.mediaSession.setActionHandler('play', () => start());
      navigator.mediaSession.setActionHandler('pause', () => audio.pause());
      if (many) {
        navigator.mediaSession.setActionHandler('previoustrack', () => prev.click());
        navigator.mediaSession.setActionHandler('nexttrack', () => next.click());
      }
    } catch (_) { /* an older browser */ }
    audio.addEventListener('play', () => {
      const e = entries[idx];
      if (!e) return;
      try {
        navigator.mediaSession.metadata = new MediaMetadata({
          title: e.title, artist: e.item.artist || '', album: e.item.album || '',
          artwork: [{ src: `${BASE}/cover/${e.item.i}?size=lg`, sizes: '550x550', type: 'image/jpeg' }],
        });
      } catch (_) { /* no MediaMetadata */ }
    });
  }
  select(0, false);
  syncPlay();
  // (a test hook: the page's state, read-only)
  window.__sbShare = { audio, entries, get index() { return idx; } };
}

main().catch(() => fail('Something went wrong loading this player.'));
