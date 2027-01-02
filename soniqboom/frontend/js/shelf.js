// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// A shelf: one sideways-scrolling row of cards (Home, both shells).
//
//   section.sb-row[aria-labelledby]
//     header.sb-row-head  > h2.sb-row-title + span.sb-row-hint + .sb-row-extra + button.sb-row-more
//     div.sb-shelf[role=list] > div.sb-card[role=listitem] …
//     button.sb-arrow.sb-arrow-l / .sb-arrow-r   (aria-hidden, tabindex -1)
//
// The owner's rules (PLAN §3.1), as this file keeps them:
//   * native horizontal overflow with scroll snap (proximity on the desktop,
//     mandatory on the phone — ``opts.snap``), a peeking cut-off card
//     (``peekWidth`` widens uniform cards by up to 12 % so the last visible
//     one is cut by ≥ 24 px);
//   * ‹ › arrows only under (hover:hover) and (pointer:fine) (shelf.css), shown
//     while the row is hovered and that direction can scroll (``.can``), each
//     paging ``pageStep`` — smooth unless prefers-reduced-motion;
//   * no press-and-drag scrolling: no pointer-drag handler here at all;
//   * cards stay draggable onto playlists / the queue: ``opts.dragRows(view)``
//     answers the rows at dragstart (null cancels the drag);
//   * one tab stop per shelf (roving tabindex over each card's main control);
//     ← → Home End move, ↑ ↓ go to the neighbouring shelf, Enter = the main
//     action, Space = play, the menu key / Shift+F10 = the menu.  Every key it
//     handles is stopped here, so the global ← → seek, ↑ ↓ volume and Space
//     play/pause never see it.
//   * a card's other controls (its ▶, the resume card's Queue key …): the
//     WAI-ARIA APG grid pattern's "navigating inside a cell" — F2 on a card
//     puts them in the Tab order and focuses the first; Tab / Shift+Tab move
//     among the card's controls, Enter / Space press the one focused, Esc or
//     F2 go back to the card's main control.  Leaving the card (Tab past its
//     last control, ← →, a click elsewhere) ends it: the shelf is one tab
//     stop again.  The main control says so (``aria-keyshortcuts="F2"``).
//
// No palette and no shell imports: each shell skins it (``--sb-card-w``,
// ``--sb-gap`` …) and passes its callbacks.  The pure helpers are exported for
// tests/js/shelf.test.mjs.

export const EDGE = 4;          // px of slack at either end (arrowState)
export const PEEK_MIN_CUT = 24; // the last visible card is cut by at least this
export const PEEK_MIN_SHOW = 24; // …and shows at least this much
export const PEEK_MAX_GROW = 0.12;
export const HOVER_INTENT_MS = 150;
export const TRACK_MIME = 'application/x-soniqboom-track';

// ── Pure helpers ────────────────────────────────────────────────────────────

/** How far one arrow click scrolls: about one screen, less one card so the
 *  card that was cut off is shown whole; never under 200 px. */
export function pageStep(clientWidth, cardWidth, gap) {
  const step = (Number(clientWidth) || 0) - (Number(cardWidth) || 0) - (Number(gap) || 0);
  return Math.max(200, Math.round(step));
}

/** The arrows' and the edge fades' state for a scroll position:
 *  {overflow, left, right, atStart, atEnd, scrolled, max}.  ``left`` /
 *  ``right`` = that direction can scroll (the arrow's ``.can``). */
export function arrowState(scrollLeft, scrollWidth, clientWidth) {
  const max = Math.max(0, (Number(scrollWidth) || 0) - (Number(clientWidth) || 0));
  const x = Number(scrollLeft) || 0;
  const overflow = max > EDGE;
  const left = overflow && x > EDGE;
  const right = overflow && x < max - EDGE;
  return { overflow, left, right, atStart: overflow && !left, atEnd: overflow && !right,
           scrolled: left && right, max };
}

// How the last card at scroll 0 ends for cards ``w`` wide: the visible part of
// the first card not fully shown (``show``) and how much of it is cut (``cut``).
function _ending(avail, w, gap, count) {
  const unit = w + gap;
  if (avail <= 0) return { show: 0, cut: w, overflow: true };
  const k = Math.floor(avail / unit);
  if (Number.isFinite(count) && k >= count) return { show: 0, cut: 0, overflow: false };
  const r = avail - k * unit;
  if (r > w) return { show: 0, cut: 0, overflow: true };    // ends in a gap: on a card edge
  return { show: r, cut: w - r, overflow: true };
}

