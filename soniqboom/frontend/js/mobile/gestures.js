// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * gestures.js — Touch-first interaction primitives for the mobile shell.
 *
 * Pointer Events only — no mousedown/mousemove, no HTML5 DnD.
 * Each helper attaches to a single row element and is cleaned up via the
 * returned `destroy()` function when the view re-renders.
 */

const LONG_PRESS_MS = 500;
const MOVE_TOLERANCE = 8;          // px — cancels long-press if exceeded
const SWIPE_TRIGGER_PCT = 0.30;    // fraction of row width to commit a swipe…
const SWIPE_TRIGGER_MAX = 160;     // …but never more px than this (a tablet row is ~1,000 px wide)
const SWIPE_AXIS_LOCK   = 10;      // px before deciding horiz vs vert

/**
 * Attach long-press, swipe-to-action, and tap to a row's content layer.
 *
 * Options:
 *   onTap()              — fired on quick tap with no swipe/long-press
 *   onLongPress()        — fired after LONG_PRESS_MS hold without movement
 *   onSwipeAction()      — fired when user swipes past trigger threshold
 *   swipeLabel           — text shown in the reveal background (default "Remove")
 *   swipeBgClass         — extra class on the reveal bg (e.g. "queue")
 */
export function attachRowGestures(row, opts = {}) {
  const content = row.querySelector('.m-row-content');
  if (!content) return () => {};
  return _bindRowGestures(row, () => ({ row, content, opts }));
}

/**
 * The same gestures for every ``.m-row`` in ``container``, with ONE set of
 * listeners on the container — for virtual lists, whose rows are recycled.
 * ``optsFor(row)`` returns the row's options (as above) when the gesture starts,
 * or null for a row without gestures.
 */
export function attachListGestures(container, optsFor) {
  return _bindRowGestures(container, (e) => {
    const row = e.target.closest('.m-row');
    if (!row || !container.contains(row)) return null;
    const content = row.querySelector('.m-row-content');
    const opts = content ? optsFor(row) : null;
    return opts ? { row, content, opts } : null;
  });
}

