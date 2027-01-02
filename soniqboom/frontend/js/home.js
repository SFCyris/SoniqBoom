// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Home on the desktop page: the renderer of #home-view (PLAN §3.2).
//
//   mount(el, deps) → { show({restore, focusKey, current}), hide(), refresh(o),
//                       markStale(), state() }
//
// library.js showHome() is the view entry (nav token, the list's surfaces
// hidden, the lazy import of this file); this file draws what
// home_model.buildPage() makes of a GET /api/home reply, one shelf
// (shelf.js) per row, and runs what a card asks for through ``deps`` — the
// player, the library's views (each with a Back to Home as it was), Track
// Info, Stations, Settings.  No word of Home is written here: home_model.js
// holds them all.  The look is css/home-styles.css (Modern) and
// css/home-retro.css (Retro hi-fi, same DOM — every element carries a
// ``home-*`` class and the state classes/attributes a skin needs:
// ``data-row``, ``data-k``, ``data-vis``, ``data-tile``, ``data-mix``,
// ``.is-live``, ``.is-playing``, ``[aria-checked]``).
//
// Rules kept here:
//   * one GET /api/home per page load at boot (the first request's URL is
//     exactly homeUrl(today): the boot prefetch's, index.html);
//   * the resume card is decided before Continue is painted (Player's first
//     queue check, ≤ 400 ms) and kept up to date by the player's events;
//   * a re-read is in place: rows update card by card (shelf.update), the
//     vertical scroll and each shelf's offset stay; a reply that comes back
//     after another view was picked paints nothing (``current``);
//   * stale = older than 60 s, or a play / rating / preference change since
//     the reply: re-read when Home is shown again (Back);
//   * drawing Home asks for nothing but /api/home and the covers
//     (/api/art/{id}/sm.jpg) — no voices / warm URL, no track file;
//   * the radio row's own stations (Library Radio, Deep cuts: ``k: radio``)
//     play through the page's radio session (radio_session.js);
//   * UX8: the first start (first_run.js) takes Home's body while it is open
//     — an administrator of a server with no music folder (ui-config
//     ``first_run``), or "Set up again" in the footer; the desktop's
//     "SoniqBoom on your phone" card (phone_card.js) shows until Hide
//     (pref ``phone_card_hidden``, the reply's ``phone_card``).
import { createShelf, defaultCard } from './shelf.js';
import {
  buildPage, homeUrl, resumeState, playPlan, openPlan,
  WARM_RETRY_MS, WARM_RETRY_MAX, ERROR_TEXT, newHomeNotice, SHELF_N,
} from './home_model.js';
import { pianoOffered, voicesKind } from './ti_tabs.js';
import { openSettings } from './settings_open.js';
import { markHomeNoticeShown } from './open_on.js';
import { scopeSaver } from './view_scope.js';
import { Toast } from './utils.js';
import { radioSession } from './radio_session.js';
import { phoneTarget, renderPhoneCard } from './phone_card.js';
import { PHONE_CARD } from './home_model.js';
import { mountFirstRun, firstRunWanted, readState, ONBOARDED_KEY, FIRST_RUN_KEY } from './first_run.js';

export const STALE_MS = 60000;          // a reply older than this is read again on return
export const OFFER_WAIT_MS = 400;       // how long the first paint waits for the queue offer
const PREDS = Object.freeze({ pianoOffered, voicesKind });
const ROW_CACHE_MAX = 60;               // album / folder cards' rows kept for a drag

const _el = (tag, cls, text) => {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
};
const _btn = (cls, text, label) => {
  const b = _el('button', cls, text);
  b.type = 'button';
  if (label) b.setAttribute('aria-label', label);
  return b;
};
const _sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// A stable hue for a name (the placeholder covers and station plates).
export function hueOf(s) {
  let h = 0;
  const str = String(s || '');
  for (let i = 0; i < str.length; i++) h = (h * 31 + str.charCodeAt(i)) >>> 0;
  return h % 360;
}
// The short word a placeholder cover shows (the format's main part).
export function shortFormat(f) {
  const s = String(f || '').split('/')[0].trim();
  return s.length > 10 ? s.slice(0, 10) : s;
}
// The platform word on a radio plate ("C64 Radio" → "C64").
export function plateWord(title) {
  return String(title || '').replace(/\s+Radio$/, '') || 'Radio';
}
// A station plate's small print ("EVERYTHING · 1,234 TUNES"): the scope it plays
// from, then its size.
const SCOPE_PRINT = { mine: 'MY MUSIC', online: 'ONLINE', all: 'EVERYTHING' };
export function stationPrint(item) {
  const n = Number(item && item.total) || 0;
  const where = SCOPE_PRINT[item && item.scope] || '';
  return [where, `${n.toLocaleString('en-US')} TUNES`].filter(Boolean).join(' \u00b7 ');
}
// A ``mix`` key's chip set → its plate's small print ("chip:sid" → "SID").
export function chipPrint(key) {
  return String(key || '').replace(/^chip:/, '').split(',').slice(0, 3)
    .map((c) => c.trim().toUpperCase()).filter(Boolean).join(' \u00b7 ');
}

/** What a card's body opens (home_model.openPlan) → the menu's label. */
export function openLabel(plan) {
  if (!plan) return '';
  switch (plan.view) {
    case 'album': return 'Open album';
    case 'folder': return 'Open folder';
    case 'composer': return 'Open composer page';
    case 'search': return 'Open the list';
    case 'stations': return 'Open Stations';
    case 'on-this-day': return 'Open On this day';
    default: return 'Open';
  }
}
/** Card kinds whose ▶ plays a finite list of tracks (Play next / Add to queue
 *  / Add to playlist make sense for them). */
export const FINITE = Object.freeze(new Set(['track', 'album', 'folder', 'tile']));