/** The card width that makes a shelf end on a peeking card: ``cardW`` when the
 *  natural layout already ends with a card cut by ≥ ``minCut`` that shows ≥
 *  ``minShow``; else the smallest width up to ``cardW × (1 + maxGrow)`` that
 *  does; else the width in that range that comes closest.  The width returned
 *  is never under ``cardW`` and never over ``maxGrow`` wider.
 *  @param containerW  the shelf's client width (padding included)
 *  @param pad         its left padding (the first card's x at scroll 0)
 *  @param opts.lead   px taken before the uniform cards (wider lead cards + gaps)
 *  @param opts.count  the number of uniform cards (all fit → ``cardW``) */
export function peekWidth(containerW, cardW, gap, pad, opts = {}) {
  const cw = Number(cardW) || 0;
  const g = Number(gap) || 0;
  const W = Number(containerW) || 0;
  if (!(cw > 0) || !(W > 0)) return cw;
  const minCut = opts.minCut ?? PEEK_MIN_CUT;
  const minShow = opts.minShow ?? PEEK_MIN_SHOW;
  const maxW = Math.floor(cw * (1 + (opts.maxGrow ?? PEEK_MAX_GROW)));
  const count = Number.isFinite(opts.count) ? opts.count : Infinity;
  const avail = W - (Number(pad) || 0) - (Number(opts.lead) || 0);
  let best = cw, bestScore = -Infinity;
  for (let w = cw; w <= maxW; w += 1) {
    const e = _ending(avail, w, g, count);
    if (!e.overflow) return cw;                       // everything fits: no peek to make
    const score = Math.min(e.show - minShow, e.cut - minCut);
    if (score >= 0) return w;
    if (score > bestScore) { bestScore = score; best = w; }
  }
  return best;
}

/** Roving focus: the card index a key moves to (null = the key isn't a move).
 *  ← → one card (clamped), Home / End first / last. */
export function rovingNext(key, index, count) {
  const n = Math.max(0, Number(count) || 0);
  if (!n) return null;
  const i = Math.min(Math.max(0, Number(index) || 0), n - 1);
  switch (key) {
    case 'ArrowLeft': return Math.max(0, i - 1);
    case 'ArrowRight': return Math.min(n - 1, i + 1);
    case 'Home': return 0;
    case 'End': return n - 1;
    default: return null;
  }
}

/** The index in ``lefts`` (card x positions) nearest to ``x`` (↑ / ↓ keep the
 *  column). */
export function nearestIndex(lefts, x) {
  let best = -1, d = Infinity;
  (lefts || []).forEach((l, i) => { const e = Math.abs(l - x); if (e < d) { d = e; best = i; } });
  return best;
}

// ── The component ───────────────────────────────────────────────────────────

const _shelves = new WeakMap();   // .sb-shelf element → controller (↑ / ↓ find their neighbours)
let _uid = 0;

// A live Style (Modern ↔ Retro, ui_style.js 'sb:ui-style') or theme switch
// can change a card's height without changing the shelf's width, which is
// all the ResizeObserver hears: every live shelf lays out again (peek width,
// the arrows' height — ``--sb-arrow-top`` —, the fades) in the next frame.
// The page's ``data-ui-style`` / ``data-theme`` attributes are watched too
// (the phone sets its scheme there; a style set before this module loads).
const _live = new Set();
let _restyleRaf = 0, _restyleWatched = false;
function _relayoutAll() {
  if (_restyleRaf || typeof requestAnimationFrame !== 'function') return;
  _restyleRaf = requestAnimationFrame(() => {
    _restyleRaf = 0;
    for (const c of _live) { try { c.layout(); } catch (_) { /* one shelf never stops the rest */ } }
  });
}
function _watchRestyle() {
  if (_restyleWatched || typeof document === 'undefined') return;
  _restyleWatched = true;
  document.addEventListener('sb:ui-style', _relayoutAll);
  if (typeof MutationObserver === 'function') {
    new MutationObserver(_relayoutAll).observe(document.documentElement,
      { attributes: true, attributeFilter: ['data-ui-style', 'data-theme'] });
  }
}

const _reduced = () => {
  try { return !!globalThis.matchMedia?.('(prefers-reduced-motion: reduce)').matches; } catch (_) { return false; }
};
const _px = (v) => { const n = parseFloat(v); return Number.isFinite(n) ? n : 0; };

/** The default cover URL of a card view (``view.coverId``): the small art tier,
 *  204 instead of a placeholder (``fallback=none``), the library-wide art epoch. */
export function defaultCoverUrl(view, bust) {
  if (!view || view.coverId == null || view.coverId === '') return null;
  const t = bust || globalThis.window?.__sbArtEpoch || 0;
  return `/api/art/${encodeURIComponent(view.coverId)}/sm.jpg?fallback=none${t ? `&_t=${t}` : ''}`;
}

function _el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