// The gesture state machine: ``resolve(e)`` picks the row (and its options) at
// pointerdown; everything after acts on that row.
function _bindRowGestures(el, resolve) {
  let cur         = null;          // { row, content, opts } of the gesture in progress
  let pointerId   = null;
  let startX      = 0;
  let startY      = 0;
  let dx          = 0;
  let dy          = 0;
  let axis        = null;          // null | 'h' | 'v'
  let longTimer   = null;
  let cancelled   = false;

  // The swipe-reveal background, built once per row (lazy) and re-labelled for
  // the gesture's options (a recycled row may have served another action).
  function ensureSwipeBg() {
    const { row, content, opts } = cur;
    let bg = row.querySelector(':scope > .m-row-swipe-bg');
    if (!bg) {
      bg = document.createElement('div');
      row.insertBefore(bg, content);
    }
    const cls = 'm-row-swipe-bg' + (opts.swipeBgClass ? ` ${opts.swipeBgClass}` : '');
    const label = opts.swipeLabel || 'Remove';
    if (bg.className !== cls) bg.className = cls;
    if (bg.textContent !== label) bg.textContent = label;
  }

  function onDown(e) {
    if (pointerId !== null) {
      if (e.pointerId === pointerId) return;
      abort();                     // a gesture whose release never reached us
    }
    const t = resolve(e);
    if (!t) return;
    cur = t;
    // A release outside ``el`` (mouse let go beside the list, the row removed
    // under the finger) must still end the gesture: listen on the window too.
    window.addEventListener('pointerup', onAway, true);
    window.addEventListener('pointercancel', onAway, true);
    // Allow the long-press timer for any pointer type (touch, pen, mouse)
    pointerId = e.pointerId;
    startX = e.clientX;
    startY = e.clientY;
    dx = dy = 0;
    axis = null;
    cancelled = false;

    const opts = cur.opts;
    if (opts.onLongPress) {
      longTimer = setTimeout(() => {
        if (cancelled) return;
        // Cancel any in-flight swipe state and fire menu
        cancelled = true;
        opts.onLongPress();
        if (navigator.vibrate) navigator.vibrate(15);
      }, LONG_PRESS_MS);
    }
  }

  function onMove(e) {
    if (e.pointerId !== pointerId || !cur) return;
    dx = e.clientX - startX;
    dy = e.clientY - startY;

    // Decide axis once movement exceeds lock threshold
    if (axis === null && (Math.abs(dx) > SWIPE_AXIS_LOCK || Math.abs(dy) > SWIPE_AXIS_LOCK)) {
      axis = Math.abs(dx) > Math.abs(dy) ? 'h' : 'v';
      if (axis === 'h') {
        // Capture pointer so the row keeps tracking even if finger leaves bounds
        try { cur.row.setPointerCapture(pointerId); } catch (_) {}
      }
    }

    // Any meaningful movement cancels long-press
    if (Math.hypot(dx, dy) > MOVE_TOLERANCE) {
      clearTimeout(longTimer); longTimer = null;
    }

    // Vertical scroll: let the OS handle it, abort our gesture
    if (axis === 'v') return;

    // Horizontal swipe: only allow if onSwipeAction is configured, only leftwards
    if (axis === 'h' && cur.opts.onSwipeAction) {
      ensureSwipeBg();
      // Clamp to leftwards translation only; resist over-pull
      const tx = Math.min(0, dx);
      cur.content.style.transform = `translateX(${tx}px)`;
      e.preventDefault();
    }
  }

  function onUp(e) {
    if (e.pointerId !== pointerId || !cur) return;
    const { row, content, opts } = cur;
    clearTimeout(longTimer); longTimer = null;
    try { row.releasePointerCapture(pointerId); } catch (_) {}
    pointerId = null;
    cur = null;
    unlistenAway();

    if (cancelled) { resetTransform(content); return; }

    if (axis === 'h' && opts.onSwipeAction) {
      const width = row.getBoundingClientRect().width;
      // (leftwards only — the row never moves right, so a right swipe does nothing)
      if (-dx >= Math.min(width * SWIPE_TRIGGER_PCT, SWIPE_TRIGGER_MAX)) {
        // Animate fully out, then fire action
        content.style.transition = 'transform 0.18s ease-out';
        content.style.transform = `translateX(-${width}px)`;
        setTimeout(() => {
          opts.onSwipeAction();
          // Caller is expected to re-render the list; if not, snap back
          resetTransform(content);
        }, 180);
        return;
      }
      resetTransform(content, true);
      return;
    }

    // Plain tap (no swipe, no long-press fired)
    if (axis === null && opts.onTap) {
      opts.onTap(e);
    }
    resetTransform(content);
  }

  function onCancel(e) {
    if (e.pointerId !== pointerId || !cur) return;
    abort();
  }

  // The gesture's pointer was released / cancelled where ``el`` doesn't hear it:
  // end it without acting.  (This capture listener runs before ``el``'s own; a
  // release on the gesture's own row is left to ``el``.)
  function onAway(e) {
    if (e.pointerId !== pointerId || !cur) return;
    if (cur.row.isConnected && cur.row.contains(e.target)) return;   // ``el`` handles it
    abort();
  }
  function unlistenAway() {
    window.removeEventListener('pointerup', onAway, true);
    window.removeEventListener('pointercancel', onAway, true);
  }
  function abort() {
    const c = cur;
    clearTimeout(longTimer); longTimer = null;
    if (c) { try { c.row.releasePointerCapture(pointerId); } catch (_) {} }
    pointerId = null;
    cur = null;
    unlistenAway();
    if (c) resetTransform(c.content, true);
  }

  function resetTransform(content, animate = false) {
    if (!content.style.transform) return;
    if (animate) content.style.transition = 'transform 0.15s ease-out';
    content.style.transform = '';
    if (animate) setTimeout(() => { content.style.transition = ''; }, 160);
    else content.style.transition = '';
  }

  el.addEventListener('pointerdown',   onDown);
  el.addEventListener('pointermove',   onMove);
  el.addEventListener('pointerup',     onUp);
  el.addEventListener('pointercancel', onCancel);

  return function destroy() {
    el.removeEventListener('pointerdown',   onDown);
    el.removeEventListener('pointermove',   onMove);
    el.removeEventListener('pointerup',     onUp);
    el.removeEventListener('pointercancel', onCancel);
    clearTimeout(longTimer);
    unlistenAway();
  };
}