export function mount(el, deps = {}) {
  const P = deps.Player;
  const user = () => (typeof deps.user === 'function' ? deps.user() : globalThis.window?.__sbAuth?.user) || null;
  const isAdmin = () => (typeof deps.isAdmin === 'function' ? !!deps.isAdmin() : !!globalThis.window?.__sbAuth?.isAdmin);
  const shownNow = () => (typeof deps.isShown === 'function' ? !!deps.isShown() : !el.hidden);

  // ── state ──
  let payload = null;           // the reply drawn
  let loadedAt = 0;             // when it was read
  let stale = false;            // a play / rating / preference change since
  // (the switch: the scope asked for — null: the server's choice —, when it
  // is saved, where a failed switch goes back to; view_scope.js scopeSaver)
  const saver = scopeSaver((s) => putPrefs({ home_scope: s }));
  const byScope = new Map();    // scope → its last reply (the switch repaints at once)
  let seq = 0;                  // the newest request
  let current = () => shownNow();
  let warmTries = 0, warmTimer = 0, refreshTimer = 0;
  let startHidden = false;      // "Hide" pressed (until a reply read after its save says so)
  let prefsPending = 0;         // preference saves under way
  let hideSeq = -1;             // the newest request when Hide was pressed
  let resume = null;            // resumeState() drawn
  const offerTracks = new Map();   // offered queue's entry id → its row (meta/batch)
  const rowCache = new Map();      // card key → rows | Promise (album / folder drag, menu)
  let saved = { top: 0, shelves: {} };   // where Home was (kept while it scrolls)
  let failed = false;
  let firstLoad = null;         // the first read, while under way
  let noticeShown = false;
  let noticeAsked = false;      // (the first reply said: no notice)
  let phoneHidden = false;      // the phone card's Hide pressed (until a reply read after its save says so)
  let phoneSeq = -1;            // the newest request when it was pressed
  let cfg = null;               // ui-config (the boot's answer: window.__sbConfigP)

  // ── the frame (built once; data fills it) ──
  el.textContent = '';
  el.classList.add('home-view');
  el.setAttribute('role', 'region');
  el.setAttribute('aria-label', 'Home');
  const top = _el('div', 'home-top');
  const hello = _el('div', 'home-hello');
  const h1 = _el('h1', 'home-greeting');
  const sub = _el('p', 'home-subline');
  const dateEl = _el('span', 'home-date');
  const countsEl = _el('span', 'home-counts');
  sub.append(dateEl, countsEl);
  hello.append(h1, sub);
  const scopeEl = _el('div', 'home-scope');
  scopeEl.setAttribute('role', 'radiogroup');
  scopeEl.setAttribute('aria-label', 'Music shown on Home');
  scopeEl.hidden = true;
  top.append(hello, scopeEl);
  const scanEl = _el('p', 'home-scan');
  scanEl.hidden = true;           // (no live region: Home's updates are quiet)
  const noticesEl = _el('div', 'home-notices');
  const leadEl = _el('div', 'home-lead');
  const shuffleKey = _btn('home-key home-key-lead', '');
  shuffleKey.dataset.key = 'shuffle';
  shuffleKey.hidden = true;
  const shuffleIco = _el('span', 'home-key-ico');
  shuffleIco.setAttribute('aria-hidden', 'true');
  shuffleIco.innerHTML = '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M1 4h3c4 0 4 8 8 8h3M12 9.5 14.5 12 12 14.5M1 12h3c1.3 0 2.1-.8 2.8-2M9.2 6c.7-1.2 1.5-2 2.8-2h3M12 1.5 14.5 4 12 6.5"/></svg>';
  const shuffleText = _el('span', 'home-key-text');
  shuffleKey.append(shuffleIco, shuffleText);
  const searchKey = _btn('home-key home-key-search', '', 'Search (/)');
  searchKey.dataset.key = 'search';
  const searchIco = _el('span', 'home-key-ico');
  searchIco.setAttribute('aria-hidden', 'true');
  searchIco.innerHTML = '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><circle cx="7" cy="7" r="4.8"/><path d="m10.5 10.5 4 4"/></svg>';
  const searchKbd = _el('kbd', 'home-key-kbd', '/');
  searchKbd.setAttribute('aria-hidden', 'true');
  searchKey.append(searchIco, _el('span', 'home-key-text', 'Search'), searchKbd);
  leadEl.append(shuffleKey, searchKey);
  // (kept from view until the reply says whether Shuffle leads: Search
  // jumping right once it does would be a layout shift)
  leadEl.style.visibility = 'hidden';
  const rowsEl = _el('div', 'home-rows');
  rowsEl.dataset.sbShelves = '';
  const fillsEl = _el('div', 'home-fills');
  const errEl = _el('div', 'home-error');
  errEl.hidden = true;
  errEl.setAttribute('role', 'alert');
  // the first start's steps (first_run.js), the phone card, the footer's
  // "Set up again"
  const frEl = _el('section', 'home-first-run');
  const phoneEl = _el('div', 'home-notice home-phone');
  phoneEl.dataset.notice = 'phone_card';
  phoneEl.hidden = true;
  const footEl = _el('div', 'home-foot');
  footEl.hidden = true;
  // (the steps above the scan line: a scan starting doesn't move them under
  // the pointer)
  el.append(top, frEl, scanEl, noticesEl, phoneEl, leadEl, rowsEl, fillsEl, footEl, errEl);

  // ── the first start (first_run.js) ──
  const firstRun = mountFirstRun(frEl, {
    Player: P,
    cfg: () => cfg,
    payload: () => payload,
    preds: PREDS,
    reload: () => load({ quiet: true }),
    openTab: (tab) => deps.openTab?.(tab),
    putPrefs: (patch) => putPrefs(patch),
    toast: Toast,
    onChange: (open) => {
      paint();
      if (open) return;
      // (closed: the focus goes to Home's first key; Home read again — a
      // folder added, the scope chosen)
      if (!el.hidden) leadEl.querySelector('.home-key:not([hidden])')?.focus({ preventScroll: true });
      stale = true;
      if (shownNow()) load({ quiet: true });
    },
  });

  const shelves = new Map();     // row id → { ctl, view (rowView) }
  let skeleton = null;

  // ── greeting (known at once: the clock and the account) ──
  function paintHello() {
    const now = new Date();
    const page = buildPage(payload || {}, { shell: 'desktop', now, user: user(), isAdmin: isAdmin() });
    h1.textContent = page.greeting;
    dateEl.textContent = page.dateLine;
    countsEl.textContent = payload ? (page.subline ? ` \u00b7 ${page.subline}` : '') : '';
  }

  // ── skeleton rows: the first paint reserves the rows' height ──
  function showSkeleton() {
    if (skeleton || shelves.size) return;
    skeleton = _el('div', 'home-skel');
    skeleton.setAttribute('aria-hidden', 'true');
    for (let r = 0; r < 3; r++) {
      const row = _el('div', 'home-skel-row sb-row');
      row.appendChild(_el('div', 'home-skel-head'));
      const shelf = _el('div', 'home-skel-shelf');
      for (let c = 0; c < 9; c++) shelf.appendChild(_el('div', 'home-skel-card'));
      row.appendChild(shelf);
      skeleton.appendChild(row);
    }
    rowsEl.appendChild(skeleton);
  }
  function dropSkeleton() { skeleton?.remove(); skeleton = null; }

  // ── the resume card's facts ──
  // "▶ Resume" whose start the browser refused (resumeQueueOffer → 'cued'
  // with the track loaded and paused — nothing is "cued" for the player
  // then): the card stays, as "Paused here", until that track plays or
  // another takes its place.  { track, sec, at, count, index }
  let heldCue = null;
  function heldFacts() {
    const h = heldCue;
    if (!h) return null;
    let cur = null, playing = false;
    try { cur = P.currentTrack || null; playing = !!P.playing; } catch (_) { cur = null; }
    if (playing || !cur || cur.id !== h.track.id) { heldCue = null; return null; }
    return h;
  }
  function resumeFacts() {
    if (!P) return null;
    let offer = null;
    try { offer = P.queueOfferInfo || null; } catch (_) { offer = null; }
    const offerTrack = offer && offer.currentId != null ? offerTracks.get(String(offer.currentId)) || null : null;
    let cuedTrack = null;
    try { cuedTrack = P.cuedTrack || null; } catch (_) { cuedTrack = null; }
    const held = !offer && !cuedTrack ? heldFacts() : null;
    if (held) {
      return resumeState({
        cuedTrack: held.track, cuedSec: held.sec, cuedSavedAt: held.at,
        cuedCount: held.count, cuedIndex: held.index,
      }, Date.now());
    }
    return resumeState({
      offer, offerTrack, cuedTrack,
      cuedSec: P.cuedSec, cuedSavedAt: P.cuedSavedAt,
      cuedCount: Array.isArray(P.queue) ? P.queue.length : 0, cuedIndex: P.queueIdx,
    }, Date.now());
  }
  // The offered queue's current entry, read once (its title on the card).
  function fetchOfferTrack(id) {
    const key = String(id);
    if (offerTracks.has(key)) return Promise.resolve(offerTracks.get(key));
    return fetch('/api/tracks/meta/batch', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, credentials: 'same-origin',
      body: JSON.stringify({ ids: [key], fields: 'list' }),
    }).then((r) => (r.ok ? r.json() : [])).then((rows) => {
      const row = Array.isArray(rows) ? rows.find((t) => t && String(t.id) === key) || null : null;
      if (row) offerTracks.set(key, row);
      return row;
    }).catch(() => null);
  }

  // ── drawing ──
  function pageNow() {
    resume = resumeFacts();
    const page = buildPage(payload || {}, {
      shell: 'desktop', now: new Date(), user: user(), isAdmin: isAdmin(),
      resume, preds: PREDS, startHidden, n: SHELF_N.desktop,
    });
    return page;
  }

  function paintScope(page) {
    const sw = page.scopeSwitch;
    scopeEl.hidden = !sw.shown;
    if (!sw.shown) { scopeEl.textContent = ''; return; }
    const want = sw.keys.map((k) => k.scope).join(',');
    if (scopeEl.dataset.keys !== want) {
      scopeEl.textContent = '';
      for (const k of sw.keys) {
        const b = _btn('home-scope-key', k.label);
        b.setAttribute('role', 'radio');
        b.dataset.scope = k.scope;
        scopeEl.appendChild(b);
      }
      scopeEl.dataset.keys = want;
    }
    // (the scope asked for: while its first reply is under way the switch
    // already shows it — a repaint meanwhile, a play or the queue, keeps it)
    const asked = saver.want || page.scope;
    for (const b of scopeEl.children) {
      const k = sw.keys.find((x) => x.scope === b.dataset.scope);
      const on = !!k && (asked ? k.scope === asked : k.checked);
      b.setAttribute('aria-checked', on ? 'true' : 'false');
      b.tabIndex = on ? 0 : -1;
      b.title = k ? `${k.label}: ${k.count.toLocaleString('en-US')} tunes` : '';
    }
  }

  function paintLead(page) {
    const sh = page.lead.find((l) => l.id === 'shuffle');
    shuffleKey.hidden = !sh;
    if (sh) { shuffleText.textContent = sh.label; shuffleKey._src = sh.src; }
    leadEl.style.visibility = '';
  }

  // The notices: drawn again only when they change (a re-read keeps the
  // focus on a notice's key).  D9's one-time "Home is the new start page":
  // ``deps.homeNotice(plays)`` (app.js; a boolean is taken as it is) — asked
  // at mount (a saved non-Home view decides it there: drawn with the
  // greeting, before the rows, no shift), and once more with the first
  // reply's play count.
  function noticeDue(withReply) {
    const h = deps.homeNotice;
    if (typeof h !== 'function') return !!h;
    try { return !!h(withReply ? payload.plays : undefined); } catch (_) { return false; }
  }
  function paintNotices(page) {
    const list = [...(page ? page.notices : [])];
    if (!noticeShown && !noticeAsked) {
      const withReply = !!(page && payload);
      if (noticeDue(withReply)) {
        noticeShown = true;
        markHomeNoticeShown();   // (once per browser: open_on.js sb_home_notice)
        noticesEl._new = true;
      } else if (withReply) noticeAsked = true;
    }
    if (noticesEl._new) list.unshift({ id: 'new_home', text: newHomeNotice('desktop'), dismiss: true });
    const sig = JSON.stringify(list);
    if (noticesEl._sig === sig) return;
    noticesEl._sig = sig;
    noticesEl.textContent = '';
    for (const n of list) {
      const box = _el('div', 'home-notice');
      box.dataset.notice = n.id;
      if (n.title) box.appendChild(_el('strong', 'home-notice-title', n.title));
      box.appendChild(_el('span', 'home-notice-text', n.text));
      if ((n.id === 'add_music' || n.id === 'folders_offline') && n.admin) {
        const b = _btn('home-key home-notice-act', 'Open Music folders');
        b.addEventListener('click', () => openSettings('music-folders'));
        box.appendChild(b);
      }
      if (n.dismiss) {
        const x = _btn('home-notice-close', '\u00d7', 'Dismiss');
        x.addEventListener('click', () => {
          noticesEl._new = false;
          noticesEl._sig = null;
          const next = box.nextElementSibling;
          box.remove();
          // (the keyboard goes on: the next notice's key, else the first lead key)
          (next?.querySelector('button') || leadEl.querySelector('.home-key:not([hidden])'))?.focus({ preventScroll: true });
        });
        box.appendChild(x);
      }
      noticesEl.appendChild(box);
    }
  }

  // The desktop's "SoniqBoom on your phone" card (D29): a notice-row card
  // until Hide.  Drawn once per address (the QR code is made then).
  function paintPhone(page, fr) {
    const show = !!page.phoneCard && !phoneHidden && !fr && !!cfg && cfg.phone_card !== false;
    phoneEl.hidden = !show;
    if (!show) return;
    const target = phoneTarget({ publicUrl: cfg.public_url, origin: globalThis.location?.origin, isAdmin: isAdmin() });
    const sig = JSON.stringify([target, cfg.can_create_app_password]);
    if (phoneEl._sig === sig) return;
    phoneEl._sig = sig;
    phoneEl.textContent = '';
    const head = _el('div', 'home-phone-head');
    head.appendChild(_el('strong', 'home-notice-title', PHONE_CARD.title));
    const hide = _btn('home-row-hide home-phone-hide', PHONE_CARD.hide, PHONE_CARD.hideLabel);
    hide.addEventListener('click', hidePhone);
    head.appendChild(hide);
    const card = _el('div', 'home-phone-card');
    renderPhoneCard(card, {
      target, canCreatePassword: cfg.can_create_app_password !== false,
      onCreatePassword: () => openSettings('account', 'my-subsonic-password'),
      onSetAddress: isAdmin() ? () => openSettings('services', 'public-address') : null,
    });
    card.querySelector('.phone-card-pw')?.classList.add('home-key');   // (Home's key look)
    phoneEl.append(head, card);
  }
  function hidePhone() {
    phoneHidden = true;
    phoneSeq = seq;
    paint();
    putPrefs({ phone_card_hidden: true }).then((ok) => {
      if (ok || !phoneHidden) return;
      phoneHidden = false;
      phoneSeq = -1;
      phoneEl._sig = null;
      paint();
      Toast.error('Couldn\u2019t hide the phone card \u2014 try again.');
    });
    leadEl.querySelector('.home-key:not([hidden])')?.focus({ preventScroll: true });
  }
  // The footer: an administrator's "Set up again" (the first start's steps).
  function paintFoot(page, fr) {
    const sa = page.setupAgain;
    footEl.hidden = !sa || fr;
    if (!sa || footEl.childElementCount) return;
    const b = _btn('home-key home-foot-key', sa.label);
    b.dataset.act = 'setup-again';
    b.title = sa.text;
    b.addEventListener('click', () => { firstRun.open({ again: true }); el.scrollTop = 0; });
    footEl.append(b, _el('span', 'home-foot-text', sa.text));
  }

  function shelfFor(rv) {
    let s = shelves.get(rv.id);
    const seeAll = rv.seeAll && rv.more ? { label: rv.more.label } : null;
    if (s) {
      s.view = rv;
      s.ctl.update(rv.items, { title: rv.title, hint: rv.hint, more: rv.more, seeAll });
      return s;
    }
    s = { view: rv, ctl: null };
    const id = rv.id;
    const cur = () => shelves.get(id)?.view;
    s.ctl = createShelf({
      id, title: rv.title, hint: rv.hint, more: rv.more, items: rv.items, seeAll,
      snap: 'proximity',
      renderCard,
      fixed: (v) => v.k === 'resume',
      onActivate: (v, i, ev) => activate(cur(), v, ev),
      onPlay: (v, i, ev) => play(cur(), v, ev),
      onMenu: (v, i, at) => openMenu(cur(), v, at),
      onMore: () => openMore(cur()?.more),
      dragRows, onDragRefused, onHoverIntent,
      headerExtra: id === 'start' ? (extra) => {
        const b = _btn('home-row-hide', 'Hide', 'Hide Start here');
        b.addEventListener('click', hideStart);
        extra.appendChild(b);
      } : null,
    });
    s.ctl.el.classList.add('home-row');
    s.ctl.el.dataset.row = id;
    shelves.set(id, s);
    return s;
  }

  function paint() {
    const page = pageNow();
    paintHello();
    paintScope(page);
    paintLead(page);
    // (the first start takes the body: no rows, keys or notices beside it —
    // a one-time notice waits until it is seen)
    const fr = firstRun.isOpen;
    if (!fr) paintNotices(page);
    for (const e of [noticesEl, leadEl, rowsEl, fillsEl]) e.classList.toggle('is-first-run', fr);
    rowsEl.hidden = fr;
    paintPhone(page, fr);
    paintFoot(page, fr);
    const ids = new Set(page.rows.map((r) => r.id));
    for (const [id, s] of shelves) {
      if (!ids.has(id)) { s.ctl.destroy(); shelves.delete(id); }
    }
    if (page.rows.length || payload) dropSkeleton();
    let prev = null;
    for (const rv of page.rows) {
      const s = shelfFor(rv);
      const node = s.ctl.el;
      const want = prev ? prev.nextSibling : rowsEl.firstChild;
      if (node !== want) rowsEl.insertBefore(node, want || null);
      prev = node;
    }
    // (a shelf built off the page measured nothing: its peek width now, in
    // this frame — not a frame later through its ResizeObserver, a visible jump)
    if (!el.hidden && !fr) for (const s of shelves.values()) s.ctl.layout();
    fillsEl.textContent = '';
    for (const line of page.fills) fillsEl.appendChild(_el('p', 'home-fill', line));
    fillsEl.hidden = fr || !page.fills.length;
    errEl.hidden = !failed;
    markPlaying();
    el.classList.toggle('is-warming', !!page.warming);
  }

  // ── cards ──
  function renderCard(v, card) {
    card.dataset.k = v.k;
    switch (v.k) {
      case 'resume': return renderResume(v, card);
      case 'start': return renderStart(v, card);
      case 'tile': return renderTile(v, card);
      case 'mix': case 'stream': case 'radio': return renderPlate(v, card);
      default: return renderCover(v, card);
    }
  }
  function placeholder(v, art) {
    const t = v.item && v.item.track;
    const fmt = shortFormat(t ? t.format : v.item && v.item.format);
    const ph = _el('span', 'home-ph');
    ph.setAttribute('aria-hidden', 'true');
    if (v.k === 'composer' || v.k === 'folder') {
      ph.classList.add('home-ph-name');
      ph.textContent = v.title;
    } else {
      if (fmt) ph.appendChild(_el('span', 'home-ph-fmt', fmt));
      ph.appendChild(_el('span', 'home-ph-title', v.title));
    }
    art.style.setProperty('--home-hue', String(hueOf(v.key)));
    art.prepend(ph);
  }
  function renderCover(v, card) {
    defaultCard(v, card);
    const art = card.querySelector('.sb-card-art');
    if (art) {
      art.classList.add('home-art');
      placeholder(v, art);
      const badge = art.querySelector('.sb-card-badge');
      if (badge && !v.live) badge.classList.add('is-collection');
    }
    card.querySelector('.sb-card-main')?.classList.add('home-card-text');
  }
  function renderPlate(v, card) {
    const art = _el('div', 'sb-card-art home-plate');
    const key = v.k === 'mix' ? String(v.item.key || '') : '';
    if (key) art.dataset.mix = key.replace(/^chip:/, '').split(',')[0];
    if (v.k === 'radio') art.dataset.radio = String(v.item.kind || '');
    art.style.setProperty('--home-hue', String(hueOf(v.key)));
    const big = _el('span', 'home-plate-name', v.k === 'stream' ? v.title : plateWord(v.title));
    const small = _el('span', 'home-plate-print',
      v.k === 'mix' ? `${chipPrint(key)} \u00b7 ${Number(v.item.total).toLocaleString('en-US')} TUNES`
        : v.k === 'radio' ? stationPrint(v.item)
          : String((v.sub || '').split(' \u00b7 ')[0] || 'STREAM').toUpperCase());
    const face = _el('span', 'home-plate-face');
    face.setAttribute('aria-hidden', 'true');
    face.append(big, small);
    art.appendChild(face);
    if (v.live) {
      const b = _el('span', 'sb-card-badge is-live home-live', 'LIVE');
      b.prepend(_el('i', 'home-live-lamp'));
      art.appendChild(b);
    }
    const play = _btn('sb-card-play', '\u25b6', `Play ${v.title}`);
    play.dataset.sbPlay = '';
    art.appendChild(play);
    const main = _btn('sb-card-main home-card-text', '', v.label);
    main.dataset.sbMain = '';
    main.appendChild(_el('span', 'sb-card-title', v.title));
    const line = v.k === 'mix' || v.k === 'radio' ? (v.kicker || v.sub) : v.sub;
    main.appendChild(_el('span', 'sb-card-sub', line));
    card.append(art, main);
  }
  function renderTile(v, card) {
    card.dataset.tile = v.tileId || '';
    const main = _btn('sb-card-main home-tile', '', v.label);
    main.dataset.sbMain = '';
    main.append(_el('span', 'home-tile-kicker', v.kicker), _el('span', 'home-tile-title', v.title),
                _el('span', 'home-tile-sub', v.sub));
    const play = _btn('sb-card-play home-tile-play', '\u25b6', `Play ${v.kicker}`);
    play.dataset.sbPlay = '';
    card.append(main, play);
  }
  function renderStart(v, card) {
    card.dataset.start = v.startId;
    const vis = _el('div', 'home-vis');
    vis.dataset.vis = { piano: 'piano', voices: 'voices', pattern: 'pattern', scene_radio: 'wave',
                        winners: 'trophy', own: 'folder', add_music: 'add' }[v.startId] || 'none';
    vis.setAttribute('aria-hidden', 'true');
    drawVis(vis, vis.dataset.vis);
    if (v.tag) {
      const tag = _el('span', `home-tag${v.tag === 'LIVE' ? ' is-live' : ''}`, v.tag);
      if (v.tag === 'LIVE') tag.prepend(_el('i', 'home-live-lamp'));
      vis.appendChild(tag);
    }
    const play = _btn('sb-card-play', '\u25b6', v.title);
    play.dataset.sbPlay = '';
    vis.appendChild(play);
    const main = _btn('sb-card-main home-start-text', '', v.label);
    main.dataset.sbMain = '';
    main.append(_el('span', 'sb-card-title', v.title), _el('span', 'home-start-sub', v.sub));
    card.append(vis, main);
  }
  function renderResume(v, card) {
    card.classList.add('home-resume');
    card.dataset.state = v.state;
    const art = _el('div', 'sb-card-art home-art home-resume-art');
    art.dataset.sbCover = '';
    placeholder({ ...v, key: `resume:${v.trackId}`, item: { format: (v.sub || '').split(' \u00b7 ').pop() } }, art);
    const body = _el('div', 'home-resume-body');
    body.appendChild(_el('span', 'home-resume-kicker', v.kicker));
    body.appendChild(_el('span', 'home-resume-title', v.title));
    if (v.sub) body.appendChild(_el('span', 'home-resume-sub', v.sub));
    const bar = _el('div', 'home-resume-bar');
    bar.setAttribute('role', 'progressbar');
    bar.setAttribute('aria-label', 'Position in the paused track');
    bar.setAttribute('aria-valuemin', '0');
    bar.setAttribute('aria-valuemax', String(Math.round(v.duration || 0)));
    bar.setAttribute('aria-valuenow', String(Math.round(v.position || 0)));
    bar.setAttribute('aria-valuetext', v.valueText);
    const fill = _el('b', 'home-resume-fill');
    fill.style.width = `${v.progress != null ? Math.round(v.progress * 1000) / 10 : 0}%`;
    bar.appendChild(fill);
    const times = _el('div', 'home-resume-times');
    times.append(_el('span', 'home-resume-at', v.timeText), _el('span', 'home-resume-left', v.leftText));
    const acts = _el('div', 'home-resume-acts');
    const go = _btn('home-key home-key-lead home-resume-go', '', v.label);
    go.dataset.sbPlay = '';
    go.dataset.sbMain = '';
    go.append(_el('span', 'home-key-glyph', '\u25b6'), _el('span', 'home-key-text', 'Resume'));
    acts.appendChild(go);
    if (v.moreText) {
      const q = _btn('home-key home-resume-queue', v.moreText);
      q.dataset.act = 'queue';
      acts.appendChild(q);
    }
    body.append(bar, times, acts);
    card.append(art, body);
  }

  // Start-here drawings: static (no motion, nothing registered as a viz).
  function drawVis(vis, kind) {
    if (kind === 'piano') {
      const notes = _el('div', 'home-vis-notes');
      [[20, 10, 30, ''], [46, 30, 22, 'o'], [72, 4, 18, ''], [98, 26, 34, 'g'], [124, 12, 26, ''], [150, 40, 20, 'o']]
        .forEach(([x, y, h, c]) => {
          const b = _el('b', c ? `is-${c}` : '');
          b.style.cssText = `left:${x}px;top:${y}px;height:${h}px`;
          notes.appendChild(b);
        });
      const keys = _el('div', 'home-vis-keys');
      ['', 'd', '', '', 'o', '', '', '', 'd', '', '', ''].forEach((c) => keys.appendChild(_el('i', c ? `is-${c}` : '')));
      vis.append(notes, keys);
    } else if (kind === 'voices') {
      const vox = _el('div', 'home-vis-vox');
      [[58, 'V1', ''], [8, 'V2', 'off'], [40, 'SOLO', 'solo'], [8, 'V4', 'off']].forEach(([h, l, c]) => {
        const d = _el('div', 'home-vis-voice');
        const m = _el('div', `home-vis-meter${c === 'off' ? ' is-off' : ''}`);
        m.style.height = `${h}px`;
        d.append(m, _el('span', `home-vis-label${c === 'solo' ? ' is-solo' : ''}`, l));
        vox.appendChild(d);
      });
      vis.appendChild(vox);
    } else if (kind === 'pattern') {
      const pat = _el('div', 'home-vis-pat');
      const lines = [
        ['00 ', ['n', 'C-3'], ' 01 ', ['f', 'A0F'], '  --- .. ...'],
        ['01 ... .. ...  ', ['n', 'E-3'], ' 02 ...'],
        ['02 ', ['n', 'G-3'], ' 01 ...  --- .. ', ['f', 'C20']],
        ['03 ... .. ', ['f', 'A04'], '  ', ['n', 'C-4'], ' 02 ...'],
        ['04 ', ['n', 'D#3'], ' 01 ...  --- .. ...'],
        ['05 ... .. ...  ', ['n', 'G-3'], ' 02 ', ['f', 'F06']],
      ];
      lines.forEach((parts, i) => {
        const ln = _el('span', `home-vis-line${i === 2 ? ' is-now' : ''}`);
        for (const p of parts) ln.appendChild(Array.isArray(p) ? _el('span', `is-${p[0]}`, p[1]) : document.createTextNode(p));
        pat.appendChild(ln);
      });
      vis.appendChild(pat);
    } else if (kind === 'wave') {
      const w = _el('div', 'home-vis-wave');
      [14, 30, 48, 26, 60, 36, 20, 44, 28, 12].forEach((h) => { const i = _el('i'); i.style.height = `${h}px`; w.appendChild(i); });
      vis.appendChild(w);
    } else {
      vis.appendChild(_el('span', 'home-vis-big', { trophy: '\u{1F3C6}', folder: '\u{1F4C1}', add: '\u2795' }[kind] || ''));
    }
  }

  function markPlaying() {
    let id = null;
    try { id = P ? (P.nowPlayingId || null) : null; } catch (_) { id = null; }
    for (const s of shelves.values()) s.ctl.setPlaying(id);
  }

  // ── what cards do ──
  const keyOfCard = (v) => v && v.key;
  function activate(rv, v, ev) {
    if (!v) return;
    if (v.k === 'resume') {
      if (ev && ev.target && ev.target.closest && ev.target.closest('[data-act="queue"]')) { openQueuePanel(); return; }
      play(rv, v, ev);
      return;
    }
    if (v.main === 'open') { open(v); return; }
    play(rv, v, ev);
  }
  function open(v) {
    const plan = openPlan(v.item);
    if (!plan) return;
    const fk = keyOfCard(v);
    switch (plan.view) {
      case 'album': deps.openAlbum?.(plan, fk); break;
      case 'folder': deps.openFolder?.(plan.path, fk); break;
      case 'composer': deps.openComposer?.(plan.name, fk); break;
      case 'search': deps.openSearch?.(plan.q); break;
      case 'stations': deps.openStations?.(plan.tab || 'scene'); break;
      case 'on-this-day': deps.openOnThisDay?.(plan.date, fk); break;
      default: break;
    }
  }
  function openMore(more) {
    if (!more) return;
    if (more.view === 'smart') deps.openSmart?.(more.key);
    else if (more.view === 'stations') deps.openStations?.(more.tab || 'scene');
    else if (more.view === 'search' && more.q) deps.openSearch?.(more.q);
  }
  function openQueuePanel() { document.getElementById('btn-queue')?.click(); }

  async function idsRows(ids) {
    const r = await fetch('/api/tracks/meta/batch', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, credentials: 'same-origin',
      body: JSON.stringify({ ids, fields: 'list' }),
    });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const rows = await r.json();
    return Array.isArray(rows) ? rows : [];
  }

  // ▶ — inside the click: the player's start (and the audio graph's wake-up)
  // happens in this call stack wherever the rows are at hand.
  function play(rv, v, ev) {
    if (!P || !v) return;
    if (v.k === 'resume') { resumePlay(v); return; }
    const plan = playPlan(rv && rv.row, v, { shell: 'desktop', preds: PREDS });
    switch (plan.do) {
      case 'queue': P.setQueue(plan.tracks, plan.index); break;
      case 'source': P.playSource(plan.src, { offset: plan.offset, explicit: true }); break;
      case 'album': {
        const have = rowCache.get(v.key);
        deps.playAlbum?.(plan, Array.isArray(have) ? have : null);
        break;
      }
      case 'folder': rowsOf(v).then((rows) => { if (rows && rows.length) P.setQueue(rows, 0); else Toast.warn('No tracks found in this folder.'); }); break;
      case 'shuffle': P.playSource(plan.src, { shuffle: true }); break;
      case 'ids':
        idsRows(plan.ids).then((rows) => { if (rows.length) P.setQueue(rows, 0); else Toast.warn('Nothing to play here.'); })
          .catch(() => Toast.error('Couldn\u2019t start it.'));
        break;
      case 'station': deps.playStation?.(plan.station); break;
      case 'radio': startRadio(plan.radio); break;
      case 'start': startHere(plan); break;
      default: break;
    }
  }
  // A station plate: the page's radio session plays it (the bar's chip says
  // "Radio: <label>"; refills as it goes — radio_session.js).
  function startRadio(desc) {
    const rs = (typeof deps.radioSession === 'function' ? deps.radioSession() : null) || radioSession();
    if (!rs || !desc) { Toast.error('Couldn\u2019t start the radio.'); return; }
    Promise.resolve(rs.start({ ...desc, origin: 'user' })).then((ok) => {
      if (ok === false) Toast.warn(`Couldn\u2019t start ${desc.label || 'the radio'} \u2014 try again.`);
    }).catch(() => Toast.error('Couldn\u2019t start the radio.'));
  }
  function startHere(plan) {
    if (plan.start === 'add_music') { openSettings('music-folders'); return; }
    if (plan.track) {
      P.setQueue([plan.track], 0, { oneOff: true });   // (on its own: no autoplay after it)
      deps.openTab?.(plan.tab || 'info');
      return;
    }
    if (plan.station) { deps.playStation?.(plan.station); return; }
    if (plan.src) P.playSource(plan.src, { shuffle: true });
  }
  async function resumePlay(v) {
    if (v.action === 'resume-offer' && typeof P.resumeQueueOffer === 'function') {
      let info = null;
      try { info = P.queueOfferInfo || null; } catch (_) { info = null; }
      let r = 'none';
      try { r = await P.resumeQueueOffer({ play: true }); } catch (_) { r = 'none'; }
      heldCue = null;
      // Refused (or failed) with the track loaded: the card stays as "Paused
      // here" — its Play plays it (resumeState's 'play-pause').
      let cur = null, cued = null;
      try { cur = P.currentTrack || null; cued = P.cuedTrack || null; } catch (_) { cur = null; }
      if (r === 'cued' && cur && !cued) {
        heldCue = { track: cur, sec: info ? Number(info.position) || 0 : 0, at: info ? info.changed : null,
                    count: Array.isArray(P.queue) ? P.queue.length : 0, index: P.queueIdx };
      }
      paintSoon();
      return r;
    }
    P.playPause?.();
    return 'play-pause';
  }

  // The tracks of a card (menu, drag): a track's own row, an album's / a
  // folder's list (read once), a tile's ids.
  function rowsOf(v) {
    if (!v) return Promise.resolve(null);
    if (v.k === 'track') return Promise.resolve([v.item.track]);
    if (v.k === 'tile') {
      const ids = v.item && v.item.play && Array.isArray(v.item.play.ids) ? v.item.play.ids : [];
      return ids.length ? idsRows(ids.slice(0, 200)).catch(() => null) : Promise.resolve(null);
    }
    if (v.k !== 'album' && v.k !== 'folder') return Promise.resolve(null);
    const have = rowCache.get(v.key);
    if (Array.isArray(have)) return Promise.resolve(have);
    if (have) return have;
    const p = (v.k === 'album' ? deps.albumRows?.(v.item) : deps.folderRows?.(v.item.path))
      ?.then((rows) => {
        if (!Array.isArray(rows)) throw new Error('rows');
        rowCache.set(v.key, rows);
        if (rowCache.size > ROW_CACHE_MAX) rowCache.delete(rowCache.keys().next().value);
        return rows;
      }).catch(() => { rowCache.delete(v.key); return null; });
    if (!p) return Promise.resolve(null);
    rowCache.set(v.key, p);
    return p;
  }
  // Drag (shelf.js asks synchronously at dragstart).
  function dragRows(v) {
    if (!v) return null;
    if (v.k === 'track') return [v.item.track];
    if (v.k === 'album' || v.k === 'folder') {
      const r = rowCache.get(v.key);
      return Array.isArray(r) && r.length ? r : null;
    }
    return null;
  }
  function onHoverIntent(v) { if (v && (v.k === 'album' || v.k === 'folder')) rowsOf(v); }
  function onDragRefused(v) {
    if (!v || (v.k !== 'album' && v.k !== 'folder')) return;
    rowsOf(v);
    Toast.info('Loading its tracks\u2026 try again in a moment.');
  }

  // ── the card menu (Home's own: the rows' menu works by list index) ──
  let menu = null, menuOpener = null;
  function closeMenu(refocus = false) {
    if (!menu) return;
    menu.remove();
    menu = null;
    document.removeEventListener('mousedown', onOutside, true);
    window.removeEventListener('resize', onResize);
    el.removeEventListener('scroll', onResize, true);
    const o = menuOpener;
    menuOpener = null;
    if (refocus && o && o.isConnected) o.focus({ preventScroll: true });
  }
  const onOutside = (e) => {
    if (menu && !menu.contains(e.target) && !e.target.closest?.('.playlist-add-dropdown')) closeMenu();
  };
  const onResize = () => closeMenu();
  function openMenu(rv, v, at) {
    closeMenu();
    if (!v) return;
    menuOpener = (at && at.ev && at.ev.target && at.ev.target.closest?.('.sb-card')?.querySelector('[data-sb-main]')) || null;
    const m = _el('div', 'ctx-menu home-menu');
    m.setAttribute('role', 'menu');
    m.setAttribute('aria-label', v.title || 'Card');
    const add = (label, fn) => {
      const b = _btn('ctx-item', label);
      b.setAttribute('role', 'menuitem');
      b.addEventListener('click', (e) => { e.stopPropagation(); fn(b); });
      m.appendChild(b);
      return b;
    };
    if (v.k === 'resume') {
      add('Resume', () => { closeMenu(true); play(rv, v); });
      add('Show the queue', () => { closeMenu(); openQueuePanel(); });
      return showMenu(m, at);
    }
    add('Play', () => { closeMenu(true); play(rv, v); });
    const finite = FINITE.has(v.k) && (v.k !== 'tile' || (v.item && v.item.play && Array.isArray(v.item.play.ids)));
    if (finite) {
      add('Play next', () => {
        closeMenu(true);
        rowsOf(v).then((rows) => {
          if (!rows || !rows.length) { Toast.warn('Nothing to queue here.'); return; }
          [...rows].reverse().forEach((t) => P.playNext(t));
          Toast.ok(rows.length === 1 ? `Playing next: ${rows[0].title || v.title}` : `${rows.length} tracks play next`);
        });
      });
      add('Add to queue', () => {
        closeMenu(true);
        rowsOf(v).then((rows) => {
          if (!rows || !rows.length) { Toast.warn('Nothing to queue here.'); return; }
          P.addAllToQueue(rows);
          Toast.ok(rows.length === 1 ? `Added to queue: ${rows[0].title || v.title}` : `${rows.length} tracks added to the queue`);
        });
      });
    }
    const op = openPlan(v.item);
    if (op) add(openLabel(op), () => { closeMenu(); open(v); });
    if (v.k === 'track') {
      add('Track info', () => { closeMenu(); deps.openInfo?.([v.item.track], 0); });
    }
    if (v.k === 'track' || v.k === 'album' || v.k === 'folder') {
      add('Add to playlist\u2026', (b) => {
        rowsOf(v).then(async (rows) => {
          if (!rows || !rows.length) { closeMenu(true); Toast.warn('Nothing to add here.'); return; }
          try {
            const mod = await import('./playlist.js');
            mod.Playlist.showAddDropdownForEntries(b, rows.map((t) => t.id), () => {});
          } catch (_) { Toast.error('Couldn\u2019t open the playlists.'); }
          closeMenu(true);
        });
      });
    }
    showMenu(m, at);
  }
  // Put the menu up at ``at`` and give it the keys (↑ ↓ Home End, Escape / Tab close).
  function showMenu(m, at) {
    m.addEventListener('keydown', (e) => {
      const items = [...m.querySelectorAll('.ctx-item')];
      const i = items.indexOf(document.activeElement);
      let handled = true;
      if (e.key === 'ArrowDown') items[(i + 1) % items.length]?.focus();
      else if (e.key === 'ArrowUp') items[(i - 1 + items.length) % items.length]?.focus();
      else if (e.key === 'Home') items[0]?.focus();
      else if (e.key === 'End') items[items.length - 1]?.focus();
      else if (e.key === 'Escape') closeMenu(true);
      else if (e.key === 'Tab') closeMenu(true);
      else if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') { /* (the menu owns them) */ }
      else handled = false;
      if (handled) { e.preventDefault(); e.stopPropagation(); }
    });
    m.style.position = 'fixed';
    m.style.left = '0px';
    m.style.top = '0px';
    document.body.appendChild(m);
    const r = m.getBoundingClientRect();
    const x = Math.max(4, Math.min((at && at.x) || 0, window.innerWidth - r.width - 4));
    const y = Math.max(4, Math.min((at && at.y) || 0, window.innerHeight - r.height - 4));
    m.style.left = `${x}px`;
    m.style.top = `${y}px`;
    menu = m;
    document.addEventListener('mousedown', onOutside, true);
    window.addEventListener('resize', onResize);
    el.addEventListener('scroll', onResize, true);
    m.querySelector('.ctx-item')?.focus({ preventScroll: true });
  }

  // ── header controls ──
  searchKey.addEventListener('click', () => {
    const inp = document.getElementById('search-input');
    if (inp) { inp.focus(); inp.select?.(); }
  });
  shuffleKey.addEventListener('click', () => {
    if (shuffleKey._src && P) P.playSource(shuffleKey._src, { shuffle: true });
  });
  scopeEl.addEventListener('click', (e) => {
    const b = e.target.closest('.home-scope-key');
    if (b) setScope(b.dataset.scope, b);
  });
  scopeEl.addEventListener('keydown', (e) => {
    const keys = [...scopeEl.querySelectorAll('.home-scope-key')];
    const i = keys.indexOf(document.activeElement);
    if (i < 0) return;
    let j = null;
    if (e.key === 'ArrowRight' || e.key === 'ArrowDown') j = (i + 1) % keys.length;
    else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') j = (i - 1 + keys.length) % keys.length;
    else if (e.key === 'Home') j = 0;
    else if (e.key === 'End') j = keys.length - 1;
    else if (e.key === ' ' || e.key === 'Enter') j = i;
    if (j == null) return;
    e.preventDefault();
    e.stopPropagation();
    keys[j].focus();
    setScope(keys[j].dataset.scope, keys[j]);
  });

  function putPrefs(patch) {
    stale = true;
    prefsPending++;
    return fetch('/api/me/prefs', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' }, credentials: 'same-origin',
      body: JSON.stringify(patch),
    }).then((r) => r.ok).catch(() => false).finally(() => { prefsPending--; });
  }
  // The switch: the scope picked is painted at once (from its last reply
  // when this page has one) and saved when a read of it lands — this
  // switch's own read or a re-read that overtook it (a play, a scan, the
  // warming retry, a show).  A failed read while it is unsaved puts the
  // switch back.  Going back to a scope read before drops the reply under
  // way (the newer request).
  function setScope(s, keyEl) {
    if (!s || !payload || s === (saver.want || payload.scope)) return;
    const cached = byScope.get(s);
    saver.pick(s, { cached: !!cached, shown: saver.want || payload.scope });
    if (cached) payload = cached;
    stale = true;               // (hidden before a read lands: the next show reads it)
    paint();
    for (const sh of shelves.values()) sh.ctl.shelf.scrollTo({ left: 0, behavior: 'auto' });
    keyEl?.focus?.({ preventScroll: true });
    load({ quiet: true });
  }
  // A quiet read failed: a switch not saved yet goes back (its rows too).
  function scopeFailed() {
    const back = saver.failed();
    if (back == null) return;
    if (byScope.get(back)) payload = byScope.get(back);
    paint();
    Toast.error('Couldn\u2019t switch Home \u2014 try again.');
  }
  function hideStart() {
    // (the keyboard goes on to the row below, not to the page)
    const next = shelves.get('start')?.ctl.el.nextElementSibling;
    startHidden = true;
    hideSeq = seq;
    paint();
    putPrefs({ home_start_hidden: true }).then((ok) => {
      if (ok || !startHidden) return;
      // (not saved: the row comes back now, with a word — not at a later read)
      startHidden = false;
      hideSeq = -1;
      paint();
      Toast.error('Couldn\u2019t hide Start here \u2014 try again.');
    });
    const to = (next && next.isConnected ? next : rowsEl).querySelector('[data-sb-main][tabindex="0"]');
    to?.focus({ preventScroll: true });
  }

  // ── reading ──
  function urlNow(first) {
    const now = new Date();
    // (the first request: exactly the boot prefetch's URL — index.html)
    if (first || !saver.want) return homeUrl(now);
    return homeUrl(now, { scope: saver.want });
  }
  async function readHome(url) {
    const r = await fetch(url, { credentials: 'same-origin' });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    return r.json();
  }
  // The queue offer at first paint (≤ OFFER_WAIT_MS): its entry's title too.
  function offerAtFirstPaint() {
    if (!P || typeof P.whenQueueOffer !== 'function') return Promise.resolve(null);
    const p = P.whenQueueOffer().then((info) => (info && info.currentId != null ? fetchOfferTrack(info.currentId) : null))
      .catch(() => null);
    return Promise.race([p, _sleep(OFFER_WAIT_MS)]);
  }
  /** Read /api/home and draw it.  ``quiet``: an in-place re-read (no
   *  skeleton, a failure keeps what is drawn). */
  async function load({ quiet = false, first = false } = {}) {
    const mine = ++seq;
    const isCurrent = current;
    const asked = first ? null : saver.want;
    clearTimeout(warmTimer);
    if (!quiet && !payload) showSkeleton();
    let data;
    try {
      [data] = await Promise.all([readHome(urlNow(first)), first ? offerAtFirstPaint() : null]);
    } catch (err) {
      if (mine !== seq || !isCurrent()) return false;
      if (quiet && payload) { scopeFailed(); return 'error'; }
      failed = true;
      dropSkeleton();
      paintError();
      return false;
    }
    if (mine !== seq || !isCurrent()) {
      // superseded, or another view is on screen: nothing painted — but a
      // reply of the scope asked for still saves the switch (and is kept)
      if (data && data.scope) {
        byScope.set(data.scope, data);
        saver.landed(asked, data.scope);
      }
      return false;
    }
    failed = false;
    errEl.hidden = true;
    payload = data;
    loadedAt = Date.now();
    // (the server's word on Start here, once no Hide is still being saved)
    if (!prefsPending && mine > hideSeq) startHidden = false;
    if (!prefsPending && mine > phoneSeq) phoneHidden = false;
    stale = false;
    if (data && data.scope) byScope.set(data.scope, data);
    saver.landed(asked, data && data.scope);
    paint();
    firstRun.update();
    if (data && data.warming && warmTries < WARM_RETRY_MAX) {
      warmTries++;
      warmTimer = setTimeout(() => { if (shownNow()) load({ quiet: true }); }, WARM_RETRY_MS);
    } else if (!(data && data.warming)) warmTries = 0;
    return true;
  }
  function paintError() {
    errEl.textContent = '';
    errEl.appendChild(_el('p', 'home-error-text', ERROR_TEXT.title));
    const retry = _btn('home-key home-key-lead', ERROR_TEXT.retry);
    retry.dataset.act = 'retry';
    retry.addEventListener('click', () => { failed = false; errEl.hidden = true; load({ first: !payload }); });
    const all = _btn('home-key', ERROR_TEXT.fallback);
    all.dataset.act = 'all-tracks';
    all.addEventListener('click', () => document.querySelector('#nav-library li[data-view="all"]')?.click());
    errEl.append(retry, all);
    errEl.hidden = false;
    paintHello();
  }

  // ── the player, ratings, covers, scans ──
  let paintRaf = 0;
  function paintSoon() {
    if (paintRaf) return;
    paintRaf = requestAnimationFrame(() => {
      paintRaf = 0;
      if (!payload || el.hidden) return;
      const before = JSON.stringify(resume);
      const now = resumeFacts();
      if (JSON.stringify(now) !== before) paint(); else markPlaying();
    });
  }
  function onOffer() {
    let info = null;
    try { info = P.queueOfferInfo; } catch (_) { info = null; }
    if (info && info.currentId != null && !offerTracks.has(String(info.currentId))) {
      fetchOfferTrack(info.currentId).then(() => paintSoon());
    }
    paintSoon();
  }
  if (P && typeof P.on === 'function') {
    P.on('queueoffer', onOffer);
    for (const ev of ['cue', 'statechange', 'queuechange']) P.on(ev, paintSoon);
    P.on('trackchange', () => { stale = true; paintSoon(); });
    P.on('playrecorded', () => {
      stale = true;
      // (on screen: Continue and Most played take the play, quietly)
      if (shownNow()) { clearTimeout(refreshTimer); refreshTimer = setTimeout(() => { if (shownNow()) load({ quiet: true }); }, 1500); }
    });
  }
  window.addEventListener('sb:rating-changed', () => { stale = true; });
  document.addEventListener('sb:art-ready', (e) => {
    const id = e.detail && e.detail.id;
    if (id != null) for (const s of shelves.values()) s.ctl.refreshCovers([id]);
  });
  document.addEventListener('sb:art-refresh', () => { for (const s of shelves.values()) s.ctl.refreshCovers(null); });
  document.addEventListener('sb:scan-progress', (e) => {
    const m = e.detail || {};
    if (m.silent) return;
    if (m.running) {
      scanEl.hidden = false;
      scanEl.textContent = m.total ? `Scanning your folders \u2014 ${m.pct}% (${Number(m.processed).toLocaleString('en-US')} of ${Number(m.total).toLocaleString('en-US')})`
        : 'Scanning your folders\u2026';
      return;
    }
    scanEl.hidden = true;
    if (m.snapshot) return;
    stale = true;
    if (shownNow()) { clearTimeout(refreshTimer); refreshTimer = setTimeout(() => { if (shownNow()) load({ quiet: true }); }, 2000); }
  });

  // Where Home is, kept as it scrolls (a hidden element loses its offsets).
  let saveRaf = 0;
  el.addEventListener('scroll', () => {
    if (el.hidden || saveRaf) return;
    saveRaf = requestAnimationFrame(() => { saveRaf = 0; if (!el.hidden) saveState(); });
  }, { capture: true, passive: true });
  function saveState() {
    const st = { top: el.scrollTop, shelves: {} };
    for (const [id, s] of shelves) st.shelves[id] = s.ctl.state();
    saved = st;
  }
  function restoreState(focusKey) {
    el.scrollTop = saved.top || 0;
    for (const [id, s] of shelves) {
      const st = saved.shelves[id];
      s.ctl.layout();                    // (the widths first: then the offset)
      if (st) s.ctl.restore(st);
    }
    if (focusKey != null) {
      // The card that opened the view takes the focus where it is: no scroll
      // of the page or of its shelf (shelf.focusKey would reveal it whole).
      for (const [id, s] of shelves) {
        if (!s.ctl.cards.some((c) => c.dataset.key === focusKey)) continue;
        const left = s.ctl.shelf.scrollLeft;
        s.ctl.restore({ focusKey, scrollLeft: left });
        s.ctl.el.querySelector('.sb-shelf [data-sb-main][tabindex="0"]')?.focus({ preventScroll: true });
        if (s.ctl.shelf.scrollLeft !== left) s.ctl.shelf.scrollLeft = left;
        el.scrollTop = saved.top || 0;
        break;
      }
    }
  }

  // Whether the page opens on the first start: ui-config ``first_run``
  // (first_run.js firstRunWanted), or steps this browser left under way after
  // step 1 (a folder is added by then, so ``first_run`` is false) while the
  // account hasn't finished them (its ``first_run_done``).
  const ls = globalThis.localStorage;
  const lsGet = (k) => { try { return ls?.getItem(k) ?? null; } catch (_) { return null; } };
  Promise.resolve(typeof deps.config === 'function' ? deps.config() : globalThis.window?.__sbConfigP)
    .then(async (c) => {
      cfg = c && typeof c === 'object' ? c : null;
      const resume = readState(lsGet(FIRST_RUN_KEY));
      if (firstRunWanted({ cfg, isAdmin: isAdmin(), onboarded: !!lsGet(ONBOARDED_KEY), state: lsGet(FIRST_RUN_KEY) })) {
        firstRun.open({ resume });
      } else if (resume && cfg && isAdmin()) {
        let prefs = null;
        try {
          const r = await fetch('/api/me/prefs', { credentials: 'same-origin' });
          prefs = r.ok ? await r.json() : null;
        } catch (_) { prefs = null; }
        if (prefs && prefs.first_run_done === false) firstRun.open({ resume });
        else if (prefs) { try { ls?.setItem(FIRST_RUN_KEY, 'done'); } catch (_) { /* storage blocked */ } }
      }
      if (!firstRun.isOpen && payload) paint();     // (the phone card: it needed the address)
    }).catch(() => { /* no ui-config: no first start, no phone card */ });
  // (Settings › Services › External access changed: ``cfg`` holds the address)
  globalThis.document?.addEventListener?.('sb:external-changed', () => {
    if (firstRun.isOpen) firstRun.addressChanged();
    else if (payload) paint();
  });
  // (the card turned on in Settings, this account's Hide with it: asked again)
  globalThis.document?.addEventListener?.('sb:phone-card-on', () => {
    stale = true;
    if (payload && shownNow()) load({ quiet: true });
  });

  // ── the controller ──
  const ctl = {
    el,
    /** Home is on screen (library.js showHome).  ``restore``: Back to it. */
    async show({ restore = false, focusKey = null, current: cur = null } = {}) {
      if (typeof cur === 'function') current = cur;
      paintHello();
      if (!payload) {
        // (the first read still under way: it draws when it lands; after a
        // failure, shown again = asked again)
        if (firstLoad) return firstLoad;
        failed = false;
        errEl.hidden = true;
        firstLoad = load({ first: true }).finally(() => { firstLoad = null; });
        return firstLoad;
      }
      if (restore) restoreState(focusKey);
      else {
        el.scrollTop = 0;
        for (const s of shelves.values()) s.ctl.layout();
        saveState();
      }
      paintSoon();
      // (stale, old, or a warming reply whose retries ran out while hidden)
      if (stale || payload.warming || Date.now() - loadedAt > STALE_MS) return load({ quiet: true });
      return true;
    },
    /** The error state is drawn (no resume card can show). */
    get failed() { return failed && !payload; },
    /** Another view took the pane. */
    hide() {
      closeMenu();
      clearTimeout(refreshTimer);
    },
    /** Re-read in place (reloadCurrentView: a library or catalogue change). */
    refresh({ reason = '' } = {}) {
      if (reason === 'reload') rowCache.clear();
      if (!payload) return ctl.show({});
      // (a library change comes in bursts — tags, a scan's end: one quiet
      // re-read 2 s after the last)
      // (stale at once: hidden before the timer fires, the next show re-reads)
      stale = true;
      clearTimeout(refreshTimer);
      refreshTimer = setTimeout(() => { if (shownNow()) load({ quiet: true }); }, 2000);
      return Promise.resolve(true);
    },
    markStale() { stale = true; },
    /** The first start's steps (first_run.js controller). */
    firstRun,
    /** For tests and the lead's checks. */
    state() {
      return { scope: payload ? payload.scope : null, want: saver.want, savedScope: saver.saved,
               firstRun: firstRun.isOpen ? firstRun.step : 0,
               loadedAt, stale, resume, rows: [...shelves.keys()],
               saved: JSON.parse(JSON.stringify(saved)) };
    },
  };
  paintHello();
  paintNotices(null);
  return ctl;
}
