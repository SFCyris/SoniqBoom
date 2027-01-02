// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * _common.js — Shared row builder + helpers for mobile views.
 */
import { artPlaceholderEmoji, staticArtUrl, Toast } from '../../utils.js';
import { offlineKind, offlineBadge } from '../../offline.js';
import { healthBadge, canReport, mark as healthMark, isUnplayable } from '../../health.js';
import { playNow, playNext, addToEnd } from '../queue_ops.js';
import { quickShare, shareItems, serviceEntry, sharingOn, sharingKnown } from '../../share_link.js';
import { isDownloaded, downloadTrack, removeDownload, offlineSupported } from '../../offline_audio.js';

// "1 track", "2 tracks", "1,234 tracks" — a count with its noun.
export function countNoun(n, one, many = `${one}s`) {
  const k = Number(n) || 0;
  return `${k.toLocaleString()} ${k === 1 ? one : many}`;
}

export { esc, fmtDur } from '../../utils.js';

// Lazy cover-art loader.  The library rows carry ``content-visibility:auto``
// (see mobile.css), which is the browser's own viewport-based deferral — it
// skips layout/paint/decode for off-screen rows.  A manual IntersectionObserver
// does NOT compose with that (observers don't fire for imgs the browser is
// skipping), so we use native ``loading="lazy"`` — also viewport-driven, so the
// two coordinate — and set ``src`` in the SAME call (creating the img with a src
// rather than the detached-append-then-src trap that dropped covers before).
export function lazyArt(img, src) {
  if (!src) return;
  img.decoding = 'async';
  // Set src directly.  The rows carry ``content-visibility:auto`` which already
  // skips off-screen layout/paint/DECODE, so the only remaining cost is the
  // network request — cheap for same-origin /api/art (mostly cacheable 204s in a
  // chiptune library).  This is deliberately NOT loading="lazy" + no manual
  // IntersectionObserver: an observer does not fire for imgs inside a
  // content-visibility-skipped subtree, which left covers permanently blank.
  img.src = src;
}

