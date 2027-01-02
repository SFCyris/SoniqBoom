// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * home.js — the phone's Home: the first chip of the Library (views/library.js).
 *
 *   greeting + the scope's count · the scope switch (My music / Online / All)
 *   the resume card (a VFD window: a queue offered from another device, or one
 *   cued here) · the lead key (Shuffle …)
 *   then one sideways shelf per row of ``GET /api/home`` (../../shelf.js), in
 *   the reply's order: Recent, Start here, Radio, Rediscover, Added to your
 *   folders, New online, Most played, Top rated — and the lines that say what
 *   fills the rows still missing.  The Radio row leads with the account's own
 *   stations (Library Radio, Deep cuts: ``k: radio``), played through the
 *   page's radio session (../../radio_session.js — made here if the page
 *   hasn't made it yet).
 *
 * Every word comes from ../../home_model.js (shell 'phone'); this file draws
 * and acts.  A card's tap: its main action (▶ plays; an album, a folder or a
 * composer opens in the Library, whose Back comes here again — ``env.open``);
 * a long press: the track's action sheet (a track card) or Play / Open.  No
 * drag on the phone.  The Start-here tiles play and open Now Playing (D5: the
 * phone has no Track Info, no Piano roll, no Voices mixer).
 *
 * Fresh rows: a new reply is compared with the one before only (the shelves
 * redraw a card whose item's signature changed) — never a list row with a
 * meta/batch row (the sparse-row trap).  Home reads again when shown after
 * 60 s; after a track change, a track sheet opened here (its Rate), a playlist
 * change or Hide; on ``catalogue_changed`` (600 ms, as the Library) and on an
 * availability change — at once while shown, else when shown next.
 */
import { Player } from '../../player.js';
import { Auth } from '../../auth.js';
import { createShelf, defaultCard } from '../../shelf.js';
import {
  buildPage, resumeState, playPlan, openPlan, homeUrl, mixTitle,
  SHELF_N, WARM_RETRY_MS, WARM_RETRY_MAX, ERROR_TEXT, newHomeNotice,
} from '../../home_model.js';
import { markHomeNoticeShown } from '../../open_on.js';
import { scopeLabel, normScope, scopeSaver } from '../../view_scope.js';
import { pianoOffered, voicesKind } from '../../ti_tabs.js';
import { artPlaceholderEmoji, staticArtUrl } from '../../utils.js';
import { trackActions, countNoun, freshArt } from './_common.js';
import { startStation } from './radio.js';
import { initRadioSession } from '../../radio_session.js';

// ── Pure parts (tests/js/m_home.test.mjs) ─────────────────────────────────
// [m-home-pure:begin] — tests/js/m_home.test.mjs runs this region as is

/** The switch keys' short legends (the phone's keys are narrow); the full
 *  name (view_scope.js scopeLabel) is each key's accessible name. */
export const SCOPE_SHORT = Object.freeze({ mine: 'My music', online: 'Online', all: 'All' });
/** Home is read again when shown after this long (as the desktop). */
export const STALE_MS = 60000;
/** A press held this long is a long press (as gestures.js); a finger that
 *  moves further than ``PRESS_SLOP`` px first is a scroll. */
export const LONG_PRESS_MS = 500;
export const PRESS_SLOP = 8;
/** The Library's re-read debounce for ``catalogue_changed``. */
export const REREAD_MS = 600;
/** The rows a whole list opened from Home reads at most (a folder's tracks). */
export const WHOLE_MAX = 10000;

/** Is a page read at ``at`` (ms) stale at ``now``?  ``dirty``: a play, a
 *  rating or a preference changed since. */
export function isStale(at, dirty, now = Date.now()) {
  return !(Number(at) > 0) || !!dirty || now - Number(at) > STALE_MS;
}

/** A platform station's art: its big word, the chips under it, its tone (a
 *  colour set in mobile-home.css). */
export function mixArt(key) {
  const chips = String(key || '').replace(/^chip:/, '').split(',').map((s) => s.trim()).filter(Boolean);
  const title = mixTitle(key);
  const big = title.replace(/ Radio$/, '') || 'Radio';
  const tone = title === 'C64 Radio' ? 'c64' : title === 'Amiga Radio' ? 'amiga'
    : title === 'Console Radio' ? 'console' : title === 'AdLib Radio' ? 'adlib'
    : title === 'Atari ST Radio' ? 'atari' : title === 'ZX Spectrum Radio' ? 'zx'
    : title === 'Atari 8-bit Radio' ? 'atari8' : 'other';
  const small = chips.slice(0, 3).map((c) => c.toUpperCase()).join(' \u00b7 ') + (chips.length > 3 ? ' \u2026' : '');
  return { big, small, tone };
}

/** A station plate's art (``k: radio``): its words and tone. */
export function stationArt(item) {
  const n = Number(item && item.total) || 0;
  const deep = item && item.kind === 'deep';
  return { big: deep ? 'Deep cuts' : 'Library', small: `${n.toLocaleString('en-US')} TUNES`,
           tone: deep ? 'deep' : 'library' };
}

/** What a card's body does on a tap: 'open' (album, folder, composer) or
 *  'play' (everything else). */
export function tapAction(view) {
  return view && view.main === 'open' ? 'open' : 'play';
}

/** The Library entry a card opens ({view: 'album' | 'composer' | 'folder', …})
 *  or null — from home_model's openPlan (the phone opens these three; the
 *  others play). */
export function openTarget(item) {
  const p = openPlan(item);
  if (!p) return null;
  if (p.view === 'album') {
    return { view: 'album', album: p.album, artist: p.artist || '', album_artist: p.album_artist || '',
             track_id: item.track_id ?? null, count: Number(item.count) || null };
  }
  if (p.view === 'composer') return { view: 'composer', name: p.name, count: Number(item.count) || null };
  if (p.view === 'folder') return { view: 'folder', path: p.path, name: item.name || '', count: Number(item.count) || null };
  return null;
}

/** Where a row's link leads on the phone: a search list ({kind: 'search', q,
 *  sort}), a ranking read whole ({kind: 'smart', key}), the Radio tab ({kind:
 *  'tab', view}), or null (no such list on the phone). */
export function moreTarget(more) {
  if (!more || typeof more !== 'object') return null;
  if (more.view === 'search' && typeof more.q === 'string' && more.q.trim()) {
    // the "added" rows' lists: newest first, as their shelves
    return { kind: 'search', q: more.q, sort: /(^|\s)added:/.test(more.q) ? { sort: 'added', order: 'desc' } : null };
  }
  if (more.view === 'smart' && ['history', 'most-played', 'top-rated'].includes(more.key)) return { kind: 'smart', key: more.key };
  if (more.view === 'stations') return { kind: 'tab', view: 'radio' };
  return null;
}

/** The Player facts home_model.resumeState reads. */
export function resumeFacts(P, offerTrack = null) {
  const offer = P && P.queueOfferInfo ? P.queueOfferInfo : null;
  const cued = P ? P.cuedTrack : null;
  return {
    offer, offerTrack: offer && offerTrack && offerTrack.id === offer.currentId ? offerTrack : null,
    cuedTrack: cued || null,
    cuedSec: cued ? Number(P.cuedSec) || 0 : 0,
    cuedSavedAt: cued ? P.cuedSavedAt ?? null : null,
    cuedCount: cued && Array.isArray(P.queue) ? P.queue.length : 0,
    cuedIndex: cued ? Number(P.queueIdx) || 0 : 0,
  };
}

/** The history's distinct track ids, newest first (``/api/smart/history``
 *  entries → ids for one ``meta/batch``). */
export function historyIds(entries, max = 200) {
  const seen = new Set();
  const out = [];
  for (const h of Array.isArray(entries) ? entries : []) {
    const id = h && typeof h.track_id === 'string' ? h.track_id : '';
    if (!id || seen.has(id)) continue;
    seen.add(id);
    out.push(id);
    if (out.length >= max) break;
  }
  return out;
}

// [m-home-pure:end]

// ── Reads ─────────────────────────────────────────────────────────────────

async function _json(url, init) {
  const r = await fetch(url, { credentials: 'same-origin', ...(init || {}) });
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return r.json();
}
async function _batch(ids) {
  if (!ids.length) return [];
  const rows = await _json('/api/tracks/meta/batch', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ids: ids.slice(0, 5000), fields: 'list' }),
  });
  const byId = new Map((Array.isArray(rows) ? rows : []).filter((t) => t && t.id).map((t) => [t.id, t]));
  return ids.map((id) => byId.get(id)).filter(Boolean);
}
/** A folder's own tracks, in folder order (the Library shows them as one
 *  list).  ``live()`` false: the list was left — no further page is asked. */
