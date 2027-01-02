// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * queue.js — Queue panel module.
 *
 * A header ("Up next": how many tracks follow the current one, the time left,
 * where the queue came from when the player knows — Player.queueSource — and
 * Shuffle / Repeat), then the queue's rows: cover, title + artist, a format
 * chip, a mini waveform (the stored one — playlist/waves.js; the playing row
 * shows its progress in it) and the length.  Two looks, Modern and Retro hi-fi
 * (a programme list on a faceplate: numbered keys whose lamp is lit for the
 * playing track, the header as a VFD with the time left on a tape counter),
 * shared with the equalizer, Stations and Playlists (ui_style.js) — the CSS is
 * css/queue-styles.css.
 *
 * The rows are a pooled virtual list (vlist.js): only the rows around the
 * viewport exist, so a queue of thousands opens and scrolls like a short one.
 * Every row event is delegated to the list.  Drag a row by its handle to move
 * it (a drop line shows where, the rows glide to their new places); × removes
 * it; a click plays it.  The waveform painter, the glide, the drop line and the
 * touch long-press are the playlist view's (playlist/listkit.js).
 *
 * Exports: Queue singleton with toggle, refresh, open, close.
 */
import { Player } from './player.js';
import { artPlaceholderEmoji, subsongWireToTune, subsongStartOf, Toast } from './utils.js';
import { offlineKind, offlineBadgeHTML } from './offline.js';
import { healthBadgeHTML, skipWord, skipReasonOf } from './health.js';
import { createVirtualList } from './vlist.js';
import { confirmKeyAction, confirmInitialFocus } from './confirm_keys.js';
import { onUiStyleChange } from './ui_style.js';
import { vizGroupEnabled } from './viz/engine.js';
import { fmtShort, fmtFamily, fmtTotal, counterDigits } from './playlist/hero.js';
import { createWaveStore } from './playlist/waves.js';
import {
  createWavePainter, rowTops, flipFrom, createDropLine, gapAt, bindLongPressDrag, moveTarget, aheadOf,
  placeBack, fmtDur, esc, NARROW_WAVES,
} from './playlist/listkit.js';

// ── DOM refs ──────────────────────────────────────────────────────────────────
const panel    = document.getElementById('queue-panel');
const listEl   = document.getElementById('queue-list');      // the scroller
const rowsEl   = document.getElementById('queue-rows');      // the virtual list's host
const statusEl = document.getElementById('queue-status');    // "No tracks queued." / "Loading…"
const countEl  = document.getElementById('queue-count');
const dropZone = document.getElementById('queue-drop-zone');
const sumEl    = document.getElementById('queue-summary');
const upEl     = document.getElementById('queue-upnext');
const leftEl   = document.getElementById('queue-left');
const counterEl = document.getElementById('queue-counter');
const fromEl   = document.getElementById('queue-from');
const fromTxt  = document.getElementById('queue-from-text');
const annShuf  = document.getElementById('queue-ann-shuffle');
const annRep   = document.getElementById('queue-ann-repeat');

document.getElementById('btn-queue-close').addEventListener('click', () => close());

// ── A queue saved on another device ───────────────────────────────────────────
// The "Resume the queue from …?" toast times out; this row keeps the offer
// reachable until something plays or the queue is resumed (Player 'queueoffer').
const offerEl     = document.getElementById('queue-offer');
const offerText   = document.getElementById('queue-offer-text');
const offerBtn    = document.getElementById('btn-queue-offer');
function _paintOffer() {
  if (!offerEl) return;
  const who = Player.queueOffer || null;
  if (who) {
    offerText.textContent = `Queue saved on ${who}`;
    offerBtn.setAttribute('aria-label', `Resume the queue from ${who}`);
  }
  if (offerEl.hidden === !who) return;
  // Hiding the row under keyboard focus would drop focus to <body>.
  if (!who && offerEl.contains(document.activeElement)) {
    try { document.getElementById('btn-queue-close').focus({ preventScroll: true }); } catch (_) {}
  }
  offerEl.hidden = !who;
}
if (offerBtn) offerBtn.addEventListener('click', () => { Player.resumeQueueOffer?.(); });
Player.on('queueoffer', _paintOffer);
// A start that failed / one that plays after all: the playing marker follows.
Player.on('statechange', () => refresh());
// A queued track was read again (its length once rendered, its title), or its
// length was measured: the entry was patched in place — by the player, or by
// the list it shares the object with.
document.addEventListener('soniqboom:track-refreshed', () => refresh());
document.addEventListener('soniqboom:durations-probed', () => refresh());
_paintOffer();

// ── Clear queue with confirmation + undo ──────────────────────────────────────
//
// Clicking ``Clear`` while the queue has ≥5 tracks pops a styled confirm
// modal — small queues clear silently because the user can rebuild them
// trivially.  After a successful clear we offer a 5-second Undo that restores
// the previous queue and play position.
const CLEAR_CONFIRM_MIN  = 5;
const UNDO_WINDOW_MS     = 5000;
// The last clear's "Cleared N tracks · Undo" offer (refresh() forgets it once closed)
let _undoToast   = null;

