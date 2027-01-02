// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * viz/free_room.js — where a pane's shown content ends, so an ambient
 * visualization can keep to the empty part below it (visualizer.js: the
 * Modern oscilloscope behind the track list).
 */

/** Where the shown content of ``host`` ends, in CSS px below ``canvasEl``'s
 *  top: the lowest bottom of its children (a child that doesn't scroll: of its
 *  own children — a short table inside a pane-high wrapper).  Overlays
 *  (``skip``) and hidden children don't count. */
export function contentBottom(host, canvasEl, skip = []) {
  const top = canvasEl.getBoundingClientRect().top;
  let bottom = top;
  for (const c of host.children) {
    if (c === canvasEl || c.hidden || skip.includes(c.id)) continue;
    const r = c.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) continue;
    let b = r.bottom;
    if (c.children.length && c.scrollHeight <= c.clientHeight + 1) {
      b = r.top;
      for (const k of c.children) {
        const kr = k.getBoundingClientRect();
        if (kr.width >= 1 && kr.height >= 1) b = Math.max(b, kr.bottom);
      }
    }
    bottom = Math.max(bottom, b);
  }
  return bottom - top;
}