// [m-art:begin] — tests/js/mobile_art_again.test.mjs runs this region as is
// ── Covers that change after they were asked ────────────────────────────────
// ``art_ready``: the server now has a cover for a track it had none for when
// its row was painted (a network share's cover fetched in the background, a
// cover looked up online).  ``art_refresh``: a cover setting changed, so any
// cover may differ.  app.js passes both to ``noteArtChanged``; the art slots
// showing that track then ask again — past the browser's remembered "no
// cover", hence the ``_t`` — and so does every slot painted for it later
// (``freshArt``).  A slot is a placeholder span plus the cover <img>, and
// records the URL it asked as ``__artSrc`` (list rows: on the row).
const _artAgain = new Map();      // track id → token
let _artEpoch = 0;                // token of every other track (0: none)
const _ART_AGAIN_MAX = 5000;
const _ART_URL = /^\/api\/art\/([^/?#]+)/;

/** ``src`` as an art slot asks it: the ``/api/art/<id>…`` URL of a track whose
 *  cover changed since the page loaded carries that change's token. */
export function freshArt(src) {
  const m = typeof src === 'string' ? _ART_URL.exec(src) : null;
  if (!m) return src;
  const bare = src.replace(/[?&]_t=\d+$/, '');
  const t = _artAgain.get(m[1]) || _artEpoch;
  return t ? `${bare}${bare.includes('?') ? '&' : '?'}_t=${t}` : bare;
}

/** The cover of track ``id`` changed (no id: any cover may have).  Sends
 *  'soniqboom:art-changed' with ``detail.id`` (null: all) on the document. */
export function noteArtChanged(id, now = Date.now()) {
  if (id) {
    if (_artAgain.size >= _ART_AGAIN_MAX && !_artAgain.has(id)) _artAgain.clear();
    _artAgain.set(id, Math.max(now, (_artAgain.get(id) || _artEpoch) + 1));
  } else {
    _artAgain.clear();
    _artEpoch = Math.max(now, _artEpoch + 1);
  }
  document.dispatchEvent(new CustomEvent('soniqboom:art-changed', { detail: { id: id || null } }));
}

/** A change may have been missed (the socket was away): the slots that show
 *  no cover ask again — 'soniqboom:art-changed' with ``detail.missing``. */
export function noteArtMissed(now = Date.now()) {
  document.dispatchEvent(new CustomEvent('soniqboom:art-changed', { detail: { id: null, missing: now } }));
}

/** Ask ``src`` for the art slot ``art``: with the <img> it has, else a new
 *  one that fades in once decoded and leaves again on "no cover". */
export function askArt(art, src) {
  let img = art.querySelector('img');
  if (!img) {
    img = new Image();
    img.alt = '';
    img.decoding = 'async';
    img.onload  = () => img.classList.add('loaded');
    img.onerror = () => img.remove();
    art.appendChild(img);
  }
  img.classList.remove('loaded');
  img.src = src;
}

/** Ask the cover of the slot ``art`` again when it shows track ``id`` (any
 *  track without an id).  ``holder`` carries the slot's ``__artSrc``.
 *  ``missing`` (a token): only a slot that shows no cover, under that token.
 *  True when it was asked. */
export function reaskArt(holder, art, id, missing = 0) {
  const was = holder && holder.__artSrc;
  const m = typeof was === 'string' ? _ART_URL.exec(was) : null;
  if (!m || !art || (id && m[1] !== id)) return false;
  if (missing) {
    if (art.querySelector('img.loaded')) return false;
    if (_artAgain.size >= _ART_AGAIN_MAX && !_artAgain.has(m[1])) _artAgain.clear();
    _artAgain.set(m[1], Math.max(missing, (_artAgain.get(m[1]) || _artEpoch) + 1));
  }
  holder.__artSrc = freshArt(was);
  askArt(art, holder.__artSrc);
  return true;
}

// Every track row on the page (the lists, search, the queue).
document.addEventListener('soniqboom:art-changed', (e) => {
  const d = (e && e.detail) || {};
  const id = d.id || null;
  const sel = id ? `[data-track-id="${(window.CSS && CSS.escape) ? CSS.escape(id) : id}"]` : '[data-track-id]';
  document.querySelectorAll(`.m-row${sel}`).forEach((row) => {
    reaskArt(row, row.querySelector('.m-row-art'), id, d.missing);
  });
});
// [m-art:end]

// A playback problem reported / cleared (health.js): rows built here (search
// results, the queue) repaint their badge in place.
document.addEventListener('soniqboom:health-changed', (e) => {
  const d = (e && e.detail) || {};
  for (const id of Array.isArray(d.ids) ? d.ids : []) {
    const sel = (window.CSS && CSS.escape) ? CSS.escape(id) : id;
    document.querySelectorAll(`.m-row[data-track-id="${sel}"]`).forEach((row) => {
      const t = row.__track;
      if (!t) return;
      Object.assign(t, d.fields || {});
      const title = row.querySelector('.m-row-title');
      if (!title) return;
      title.querySelector('.track-health-badge')?.remove();
      const b = healthBadge(t);
      if (!b) return;
      if (!title.classList.contains('m-row-title--badged')) {
        const txt = document.createElement('span');
        txt.className = 'm-row-title-text';
        txt.textContent = title.textContent;
        title.textContent = '';
        title.classList.add('m-row-title--badged');
        title.append(txt);
      }
      const off = title.querySelector('.track-offline-badge');
      title.insertBefore(b, off || null);
    });
  }
});

/**
 * Build a track row DOM node.  Caller wires gestures via attachRowGestures().
 *
 * Options:
 *   showHandle   — render a drag handle on the right (queue view)
 *   trailing     — extra element placed before the handle (e.g. duration)
 */
export function buildTrackRow(track, opts = {}) {
  const row = document.createElement('div');
  row.className = 'm-row';
  if (track.id) row.dataset.trackId = track.id;
  row.__track = track;

  const content = document.createElement('div');
  content.className = 'm-row-content';

  // Art: always paint the emoji placeholder first, then try to load real art async.
  const art = document.createElement('div');
  art.className = 'm-row-art';
  const ph = document.createElement('span');
  ph.textContent = artPlaceholderEmoji(track);
  art.appendChild(ph);
  const artSrc = freshArt(staticArtUrl(track.cover_art) || (track.id ? `/api/art/${track.id}/sm.jpg?fallback=none` : null));
  row.__artSrc = artSrc;      // (asked again when the cover changes — see freshArt)
  if (artSrc) {
    const img = new Image();
    img.alt = '';
    img.decoding = 'async';   // decode off the main thread — keeps scroll smooth
    // Append the img alongside the placeholder span (no innerHTML wipe)
    // so a 204 (no art) / decode failure leaves the format glyph visible.  The
    // .loaded class triggers the CSS opacity fade-in defined in mobile.css.
    // src is set on viewport entry via lazyArt() (see the trap note above).
    img.onload  = () => img.classList.add('loaded');
    img.onerror = () => img.remove();
    art.appendChild(img);
    lazyArt(img, artSrc);
  }
  content.appendChild(art);

  // Title + artist
  const meta = document.createElement('div');
  meta.className = 'm-row-meta';
  const title  = document.createElement('div');
  title.className = 'm-row-title';
  // Health badge for a playback problem (health.js), "offline" for a track that
  // can't play right now — only badged rows (rare) take the flex layout so the
  // common path keeps its plain ellipsised text.
  const _dfct = healthBadge(track);
  const _off = offlineKind(track);
  if (_off) row.classList.add('track-offline');
  if (_dfct || _off) {
    title.classList.add('m-row-title--badged');
    const ttlText = document.createElement('span');
    ttlText.className = 'm-row-title-text';
    ttlText.textContent = track.title || '—';
    title.append(ttlText);
    if (_dfct) title.append(_dfct);
    if (_off) title.append(offlineBadge(_off));
  } else {
    title.textContent = track.title || '—';
  }
  const artist = document.createElement('div');
  artist.className = 'm-row-artist';
  artist.textContent = track.artist || track.album_artist || '';
  meta.appendChild(title);
  meta.appendChild(artist);
  content.appendChild(meta);
  // The album column (shown where the list is wide — a tablet; mobile.css).
  const album = document.createElement('span');
  album.className = 'm-row-album';
  album.textContent = track.album || '';
  content.appendChild(album);

  if (opts.trailing) content.appendChild(opts.trailing);

  if (opts.showHandle) {
    const handle = document.createElement('div');
    handle.className = 'm-row-handle';
    handle.innerHTML = '☰';
    content.appendChild(handle);
  }

  row.appendChild(content);
  return row;
}


/** The phone's offer toast: a message with one key ("Undo") and a ×, the
 *  shared Toast.action (utils.js; mobile.css styles it as a display with keys
 *  and lets it take taps).  ``onAction`` runs once.  Returns the toast, for
 *  ``actionToast.dismiss`` (withdraw it once it no longer applies). */
export function actionToast(msg, label, onAction, ms = 5000) {
  return Toast.action(msg, label, onAction, ms);
}
actionToast.dismiss = (el) => { if (el) Toast.dismiss(el); };

// [m-keep:begin] — tests/js/m_track_sheet.test.mjs runs this region as is
/** Whether ``track`` can be kept on this phone (offline_audio.js): a library
 *  track (an id; not a station), Cache Storage there (a secure page, not a
 *  private window), and its stream is what plays — not one tune of a
 *  multi-tune file (its play asks for ``subsong``, which the service worker
 *  never answers from the kept copy: sw.js) and not a track that doesn't play
 *  at all (``unplayable``: health.js isUnplayable). */
export function offlineKeepable(track, { supported = true, unplayable = false } = {}) {
  if (!supported || !track || typeof track !== 'object') return false;
  if (track.station || !track.id || typeof track.id !== 'string') return false;
  if (Number.isInteger(track.subsong) || track.id.includes('~')) return false;
  return !unplayable;
}
// [m-keep:end]

// "Keep on this phone" / "Remove from this phone" (offline_audio.js — the
// desktop's download key's store: the service worker plays a kept track with
// no network).
function keepEntry(track) {
  if (!offlineKeepable(track, { supported: offlineSupported(), unplayable: isUnplayable(track) })) return [];
  const name = `\u201c${track.title || 'track'}\u201d`;
  if (isDownloaded(track.id)) {
    return [{ label: '\u2715\uFE0E Remove from this phone', onSelect: async () => {
      try {
        await removeDownload(track.id);
        Toast.info(`Removed ${name} from this phone.`);
      } catch (_) {
        Toast.error('Could not remove it \u2014 try again.');
      }
    } }];
  }
  return [{ label: '\u2193\uFE0E Keep on this phone', onSelect: async () => {
    Toast.info(`Keeping ${name} on this phone\u2026`);
    try {
      await downloadTrack(track);
      Toast.ok(`${name} plays without a connection now.`);
    } catch (_) {
      Toast.error(`Could not keep ${name} \u2014 try again.`);
    }
  } }];
}

/** Standard long-press action sheet for a track row.
 *  Deliberately NO tag-editing on mobile — playback + playlist actions only,
 *  and (edit rights) reporting a playback problem, which is no tag edit.
 *  The queue actions keep the queue (queue_ops.js): "Play now" plays the track
 *  right after the current one, "Play next" / "Add to end of queue" offer an
 *  Undo.  ``nowPlaying``: the sheet of the track that plays (Now Playing's
 *  ⋯) — without "Play now". */
export function trackActions(track, ctx, { nowPlaying = false } = {}) {
  // (Not for a track that doesn't play at all — health.js isUnplayable —
  // unless a report is on it to clear.)
  const report = canReport() && (!isUnplayable(track) || track.health) ? [
    { label: '⚠︎ Report a problem…', onSelect: () => reportSheet(track, ctx) },
  ] : [];
  const name = `\u201c${track.title || 'track'}\u201d`;
  return [
    ...(nowPlaying ? [] : [{ label: '\u25B6\uFE0E Play now', onSelect: () => { playNow(ctx.player, track); } }]),
    { label: '\u21AA\uFE0E Play next', onSelect: () => {
      const op = playNext(ctx.player, track);
      if (op && op.started) Toast.info(`Playing ${name}.`);
      else if (op) actionToast(`Playing ${name} next.`, 'Undo', op.undo);
    }},
    { label: '+ Add to end of queue', onSelect: () => {
      const op = addToEnd(ctx.player, track);
      if (op) actionToast(`Added ${name} to the end of the queue.`, 'Undo', op.undo);
    }},
    { label: '♫ Add to Playlist…', onSelect: () => addToPlaylistSheet(track, ctx) },
    ...keepEntry(track),
    // Every account rates for itself (readonly too): its own stars.
    ...(track.id ? [{ label: '\u2605\uFE0E Rate…', onSelect: () => rateSheet(track, ctx) }] : []),
    // A public link (Settings › Services › Public share links; admin / edit):
    // the system share sheet, else the clipboard (share_link.js).  The service
    // off: an admin's entry says how to turn it on (as on the desktop); no
    // entry for anyone else.
    ...shareEntry(track, ctx),
    ...report,
  ];
}

// The track sheet's "Share…" (share_link.js serviceEntry): 'use' — a link;
// 'explain' (an admin, the service off, once that is known) — a note on
// where it is turned on; none for anyone else.
export const SHARING_OFF_NOTE = 'A share link lets anyone with its address listen in a browser, without an '
  + 'account. Turn on Public share links on the desktop under Settings › Services, then '
  + 'choose Share… again.';
function shareEntry(track, ctx) {
  const how = serviceEntry(sharingOn());
  if (how === 'use') {
    return [{ label: '↗︎ Share…', onSelect: () => {
      const item = shareItems(track);
      if (item) quickShare([item], track.title || '');
    } }];
  }
  if (how === 'explain' && sharingKnown() && ctx && ctx.showSheet) {
    return [{ label: '↗︎ Share…', onSelect: () => ctx.showSheet({
      title: 'Public share links are off', text: SHARING_OFF_NOTE, actions: [] }) }];
  }
  return [];
}

// [rate-sheet:begin]
/** The sheet's text for a rating reply ``d`` (``GET /api/tracks/{id}/rating``:
 *  the account's own ``rating``, the ``average`` of every account's and how
 *  many ``ratings``). */
export function rateSheetText(d) {
  const mine = d && d.rating > 0 ? `Your rating: ${d.rating} of 5 stars.` : 'You have not rated it.';
  if (!d || !(d.ratings > 0)) return mine;
  const avg = Number(d.average).toFixed(1).replace(/\.0$/, '');
  return `${mine} Average of every account: ${avg} (${d.ratings} ${d.ratings === 1 ? 'rating' : 'ratings'}).`;
}
// [rate-sheet:end]

/** "Rate": the account's own 1–5 stars (✓ on the current one) or none. */
export async function rateSheet(track, ctx) {
  const id = track.id;
  let d = null;
  try {
    const r = await fetch(`/api/tracks/${encodeURIComponent(id)}/rating`, { credentials: 'same-origin' });
    if (r.ok) d = await r.json();
  } catch (_) { /* offered without the current value */ }
  const cur = d && d.rating > 0 ? d.rating : 0;
  const save = async (rating) => {
    try {
      const r = await fetch(`/api/tracks/${encodeURIComponent(id)}/rating`, {
        method: 'PUT', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ rating }) });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      Toast.info(rating ? `Rated \u201c${track.title || 'track'}\u201d ${rating} of 5.` : 'Rating removed.');
    } catch (_) {
      Toast.error('Couldn\u2019t save the rating.');
    }
  };
  const stars = (n) => '\u2605\uFE0E'.repeat(n) + '\u2606\uFE0E'.repeat(5 - n);
  const actions = [5, 4, 3, 2, 1].map(n => ({
    label: `${n === cur ? '✓ ' : ''}${stars(n)}  ${n} ${n === 1 ? 'star' : 'stars'}`,
    onSelect: () => { if (n !== cur) save(n); },
  }));
  // (not read just now: removing is offered too)
  if (cur || !d) actions.push({ label: 'Remove my rating', onSelect: () => save(0) });
  ctx.showSheet({ title: `Rate — ${track.title || 'track'}`, actions,
                  text: d ? rateSheetText(d) : 'Your rating couldn\u2019t be read just now.' });
}