// The shared offer toast (Toast.action), docked above the player bar with the
// other toasts — it was a toast of its own, bottom-right, on the volume slider
// for its 5 s.  It is announced, and stays up while it is pointed at or focused;
// its Undo holds the snapshot, so Undo works for as long as the offer shows.
// (Undo forgets the offer first, so the restore's 'queuechange' can't withdraw it.)
function _offerUndo(count, snap) {
  _dismissUndoToast();
  _undoToast = Toast.action(`Cleared ${count} track${count === 1 ? '' : 's'}.`, 'Undo', () => {
    _undoToast = null;
    try { Player.restoreQueue(snap); } catch (e) { console.error('Queue undo failed', e); }   // (Toast swallows errors)
    refresh();
  }, UNDO_WINDOW_MS);
}

function _dismissUndoToast() {
  if (_undoToast) Toast.dismiss(_undoToast);
  _undoToast = null;
}

function _showClearConfirm(count) {
  return new Promise((resolve) => {
    const backdrop = document.createElement('div');
    backdrop.className = 'pl-modal-backdrop';
    const dialog = document.createElement('div');
    dialog.className = 'pl-modal-dialog';
    dialog.innerHTML = `
      <div class="pl-modal-title">Clear queue</div>
      <div class="pl-modal-body" style="padding:6px 0 14px;color:var(--text2,#bbb);font-size:13px">
        Clear ${count} tracks from the queue?
      </div>
      <div class="pl-modal-actions">
        <button class="pl-modal-btn pl-modal-cancel">Cancel</button>
        <button class="pl-modal-btn pl-modal-ok">Clear</button>
      </div>
    `;
    backdrop.appendChild(dialog);
    document.body.appendChild(backdrop);
    const btnOk  = dialog.querySelector('.pl-modal-ok');
    const btnCan = dialog.querySelector('.pl-modal-cancel');
    function finish(value) {
      backdrop.classList.add('pl-modal-out');
      setTimeout(() => backdrop.remove(), 150);
      resolve(value);
    }
    // (confirm_keys.js, as the playlist and Settings confirms: a destructive
    // confirm opens on Cancel, and Enter / Space answer for the focused
    // button only — a stray Enter never clears the queue)
    confirmInitialFocus(true, btnOk, btnCan).focus();
    btnOk.addEventListener('click',  () => finish(true));
    btnCan.addEventListener('click', () => finish(false));
    backdrop.addEventListener('click', (e) => { if (e.target === backdrop) finish(false); });
    dialog.addEventListener('keydown', (e) => {
      const act = confirmKeyAction(e.key, document.activeElement, btnOk, btnCan);
      e.stopPropagation();                     // (the page's shortcuts must not act behind it)
      if (act === null) return;
      e.preventDefault();                      // (no native click on top of ours)
      if (act === 'ok') finish(true);
      else if (act === 'cancel') finish(false);
    });
  });
}

document.getElementById('btn-queue-clear').addEventListener('click', async () => {
  const q   = Player.queue;
  if (!q || !q.length) return;

  if (q.length >= CLEAR_CONFIRM_MIN) {
    const ok = await _showClearConfirm(q.length);
    if (!ok) return;
  }

  // Snapshot for undo BEFORE we clear — the queue plus its source / shuffle
  // state, so Undo brings back exactly what was there.
  const count = q.length;
  const snap = Player.snapshotQueue();

  _dismissRowUndo();                 // (its rows' neighbours go with the queue)
  Player.setQueue([], 0);

  _offerUndo(count, snap);
});

// A subsong entry's wire index (0-based), or null for the file's default tune.
function _subKey(t) { const s = t && t.subsong; return (Number.isInteger(s) && s >= 0) ? s : null; }

// The row the queue marks as playing: the current one — none while its start
// has failed (nothing plays; its badge says why).
function _playingIdx() {
  return Player.startFailed ? -1 : Player.queueIdx;
}

// ── Rows: a pooled virtual list ───────────────────────────────────────────────
// Rows are keyed by queue index; a refresh (any queue change) repaints the
// rows on screen in place — the cover is re-asked only when a row shows
// another track than before, the title line only rebuilt when it changed.
let _dragFrom = -1;               // index being dragged (reorder), -1 = none
let _dragTrack = null;            // …and the entry it was when the drag began