/** The plain card: cover (with badge and ▶), then title and sub line in the
 *  main control.  Shells pass ``renderCard`` for their own kinds and can call
 *  this for the rest. */
export function defaultCard(view, card) {
  const art = _el('div', 'sb-card-art');
  art.dataset.sbCover = '';
  if (view.badge) art.appendChild(_el('span', `sb-card-badge${view.live ? ' is-live' : ''}`, view.badge));
  const play = _el('button', 'sb-card-play', '\u25b6');
  play.type = 'button';
  play.dataset.sbPlay = '';
  play.setAttribute('aria-label', `Play ${view.title || ''}`.trim());
  art.appendChild(play);
  const main = _el('button', 'sb-card-main');
  main.type = 'button';
  main.dataset.sbMain = '';
  if (view.label) main.setAttribute('aria-label', view.label);
  if (view.kicker) main.appendChild(_el('span', 'sb-card-kicker', view.kicker));
  main.appendChild(_el('span', 'sb-card-title', view.title || ''));
  if (view.sub) main.appendChild(_el('span', 'sb-card-sub', view.sub));
  if (view.note) main.appendChild(_el('span', 'sb-card-note', view.note));
  card.append(art, main);
}

/** Build a shelf.  Returns its controller; ``controller.el`` is the section.
 *  opts:
 *    id, title, hint, more ({label}) — the header; ``headerExtra(headEl)`` adds
 *                    shell controls (a "Hide" key …)
 *    items           card views (home_model.itemView: {key, k, title, …})
 *    seeAll          {label} → a last "See all" card (→ onMore)
 *    snap            'proximity' (default) | 'mandatory'
 *    renderCard(view, cardEl, i) → fill the card (default: defaultCard); the
 *                    card's main control carries ``data-sb-main``, its ▶
 *                    ``data-sb-play``, its cover box ``data-sb-cover``
 *    fixed(view)     true for a card that keeps its own width (left out of the
 *                    peek sizing; it must lead the shelf)
 *    onActivate(view, i, ev)  the main control (click, Enter)
 *    onPlay(view, i, ev)      ▶ (click, Space, Enter on ▶)
 *                    ``i`` is the position on the shelf; home_model's playPlan
 *                    takes the view itself (its ``index`` is the reply's)
 *    onMenu(view, i, {x, y, ev})  right click, the menu key, Shift+F10
 *    onMore(ev)      the header link and the See-all card
 *    dragRows(view)  → track rows | null — makes cards draggable; null cancels
 *    canDrag(view)   which cards are draggable (default: ``view.draggable``,
 *                    which home_model sets on track, album and folder cards)
 *    onDragRefused(view)  a drag was cancelled (dragRows answered null)
 *    onHoverIntent(view)  once per card, after 150 ms of a mouse resting on it
 *    coverUrl(view, bust) → url | null (default: defaultCoverUrl)
 */
