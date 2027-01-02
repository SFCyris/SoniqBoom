// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * queue.js — Mobile queue view: drag handle reorder, swipe to remove (with
 * Undo), tap to play.  Subscribes to Player queuechange to stay in sync.  The
 * header is a tape counter: the time the queue still plays (the playing
 * track's rest and every track after it; "+" when a length is unknown or the
 * queue's list goes on).
 *
 * The list is a virtual list (../../vlist.js): only the rows around the
 * viewport exist, with ONE delegated gesture handler and one drag controller on
 * the list.  A queue change repaints the rows on screen keyed by TRACK: a row
 * whose track moved to another index takes that track's painted content along
 * (``_spare``), so a removal or a move builds next to nothing; a track change
 * only moves the ``.playing`` mark.
 */
import { Player } from '../../player.js';
import { attachListGestures, attachDragReorder } from '../gestures.js';
import { createVirtualList } from '../../vlist.js';
import { buildTrackRow, fmtDur, actionToast } from './_common.js';
import { removeAt, clearQueue, indexNear } from '../queue_ops.js';

const UNDO_MS = 5000;       // (desktop's Clear queue offers its Undo as long)

export function mountQueue(root, ctx) {
  root.innerHTML = `
    <div class="m-queue-head">
      <div class="m-queue-counter" id="m-queue-counter">
        <span class="m-queue-counter-label" aria-hidden="true">Time left</span>
        <span class="m-tape-counter" id="m-queue-left-digits" aria-hidden="true"></span>
        <span class="sr-only" id="m-queue-left"></span>
      </div>
      <span class="m-queue-count" id="m-queue-count"></span>
      <button id="m-queue-clear" class="m-key m-queue-clear" type="button">Clear</button>
    </div>
    <div id="m-queue-offer" class="m-queue-offer" style="display:none">
      <span id="m-queue-offer-text" class="m-queue-offer-text"></span>
      <button id="m-queue-offer-btn" class="m-key m-key-lit" type="button">Resume</button>
    </div>
    <ul class="m-list" id="m-queue-list"></ul>
    <div class="m-row-artist m-queue-more" id="m-queue-more" style="display:none"></div>
    <div class="m-empty hidden" id="m-queue-empty">Queue is empty.<br><br>Tap a track in the Library or Search to start playing.</div>
  `;

  const listEl   = root.querySelector('#m-queue-list');
  const moreEl   = root.querySelector('#m-queue-more');
  const headEl   = root.querySelector('.m-queue-head');
  const countEl  = root.querySelector('#m-queue-count');
  const emptyEl  = root.querySelector('#m-queue-empty');
  const clearBtn = root.querySelector('#m-queue-clear');
  const offerEl  = root.querySelector('#m-queue-offer');
  const offerTxt = root.querySelector('#m-queue-offer-text');
  const offerBtn = root.querySelector('#m-queue-offer-btn');
  const ctrDigits = root.querySelector('#m-queue-left-digits');
  const ctrSr    = root.querySelector('#m-queue-left');

  // ── Tape counter ────────────────────────────────────────────────────────
  // ``_after``: seconds of the tracks after the playing one (summed per render),
  // ``_unknown``: one of them (or the playing one) has no length, or the queue's
  // list goes on; the playing track's rest comes from timeupdate.
  let _after = 0, _unknown = false, _curDur = 0, _curPos = 0, _shown = '', _curItem = null;
  function sumAhead() {
    const q = Player.queue, idx = Player.queueIdx;
    let sec = 0, unknown = false;
    for (let i = Math.max(0, idx + 1); i < q.length; i++) {
      const d = Number(q[i] && q[i].duration) || 0;
      if (d > 0) sec += d; else unknown = true;
    }
    const cur = q[idx];
    if (cur !== _curItem) { _curItem = cur; _curPos = 0; }   // (another track: its own position)
    _curDur = Number(cur && cur.duration) || 0;
    if (cur && !(_curDur > 0)) unknown = true;
    const src = Player.queueSource;
    _after = sec;
    _unknown = unknown || !!(src && src.hasMore);
    paintCounter();
  }
  function paintCounter() {
    // (an empty queue: the counter at zero)
    const empty = !Player.queue.length || Player.queueIdx < 0;
    const left = empty ? 0 : Math.max(0, Math.round(_after + Math.max(0, _curDur - _curPos)));
    const unknown = !empty && _unknown;
    const h = Math.floor(left / 3600), m = Math.floor((left % 3600) / 60), sec = left % 60;
    const txt = `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}:${String(sec).padStart(2, '0')}`
      + (unknown ? '+' : '');
    if (txt === _shown) return;               // (timeupdate fires several times a second)
    _shown = txt;
    ctrDigits.replaceChildren(...[...txt].map((ch) => {
      const d = document.createElement('i');
      d.textContent = ch;
      if (ch === ':' || ch === '+') d.className = 'sep';
      return d;
    }));
    ctrSr.textContent = `Time left ${h ? `${h} h ` : ''}${m} min ${sec} s${unknown ? ' or more' : ''}`;
  }
  Player.on('timeupdate', ({ current, duration }) => {
    _curPos = Number(current) || 0;
    if (Number(duration) > 0) _curDur = Number(duration);
    if (root.classList.contains('active')) paintCounter();
  });

  // A queue saved on another device, on offer until something plays (the
  // "Resume the queue from …?" toast times out; this row stays).
  const paintOffer = () => {
    const who = Player.queueOffer || null;
    if (who) {
      offerTxt.textContent = `Queue saved on ${who}`;
      offerBtn.setAttribute('aria-label', `Resume the queue from ${who}`);
    }
    offerEl.style.display = who ? 'flex' : 'none';
  };
  offerBtn.addEventListener('click', () => { Player.resumeQueueOffer?.(); });
  Player.on('queueoffer', paintOffer);
  paintOffer();

  // Clear at once, with "Cleared N tracks · Undo" (as desktop's Clear queue):
  // the Undo puts the queue back with its source and deal.  It is withdrawn
  // once something else is queued (it would throw that away).
  let _clearUndo = null;
  clearBtn.addEventListener('click', () => {
    const op = clearQueue(Player);
    if (!op) return;
    if (_clearUndo) actionToast.dismiss(_clearUndo);
    dropRemoveUndo();                      // (it would put one track into the empty queue)
    _clearUndo = actionToast(`Cleared ${op.count.toLocaleString()} track${op.count === 1 ? '' : 's'}.`, 'Undo', () => {
      _clearUndo = null;
      op.undo();
    }, UNDO_MS);
  });

  // Swipe-remove at once, with an Undo that puts the track back where it was.
  // One such offer at a time (a run of swipes doesn't stack them up).
  let _removeUndo = null;
  function dropRemoveUndo() { if (_removeUndo) actionToast.dismiss(_removeUndo); _removeUndo = null; }
  // (the queue may have changed since the gesture began: the nearest copy of
  // the track — the queue may hold one twice)
  const indexNow = (idx, t) => (Player.queue[idx] === t ? idx : indexNear(Player.queue, t, idx));
  function removeRow(idx, t) {
    idx = indexNow(idx, t);
    const op = idx >= 0 ? removeAt(Player, idx) : null;
    if (!op) return;
    dropRemoveUndo();
    const el = actionToast(`Removed \u201c${t.title || 'track'}\u201d.`, 'Undo', () => {
      if (_removeUndo === el) _removeUndo = null;
      if (!op.undo()) ctx.toast('Couldn\u2019t put it back \u2014 the queue has changed.');
    }, UNDO_MS);
    _removeUndo = el;
  }

  // ── The list ────────────────────────────────────────────────────────────
  // A pooled row; its content is buildTrackRow's (the art / health handlers in
  // _common.js find it by ``.m-row`` + ``__track`` / ``__artSrc``).
  function makeRow() {
    const row = document.createElement('div');
    row.className = 'm-row';
    return row;
  }
  // Painted content of tracks whose row is about to show another one, by track
  // (filled right before a queue-change render, emptied after it).
  let _spare = null;
  const contentOf = (row) => row.querySelector(':scope > .m-row-content');
  function paint(row, t) {
    const sp = _spare && _spare.get(t);
    let content = null;
    if (sp) {
      _spare.delete(t);
      // (taken from a row that hasn't been repainted yet: it must build anew)
      if (sp.row.__item === t && contentOf(sp.row) === sp.content) sp.row.__item = undefined;
      content = sp.content;
      row.__artSrc = sp.artSrc;
      row.classList.toggle('track-offline', sp.offline);
    } else {
      const dur = document.createElement('span');
      dur.className = 'm-row-artist m-row-trail';
      dur.textContent = fmtDur(t.duration);
      const built = buildTrackRow(t, { trailing: dur, showHandle: true });
      content = built.firstElementChild;
      row.__artSrc = built.__artSrc;
      row.classList.toggle('track-offline', built.classList.contains('track-offline'));
    }
    if (content.style.transform) { content.style.transform = ''; content.style.transition = ''; }
    const old = contentOf(row);
    if (old) old.replaceWith(content); else row.appendChild(content);
    row.__item = t;
    row.__track = t;
    if (t.id) row.dataset.trackId = t.id; else delete row.dataset.trackId;
  }
  // What a row shows of its track: a track patched in place (new metadata,
  // a defect, a drive gone offline, an exact length) is painted again.
  const sigOf = (t) => [t.id, t.title, t.artist, t.album_artist, t.album, t.duration, t.cover_art,
                        t.health, t.defect, t.defect_detail, t.offline].join('\u0001');
  const isPlaying = (idx) => idx === Player.queueIdx && !Player.startFailed;
  function fillRow(row, idx) {
    const t = Player.queue[idx];
    if (!t) return;
    const sig = sigOf(t);
    if (row.__item !== t || row.__sig !== sig || !contentOf(row)) {
      if (row.__item === t) row.__item = undefined;       // (its own content is stale: build anew)
      paint(row, t);
      row.__sig = sig;
    }
    row.classList.toggle('playing', isPlaying(idx));
  }

  let listTop = 0, headH = 0;
  function measureChrome() {
    listTop = listEl.offsetTop;
    headH = headEl.offsetHeight;
  }
  const vl = createVirtualList({
    scroller: root, host: listEl, buffer: 8, rowHeight: 61, autoScroll: true,
    make: makeRow,
    fill: fillRow,
    keyOf: (i) => Player.queue[i],
    spacer: () => { const d = document.createElement('div'); d.className = 'm-vl-spacer'; return d; },
    setSpacer: (el, px) => { el.style.height = px + 'px'; },
    offset: () => listTop,
    topInset: () => headH,
    onResize: measureChrome,
    // The lines are numbered by a CSS counter (mobile.css): from the first row
    // in the window, not from 1.
    onRender: (start) => { listEl.style.counterReset = `m-q ${start}`; },
  });

  // Gestures for every row, by the index it shows when the gesture starts.
  attachListGestures(listEl, (row) => {
    const idx = vl.indexOf(row);
    const t = idx === undefined ? null : Player.queue[idx];
    if (!t) return null;
    return {
      onTap: () => { const i = indexNow(idx, t); if (i >= 0) Player.setQueue(Player.queue, i); },
      onSwipeAction: () => removeRow(idx, t),
      swipeLabel: 'Remove',
    };
  });
  // Drag handle reorder: the rows are a window, so indexes come from the list.
  attachDragReorder(listEl, {
    onReorder: (from, to) => { Player.moveInQueue(from, to); },
    getRows: () => vl.rows(),
    indexOf: (row) => vl.indexOf(row),
  });

  // A view-backed queue refills a page at a time — right after shuffle goes on
  // there is nothing behind the current track for a moment.  Say so (as the
  // desktop panel does), or the toggle looks like it wiped the queue.
  function paintMore() {
    const q = Player.queue, src = Player.queueSource;
    const more = !!(q.length && src && src.hasMore && Player.queueIdx >= q.length - 1);
    if (more) moreEl.textContent = src.mode === 'shuffled' ? 'Shuffling the rest of the list\u2026' : 'Loading the next tracks\u2026';
    moreEl.style.display = more ? '' : 'none';
  }

  function render() {
    const q   = Player.queue;
    countEl.textContent = q.length ? `${q.length} track${q.length === 1 ? '' : 's'}` : '';
    sumAhead();
    emptyEl.classList.toggle('hidden', !!q.length);

    paintMore();

    // Keyed repaint: the content of a row whose index now holds another track
    // is on offer to the row that shows that track now.
    _spare = new Map();
    for (const row of vl.rows()) {
      const t = row.__item, c = contentOf(row);
      if (t && c && q[vl.indexOf(row)] !== t && !_spare.has(t) && row.__sig === sigOf(t)) {
        _spare.set(t, { row, content: c, artSrc: row.__artSrc, offline: row.classList.contains('track-offline') });
      }
    }
    measureChrome();
    vl.setCount(q.length);
    vl.render(true);
    _spare = null;
  }

  // Only the ``.playing`` mark moves (a track change, a start that failed —
  // nothing plays: its row is not lit — or that then plays after all).
  function markPlaying() {
    for (const row of vl.rows()) row.classList.toggle('playing', isPlaying(vl.indexOf(row)));
  }
  // A track change may come with fields patched in place (an exact length):
  // the rows on screen check theirs — only a changed one is painted again.
  function refill() { if (vl.count && vl.active) vl.render(true); }

  // Rendering while another tab is showing is wasted main-thread time;
  // 'viewactive' renders fresh.
  const shown = () => root.classList.contains('active');
  Player.on('queuechange', () => {
    // Something new queued after a Clear: its Undo would throw that away.
    if (_clearUndo && Player.queue.length) { actionToast.dismiss(_clearUndo); _clearUndo = null; }
    if (shown()) render();
  });
  Player.on('trackchange', () => { if (shown()) { sumAhead(); paintMore(); refill(); } });
  Player.on('statechange', () => { if (shown()) markPlaying(); });
  root.addEventListener('viewactive', render);
  // A track's metadata read again, or which drives are online changed.
  const reread = () => { if (shown()) { sumAhead(); refill(); } };   // (its length counts in "Time left")
  document.addEventListener('soniqboom:track-refreshed', reread);
  document.addEventListener('soniqboom:durations-probed', reread);
  document.addEventListener('soniqboom:availability-changed', () => { if (shown()) refill(); });

  render();
}