function _makeRow() {
  const row = document.createElement('div');
  row.className = 'queue-row qx-row';
  // A list item, and the list's one Tab stop when it is the roving row (below).
  row.setAttribute('role', 'listitem');
  row.tabIndex = -1;
  // Drag begins from the handle only (it is draggable) — a touch long-press
  // makes the row itself draggable for a moment (below).
  row.draggable = false;
  row.innerHTML = `
      <span class="queue-drag-handle" draggable="true" title="Drag to reorder">&#10783;</span>
      <span class="queue-playing-icon"></span>
      <span class="qx-num" aria-hidden="true"></span>
      <div class="queue-row-art"><span class="qr-art-ph"></span><img class="qr-art-img" decoding="async" alt=""></div>
      <div class="queue-track-info">
        <div class="queue-track-titlerow"><span class="queue-track-title"></span></div>
        <span class="queue-track-artist"></span>
      </div>
      <span class="plx-fmt"></span>
      <span class="plx-wave-wrap qx-wave-wrap" aria-hidden="true"><canvas class="plx-wave"></canvas></span>
      <span class="queue-track-dur"></span>
      <button class="queue-remove-btn" title="Remove from queue">&times;</button>`;
  row.__wave = row.querySelector('.plx-wave');
  row.__fmt = row.querySelector('.plx-fmt');
  row.__num = row.querySelector('.qx-num');
  row.__icon = row.querySelector('.queue-playing-icon');
  row.__dur = row.querySelector('.queue-track-dur');
  row.__rm = row.querySelector('.queue-remove-btn');
  row.__rm.tabIndex = -1;                 // (Tab reaches the roving row's × only — _syncRoving)
  // The cover fades in on a successful decode; on error the <img> stays (it is
  // opacity:0, the format placeholder shows through) — app.js re-busts every
  // /api/art/ <img> in the DOM when a remote cover arrives later (art_ready).
  const img = row.querySelector('.qr-art-img');
  img.onload  = () => img.classList.add('loaded');
  img.onerror = () => img.classList.remove('loaded');
  return row;
}

// Pool callback: paint row ``i`` (text, badges, state, waveform, cover).
function _fillRow(row, i) {
  const q = Player.queue;
  const track = q[i];
  if (!track) return;
  const idx = _playingIdx();
  const playing = i === idx;
  const offKind = offlineKind(track);
  // A row the queue will pass by when it moves on by itself (not the one
  // playing): dimmed, with the reason (health.js skipWord).
  // (An offline row has its own look; a broken / corrupt one is dimmed and
  // its badge says why; a short tune says "short · skipped".)
  const reason = skipReasonOf(track);
  const dim = !!reason && reason !== 'offline';
  const skip = skipWord(track);
  // (Only what changed is written: a scroll step refills a few recycled rows,
  // and every write costs a style recalc.)
  const cls = 'queue-row qx-row' + (playing ? ' playing' : '') + (offKind ? ' track-offline' : '')
    + (dim && !playing ? ' queue-skipped' : '') + (_dragFrom === i && track === _dragTrack ? ' dragging' : '');
  if (row.className !== cls) row.className = cls;
  const sk = dim ? reason : undefined;
  if (row.dataset.skip !== sk) { if (sk) row.dataset.skip = sk; else delete row.dataset.skip; }
  if (row.dataset.idx !== String(i)) {
    row.dataset.idx = i;
    row.setAttribute('aria-posinset', String(i + 1));
  }
  if (row.__setsize !== q.length) { row.__setsize = q.length; row.setAttribute('aria-setsize', String(q.length)); }
  if (row.__playing !== playing) {
    row.__playing = playing;
    if (playing) row.setAttribute('aria-current', 'true'); else row.removeAttribute('aria-current');
    row.__icon.textContent = playing ? '▶' : '';
  }
  const num = String(i + 1).padStart(2, '0');
  if (row.__num.textContent !== num) row.__num.textContent = num;

  // Title line: title, "Tune n" for a subsong entry, playback / offline badges
  // and the skip reason (never on the playing row).
  const sub = _subKey(track);
  const tune = sub !== null
    ? (() => { const n = subsongWireToTune(sub, subsongStartOf(track), track.subsongs); return `<span class="qr-subsong" title="Tune ${n}">Tune ${n}</span>`; })()
    : '';
  const titleHtml = `<span class="queue-track-title" title="${esc(track.title)}">${esc(track.title || '—')}</span>${tune}`
    + `${healthBadgeHTML(track)}${offKind ? offlineBadgeHTML(offKind) : ''}`
    + `${skip && !playing ? `<span class="queue-skip-word">${esc(skip)}</span>` : ''}`;
  if (row.__titleHtml !== titleHtml) {
    row.querySelector('.queue-track-titlerow').innerHTML = titleHtml;
    row.__titleHtml = titleHtml;
  }
  const rmLabel = `Remove ${track.title || 'this track'} from queue`;
  if (row.__rmLabel !== rmLabel) { row.__rmLabel = rmLabel; row.__rm.setAttribute('aria-label', rmLabel); }
  const artist = track.artist || track.album_artist || '';
  if (row.__artist !== artist) { row.querySelector('.queue-track-artist').textContent = artist; row.__artist = artist; }
  // (A rendered format's length arrives after the row was built: the track
  // object is patched in place.)
  const dur = fmtDur(track.duration);
  if (row.__dur.textContent !== dur) row.__dur.textContent = dur;

  const fl = fmtShort(track), fam = fmtFamily(track);
  if (row.__fmtTxt !== fl || row.__fmtFam !== fam) {
    row.__fmt.textContent = fl;
    row.__fmt.className = `plx-fmt plx-fam-${fam}`;
    row.__fmt.title = track.format || fl;
    row.__fmtTxt = fl; row.__fmtFam = fam;
  }
  row.__trk = track;
  _paintWave(row, track, playing ? _curPct : -1);

  // Cover: always ask /api/art (it extracts on demand); ``fallback=none`` so
  // an art-less track gets a 204 and the format placeholder shows.
  if (row.__artId !== track.id) {
    row.__artId = track.id;
    row.querySelector('.qr-art-ph').textContent = artPlaceholderEmoji(track);
    const img = row.querySelector('.qr-art-img');
    img.classList.remove('loaded');
    if (track.id) {
      const ep = window.__sbArtEpoch ? `&_t=${window.__sbArtEpoch}` : '';
      img.src = `/api/art/${track.id}/sm.jpg?fallback=none${ep}`;
    } else {
      img.removeAttribute('src');
    }
  }
}

