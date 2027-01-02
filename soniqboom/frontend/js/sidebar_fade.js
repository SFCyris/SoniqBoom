// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * sidebar_fade.js — the sidebar's sections that scroll inside (Library,
 * Smart, the folder tree, the playlists) say when they hold more than shows:
 * ``data-fade-end`` while there is more below, ``data-fade-start`` while
 * there is more above.  css/app.css fades that edge (Modern; Retro keeps its
 * plain edge).  Kept in step on scroll, on a size change (a fold, a splitter,
 * the window) and when rows come or go.
 */

export const FADE_SCROLLERS = ['#section-library', '#section-smart', '#folder-tree-wrap', '#sidebar-playlist-list'];

/** Set ``el``'s fade marks from its scroll position.  Returns [start, end]. */
export function syncFade(el) {
  const below = el.scrollHeight - el.clientHeight - el.scrollTop;
  const start = el.scrollTop > 1;
  const end = below > 1;
  if (el.hasAttribute('data-fade-start') !== start) el.toggleAttribute('data-fade-start', start);
  if (el.hasAttribute('data-fade-end') !== end) el.toggleAttribute('data-fade-end', end);
  return [start, end];
}

/** Watch the sidebar's scrolling sections.  Returns a function that stops. */
export function initSidebarFades(doc = document) {
  const win = doc.defaultView;
  const els = FADE_SCROLLERS.map((s) => doc.querySelector(s)).filter(Boolean);
  if (!els.length) return () => {};
  const pending = new Set();
  let raf = 0;
  const later = (el) => {
    pending.add(el);
    if (!raf) raf = win.requestAnimationFrame(() => { raf = 0; for (const e of pending) syncFade(e); pending.clear(); });
  };
  const offs = [];
  const ro = typeof win.ResizeObserver === 'function'
    ? new win.ResizeObserver((entries) => { for (const en of entries) later(en.target.closest(FADE_SCROLLERS.join(',')) || en.target); })
    : null;
  const mo = typeof win.MutationObserver === 'function'
    ? new win.MutationObserver((recs) => {
      for (const r of recs) {
        const el = els.find((e) => e.contains(r.target));
        if (!el) continue;
        later(el);
        // (the section's own children: an added one's later growth counts too;
        // a removed one is let go — a list rebuilt replaces them all)
        if (ro && r.target === el) {
          for (const n of r.removedNodes) if (n.nodeType === 1) ro.unobserve(n);
          for (const n of r.addedNodes) if (n.nodeType === 1) ro.observe(n);
        }
      }
    })
    : null;
  for (const el of els) {
    const onScroll = () => later(el);
    el.addEventListener('scroll', onScroll, { passive: true });
    offs.push(() => el.removeEventListener('scroll', onScroll));
    if (ro) { ro.observe(el); for (const c of el.children) ro.observe(c); }
    if (mo) mo.observe(el, { childList: true, subtree: true, attributes: true, attributeFilter: ['hidden'] });
    syncFade(el);
  }
  return () => {
    for (const off of offs) off();
    if (ro) ro.disconnect();
    if (mo) mo.disconnect();
    if (raf) win.cancelAnimationFrame(raf);
  };
}