/** "Report a problem": No problem · Glitched · Broken (health.js). */
export function reportSheet(track, ctx) {
  const cur = track.health === 'broken' || track.health === 'glitched' ? track.health : '';
  const tick = (s) => (s === cur ? '✓ ' : '');
  ctx.showSheet({
    title: `Playback problem — ${track.title || 'track'}`,
    actions: [
      { label: `${tick('glitched')}Glitched — plays, with wrong sounds`,
        onSelect: () => { if (cur !== 'glitched') healthMark(track, 'glitched'); } },
      { label: `${tick('broken')}Broken — passed by when a list plays through`,
        onSelect: () => { if (cur !== 'broken') healthMark(track, 'broken'); } },
      { label: `${tick('')}No problem`,
        onSelect: () => { if (cur) healthMark(track, null); } },
    ],
  });
}

// ── Playlists ────────────────────────────────────────────────────────────────

/** The playlist API accepts a bare id string, or `{id, subsong}` for a
 *  specific subsong.  Mobile tracks rarely carry a subsong, but honour it if
 *  present so a queued subsong lands in a playlist as the right tune. */
export function playlistEntry(track) {
  return (Number.isInteger(track.subsong) && track.subsong >= 0)
    ? { id: track.id, subsong: track.subsong } : track.id;
}