const _vl = createVirtualList({
  scroller: listEl, host: rowsEl, buffer: 8, rowHeight: 49, autoScroll: true,
  make: _makeRow,
  fill: _fillRow,
  keyOf: (i) => Player.queue[i],
  spacer: () => { const d = document.createElement('div'); d.className = 'vl-spacer'; d.setAttribute('role', 'none'); return d; },
  setSpacer: (el, px) => { el.style.height = px + 'px'; },
  onResize: () => _waveRelayout(),
  onRender: () => _syncRoving(),
});

// ── Mini waveforms ────────────────────────────────────────────────────────────
// The stored waveforms of the rows on screen, asked in one batch; a row whose
// answer arrives is repainted in place.
const _waves = createWaveStore({
  onReady(ids) {
    if (!_vl.active) return;
    const got = new Set(ids);
    const pi = _playingIdx();
    for (const row of _vl.rows()) {
      const i = +row.dataset.idx;
      const t = Player.queue[i];
      if (t && got.has(t.id)) _paintWave(row, t, i === pi ? _curPct : -1);
    }
  },
});
let _curPct = 0;              // the playing entry's progress 0..1 (player timeupdate)
let _curLeft = null;          // seconds left in it (null: not known from the player yet)
// A subsong entry gets the placeholder: the stored waveform is the file's
// default tune's.
const _painter = createWavePainter({ store: _waves, colorsFrom: panel, prefix: 'qx', stored: (t) => _subKey(t) === null });
function _paintWave(row, track, progress = -1) { _painter.paint(row, track, progress); }

// Layout / look / theme changed: measure + read the colours again, repaint
// (the rows of a closed panel are repainted when it opens).
function _waveRelayout() {
  _painter.invalidate(_vl.active ? _vl.rows() : []);
  if (!_vl.active || panel.classList.contains('hidden')) return;
  const pi = _playingIdx();
  for (const row of _vl.rows()) {
    const i = +row.dataset.idx;
    const t = Player.queue[i];
    if (t) _paintWave(row, t, i === pi ? _curPct : -1);
  }
}

// Animated touches (the progress sheen) only while visualizations are on and
// motion is welcome; and only while it plays.  The progress itself always
// advances.
const _rmq = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : null;
function _syncMotion() {
  panel.classList.toggle('qx-anim', vizGroupEnabled('nowPlaying') && !(_rmq && _rmq.matches));
  panel.classList.toggle('qx-is-playing', !!Player.playing && !Player.startFailed && !Player.stationMode);
}
window.addEventListener('sb:viz-settings', _syncMotion);
if (_rmq && _rmq.addEventListener) _rmq.addEventListener('change', _syncMotion);

// ── Header: up next, time left, source, Shuffle / Repeat ──────────────────────
// What follows the current entry and will play (the rows the queue passes by
// are not counted) — kept until the queue or its position changes.
let _ahead = null;            // {n, sec, unknown, q, at, len}

function _aheadNow(q, at) {
  if (!_ahead || _ahead.q !== q || _ahead.at !== at || _ahead.len !== q.length) {
    _ahead = { ...aheadOf(q, at, (t) => !!skipReasonOf(t)), q, at, len: q.length };
  }
  return _ahead;
}

function _setText(el, txt) { if (el.textContent !== txt) el.textContent = txt; }
function _setAttr(el, k, v) { if (el.getAttribute(k) !== v) el.setAttribute(k, v); }