export async function folderRows(path, live = () => true) {
  const out = [];
  for (let off = 0; out.length < WHOLE_MAX;) {
    const q = new URLSearchParams({ path, recursive: 'false', offset: String(off), limit: '1000', fields: 'list' });
    const j = await _json(`/api/fstree/tracks-with-meta?${q}`);
    if (!live()) return out;
    const page = Array.isArray(j) ? j : (j && Array.isArray(j.tracks) ? j.tracks : []);
    out.push(...page.filter((t) => t && t.id));
    off += page.length;
    const total = j && !Array.isArray(j) && typeof j.total === 'number' ? j.total : null;
    if (!page.length || page.length < 1000 || (total != null && off >= total)) break;
  }
  return out;
}
/** A ranking read whole: History, Most played, Top rated. */
export async function smartRows(key, live = () => true) {
  if (key === 'history') {
    const ids = historyIds(await _json('/api/smart/history?limit=200'));
    return live() ? _batch(ids) : [];
  }
  const rows = await _json(`/api/smart/${key === 'top-rated' ? 'top-rated' : 'most-played'}?limit=500&fields=list`);
  return (Array.isArray(rows) ? rows : []).filter((t) => t && t.id);
}

// ── The view ──────────────────────────────────────────────────────────────

const PREDS = { pianoOffered, voicesKind };
const GLYPH = { folder: '\uD83D\uDCC1', composer: '\uD83C\uDFBC', album: '\uD83D\uDCBF' };
const el = (tag, cls, text) => {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
};

/** Mount Home into ``host`` (#lib-home).  ``env``:
 *    scroller        the Library's scroller (the view section)
 *    toast(msg, kind), showSheet, sheetOpen, navigate(view, then)
 *    gctx            the track sheet's context ({player, toast, showSheet})
 *    open(target)    the Library opens a level ({view: album | composer |
 *                    search | whole, …}); its Back shows Home again
 *    onScope(scope)  optional: the shown scope changed
 *    allTracks()     the error state's "All Tracks" key
 *    shown()         Home is what the Library shows (and the Library is shown)
 *  → {show({restore}), hide(), state(), restore(st), reselect(), refresh(),
 *     markDirty(), get visible, get scope, get shelves}.  ``state()``:
 *  {scrollTop, rows: {id: shelf state}} — what Back hands to show(). */