/** A playlist was made or took tracks here: the Library's kept list of
 *  playlists (its Back) is read again ('sb:m-playlists-changed'). */
function playlistsChanged() {
  try { document.dispatchEvent(new CustomEvent('sb:m-playlists-changed')); } catch (_) { /* no DOM */ }
}

/** Fetch the user's playlists, or `[]`. */
export async function fetchPlaylists() {
  try {
    const r = await fetch('/api/playlists');
    if (!r.ok) return [];
    const d = await r.json();
    return Array.isArray(d) ? d : (d.playlists || []);
  } catch { return []; }
}

/** "Add to playlist" sub-sheet: pick an existing (non-smart) playlist or make a
 *  new one.  Smart playlists are query-driven and can't take manual tracks, so
 *  they're excluded here. */
export async function addToPlaylistSheet(track, ctx) {
  // (nor imported ones: someone else's, read-only)
  const pls = (await fetchPlaylists()).filter(p => !p.smart && !p.read_only);
  const actions = [
    { label: '＋ New playlist…', onSelect: async () => {
      const name = (window.prompt('New playlist name') || '').trim();
      if (!name) return;
      try {
        const r = await fetch('/api/playlists', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name, track_ids: [playlistEntry(track)] }),
        });
        if (!r.ok) throw new Error();
        playlistsChanged();
        ctx.toast(`Created "${name}"`);
      } catch { ctx.toast('Could not create playlist', 'error'); }
    }},
    ...pls.map(p => ({
      label: `${p.name}${p.track_count ? `  ·  ${p.track_count}` : ''}`,
      onSelect: async () => {
        try {
          const r = await fetch(`/api/playlists/${encodeURIComponent(p.id)}/tracks`, {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ track_ids: [playlistEntry(track)] }),
          });
          if (!r.ok) throw new Error();
          playlistsChanged();
          ctx.toast(`Added to "${p.name}"`);
        } catch { ctx.toast('Could not add to playlist', 'error'); }
      },
    })),
  ];
  ctx.showSheet({ title: 'Add to playlist', actions });
}