function _paintSummary() {
  const q = Player.queue || [];
  if (!q.length) { sumEl.hidden = true; return; }
  sumEl.hidden = false;
  const at = Player.queueIdx;
  const up = _aheadNow(q, at);
  const src = Player.queueSource;
  const more = !!(src && src.hasMore);
  const cur = at >= 0 ? q[at] : null;
  // Time left: what is left of the current entry + the lengths after it.
  let left = up.sec, unknown = up.unknown;
  if (cur && !Player.stationMode) {
    if (_curLeft != null) left += _curLeft;
    else if (cur.duration > 0) left += cur.duration;
    else unknown++;
  }
  const plus = (unknown || more) ? '+' : '';
  _setText(upEl, up.n
    ? `${up.n.toLocaleString()}${more ? '+' : ''} track${up.n === 1 && !more ? '' : 's'}`
    : (more ? 'more to come' : 'last track'));
  const leftTxt = left > 0 ? `${fmtTotal(left)}${plus} left` : '';
  _setText(leftEl, leftTxt);
  leftEl.hidden = !leftTxt;
  // Retro: the time left on a tape counter (aria-hidden — #queue-left says it),
  // with a "+" when it is a lower bound.
  const digits = left > 0 ? counterDigits(left) : '';
  if (counterEl.__d !== digits) {
    counterEl.__d = digits;
    counterEl.replaceChildren(...[...digits].map((ch) => {
      const s = document.createElement('span');
      s.className = ch === ':' ? 'plx-cnt-sep' : 'plx-cnt-dig';
      s.textContent = ch;
      return s;
    }));
  }
  counterEl.hidden = !digits;
  counterEl.classList.toggle('qx-more', !!plus);
  const label = (src && src.desc && src.desc.label) || '';
  _setText(fromTxt, label);
  fromEl.hidden = !label;
  const shuf = !!Player.shuffle;
  annShuf.classList.toggle('on', shuf);
  _setAttr(annShuf, 'aria-label', shuf ? 'Shuffle on' : 'Shuffle off');
  const rep = Player.repeatMode || 'none';
  annRep.classList.toggle('on', rep !== 'none');
  _setText(annRep, rep === 'one' ? 'Repeat 1' : 'Repeat');
  _setAttr(annRep, 'aria-label', { none: 'Repeat off', all: 'Repeat all', one: 'Repeat one' }[rep] || 'Repeat off');
}

// ── Render ────────────────────────────────────────────────────────────────────
function refresh() {
  const q   = Player.queue;
  const idx = _playingIdx();

  // Update count badge
  countEl.textContent = q.length ? `(${q.length.toLocaleString()})` : '';

  // A queue the listener started AFTER clearing makes "Undo" a trap: it would
  // replace what is playing now with the old queue.
  // (Rows Radio Mode appends on its own are not "a new queue the listener started".)
  if (_undoToast && !_undoToast.isConnected) _undoToast = null;   // (closed — timed out, ×, Escape — with its snapshot)
  if (_rowUndo && !_rowUndo.toast.isConnected) _rowUndo = null;
  if (_undoToast && q.length && Player.autoAhead < q.length) _dismissUndoToast();

  // The panel is closed most of the time, and 'queuechange' fires on every
  // track change and every page the queue reads on: open() renders.
  if (panel.classList.contains('hidden')) return;

  _syncMotion();
  _ahead = null;                    // (lengths / marks changed in place since: count again)
  // The queue moved under a drag: follow the dragged entry (gone → no drop).
  if (_dragTrack && Player.queue[_dragFrom] !== _dragTrack) _dragFrom = Player.queue.indexOf(_dragTrack);
  _paintSummary();
  rowsEl.style.setProperty('--qx-numw', `${Math.max(2, String(q.length).length)}ch`);

  if (!q.length) {
    if (_vl.active) { _vl.reset(); rowsEl.replaceChildren(); }
    _showStatus('No tracks queued.');
    return;
  }
  _vl.setCount(q.length);
  _vl.render(true);

  // A view-backed queue refills itself a page at a time.  Right after shuffle is
  // switched on there is nothing behind the current track for a moment — say so,
  // or the toggle looks like it wiped the queue.
  const src = Player.queueSource;
  const loading = !!(src && src.hasMore && idx >= q.length - 1);   // hasMore: not ended AND not parked by Radio Mode
  _showStatus(loading ? (src.mode === 'shuffled' ? 'Shuffling the rest of the list…' : 'Loading the next tracks…') : '');
}

// The line under the rows (visual only: no live region, it is rewritten often).
function _showStatus(text) {
  if (statusEl.textContent !== text) statusEl.textContent = text;
  statusEl.hidden = !text;
}

// ── Delegated row events ──────────────────────────────────────────────────────
function _rowOf(e) {
  const row = e.target.closest && e.target.closest('.queue-row');
  return row && rowsEl.contains(row) && row.dataset.idx != null ? row : null;
}

// Rows glide to their new places after a move or a removal (FLIP).
const _rowTops = () => rowTops(_vl.rows());
const _flipFrom = (before) => flipFrom(_vl.rows(), before, rowsEl, !!(_rmq && _rmq.matches));

rowsEl.addEventListener('click', (e) => {
  const row = _rowOf(e);
  if (!row) return;
  const i = +row.dataset.idx;
  if (!Player.queue[i]) return;
  if (e.target.closest('.queue-remove-btn')) {
    e.stopPropagation();
    _removeRow(i);
    return;
  }
  Player.setQueue(Player.queue, i);
});