export function mountHome(host, env) {
  host.classList.add('m-home');
  host.setAttribute('role', 'region');
  host.setAttribute('aria-label', 'Home');
  host.innerHTML = '';
  const hello = el('div', 'm-home-hello');
  const helloText = el('div', 'm-home-hello-text');
  const greetEl = el('p', 'm-home-greet');
  const subEl = el('p', 'm-home-sub');
  helloText.append(greetEl, subEl);
  const scopeEl = el('div', 'm-home-scope');
  scopeEl.setAttribute('role', 'radiogroup');
  scopeEl.setAttribute('aria-label', 'Show on Home');
  scopeEl.hidden = true;
  hello.append(helloText, scopeEl);
  const resumeEl = el('div', 'm-home-resume');
  resumeEl.hidden = true;
  const leadEl = el('div', 'm-home-lead');
  const noticeEl = el('div', 'm-home-notices');
  const warmEl = el('p', 'm-home-warming', 'Getting the library ready\u2026 more rows in a moment.');
  warmEl.hidden = true;
  const rowsEl = el('div', 'm-home-rows');
  rowsEl.dataset.sbShelves = '';
  const fillsEl = el('div', 'm-home-fills');
  const errEl = el('div', 'm-home-error');
  errEl.hidden = true;
  host.append(hello, resumeEl, leadEl, noticeEl, warmEl, rowsEl, fillsEl, errEl);

  let payload = null;          // the reply drawn
  let page = null;             // its buildPage()
  let readAt = 0;              // when it was read
  let dirty = false;           // a play / a rating / a preference since
  let reqGen = 0;              // a newer request drops an older answer
  let warmTries = 0, warmTimer = 0;
  let startHidden = false;     // "Hide" pressed here (the server leaves the row out from then on)
  // The scope switch (as the desktop's, home.js; ../../view_scope.js
  // scopeSaver): the scope picked is shown at once and saved
  // (``home_scope``) when a read of it lands — whichever read; a failed read
  // while it is unsaved puts the switch and the rows back.
  const saver = scopeSaver((s) => fetch('/api/me/prefs', {
    method: 'PUT', headers: { 'Content-Type': 'application/json' }, credentials: 'same-origin',
    body: JSON.stringify({ home_scope: s }),
  }).then((r) => r.ok));
  const scopeNow = () => saver.want || (page && page.scope) || null;
  const byScope = new Map();   // scope → its last reply (the switch repaints from it at once)
  const shelves = new Map();   // row id → shelf controller
  const rowViews = new Map();  // row id → its latest row view (the callbacks read it)
  let visible = false;
  let offerTrack = null;       // the offered queue's current entry (a meta/batch row)
  let offerAsked = null;

  // ── reading ──
  let loading = false;          // a read in flight (a second show() asks no second one)
  async function load({ scope = null, quiet = false } = {}) {
    const gen = ++reqGen;
    clearTimeout(warmTimer);
    loading = true;
    if (!payload && !quiet) host.classList.add('is-loading');
    try {
      const p = await _json(homeUrl(new Date(), { scope, n: SHELF_N.phone }));
      if (gen !== reqGen) {
        // (overtaken: not drawn — a reply of the scope asked for still saves
        // the switch, and is kept for it)
        if (p && typeof p === 'object' && p.scope) { byScope.set(p.scope, p); saver.landed(scope, p.scope); }
        return;
      }
      take(p, scope);
    } catch (err) {
      if (gen !== reqGen) return;
      console.error('Home load failed', err);
      const back = saver.failed();
      rowsEl.removeAttribute('aria-busy');
      if (back != null) {             // (a scope switch: back to what was shown, and say why)
        if (byScope.get(back)) payload = { ...byScope.get(back) };
        paint();
        env.onScope?.(back);
        env.toast('Couldn\u2019t switch \u2014 check the connection.', 'error');
      } else if (!payload) showError();
      else if (!quiet) env.toast('Couldn\u2019t update Home \u2014 check the connection.', 'error');
    } finally {
      if (gen === reqGen) { host.classList.remove('is-loading'); loading = false; }
    }
  }
  function take(p, asked = null) {
    payload = p && typeof p === 'object' ? p : {};
    readAt = Date.now();
    dirty = false;
    if (payload.scope) byScope.set(payload.scope, payload);
    saver.landed(asked, payload.scope);
    rowsEl.removeAttribute('aria-busy');
    errEl.hidden = true;
    paint();
    if (payload.warming && warmTries < WARM_RETRY_MAX) {
      warmTries++;
      warmTimer = setTimeout(() => load({ scope: scopeNow(), quiet: true }), WARM_RETRY_MS);
    } else if (!payload.warming) warmTries = 0;
  }
  function showError() {
    for (const c of shelves.values()) c.destroy();
    shelves.clear();
    [hello, leadEl, noticeEl, warmEl, fillsEl].forEach((e) => { e.hidden = true; });
    paintResume();                    // (an offer taken meanwhile still has its card)
    const t = el('p', 'm-home-error-text', ERROR_TEXT.title);
    const again = el('button', 'm-key', ERROR_TEXT.retry);
    again.type = 'button';
    again.addEventListener('click', () => { errEl.hidden = true; load(); });
    const all = el('button', 'm-key', ERROR_TEXT.fallback);
    all.type = 'button';
    all.addEventListener('click', () => env.allTracks());
    const keys = el('div', 'm-home-error-keys');
    keys.append(again, all);
    errEl.replaceChildren(t, keys);
    errEl.hidden = false;
  }

  // ── painting ──
  function paint() {
    if (!payload) return;
    hello.hidden = false;
    leadEl.hidden = false;
    page = buildPage(payload, { shell: 'phone', now: new Date(), user: Auth.user, isAdmin: !!Auth.isAdmin,
                                preds: PREDS, startHidden, n: SHELF_N.phone });
    greetEl.textContent = page.greeting;
    subEl.textContent = page.subline;
    paintScope(page.scopeSwitch);
    paintLead(page.lead);
    paintNotices(page.notices);
    warmEl.hidden = !page.warming || warmTries >= WARM_RETRY_MAX;
    paintRows(page.rows);
    fillsEl.replaceChildren(...page.fills.map((t) => el('p', 'm-home-fill', t)));
    fillsEl.hidden = !page.fills.length;
    paintResume();
  }

  function paintScope(sw) {
    scopeEl.hidden = !sw.shown;
    if (!sw.shown) { scopeEl.replaceChildren(); return; }
    const want = scopeNow();
    const keys = sw.keys.map((k0) => {
      // (the scope asked for: shown while its reply is under way)
      const k = want ? { ...k0, checked: k0.scope === want } : k0;
      const b = el('button', 'm-home-scope-key');
      b.type = 'button';
      b.setAttribute('role', 'radio');
      b.setAttribute('aria-checked', String(k.checked));
      const short = SCOPE_SHORT[k.scope] || k.label, full = scopeLabel(k.scope);
      b.setAttribute('aria-label', `${short}${full && full !== short ? ` (${full})` : ''}, ${countNoun(k.count, 'tune')}`);
      b.tabIndex = k.checked ? 0 : -1;
      b.dataset.scope = k.scope;
      b.classList.toggle('on', k.checked);
      b.append(el('span', 'm-home-scope-lamp'), el('span', 'm-home-scope-word', SCOPE_SHORT[k.scope] || k.label));
      return b;
    });
    const had = scopeEl.contains(document.activeElement);
    scopeEl.replaceChildren(...keys);
    // (a repaint — the reply came — keeps the keyboard on the switch)
    if (had) scopeEl.querySelector('[aria-checked="true"]')?.focus({ preventScroll: true });
  }
  scopeEl.addEventListener('click', (e) => {
    const b = e.target.closest('[data-scope]');
    if (b) setScope(b.dataset.scope, true);
  });
  scopeEl.addEventListener('keydown', (e) => {
    const keys = [...scopeEl.querySelectorAll('[data-scope]')];
    const i = keys.indexOf(document.activeElement);
    if (i < 0) return;
    let j = null;
    if (e.key === 'ArrowRight' || e.key === 'ArrowDown') j = (i + 1) % keys.length;
    else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') j = (i - 1 + keys.length) % keys.length;
    else if (e.key === 'Home') j = 0;
    else if (e.key === 'End') j = keys.length - 1;
    if (j == null) return;
    e.preventDefault();
    e.stopPropagation();
    setScope(keys[j].dataset.scope, true);
  });
  function setScope(s, focus = false) {
    const scope = normScope(s);
    if (!scope || !payload || scope === scopeNow()) return;
    // at once from what this scope showed last; a scope not read yet keeps
    // the shelves on screen until its reply (no empty page, no jump)
    const kept = byScope.get(scope);
    saver.pick(scope, { cached: !!kept, shown: scopeNow() });
    if (kept) { payload = { ...kept }; rowsEl.removeAttribute('aria-busy'); }
    else rowsEl.setAttribute('aria-busy', 'true');
    dirty = true;                     // (hidden before a read lands: the next show reads it)
    paint();
    if (focus) scopeEl.querySelector(`[data-scope="${scope}"]`)?.focus({ preventScroll: true });
    load({ scope, quiet: true });     // (a reply under way for another scope: dropped)
    env.onScope?.(scope);
  }

  function paintLead(lead) {
    leadEl.replaceChildren(...lead.filter((k) => k.id === 'shuffle').map((k) => {
      const b = el('button', 'm-key m-home-lead-key');
      b.type = 'button';
      b.dataset.lead = k.id;
      const g = el('span', 'm-home-glyph', '\u21C4');
      g.setAttribute('aria-hidden', 'true');
      b.append(g, el('span', null, k.label));
      b.addEventListener('click', () => shuffle(k.src, b));
      return b;
    }));
    leadEl.hidden = !leadEl.children.length;
  }

  // D9's one-time "Home is the new start page" (``env.newHomeNotice``, known
  // at the landing): drawn first, until its × is pressed; shown once per
  // browser (open_on.js sb_home_notice — marked when first drawn, as the
  // desktop).  Redrawn only when the list changes (a re-read keeps focus).
  // (``env.newHomeNotice``: a boolean, or ``(plays) => boolean`` asked once
  // with the first reply's play count — views/library.js)
  let newNotice = typeof env.newHomeNotice === 'function' ? 'ask' : !!env.newHomeNotice;
  let noticeSig = null;
  function paintNotices(list) {
    const all = [...list];
    if (newNotice === 'ask') {
      try { newNotice = !!env.newHomeNotice(payload && payload.plays); } catch (_) { newNotice = false; }
    }
    if (newNotice) {
      if (newNotice === true) { markHomeNoticeShown(); newNotice = 'shown'; }
      all.unshift({ id: 'new_home', text: newHomeNotice('phone'), dismiss: true });
    }
    const sig = JSON.stringify(all);
    noticeEl.hidden = !all.length;
    if (sig === noticeSig) return;
    noticeSig = sig;
    noticeEl.replaceChildren(...all.map((n) => {
      const box = el('div', 'm-home-notice');
      box.dataset.notice = n.id;
      if (n.title) box.appendChild(el('p', 'm-home-notice-title', n.title));
      box.appendChild(el('p', 'm-home-notice-text', n.text));
      if (n.dismiss) {
        box.classList.add('has-close');
        const x = el('button', 'm-home-notice-close', '\u00d7');
        x.type = 'button';
        x.setAttribute('aria-label', 'Dismiss');
        x.addEventListener('click', () => {
          newNotice = false;
          noticeSig = null;
          const next = box.nextElementSibling;
          box.remove();
          noticeEl.hidden = !noticeEl.children.length;
          // (the keyboard goes on: the next notice, else the lead key)
          (next?.querySelector('button') || leadEl.querySelector('button'))?.focus({ preventScroll: true });
        });
        box.appendChild(x);
      }
      return box;
    }));
  }

  // ── the resume card ──
  function paintResume() {
    const facts = resumeFacts(Player, offerTrack);
    if (facts.offer && facts.offer.currentId && !facts.offerTrack && offerAsked !== facts.offer.currentId) {
      const id = facts.offer.currentId;
      offerAsked = id;
      _batch([id]).then((rows) => { if (rows[0]) { offerTrack = rows[0]; paintResume(); } })
        .catch(() => { if (offerAsked === id) offerAsked = null; });
    }
    const st = resumeState(facts);
    const wasFocused = resumeEl.contains(document.activeElement);
    resumeEl.hidden = !st;
    if (!st) {
      resumeEl.replaceChildren();
      delete resumeEl.dataset.state;
      if (wasFocused) leadEl.querySelector('button')?.focus({ preventScroll: true });
      return;
    }
    resumeEl.dataset.state = st.state;
    const art = el('div', 'm-home-resume-art');
    art.setAttribute('aria-hidden', 'true');
    const t = st.state === 'offer' ? (facts.offerTrack || null) : facts.cuedTrack;
    art.append(el('span', 'm-home-ph', artPlaceholderEmoji(t || {})));
    const src = t && t.id ? freshArt(staticArtUrl(t.cover_art) || `/api/art/${encodeURIComponent(t.id)}/sm.jpg?fallback=none`) : null;
    if (src) {
      const img = new Image();
      img.alt = '';
      img.decoding = 'async';
      img.onload = () => { if (img.naturalWidth) img.classList.add('loaded'); };
      img.onerror = () => img.remove();
      img.src = src;
      art.append(img);
    }
    const body = el('div', 'm-home-resume-body');
    const k = el('p', 'm-home-resume-kicker', st.kicker);
    const ti = el('p', 'm-home-resume-title', st.title);
    const sub = el('p', 'm-home-resume-sub', [st.sub, st.leftText].filter(Boolean).join(' \u00b7 '));
    const bar = el('div', 'm-home-resume-bar');
    bar.setAttribute('role', 'progressbar');
    bar.setAttribute('aria-label', 'Position');
    bar.setAttribute('aria-valuemin', '0');
    bar.setAttribute('aria-valuemax', '100');
    if (Number(st.duration) > 0) bar.setAttribute('aria-valuenow', String(Math.round((st.progress || 0) * 100)));
    bar.setAttribute('aria-valuetext', st.valueText);
    const fill = el('b');
    fill.style.width = `${Math.round((st.progress || 0) * 1000) / 10}%`;
    bar.append(fill);
    const acts = el('div', 'm-home-resume-acts');
    const key = el('button', 'm-key m-home-resume-key');
    key.type = 'button';
    key.setAttribute('aria-label', `Resume ${st.title}`);
    const g = el('span', 'm-home-glyph', '\u25B6\uFE0E');
    g.setAttribute('aria-hidden', 'true');
    key.append(g, el('span', null, 'Resume'));
    key.addEventListener('click', () => resume(st.action, key));
    acts.append(key);
    if (st.moreText) acts.append(el('span', 'm-home-resume-more', st.moreText));
    body.append(k, ti, sub, bar, acts);
    resumeEl.setAttribute('role', 'group');
    resumeEl.setAttribute('aria-label', st.state === 'offer' ? 'Resume the queue from another device' : 'Resume the queue');
    const hadFocus = resumeEl.contains(document.activeElement);
    resumeEl.replaceChildren(art, body);
    if (hadFocus) key.focus({ preventScroll: true });
  }
  function resume(action, key) {
    if (action === 'resume-offer') {
      key.setAttribute('aria-busy', 'true');
      let p;
      try { p = Player.resumeQueueOffer({ play: true }); } catch (_) { p = Promise.resolve('none'); }
      Promise.resolve(p).then((res) => {
        if (res === 'none' && !Player.cuedTrack) env.toast('That queue can\u2019t be resumed any more.');
      }).catch(() => {}).finally(() => { key.removeAttribute('aria-busy'); paintResume(); });
      return;
    }
    try { Player.playPause(); } catch (_) { /* the mini player still has ▶ */ }
  }
  // (what the card shows follows the player: an offer taken or gone, a queue
  // cued or started)
  const _repaintResume = () => paintResume();
  Player.on('queueoffer', _repaintResume);
  Player.on('cue', _repaintResume);
  Player.on('queuechange', _repaintResume);
  Player.on('statechange', _repaintResume);
  Player.on('trackchange', (t) => {
    _repaintResume();
    const id = ('nowPlayingId' in Player) ? Player.nowPlayingId : Player.currentTrackId;
    for (const c of shelves.values()) c.setPlaying(id || null);
    if (t) dirty = true;                       // (a play: Recent and the rankings move)
  });

  // ── the rows ──
  function paintRows(rows) {
    const want = new Set(rows.map((r) => r.id));
    for (const [id, c] of shelves) if (!want.has(id)) { c.destroy(); shelves.delete(id); rowViews.delete(id); }
    const playing = ('nowPlayingId' in Player) ? Player.nowPlayingId : Player.currentTrackId;
    rows.forEach((v, i) => {
      rowViews.set(v.id, v);
      const seeAll = v.seeAll && v.more ? { label: v.more.label } : null;
      let c = shelves.get(v.id);
      if (!c) {
        c = createShelf({
          id: v.id, title: v.title, hint: v.hint, more: v.more, items: v.items, seeAll, snap: 'mandatory',
          renderCard,
          onActivate: (view) => act(v.id, view),
          onPlay: (view) => play(v.id, view),
          onMenu: (view) => menu(v.id, view),
          onMore: () => more(v.id),
          coverUrl,
          headerExtra: v.hide ? hideKey : undefined,
        });
        shelves.set(v.id, c);
      } else {
        c.update(v.items, { title: v.title, hint: v.hint, more: v.more, seeAll });
      }
      c.setPlaying(playing || null);
      if (rowsEl.children[i] !== c.el) rowsEl.insertBefore(c.el, rowsEl.children[i] || null);
    });
  }
  function hideKey(extra) {
    const b = el('button', 'm-home-hide', 'Hide');
    b.type = 'button';
    b.setAttribute('aria-label', 'Hide Start here');
    b.addEventListener('click', () => {
      startHidden = true;
      dirty = true;
      const had = extra.contains(document.activeElement);
      paint();
      if (had) leadEl.querySelector('button')?.focus({ preventScroll: true });
      fetch('/api/me/prefs', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' }, credentials: 'same-origin',
        body: JSON.stringify({ home_start_hidden: true }),
      }).catch(() => {});
      env.toast('Start here is hidden.');
    });
    extra.append(b);
  }

  function coverUrl(view, bust) {
    if (view.coverId == null) return null;
    const t = view.k === 'track' && view.item ? view.item.track : null;
    const own = t && t.cover_art ? staticArtUrl(t.cover_art) : null;
    if (own) return own;
    const url = `/api/art/${encodeURIComponent(view.coverId)}/sm.jpg?fallback=none`;
    // (the phone's own art token — _common.js freshArt; ``bust``: the shelf's refresh)
    return bust ? `${url}&_t=${bust}` : freshArt(url);
  }

  function renderCard(view, card) {
    switch (view.k) {
      case 'tile': return renderTile(view, card);
      case 'start': return renderStart(view, card);
      case 'mix': case 'stream': case 'radio': return renderStation(view, card);
      default: break;
    }
    defaultCard(view, card);
    textPlay(card);
    const art = card.querySelector('[data-sb-cover]');
    const it = view.item || {};
    const glyph = view.k === 'track' ? artPlaceholderEmoji(it.track || {})
      : view.k === 'album' ? artPlaceholderEmoji({ format: it.format || '' }) || GLYPH.album
      : GLYPH[view.k] || '\uD83C\uDFB5';
    if (art) art.prepend(el('span', 'm-home-ph', glyph));
  }
  // (U+FE0E: ▶ drawn as text in the key's colour — iOS shows it as an emoji)
  function textPlay(card) {
    const p = card.querySelector('[data-sb-play]');
    if (p) p.textContent = '\u25B6\uFE0E';
  }
  function renderStation(view, card) {
    defaultCard(view, card);
    textPlay(card);
    const art = card.querySelector('.sb-card-art');
    art.removeAttribute('data-sb-cover');      // (drawn, no cover to ask)
    const face = el('div', 'm-home-station');
    if (view.k === 'mix' || view.k === 'radio') {
      const m = view.k === 'mix' ? mixArt(view.item.key) : stationArt(view.item);
      art.dataset.tone = m.tone;
      face.append(el('span', 'm-home-station-big', m.big), el('span', 'm-home-station-small', m.small));
    } else {
      art.dataset.tone = 'live';
      face.append(el('span', 'm-home-station-big', view.title),
                  el('span', 'm-home-station-small', String((view.item.station || {}).tags || '').split(',')[0].trim().toUpperCase()));
    }
    art.prepend(face);
  }
  function renderTile(view, card) {
    card.dataset.tile = view.tileId || '';
    const main = el('button', 'sb-card-main m-home-disc');
    main.type = 'button';
    main.dataset.sbMain = '';
    main.setAttribute('aria-label', view.label);
    main.append(el('span', 'sb-card-kicker', view.kicker), el('span', 'sb-card-title', view.title),
                el('span', 'sb-card-sub', view.sub));
    const play = el('button', 'sb-card-play', '\u25B6\uFE0E');
    play.type = 'button';
    play.dataset.sbPlay = '';
    play.setAttribute('aria-label', `Play ${view.kicker}`);
    card.append(main, play);
  }
  function renderStart(view, card) {
    card.dataset.start = view.startId || '';
    const vis = el('div', 'm-home-start-vis');
    vis.setAttribute('aria-hidden', 'true');
    vis.dataset.draw = view.startId;
    drawStart(vis, view.startId);
    if (view.tag) vis.append(el('span', `m-home-start-tag${view.tag === 'LIVE' ? ' is-live' : ''}`, view.tag));
    const main = el('button', 'sb-card-main m-home-start-main');
    main.type = 'button';
    main.dataset.sbMain = '';
    main.setAttribute('aria-label', view.label);
    main.append(el('span', 'sb-card-title', view.title), el('span', 'sb-card-sub m-home-start-sub', view.sub));
    card.append(vis, main);
  }
  // The tiles' static drawings (no motion: nothing for the viz settings).
  function drawStart(vis, id) {
    if (id === 'piano' || id === 'voices') {
      // three SID voices, the middle one muted — as Now Playing's meters
      const v = el('div', 'm-home-vox');
      [[70, 'V1'], [12, 'V2'], [52, 'V3']].forEach(([h, l], i) => {
        const col = el('span', 'm-home-vox-col');
        const m = el('span', `m-home-vox-m${i === 1 ? ' off' : ''}`);
        m.style.height = `${h}%`;
        col.append(m, el('span', 'm-home-vox-l', l));
        v.append(col);
      });
      vis.append(v);
    } else if (id === 'pattern') {
      const p = el('div', 'm-home-pat');
      ['00 C-3 01 A0F  --- .. ...', '01 ... .. ...  E-3 02 ...', '02 G-3 01 ...  --- .. C20', '03 ... .. A04  C-4 02 ...']
        .forEach((line, i) => p.append(el('span', i === 2 ? 'hi' : null, line)));
      vis.append(p);
    } else if (id === 'scene_radio') {
      const w = el('div', 'm-home-wave');
      [12, 26, 42, 22, 52, 30, 18, 38, 24].forEach((h) => { const b = el('i'); b.style.height = `${h}px`; w.append(b); });
      vis.append(w);
    } else {
      vis.append(el('span', 'm-home-big', id === 'winners' ? '\uD83C\uDFC6' : id === 'own' ? '\uD83D\uDCC1' : '\uFF0B'));
    }
  }

  // ── acting ──
  let openedFrom = null;        // the card that opened the level shown now (Back focuses it)
  function act(rowId, view) {
    if (tapAction(view) === 'open') { open(view, rowId); return; }
    play(rowId, view);
  }
  function open(view, rowId = null) {
    const t = openTarget(view.item);
    if (!t) return;
    openedFrom = { key: view.key, row: rowId };
    if (t.view === 'folder') {
      // (the Library opens it in Folders; ``whole`` — the folder's own tracks
      // as a list — where no music folder holds it)
      const label = t.name || t.path.split('/').filter(Boolean).pop() || 'Folder';
      env.open({ ...t, key: view.key,
                 whole: { view: 'whole', label, load: (live) => folderRows(t.path, live), count: t.count, key: view.key } });
    } else env.open({ ...t, key: view.key });
  }
  function more(rowId) {
    const v = rowViews.get(rowId);
    openedFrom = null;
    const m = moreTarget(v && v.row ? v.row.more : null);
    if (!m) return;
    if (m.kind === 'tab') { env.navigate(m.view); return; }
    if (m.kind === 'search') {
      env.open({ view: 'search', label: v.title, q: m.q, sort: m.sort });
      return;
    }
    const label = v.more && v.more.label ? v.more.label : v.title;
    env.open({ view: 'whole', label, load: (live) => smartRows(m.key, live),
               emptyText: m.key === 'top-rated' ? 'No rated tracks yet.' : 'Nothing played yet.' });
  }
  // → true once the shuffle started
  async function shuffle(src, key) {
    if (!src) return false;
    key?.setAttribute('aria-busy', 'true');
    try {
      const ok = await Player.playSource(src, { shuffle: true });
      if (ok) {
        const total = Player.queueSource?.total ?? src.total;
        env.toast(`Shuffling ${typeof total === 'number' && total > 0 ? countNoun(total, 'track') : 'every track'} \u00b7 ${src.label || 'Home'}`);
        return true;
      }
      if (ok === false && !Player.lastStartAllOffline) env.toast('Couldn\u2019t start shuffle \u2014 try again.', 'error');
      return false;
    } catch (_) {
      env.toast('Couldn\u2019t start shuffle \u2014 try again.', 'error');
      return false;
    } finally { key?.removeAttribute('aria-busy'); }
  }
  let playGen = 0;              // a later ▶ wins over a read still under way
  async function play(rowId, view) {
    const v = rowViews.get(rowId);
    if (!v) return;
    const gen = ++playGen;
    const latest = () => gen === playGen;
    const plan = playPlan(v.row, view, { shell: 'phone', preds: PREDS });
    try {
      switch (plan.do) {
        case 'queue': Player.setQueue(plan.tracks, plan.index); return;
        case 'source': {
          const ok = await Player.playSource(plan.src, { offset: plan.offset, explicit: plan.explicit !== false });
          if (ok === false && !Player.lastStartAllOffline) env.toast('Couldn\u2019t start playback \u2014 try again.', 'error');
          return;
        }
        case 'shuffle': await shuffle(plan.src); return;
        case 'album': {
          const params = new URLSearchParams({ album: plan.album, order: 'album', fields: 'list', limit: '2000' });
          if (plan.album_artist) params.set('album_artist', plan.album_artist);
          else if (plan.artist) params.set('artist', plan.artist);
          const rows = await _json(`/api/search/filter?${params}`);
          if (!latest()) return;
          if (Array.isArray(rows) && rows.length) Player.setQueue(rows, 0);
          else env.toast('No tracks found for this album.');
          return;
        }
        case 'folder': {
          const rows = await folderRows(plan.path, latest);
          if (!latest()) return;
          if (rows.length) Player.setQueue(rows, 0); else env.toast('No tracks in this folder.');
          return;
        }
        case 'ids': {
          const rows = await _batch(plan.ids);
          if (!latest()) return;
          if (rows.length) Player.setQueue(rows, 0); else env.toast('Those tunes are no longer in the library.');
          return;
        }
        case 'station': await startStation(plan.station, env.toast); return;
        case 'radio': {
          // (the page's one session — radio_session.js: made here if the
          // page hasn't made it yet, the same one otherwise)
          const ok = await initRadioSession({ player: Player }).start({ ...plan.radio, origin: 'user' });
          if (!latest()) return;
          if (ok === false) env.toast(`Couldn\u2019t start ${plan.radio.label || 'the radio'} \u2014 try again.`, 'error');
          else if (ok) env.toast(`Radio: ${plan.radio.label}`);
          return;
        }
        case 'start': return start(plan);
        default: return;
      }
    } catch (err) {
      console.error('Home play failed', err);
      if (latest()) env.toast('Couldn\u2019t start playback \u2014 try again.', 'error');
    }
  }
  // Start here (D5): the tune plays and Now Playing opens; the station tunes
  // in (Now Playing shows it too); a query is shuffled; Add your music shows
  // the phone's Settings (its Music Folders list; adding is the desktop's).
  async function start(plan) {
    if (plan.start === 'add_music') { env.navigate('settings'); return; }
    if (plan.track) {
      Player.setQueue([plan.track], 0, { oneOff: true });   // (on its own: no autoplay after it)
      env.navigate('nowplaying');
      return;
    }
    if (plan.station) {
      env.navigate('nowplaying');
      await startStation(plan.station, env.toast);
      return;
    }
    if (plan.src && await shuffle(plan.src)) env.navigate('nowplaying');
  }
  function menu(rowId, view) {
    if (env.sheetOpen && env.sheetOpen()) return;   // (a long press and its contextmenu: one sheet)
    if (view.k === 'track' && view.item && view.item.track) {
      dirty = true;                   // (its Rate / Add to playlist may move Top rated: read again when shown)
      env.showSheet({ title: view.title || 'Track', actions: trackActions(view.item.track, env.gctx) });
      return;
    }
    if (tapAction(view) === 'open') {
      env.showSheet({ title: view.title || '', actions: [
        { label: '\u25B6\uFE0E Play', onSelect: () => play(rowId, view) },
        { label: '\u203A Open', onSelect: () => afterSheet(() => open(view, rowId)) },
      ] });
    }
  }

  // An action of the sheet that opens a level: the sheet's history entry is
  // being taken out (app.js hideSheet → history.back(), answered later) — the
  // Library's own entry goes in after that Back, never under it.
  function afterSheet(fn) {
    let st = null;
    try { st = history.state; } catch (_) { /* no history */ }
    if (!(st && st.sbSheet)) { fn(); return; }
    let done = false;
    const go = () => {
      if (done) return;
      done = true;
      window.removeEventListener('popstate', go);
      clearTimeout(timer);
      setTimeout(fn, 0);                // (after every popstate handler of that Back)
    };
    window.addEventListener('popstate', go);
    const timer = setTimeout(go, 1000);
  }

  // ── long press (touch: no drag on the phone) ──
  let press = null, swallowUntil = 0;
  rowsEl.addEventListener('pointerdown', (e) => {
    if (e.button !== 0 && e.pointerType === 'mouse') return;
    const card = e.target.closest('.sb-card');
    if (!card || card.classList.contains('sb-see-all') || !rowsEl.contains(card)) return;
    const row = card.closest('.sb-row');
    const ctl = row ? shelves.get(row.dataset.row) : null;
    if (!ctl) return;
    const i = ctl.cards.indexOf(card);
    const view = ctl.views[i];
    if (!view) return;
    clearTimeout(press?.timer);
    press = { x: e.clientX, y: e.clientY, id: e.pointerId, timer: setTimeout(() => {
      press = null;
      swallowUntil = performance.now() + 900;     // (the release's click is not a tap)
      menu(row.dataset.row, view);
    }, LONG_PRESS_MS) };
  });
  const endPress = () => { if (press) { clearTimeout(press.timer); press = null; } };
  rowsEl.addEventListener('pointermove', (e) => {
    if (press && e.pointerId === press.id && Math.hypot(e.clientX - press.x, e.clientY - press.y) > PRESS_SLOP) endPress();
  });
  rowsEl.addEventListener('pointerup', endPress);
  rowsEl.addEventListener('pointercancel', endPress);
  rowsEl.addEventListener('scroll', endPress, true);
  rowsEl.addEventListener('click', (e) => {
    if (performance.now() < swallowUntil) { swallowUntil = 0; e.stopPropagation(); e.preventDefault(); }
  }, true);

  // ── keeping fresh ──
  let rereadTimer = 0;
  document.addEventListener('soniqboom:catalogue-changed', () => {
    clearTimeout(rereadTimer);
    rereadTimer = setTimeout(() => { if (visible && env.shown()) load({ scope: scopeNow(), quiet: true }); else dirty = true; }, REREAD_MS);
  });
  document.addEventListener('soniqboom:availability-changed', () => {
    if (visible && env.shown()) load({ scope: scopeNow(), quiet: true }); else dirty = true;
  });
  document.addEventListener('sb:m-playlists-changed', () => { dirty = true; });   // (a playlist made or added to)
  document.addEventListener('soniqboom:art-changed', (e) => {
    const d = (e && e.detail) || {};
    for (const c of shelves.values()) c.refreshCovers(d.id && !d.missing ? [String(d.id)] : null);
  });

  // ── the Library's calls ──
  function state() {
    const rows = {};
    for (const [id, c] of shelves) rows[id] = c.state();
    const st = { scrollTop: env.scroller.scrollTop, rows };
    if (openedFrom) { st.opened = openedFrom.key; st.openedRow = openedFrom.row; }
    return st;
  }
  function restore(st) {
    if (!st) return;
    for (const [id, c] of shelves) { c.layout(); if (st.rows && st.rows[id]) c.restore(st.rows[id]); }
    env.scroller.scrollTop = st.scrollTop || 0;
    // Back from a level a card opened: the focus goes back to that card (its
    // shelf keeps the offset restored above — the card was in view)
    if (st.opened != null) {
      const row = st.openedRow != null ? shelves.get(st.openedRow) : null;
      const left = row ? row.shelf.scrollLeft : 0;
      const top = env.scroller.scrollTop;
      if (row && row.focusKey(st.opened)) {
        // (focusing scrolls the card's row into view: the places as they were)
        if (row.shelf.scrollLeft !== left) row.shelf.scrollLeft = left;
        if (env.scroller.scrollTop !== top) env.scroller.scrollTop = top;
      }
    }
  }
  function show({ restore: st = null } = {}) {
    host.hidden = false;
    visible = true;
    if (!payload) { if (!loading) load(); return; }
    for (const c of shelves.values()) c.layout();
    paintResume();
    if (st) restore(st);
    openedFrom = null;                         // (used: Back is over)
    if (isStale(readAt, dirty)) load({ scope: scopeNow(), quiet: true });
  }
  function hide() {
    host.hidden = true;
    visible = false;
    clearTimeout(press?.timer);
    press = null;
  }
  function reselect() {
    try { env.scroller.scrollTo({ top: 0, behavior: 'smooth' }); } catch (_) { env.scroller.scrollTop = 0; }
  }

  return {
    show, hide, state, restore, reselect,
    refresh: () => load({ scope: scopeNow(), quiet: true }),
    markDirty: () => { dirty = true; },
    get visible() { return visible; },
    get scope() { return page ? page.scope : null; },
    get shelves() { return shelves; },
  };
}