/**
 * Drag-reorder a list of rows. Initiated only on the visible drag handle
 * (`.m-row-handle`), so the rest of the row remains tap/swipe-able.
 *
 * Options:
 *   onReorder(fromIdx, toIdx) — fired once on commit
 *   getRows()                 — returns the live array of row DOM nodes
 *   indexOf(row)              — a row's index in the list (default: its
 *                               position among the rows — a virtual list,
 *                               whose rows are a window, passes its own)
 */
export function attachDragReorder(container, opts = {}) {
  let pointerId = null;
  let dragRow   = null;
  let fromIdx   = -1;
  let toIdx     = -1;
  let startY    = 0;

  function rows() {
    return opts.getRows ? opts.getRows() : Array.from(container.querySelectorAll('.m-row'));
  }

  function indexOfRow(row) {
    return opts.indexOf ? opts.indexOf(row) : rows().indexOf(row);
  }

  function onHandleDown(e) {
    const handle = e.target.closest('.m-row-handle');
    if (!handle) return;
    const row = handle.closest('.m-row');
    if (!row) return;

    pointerId = e.pointerId;
    dragRow   = row;
    fromIdx   = indexOfRow(row);
    toIdx     = fromIdx;
    startY    = e.clientY;

    row.classList.add('dragging');
    try { handle.setPointerCapture(pointerId); } catch (_) {}
    e.preventDefault();
  }

  function onMove(e) {
    if (e.pointerId !== pointerId || !dragRow) return;

    // Translate the dragged row to follow the finger
    const dy = e.clientY - startY;
    dragRow.style.transform = `translateY(${dy}px)`;

    // Find which row we're hovering over
    clearDropMarkers();
    const rs = rows();
    for (let i = 0; i < rs.length; i++) {
      const r = rs[i];
      if (r === dragRow) continue;
      const rect = r.getBoundingClientRect();
      if (e.clientY >= rect.top && e.clientY <= rect.bottom) {
        const above = e.clientY < rect.top + rect.height / 2;
        r.classList.add(above ? 'drop-above' : 'drop-below');
        const at = opts.indexOf ? opts.indexOf(r) : i;
        toIdx = above ? at : at + 1;
        // Index correction: removing the dragged row shifts the index when moving down
        if (toIdx > fromIdx) toIdx -= 1;
        return;
      }
    }
  }

  function onUp(e) {
    if (e.pointerId !== pointerId || !dragRow) return;
    try { dragRow.releasePointerCapture(pointerId); } catch (_) {}
    pointerId = null;

    dragRow.classList.remove('dragging');
    dragRow.style.transform = '';
    clearDropMarkers();

    if (toIdx !== fromIdx && toIdx >= 0 && opts.onReorder) {
      opts.onReorder(fromIdx, toIdx);
    }
    dragRow = null;
    fromIdx = toIdx = -1;
  }

  function onCancel(e) {
    if (e.pointerId !== pointerId) return;
    if (dragRow) {
      dragRow.classList.remove('dragging');
      dragRow.style.transform = '';
    }
    clearDropMarkers();
    pointerId = null;
    dragRow = null;
  }

  function clearDropMarkers() {
    container.querySelectorAll('.drop-above, .drop-below').forEach(r => {
      r.classList.remove('drop-above', 'drop-below');
    });
  }

  container.addEventListener('pointerdown',   onHandleDown);
  container.addEventListener('pointermove',   onMove);
  container.addEventListener('pointerup',     onUp);
  container.addEventListener('pointercancel', onCancel);

  return function destroy() {
    container.removeEventListener('pointerdown',   onHandleDown);
    container.removeEventListener('pointermove',   onMove);
    container.removeEventListener('pointerup',     onUp);
    container.removeEventListener('pointercancel', onCancel);
  };
}