// ── Keyboard ──────────────────────────────────────────────────────────────────
// The rows are one Tab stop (a roving tabindex): the row last focused — kept by
// its ENTRY, so it survives moves and the pool recycling rows — else the
// playing row, else the first on screen.  On a row: ↑ / ↓ / Home / End move
// between rows, Enter plays it, Alt+↑ / ↓ moves it (announced), Delete / ⌫
// removes it (with Undo).  The keys it uses go no further (↑ / ↓ are the
// volume, Enter plays the library's focused track, app-wide).
let _rovEntry = null;          // the entry whose row is the Tab stop
let _rovAt = -1;               // …its index when last looked up

function _rovIdx() {
  const q = Player.queue;
  if (_rovEntry && q[_rovAt] !== _rovEntry) _rovAt = q.indexOf(_rovEntry);
  if (!_rovEntry || _rovAt < 0) { _rovEntry = null; _rovAt = -1; }
  return _rovAt;
}

function _syncRoving() {
  const rows = _vl.rows();
  if (!rows.length) return;
  const at = _rovIdx();
  const stop = (at >= 0 && _vl.rowFor(at)) || _vl.rowFor(_playingIdx())
    || _vl.rowFor(_vl.firstVisible().idx) || rows[0];
  // (…and its × the only one Tab reaches: Delete removes from any row)
  for (const r of rows) {
    const ti = r === stop ? 0 : -1;
    if (r.tabIndex !== ti) { r.tabIndex = ti; if (r.__rm) r.__rm.tabIndex = ti; }
  }
}

function _focusRow(i) {
  const q = Player.queue;
  if (!q.length) return;
  i = Math.max(0, Math.min(q.length - 1, i));
  _rovEntry = q[i]; _rovAt = i;
  _vl.scrollToIndex(i, 'nearest');
  _syncRoving();
  const row = _vl.rowFor(i);
  if (row) { try { row.focus({ preventScroll: true }); } catch (_) {} }
}

rowsEl.addEventListener('focusin', (e) => {
  const row = _rowOf(e);
  if (!row) return;
  const i = +row.dataset.idx;
  if (Player.queue[i] && Player.queue[i] !== _rovEntry) { _rovEntry = Player.queue[i]; _rovAt = i; _syncRoving(); }
});

rowsEl.addEventListener('keydown', (e) => {
  const row = _rowOf(e);
  if (!row || e.metaKey || e.ctrlKey) return;
  const i = +row.dataset.idx;
  if (!Player.queue[i]) return;
  const onRow = e.target === row;
  const k = e.key;
  let act = null;
  if (e.altKey) {
    if (onRow && (k === 'ArrowUp' || k === 'ArrowDown')) act = () => _moveRow(i, k === 'ArrowDown' ? 1 : -1);
  } else if (k === 'Delete' || k === 'Backspace') {
    if (e.repeat) { e.preventDefault(); e.stopPropagation(); return; }   // (held down: one row, not the queue)
    act = () => _removeRow(i);
  } else if (onRow) {
    if (k === 'Enter') act = () => Player.setQueue(Player.queue, i);
    else if (k === 'ArrowDown') act = () => _focusRow(i + 1);
    else if (k === 'ArrowUp') act = () => _focusRow(i - 1);
    else if (k === 'Home') act = () => _focusRow(0);
    else if (k === 'End') act = () => _focusRow(Player.queue.length - 1);
  }
  if (!act) return;
  e.preventDefault();
  e.stopPropagation();
  act();
});

// Alt+↑ / ↓: one place up / down, the focus going with it.
function _moveRow(i, d) {
  const to = i + d;
  if (to < 0 || to >= Player.queue.length) return;
  const tops = _rowTops();
  Player.moveInQueue(i, to);       // queuechange → refresh() repaints the rows
  _flipFrom(tops);
  _focusRow(to);
  Toast.announce(`Moved to position ${to + 1}`);
}

// ── Remove a row, with Undo ───────────────────────────────────────────────────
// × and Delete remove at once; the offer toast's Undo puts the row back where
// it was — next to the same neighbours, wherever they are now.  Removals made
// while the offer is up join it ("Removed 3 tracks"), undone last first.
let _rowUndo = null;           // { toast, recs: [{track, at, prev, next, current, extra}] }

function _removeRow(i) {
  const q = Player.queue;
  const track = q[i];
  if (!track) return;
  const hadFocus = rowsEl.contains(document.activeElement);
  const near = { at: i, prev: q[i - 1], next: q[i + 1] };
  const tops = _rowTops();
  const rec = Player.removeFromQueue(i);   // queuechange → refresh() repaints the rows
  _flipFrom(tops);
  if (hadFocus) {
    if (Player.queue.length) _focusRow(Math.min(i, Player.queue.length - 1));
    else { try { document.getElementById('btn-queue-close').focus({ preventScroll: true }); } catch (_) {} }
  }
  if (rec) _offerRowUndo({ ...rec, ...near });
}