export function createShelf(opts = {}) {
  const uid = `sb-row-${opts.id || 'x'}-${++_uid}`;
  const section = _el('section', 'sb-row');
  section.dataset.row = opts.id || '';
  const head = _el('header', 'sb-row-head');
  const h2 = _el('h2', 'sb-row-title', opts.title || '');
  h2.id = `${uid}-h`;
  section.setAttribute('aria-labelledby', h2.id);
  head.appendChild(h2);
  const hint = _el('span', 'sb-row-hint');
  head.appendChild(hint);
  const extra = _el('span', 'sb-row-extra');
  head.appendChild(extra);
  const moreBtn = _el('button', 'sb-row-more');
  moreBtn.type = 'button';
  head.appendChild(moreBtn);
  const shelf = _el('div', 'sb-shelf');
  shelf.setAttribute('role', 'list');
  shelf.setAttribute('aria-labelledby', h2.id);
  shelf.dataset.snap = opts.snap === 'mandatory' ? 'mandatory' : 'proximity';
  // (Gecko gives an overflowing scroller a tab stop of its own, even with a
  // focusable card inside: the shelf keeps one stop, its roving card)
  shelf.tabIndex = -1;
  const mkArrow = (dir, glyph) => {
    const b = _el('button', `sb-arrow sb-arrow-${dir}`, glyph);
    b.type = 'button';
    b.tabIndex = -1;
    b.setAttribute('aria-hidden', 'true');
    b.dataset.dir = dir;
    return b;
  };
  const arrowL = mkArrow('l', '\u2039');
  const arrowR = mkArrow('r', '\u203a');
  section.append(head, shelf, arrowL, arrowR);
  if (typeof opts.headerExtra === 'function') { try { opts.headerExtra(extra, head); } catch (_) {} }

  let views = [];
  let cards = [];          // the card elements in order (See-all included)
  let focusIdx = 0;
  let rafId = 0;
  let destroyed = false;
  let lastSig = '';
  // Covers: the row near the viewport (vertically) arms a sideways observer
  // rooted at the shelf, so cards just past its edge ask ahead of a scroll.
  const hasIO = typeof IntersectionObserver === 'function';
  const coverIO = hasIO ? new IntersectionObserver(_onCoverSeen, { root: shelf, rootMargin: '0px 400px' }) : null;
  let rowNear = false;
  const nearIO = hasIO ? new IntersectionObserver((es) => {
    if (!es.some(e => e.isIntersecting) || rowNear) return;
    rowNear = true;
    nearIO.disconnect();
    cards.forEach(c => { if (c.querySelector('[data-sb-cover]')) coverIO.observe(c); });
  }, { rootMargin: '300px 0px' }) : null;
  nearIO?.observe(section);

  // ── header ──
  let curMore = null;
  function setHeader(o) {
    h2.textContent = o.title || '';
    hint.textContent = o.hint || '';
    hint.hidden = !o.hint;
    curMore = o.more && o.more.label ? o.more : null;
    moreBtn.textContent = curMore ? `${curMore.label} \u203a` : '';
    if (curMore) moreBtn.setAttribute('aria-label', curMore.label); else moreBtn.removeAttribute('aria-label');
    moreBtn.hidden = !curMore;
  }

  // ── cards ──
  const mainOf = (card) => card.querySelector('[data-sb-main]') || card;
  function sigOf(v) { try { return JSON.stringify(v.item ?? v); } catch (_) { return String(v.key); } }

  function renderOne(v, i) {
    const card = _el('div', `sb-card sb-k-${v.k || 'card'}`);
    card.setAttribute('role', 'listitem');
    card.dataset.key = v.key ?? String(i);
    if (v.trackId != null) card.dataset.trackId = String(v.trackId);
    if (typeof opts.fixed === 'function' && opts.fixed(v)) card.classList.add('sb-fixed');
    (typeof opts.renderCard === 'function' ? opts.renderCard : defaultCard)(v, card, i);
    card._sbSig = sigOf(v);
    card._sbView = v;
    _wireCard(card);
    return card;
  }

  function renderSeeAll() {
    const card = _el('div', 'sb-card sb-see-all sb-fixed');
    card.setAttribute('role', 'listitem');
    card.dataset.key = '\u0000see-all';
    const label = opts.seeAll.label || 'See all';
    const main = _el('button', 'sb-card-main', `${label} \u203a`);
    main.type = 'button';
    main.dataset.sbMain = '';
    main.setAttribute('aria-label', label);
    card.appendChild(main);
    card._sbSig = 'see-all';
    return card;
  }

  function _wireCard(card) {
    if (typeof opts.dragRows === 'function') {
      const v = card._sbView;
      let can = false;
      try { can = typeof opts.canDrag === 'function' ? !!opts.canDrag(v) : !!(v && v.draggable); } catch (_) { can = false; }
      card.draggable = can;
    }
    if (typeof opts.onHoverIntent === 'function') {
      let t = 0;
      card.addEventListener('pointerenter', (e) => {
        if (e.pointerType === 'touch' || card._sbIntent) return;
        clearTimeout(t);
        t = setTimeout(() => {
          if (destroyed || card._sbIntent || !card.isConnected) return;
          card._sbIntent = true;
          const v = viewOf(card);
          if (v) { try { opts.onHoverIntent(v); } catch (_) {} }
        }, HOVER_INTENT_MS);
      });
      card.addEventListener('pointerleave', () => clearTimeout(t));
    }
    if (coverIO && rowNear && card.querySelector('[data-sb-cover]')) coverIO.observe(card);
  }

  function viewOf(card) {
    const i = cards.indexOf(card);
    return i >= 0 && i < views.length ? views[i] : null;
  }

  function update(items, o = {}) {
    if (destroyed) return;
    if (o.title !== undefined || o.hint !== undefined || o.more !== undefined) {
      setHeader({ title: o.title ?? h2.textContent, hint: o.hint ?? hint.textContent,
                  more: o.more !== undefined ? o.more : curMore });
    }
    if (o.seeAll !== undefined) opts.seeAll = o.seeAll;
    const next = Array.isArray(items) ? items.filter(Boolean) : [];
    const sig = next.map(sigOf).join('\u0001') + (opts.seeAll ? '\u0002' : '');
    if (sig === lastSig && cards.length) return;
    lastSig = sig;
    const focusKey = cards[focusIdx]?.dataset.key;
    const ae = typeof document !== 'undefined' ? document.activeElement : null;
    const hadFocus = !!ae && ae !== shelf && shelf.contains(ae);
    const old = new Map(cards.map(c => [c.dataset.key, c]));
    const keep = new Set();
    const built = next.map((v, i) => {
      const prev = old.get(v.key ?? String(i));
      if (prev && prev._sbSig === sigOf(v) && !keep.has(prev)) { keep.add(prev); return prev; }
      return renderOne(v, i);
    });
    if (opts.seeAll) {
      const prev = old.get('\u0000see-all');
      built.push(prev && !keep.has(prev) ? (keep.add(prev), prev) : renderSeeAll());
    }
    // (a card kept as it was keeps its view object: rebind the new one)
    built.forEach((c, i) => { if (i < next.length) c._sbView = next[i]; });
    for (const c of cards) if (!keep.has(c)) { coverIO?.unobserve(c); c.remove(); }
    built.forEach((c, i) => { if (shelf.children[i] !== c) shelf.insertBefore(c, shelf.children[i] || null); });
    views = next;
    cards = built;
    const fi = cards.findIndex(c => c.dataset.key === focusKey);
    setRoving(fi >= 0 ? fi : Math.min(focusIdx, Math.max(0, cards.length - 1)));
    section.hidden = !cards.length;
    if (!coverIO) cards.forEach(c => loadCover(c));   // (no IntersectionObserver: ask at once)
    layout();
    // the focused card was rebuilt or moved (a re-read while a keyboard user is
    // on it): focus its successor instead of dropping to <body>
    if (hadFocus && cards.length && !shelf.contains(document.activeElement)) {
      mainOf(cards[focusIdx]).focus({ preventScroll: true });
    }
  }

  // (``inside``: the card element whose other controls are in the Tab order —
  // F2 —, or null; an element, so a re-read that moves or rebuilds cards
  // keeps it only while that very card is kept and roving)
  let inside = null;
  function setRoving(i) {
    focusIdx = i;
    if (inside !== cards[i]) inside = null;
    cards.forEach((c, j) => {
      const m = mainOf(c);
      m.tabIndex = j === i ? 0 : -1;
      const others = othersOf(c);
      for (const b of others) b.tabIndex = c === inside ? 0 : -1;
      if (others.length) m.setAttribute('aria-keyshortcuts', 'F2'); else m.removeAttribute('aria-keyshortcuts');
    });
  }
  // A card's controls other than its main one (shown and enabled ones).
  function othersOf(card) {
    const m = mainOf(card);
    return [...card.querySelectorAll('button, a[href], [tabindex]')]
      .filter(b => b !== m && b !== card && !b.disabled && !b.hidden && b.getAttribute('aria-hidden') !== 'true');
  }
  /** F2: card ``i``'s other controls join the Tab order; the first takes focus. */
  function enterCard(i) {
    const c = cards[i];
    const others = c ? othersOf(c) : [];
    if (!others.length) return false;
    inside = c;
    setRoving(i);
    others[0].focus({ preventScroll: true });
    return true;
  }
  /** Esc / F2 inside a card: back to its main control, one tab stop again. */
  function leaveCard(focusMain) {
    if (!inside) return;
    inside = null;
    setRoving(focusIdx);
    if (focusMain && cards[focusIdx]) mainOf(cards[focusIdx]).focus({ preventScroll: true });
  }

  // ── covers ──
  function loadCover(card, bust) {
    const v = viewOf(card);
    const box = card.querySelector('[data-sb-cover]');
    if (!v || !box) return;
    const url = (typeof opts.coverUrl === 'function' ? opts.coverUrl : defaultCoverUrl)(v, bust);
    if (!url || card._sbCoverUrl === url) return;
    card._sbCoverUrl = url;
    // a detached Image: never loading="lazy" on a JS-set src (WebKit / Gecko
    // differ on it), and a 204 (no art) keeps the format placeholder
    const img = new Image();
    img.decoding = 'async';
    img.onload = () => {
      if (card._sbCoverUrl !== url || !img.naturalWidth) return;
      box.style.backgroundImage = `url("${url.replace(/"/g, '%22')}")`;
      card.classList.add('has-cover');
    };
    img.src = url;
  }
  function _onCoverSeen(entries) {
    for (const e of entries) {
      if (!e.isIntersecting) continue;
      coverIO.unobserve(e.target);
      e.target._sbCoverSeen = true;
      loadCover(e.target);
    }
  }
  /** Ask the covers again (``art_ready`` for ``ids``, or every card: null). */
  function refreshCovers(ids) {
    const want = ids == null ? null : new Set([].concat(ids).map(String));
    const bust = Date.now();
    cards.forEach((c) => {
      const v = viewOf(c);
      if (!v || v.coverId == null) return;
      if (want && !want.has(String(v.coverId))) return;
      c._sbCoverUrl = null;
      if (c._sbCoverSeen || !coverIO) loadCover(c, bust);
    });
  }

  // ── layout: peek, arrows, fades ──
  function layout() {
    if (destroyed || !shelf.isConnected || !shelf.clientWidth) return;   // (hidden: nothing to measure)
    const cs = getComputedStyle(shelf);
    const base = _px(cs.getPropertyValue('--sb-card-w'));
    const gap = _px(cs.columnGap) || _px(cs.getPropertyValue('--sb-gap'));
    const pad = _px(cs.paddingLeft);
    if (base > 0) {
      let lead = 0, count = 0;
      for (const c of cards) {
        if (c.classList.contains('sb-see-all')) continue;
        if (c.classList.contains('sb-fixed')) { if (!count) lead += c.offsetWidth + gap; continue; }
        count++;
      }
      const w = peekWidth(shelf.clientWidth, base, gap, pad, { lead, count });
      shelf.style.setProperty('--sb-cw', `${w}px`);
    }
    // Every card in view: the right padding alone would make the shelf
    // scroll a few px (an arrow and a fade for nothing) — drop it.
    const last = cards[cards.length - 1];
    shelf.classList.toggle('fits', !!last && last.offsetLeft + last.offsetWidth <= shelf.clientWidth);
    placeArrows();
    applyState();
  }
  function placeArrows() {
    const h = arrowR.offsetHeight;
    if (!h) return;                     // display:none (touch, no fine pointer)
    const sr = section.getBoundingClientRect();
    const box = shelf.querySelector('.sb-card:not(.sb-fixed) [data-sb-cover]') || shelf.querySelector('[data-sb-cover]');
    let mid;
    if (box) { const r = box.getBoundingClientRect(); mid = r.top + r.height / 2 - sr.top; }
    else { const r = shelf.getBoundingClientRect(); mid = r.top + r.height / 2 - sr.top; }
    section.style.setProperty('--sb-arrow-top', `${Math.round(mid - h / 2)}px`);
  }
  function applyState() {
    rafId = 0;
    const s = arrowState(shelf.scrollLeft, shelf.scrollWidth, shelf.clientWidth);
    arrowL.classList.toggle('can', s.left);
    arrowR.classList.toggle('can', s.right);
    shelf.classList.toggle('at-start', s.atStart);
    shelf.classList.toggle('scrolled', s.scrolled);
    shelf.classList.toggle('at-end', s.atEnd);
    shelf.classList.toggle('overflows', s.overflow);
  }
  const onScroll = () => { if (!rafId) rafId = requestAnimationFrame(applyState); };
  shelf.addEventListener('scroll', onScroll, { passive: true });
  // Width changes only, laid out in the next frame: the peek width changes the
  // cards' height (square covers), which must not re-fire the observer inside
  // its own callback (WebKit reports "ResizeObserver loop …"); the border box,
  // as ``.fits`` changes the padding.
  let roW = -1, roRaf = 0;
  const ro = typeof ResizeObserver === 'function' ? new ResizeObserver((entries) => {
    const e = entries[entries.length - 1];
    const w = e.borderBoxSize?.[0]?.inlineSize ?? e.contentRect.width;
    if (w === roW) return;
    roW = w;
    if (!roRaf) roRaf = requestAnimationFrame(() => { roRaf = 0; layout(); });
  }) : null;
  ro?.observe(shelf, { box: 'border-box' });

  function cardStep() {
    const c = cards.find(x => !x.classList.contains('sb-fixed')) || cards[0];
    const gap = _px(getComputedStyle(shelf).columnGap);
    return { w: c ? c.offsetWidth : 0, gap };
  }
  /** Page one screen left (-1) or right (+1). */
  function page(dir) {
    const { w, gap } = cardStep();
    shelf.scrollBy({ left: dir * pageStep(shelf.clientWidth, w, gap), behavior: _reduced() ? 'auto' : 'smooth' });
  }
  const onArrow = (e) => { e.preventDefault(); e.stopPropagation(); page(e.currentTarget.dataset.dir === 'l' ? -1 : 1); };
  arrowL.addEventListener('click', onArrow);
  arrowR.addEventListener('click', onArrow);
  // (the arrows never take focus: a mouse click on one leaves focus where it was)
  const noFocus = (e) => e.preventDefault();
  arrowL.addEventListener('mousedown', noFocus);
  arrowR.addEventListener('mousedown', noFocus);

  /** Scroll card ``i`` fully into view (the fades and the padding count). */
  function reveal(i, smooth = true) {
    const c = cards[i];
    if (!c) return;
    const pad = _px(getComputedStyle(shelf).paddingLeft);
    const left = c.offsetLeft;            // (.sb-shelf is the cards' offsetParent: unscrolled x)
    const right = left + c.offsetWidth;
    const x = shelf.scrollLeft, W = shelf.clientWidth;
    let to = null;
    if (left - pad < x) to = left - pad;
    else if (right + pad > x + W) to = right + pad - W;
    if (to != null) shelf.scrollTo({ left: Math.max(0, to), behavior: smooth && !_reduced() ? 'smooth' : 'auto' });
  }
  function focusCard(i, smooth = true) {
    if (!cards.length) return;
    const j = Math.min(Math.max(0, i), cards.length - 1);
    setRoving(j);
    mainOf(cards[j]).focus({ preventScroll: true });
    reveal(j, smooth);
    // (↑ / ↓ can land on a row below the fold: the page scrolls to it; the
    // section is outside the shelf, so its scrollLeft is not touched)
    try { section.scrollIntoView({ block: 'nearest', inline: 'nearest', behavior: smooth && !_reduced() ? 'smooth' : 'auto' }); } catch (_) {}
  }

  // ── events (delegated) ──
  const cardFrom = (t) => { const c = t && t.closest ? t.closest('.sb-card') : null; return c && c.parentElement === shelf ? c : null; };
  function activate(card, ev, playKey) {
    const i = cards.indexOf(card);
    if (i < 0) return;
    if (card.classList.contains('sb-see-all')) { opts.onMore?.(ev); return; }
    const v = views[i];
    if (!v) return;
    if (playKey) opts.onPlay?.(v, i, ev); else opts.onActivate?.(v, i, ev);
  }
  shelf.addEventListener('click', (e) => {
    const card = cardFrom(e.target);
    if (!card) return;
    const i = cards.indexOf(card);
    if (i >= 0) setRoving(i);
    activate(card, e, !!e.target.closest('[data-sb-play]'));
  });
  let ctxKeyAt = 0;
  shelf.addEventListener('contextmenu', (e) => {
    const card = cardFrom(e.target);
    if (!card || card.classList.contains('sb-see-all') || typeof opts.onMenu !== 'function') return;
    e.preventDefault();
    if (Date.now() - ctxKeyAt < 500) return;   // the key's own event: the menu is already open
    const i = cards.indexOf(card);
    opts.onMenu(views[i], i, { x: e.clientX, y: e.clientY, ev: e });
  });
  // A press on a gap must not focus the shelf (the global keys would then
  // fire from it); if something focuses it anyway, hand focus to the card.
  // (A press on a card's cover focuses the shelf: moving focus then would
  // cancel the drag that press may start — its keys are taken below instead.)
  let pressAt = 0;
  shelf.addEventListener('mousedown', (e) => { pressAt = Date.now(); if (e.target === shelf) e.preventDefault(); });
  shelf.addEventListener('focus', () => {
    if (cards.length && Date.now() - pressAt > 400) mainOf(cards[focusIdx]).focus({ preventScroll: true });
  });
  shelf.addEventListener('focusin', (e) => {
    const card = cardFrom(e.target);
    if (card) { const i = cards.indexOf(card); if (i >= 0 && i !== focusIdx) setRoving(i); }
  });
  // (focus leaves the card whose controls were opened with F2: one tab stop again)
  // (the window losing focus is no leaving: focus comes back where it was)
  shelf.addEventListener('focusout', (e) => {
    if (!inside) return;
    if (!e.relatedTarget && typeof document.hasFocus === 'function' && !document.hasFocus()) return;
    if (!e.relatedTarget || !inside.contains(e.relatedTarget)) leaveCard(false);
  });
  shelf.addEventListener('keydown', (e) => {
    // (the shelf itself focused — a press on a cover — acts for its roving card)
    const card = cardFrom(e.target) || (e.target === shelf ? cards[focusIdx] : null);
    if (!card || e.altKey || e.ctrlKey || e.metaKey) return;
    const i = cards.indexOf(card);
    const k = e.key;
    let handled = true;
    // (a control of the card other than its main one: Enter / Space press it)
    const other = e.target !== shelf && e.target !== mainOf(card) && e.target !== card
      && e.target.closest && e.target.closest('button, a[href]');
    const nx = e.shiftKey ? null : rovingNext(k, i, cards.length);
    if (k === 'F2' && !e.shiftKey) { if (inside === card) leaveCard(true); else if (!enterCard(i)) handled = false; }
    else if (k === 'Escape' && inside === card) leaveCard(true);
    else if (other && (k === 'Enter' || k === ' ' || k === 'Spacebar') && !e.shiftKey) { if (!e.repeat) other.click(); }
    else if (nx != null) focusCard(nx);
    else if ((k === 'ArrowUp' || k === 'ArrowDown') && !e.shiftKey) moveRow(k === 'ArrowUp' ? -1 : 1, card);
    else if (k === 'Enter' && !e.shiftKey) { if (!e.repeat) activate(card, e, !!e.target.closest('[data-sb-play]')); }
    else if ((k === ' ' || k === 'Spacebar') && !e.shiftKey) { if (!e.repeat) activate(card, e, true); }
    else if (k === 'ContextMenu' || (k === 'F10' && e.shiftKey)) {
      ctxKeyAt = Date.now();      // (Windows / Linux follow the key with a contextmenu event)
      if (typeof opts.onMenu === 'function' && !card.classList.contains('sb-see-all')) {
        const r = card.getBoundingClientRect();
        opts.onMenu(views[i], i, { x: Math.round(r.left + 12), y: Math.round(r.top + 12), ev: e });
      }
    } else handled = false;
    if (handled) { e.preventDefault(); e.stopPropagation(); }
  });
  // Space activates a button on keyup in some engines: keep that one too.
  shelf.addEventListener('keyup', (e) => {
    if ((e.key === ' ' || e.key === 'Spacebar') && (cardFrom(e.target) || e.target === shelf)) { e.preventDefault(); e.stopPropagation(); }
  });
  function moveRow(dir, card) {
    const scope = section.closest('[data-sb-shelves]') || section.parentElement;
    if (!scope) return;
    const list = [...scope.querySelectorAll('.sb-shelf')].filter(s => _shelves.has(s) && s.getClientRects().length);
    const at = list.indexOf(shelf);
    const target = at >= 0 ? list[at + dir] : null;
    if (!target) return;                    // first / last shelf: the key stays here
    const x = card.getBoundingClientRect().left;
    _shelves.get(target).focusNear(x);
  }
  function focusNear(x) {
    const lefts = cards.map(c => c.getBoundingClientRect().left);
    const j = nearestIndex(lefts, x);
    focusCard(j >= 0 ? j : 0);
  }

  // ── drag source ──
  shelf.addEventListener('dragstart', (e) => {
    const card = cardFrom(e.target);
    if (!card || typeof opts.dragRows !== 'function') return;
    const v = viewOf(card);
    let rows = null;
    try { rows = v ? opts.dragRows(v) : null; } catch (_) { rows = null; }
    if (!Array.isArray(rows) || !rows.length) {
      e.preventDefault();
      if (v) opts.onDragRefused?.(v);
      return;
    }
    e.dataTransfer.effectAllowed = 'copy';
    e.dataTransfer.setData(TRACK_MIME, JSON.stringify(rows));
    card.classList.add('dragging');
  });
  shelf.addEventListener('dragend', (e) => { cardFrom(e.target)?.classList.remove('dragging'); });

  /** Mark the card(s) of the track playing now (``null``: none). */
  function setPlaying(trackId) {
    const id = trackId == null ? null : String(trackId);
    cards.forEach(c => c.classList.toggle('is-playing', id != null && c.dataset.trackId === id));
  }

  function destroy() {
    destroyed = true;
    ro?.disconnect();
    coverIO?.disconnect();
    nearIO?.disconnect();
    if (rafId) cancelAnimationFrame(rafId);
    if (roRaf) cancelAnimationFrame(roRaf);
    shelf.removeEventListener('scroll', onScroll);
    _shelves.delete(shelf);
    _live.delete(ctl);
    section.remove();
  }

  const ctl = {
    el: section, shelf, arrows: { left: arrowL, right: arrowR },
    update, layout, page, focusCard, focusNear, reveal, refreshCovers, setPlaying, destroy,
    get views() { return views.slice(); },
    get cards() { return cards.slice(); },
    /** {scrollLeft, focusKey} — what Back restores. */
    state() { return { scrollLeft: shelf.scrollLeft, focusKey: cards[focusIdx]?.dataset.key ?? null }; },
    restore(st) {
      if (!st) return;
      if (st.focusKey != null) { const i = cards.findIndex(c => c.dataset.key === st.focusKey); if (i >= 0) setRoving(i); }
      if (Number.isFinite(st.scrollLeft)) shelf.scrollTo({ left: st.scrollLeft, behavior: 'auto' });
      applyState();
    },
    /** Focus the card with ``key`` (Back returns focus to the card that opened a view). */
    focusKey(key) { const i = cards.findIndex(c => c.dataset.key === key); if (i >= 0) focusCard(i, false); return i >= 0; },
  };
  _shelves.set(shelf, ctl);
  _live.add(ctl);
  _watchRestyle();
  setHeader({ title: opts.title, hint: opts.hint, more: opts.more });
  moreBtn.addEventListener('click', (e) => opts.onMore?.(e));
  update(opts.items || []);
  return ctl;
}