function _offerRowUndo(rec) {
  const live = _rowUndo && _rowUndo.toast.isConnected && !_rowUndo.toast._sbLeaving;
  const recs = live ? [..._rowUndo.recs, rec] : [rec];
  _dismissRowUndo();
  const msg = recs.length === 1 ? `Removed "${recs[0].track.title || 'track'}"` : `Removed ${recs.length} tracks`;
  const u = { recs, toast: null };
  u.toast = Toast.action(msg, 'Undo', () => {
    if (_rowUndo === u) _rowUndo = null;
    let back = 0;
    try {
      for (const r of [...recs].reverse()) {
        if (Player.queue.includes(r.track)) continue;   // (a new queue that has it again)
        const at = placeBack(Player.queue, r);
        if (at >= 0 && Player.reinsertInQueue(at, r)) back++;
      }
    } catch (e) { console.error('Queue undo failed', e); }   // (Toast swallows errors)
    if (!back) Toast.info('The queue has changed since — nothing to put back.');
    refresh();
  }, UNDO_WINDOW_MS);
  _rowUndo = u;
}

function _dismissRowUndo() {
  if (_rowUndo) Toast.dismiss(_rowUndo.toast);
  _rowUndo = null;
}

// ── Drag to reorder ───────────────────────────────────────────────────────────
// The handle starts the drag; the list may scroll (and recycle the dragged row)
// meanwhile, so the drop goes by the entry noted at dragstart.
rowsEl.addEventListener('dragstart', (e) => {
  const row = _rowOf(e);
  if (!row) return;
  _dragFrom = +row.dataset.idx;
  _dragTrack = Player.queue[_dragFrom] || null;
  e.dataTransfer.effectAllowed = 'move';
  e.dataTransfer.setData('application/x-soniqboom-queue-idx', String(_dragFrom));
  row.classList.add('dragging');
  // (The list may recycle the dragged row while it scrolls: its 'dragend' then
  // no longer bubbles to the list, so listen on the drag source itself.)
  e.target.addEventListener('dragend', _endDrag, { once: true });
});

// The drop line: where the dragged row will land (a gap between two rows).
const _dropLine = createDropLine(panel, 'qx-dropline');
let _dropGap = -1;            // insert before this index (0..count); -1 = none

function _hideDropLine() { _dropLine.hide(); _dropGap = -1; }

// The gap under the pointer (null = not over the rows).
function _gapAt(e) {
  const n = Player.queue.length;
  return gapAt(e, _rowOf(e), _vl.rowFor(n - 1), n);
}

function _showDropLine(g) {
  if (!g || moveTarget(_dragFrom, g.gap) < 0) { _hideDropLine(); return; }
  _dropGap = g.gap;
  _dropLine.show(g.y, listEl);
}

function _endDrag() {
  _dragFrom = -1;
  _dragTrack = null;
  _hideDropLine();
  rowsEl.querySelectorAll('.queue-row.dragging').forEach(r => r.classList.remove('dragging'));
  // Drop the transient draggable flag (set during a touch long-press) so the
  // next tap on the row isn't treated as a drag-handle gesture.
  rowsEl.querySelectorAll('.queue-row[draggable="true"]').forEach(r => { r.draggable = false; });
}
rowsEl.addEventListener('dragend', _endDrag);

// ── Touch: a long press on the handle starts a drag (playlist/listkit.js) ─────
bindLongPressDrag(rowsEl, _rowOf);

// ── Drops on the list: a queue row → move it; library tracks → add them ──────
const _isQueueDrag = (dt) => dt.types.includes('application/x-soniqboom-queue-idx');
const _isTrackDrag = (dt) => dt.types.includes('application/x-soniqboom-track') && !_isQueueDrag(dt);

function _addDropped(e) {
  try {
    const data = JSON.parse(e.dataTransfer.getData('application/x-soniqboom-track'));
    const tracks = Array.isArray(data) ? data : [data];
    Player.addAllToQueue(tracks.filter(t => t?.id));
    if (tracks.length) refresh();
  } catch (_) {}
}

listEl.addEventListener('dragover', (e) => {
  if (_isQueueDrag(e.dataTransfer)) {
    if (_dragFrom < 0) return;                // (a row of another tab's queue)
    const g = _gapAt(e);
    e.preventDefault();
    e.dataTransfer.dropEffect = 'move';
    _showDropLine(g);
    return;
  }
  if (_isTrackDrag(e.dataTransfer)) {
    e.preventDefault();
    e.dataTransfer.dropEffect = 'copy';
    dropZone.classList.add('drag-active');
  }
});

listEl.addEventListener('dragleave', (e) => {
  // (Chromium often leaves relatedTarget null between two rows: go by where the
  // pointer is, so the line doesn't flicker from row to row.)
  const r = listEl.getBoundingClientRect();
  const out = e.clientX < r.left || e.clientX >= r.right || e.clientY < r.top || e.clientY >= r.bottom;
  if (out || (e.relatedTarget && !listEl.contains(e.relatedTarget) && !dropZone.contains(e.relatedTarget))) {
    dropZone.classList.remove('drag-active');
    _hideDropLine();
  }
});

listEl.addEventListener('drop', (e) => {
  if (_isQueueDrag(e.dataTransfer)) {
    e.preventDefault();
    const g = _gapAt(e);
    const gap = g ? g.gap : _dropGap;
    // (refresh() keeps _dragFrom on the dragged entry when the queue changed
    // under the drag — a re-deal, an extension, a removal; -1 once it is gone.)
    const from = _dragTrack && Player.queue[_dragFrom] === _dragTrack ? _dragFrom : -1;
    const to = moveTarget(from, gap);
    _endDrag();
    if (to < 0) return;
    const tops = _rowTops();
    Player.moveInQueue(from, to);   // queuechange → refresh() repaints the rows
    _flipFrom(tops);
    return;
  }
  if (!_isTrackDrag(e.dataTransfer)) return;
  e.preventDefault();
  dropZone.classList.remove('drag-active');
  _addDropped(e);
});

// ── Drop zone — receives library track drops ──────────────────────────────────
dropZone.addEventListener('dragover', (e) => {
  if (_isTrackDrag(e.dataTransfer)) {
    e.preventDefault();
    e.dataTransfer.dropEffect = 'copy';
    dropZone.classList.add('drag-active');
  }
});

dropZone.addEventListener('dragleave', (e) => {
  if (!dropZone.contains(e.relatedTarget)) {
    dropZone.classList.remove('drag-active');
  }
});

dropZone.addEventListener('drop', (e) => {
  if (!_isTrackDrag(e.dataTransfer)) return;
  e.preventDefault();
  dropZone.classList.remove('drag-active');
  _addDropped(e);
});

// ── Look, theme, width ────────────────────────────────────────────────────────
// The look (Modern / Retro hi-fi) is shared with the equalizer, Stations and
// Playlists; the CSS keys off <html data-ui-style>.  Rows change height with it.
onUiStyleChange(() => {
  _waveRelayout();
  if (_vl.active && !panel.classList.contains('hidden')) _vl.remeasure();
});
// The narrow-window rule resizes the waveform while the list keeps its width.
try { window.matchMedia(NARROW_WAVES).addEventListener('change', () => _waveRelayout()); } catch (_) { /* old engine */ }
// The theme (light / dark) changes the waveform colours.
new MutationObserver(() => _waveRelayout())
  .observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
// Repeat has no player event: follow the player bar's button.
const _btnRepeat = document.getElementById('btn-repeat');
if (_btnRepeat) {
  new MutationObserver(() => { if (!panel.classList.contains('hidden')) _paintSummary(); })
    .observe(_btnRepeat, { attributes: true, attributeFilter: ['title', 'class'] });
}
Player.on('shufflechange', () => { if (!panel.classList.contains('hidden')) _paintSummary(); });

// ── Playback: the playing row's progress, the time left ───────────────────────
let _waveRecheck = [];
Player.on('trackchange', () => {
  _curPct = 0;
  _curLeft = null;
  // A track's first play stores its waveform: ask again for it a little later.
  _waveRecheck.forEach(clearTimeout);
  const id = Player.currentTrack && Player.currentTrack.id;
  if (!id) return;
  // (The same steps as the playlist view's retries, ~1 min in all.)
  _waveRecheck = [5000, 15000, 30000, 60000].map(ms => setTimeout(() => {
    if (_waves.state(id) !== null) return;
    _waves.forget(id);
    if (panel.classList.contains('hidden')) return;
    const row = _vl.rowFor(_playingIdx());
    if (row && row.__trk && row.__trk.id === id) _paintWave(row, row.__trk, _curPct);
  }, ms));
});
// The playing row's progress inside its mini waveform (≈4 Hz, no timer of its own).
Player.on('timeupdate', (d) => {
  _curPct = d && d.duration ? Math.max(0, Math.min(1, d.current / d.duration)) : 0;
  _curLeft = d && Number.isFinite(d.duration) && d.duration > 0 ? Math.max(0, d.duration - (d.current || 0)) : null;
  if (panel.classList.contains('hidden')) return;
  const row = _vl.active ? _vl.rowFor(_playingIdx()) : null;
  if (row && row.__trk) _paintWave(row, row.__trk, _curPct);
  _paintSummary();
});

// ── Panel visibility ──────────────────────────────────────────────────────────
function open() {
  document.dispatchEvent(new CustomEvent('panelopen', { detail: { panel: 'queue' } }));
  const wasHidden = panel.classList.contains('hidden');
  panel.classList.remove('hidden');
  if (wasHidden) _waves.forgetMissing();   // (tracks played since may have a waveform now)
  refresh();
  // The playing row in view (a long queue opens where it plays).
  const at = _playingIdx();
  if (wasHidden && at >= 0 && _vl.active) {
    const v = _vl.firstVisible();
    const rows = Math.floor(listEl.clientHeight / Math.max(1, _vl.rowHeight));
    if (at < v.idx || at >= v.idx + rows) _vl.scrollToIndex(at, 'center');
  }
}

function close() {
  panel.classList.add('hidden');
  _endDrag();
}

function toggle() {
  if (panel.classList.contains('hidden')) {
    open();
  } else {
    close();
  }
}

// Close when another panel opens
document.addEventListener('panelopen', (e) => {
  if (e.detail?.panel !== 'queue') close();
});

_syncMotion();

export const Queue = { toggle, refresh, open, close };
