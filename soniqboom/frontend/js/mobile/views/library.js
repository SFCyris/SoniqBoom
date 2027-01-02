// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * library.js — Mobile Library view.
 *
 * Group chips: Home / All / Folders / Artists / Album Artists / Albums / Genres / Years.
 * - Home:               ./home.js (the start page: shelves); what a card opens
 *                       is a level under Home, and Back shows Home as it was.
 *                       The Library opens on Home unless Settings › Open on is
 *                       "The last list" (``libraryLanding``).
 * - All:                flat track list (paginated lazily on scroll).
 * - Folders:            the music folders → one folder per screen (its
 *                       subfolders, then its own tracks); see "Folders" below.
 * - Artists/Albums/etc: group list → tap → filtered track list.
 *
 * Going into a folder or a group puts one entry in the browser's history, so
 * the system Back (Android, Safari's edge swipe) goes up a level instead of
 * leaving the page (the desktop library does the same).  Back from a group's
 * tracks shows the group list as it was left — its rows, filter and scroll —
 * without reading it again (``groupSnap``).  The chip chosen last is kept on
 * the device (``sb_m_lib_chip``).
 *
 * A group list (Artists, Albums, Genres …) has a filter field under the chips
 * and, by name and long, an A–Z strip at the right edge (../lists.js).  A
 * list's tracks (All, a group's, a playlist's) are headed by Play / Shuffle;
 * an album's come in album order (disc, track number — ``order=album``), each
 * row with its number.  An album another view opens by one of its tracks
 * (Now Playing's "Go to album", a Search album row) is that one album, as the
 * desktop's Album link opens it (../lists.js ``albumOfTrack``).
 *
 * Track lists, group lists and a playlist's tracks are a pooled virtual list
 * (../../vlist.js): only the rows around the viewport exist, and one delegated
 * set of gesture listeners (tap / long-press / swipe) serves every row.
 */
import { Player } from '../../player.js';
import { attachRowGestures, attachListGestures, attachDragReorder } from '../gestures.js';
import { fmtDur, esc, trackActions, playlistEntry, countNoun, freshArt } from './_common.js';
import { askCoverWhenUseful, noteCoverShown, noteCoverGone } from '../../cover_status.js';
import { artPlaceholderEmoji, probeAdlibDurations, staticArtUrl, compoLabel } from '../../utils.js';
import { createVirtualList } from '../../vlist.js';
import { offlineKind, offlineBadge, Offline } from '../../offline.js';
import { healthBadge } from '../../health.js';
import { folderLabel, isArchiveFolder, rootKind, rootLabel, rootOf, levelsTo, parentsText, folderScope,
         folderMatcher, savePath, restorePath } from '../folders.js';
import { AZ_LETTERS, AZ_GROUPS, AZ_MIN_ROWS, indexForLetter, letterAt, filterItems,
         isMultiDisc, trackNumberLabel, albumOfTrack } from '../lists.js';
import { autoRetry, retryFocus } from '../nav.js';
import { mountHome } from './home.js';
import { readOpenOn, landing, homeNoticeDue } from '../../open_on.js';
import { scopedUrl, listInitial } from '../../view_scope.js';
import { scopeTrackParams, VIEW_KEYS } from '../../scope_key.js';
import { genreRows, genreToggleText, readShowAllGenres, saveShowAllGenres, GENRE_NAMES_PREF, readGenreNames,
         withNamesParam, namesSwitchText, namesSwitchShown, genreReplyRows } from '../../genre_list.js';

const countTracks = (n) => countNoun(n, 'track');   // "1 track", "2 tracks"

const PAGE_SIZE = 100;

// [m-landing] The chip the Library opens on: Home, or with Settings › Library
// › Open on = "The last list" (open_on.js) the chip kept on this device
// (``sb_m_lib_chip``; before it was kept, only Folders was —
// ``sb_m_folders.open``).  app.js asks it too before the Library mounts (the
// queue offer's place): one answer for both.
// [m-landing:begin] — tests/js/m_home.test.mjs runs this region as is
export const LIB_CHIPS = Object.freeze(['home', 'all', 'folders', 'artists', 'album_artists', 'albums', 'genres',
                                        'years', 'composers', 'games', 'platforms', 'parties', 'playlists']);
const _knownChip = (g) => LIB_CHIPS.includes(g);
/** The chip kept on this device (null: none) — what "The last list" opens. */
export function libraryKept(storage) {
  let kept = null, folders = null;
  try { kept = storage.getItem('sb_m_lib_chip'); } catch (_) { /* storage off */ }
  try { folders = JSON.parse(storage.getItem('sb_m_folders') || 'null'); } catch (_) { /* unreadable: none */ }
  return _knownChip(kept) ? kept : (folders && typeof folders === 'object' && folders.open ? 'folders' : null);
}
export function libraryLanding(storage) {
  return landing(readOpenOn(storage), libraryKept(storage), { home: 'home', known: _knownChip });
}
// [m-landing:end]

// [m-scope-lists:begin] — tests/js/m_scope_lists.test.mjs runs this region as is
// The View (My music / Online / All — the account's ``view_scope``, kept by
// scope_key.js) narrows All and the group lists, as on the desktop; a
// group's own tracks, Home, Folders, Playlists and Search are never narrowed.
const SCOPED_GROUPS = new Set(['artists', 'album_artists', 'albums', 'genres', 'years',
                               'composers', 'games', 'platforms', 'parties']);
/** The View key's words for ``scope``. */
export function viewKeyText(scope) {
  const k = VIEW_KEYS.find((x) => x.scope === scope);
  return `View: ${k ? k.label : 'All'}`;
}
/** Where the View key shows: 'head' (All, beside Play / Shuffle), 'filter'
 *  (a group list, beside its filter) or null (anywhere else, and while the
 *  account sees one kind of music — ``shown`` false). */
export function viewKeyPlace({ group, crumb = false, inFolder = false, shown = false }) {
  if (!shown || crumb || inFolder) return null;
  if (group === 'all') return 'head';
  return SCOPED_GROUPS.has(group) ? 'filter' : null;
}
/** A group list's request: narrowed to ``scope``; the genres' with
 *  ``names=`` always (the "Games, groups, parties" switch: ``names``). */
export function groupListUrl(endpoint, group, scope, names = false) {
  const u = SCOPED_GROUPS.has(group) ? scopedUrl(endpoint, scope) : endpoint;
  return group === 'genres' ? withNamesParam(u, !!names) : u;
}
/** A group list's rows from its reply; the genres without the genres of one
 *  track unless ``showAll`` (genre_list.js), and what their keys need. */
export function groupReplyRowsOf(group, reply, showAll) {
  if (group !== 'genres') return { rows: Array.isArray(reply) ? reply : [], genre: null };
  const g = genreRows(genreReplyRows(reply), showAll);
  return { rows: g.rows, genre: { total: g.total, single: g.single, namesShown: namesSwitchShown(reply) } };
}
/** The A–Z key a row files under, in the server's letters-first order: its
 *  letter, '#' (the rows at the end) — another script's '~' (after Z, before
 *  the '#' rows: no key of its own). */
export function azKeyOf(name) {
  return listInitial(name) || '~';
}
// [m-scope-lists:end]

// The track the now-playing highlight shows: the current one, unless its start
// failed (nothing plays) — ``Player.nowPlayingId``; an older cached player.js:
// the current one.
function _nowPlayingId() {
  return ('nowPlayingId' in Player) ? Player.nowPlayingId : Player.currentTrackId;
}

export function mountLibrary(root, ctx) {
  // ── State ────────────────────────────────────────────────────────────
  let group   = 'all';        // 'home' | 'all' | 'artists' | 'album_artists' | 'albums' | 'genres' | 'years'
                              // | 'composers' | 'games' | 'platforms' | 'parties' | 'playlists'
                              // ('home': views/home.js; the levels it opens are crumbs under it)
  let crumb   = null;         // when set, we're inside a group → showing tracks
  let tracks  = [];
  // A loaded row → its position in the server's order when its page came.
  const _posOf = new WeakMap();
  let groupItems = [];        // the group list's rows shown (``groupAll`` through the filter)
  let groupAll   = [];        // the group list as the server sent it
  let gFilter    = '';        // the filter text over it
  // The group list left for one of its groups: {group, all, filter, scrollTop,
  // stale} — Back shows it again as it was (``stale``: the library changed
  // meanwhile — read again in place once shown).
  let groupSnap  = null;
  // A folder a Home card opened in Folders, while it or one below it shows:
  // {depth, snap (Home's state), prev (the Folders' stack before)} — Back at
  // that depth comes to Home again (openHomeFolder).
  let homeFolder = null;
  let crumbMulti = false;     // an album's page: on several discs (its numbers say the disc)
  let _errRetry  = null;      // what the error on screen's Try again runs
  let groupField = '';
  let offset  = 0;
  let exhausted = false;
  let loadingGen = -1;        // the view generation whose page is being fetched
  let viewGen = 0;            // bumped by every render(): late fetches of a left view are dropped
  // What the virtual list shows: 'tracks' (All / a group's tracks), 'groups',
  // 'pltracks' (a playlist's tracks), or null (the playlist list / nothing).
  let mode = null;
  let _gestureCleanups = [];
  let _dragCleanup     = null;

  // Folders (see "Folders" below).  ``fStack``: the open folders, the music
  // folder first; the last one is shown.  Each keeps what was read of it, so
  // Back shows a folder as it was, where it was scrolled.
  let fStack   = [];
  let fRoots   = null;           // the music folders: [{ path, hash, name, kind, status, catalogue, count }]
  const fHome  = { scrollTop: 0, from: null, restore: null };   // the Folders home's own place
  let fPending = null;           // folders kept on this device: opened once the roots are known
  let fLast    = null;           // the folders open when one was last opened (the home's Continue)
  let fLastPending = null;       // …as kept on this device, until the roots are known
  let fRootsAt = 0;              // when the music folders were read (their status ages)
  let fBusy    = false;          // a Play / Shuffle start in flight
  let shownLevel;                // the folder drawn (null: the Folders home; undefined: neither)

  const gctx = { player: Player, toast: ctx.toast, showSheet: ctx.showSheet };

  // ── DOM scaffold ─────────────────────────────────────────────────────
  root.innerHTML = `
    <div class="m-group-bar" id="lib-groups">
      <button class="m-group-chip"        data-g="home">Home</button>
      <button class="m-group-chip"        data-g="all">All</button>
      <button class="m-group-chip"        data-g="folders">Folders</button>
      <button class="m-group-chip"        data-g="artists">Artists</button>
      <button class="m-group-chip"        data-g="album_artists">Album Artists</button>
      <button class="m-group-chip"        data-g="albums">Albums</button>
      <button class="m-group-chip"        data-g="genres">Genres</button>
      <button class="m-group-chip"        data-g="years">Years</button>
      <button class="m-group-chip hidden" data-g="composers">Composers</button>
      <button class="m-group-chip hidden" data-g="games">Games</button>
      <button class="m-group-chip hidden" data-g="platforms">Platforms</button>
      <button class="m-group-chip hidden" data-g="parties">Parties</button>
      <button class="m-group-chip"        data-g="playlists">Playlists</button>
    </div>
    <div class="m-ffilter m-gfilter hidden" id="lib-gfilter">
      <input class="m-search-input" id="lib-gfilter-input" type="search" enterkeyhint="done"
             autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false"
             placeholder="Filter" aria-label="Filter this list">
      <span class="m-ffilter-count" id="lib-gfilter-count" aria-live="polite"></span>
      <button type="button" class="m-key m-view-key hidden" id="lib-view-g" aria-haspopup="dialog">View: All</button>
      <div class="m-gkeys hidden" id="lib-gkeys">
        <button type="button" class="m-key" id="lib-gsingle"></button>
        <button type="button" class="m-key m-key-lit" id="lib-gnames" aria-pressed="false"></button>
      </div>
    </div>
    <div class="m-az hidden" id="lib-az" role="group" aria-label="Jump to a letter">
      ${AZ_LETTERS.map((ch) => `<button type="button" class="m-az-letter" tabindex="-1" data-ch="${ch}" aria-label="${ch === '#' ? 'Numbers and signs' : ch}">${ch}</button>`).join('')}
      <span class="m-az-bubble" aria-hidden="true"></span>
    </div>
    <div class="m-lib-sticky" id="lib-sticky">
      <div class="m-crumb-bar hidden" id="lib-crumb">
        <button class="m-crumb-back" id="lib-back" aria-label="Back">←</button>
        <span class="m-crumb-text" id="lib-crumb-text"></span>
        <button class="m-crumb-back m-crumb-find hidden" id="lib-ffind" aria-label="Filter these folders"
                aria-pressed="false" aria-controls="lib-ffilter"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="M21 21l-5-5"/></svg></button>
      </div>
      <div class="m-ffilter hidden" id="lib-ffilter">
        <input class="m-search-input" id="lib-ffilter-input" type="search" enterkeyhint="done"
               autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false"
               placeholder="Filter folders" aria-label="Folder name">
        <span class="m-ffilter-count" id="lib-ffilter-count" aria-live="polite"></span>
      </div>
    </div>
    <div class="m-fhead hidden" id="lib-fhead">
      <div class="m-fhead-keys">
        <button class="m-key" id="lib-fplay">▶︎ <span>Play</span></button>
        <button class="m-key" id="lib-fshuf">⇄ <span>Shuffle</span></button>
        <button class="m-key" id="lib-fmore" aria-label="More for this folder">⋯</button>
        <button type="button" class="m-key m-view-key hidden" id="lib-view-h" aria-haspopup="dialog">View: All</button>
      </div>
      <div class="m-fhead-text" id="lib-fhead-text"></div>
    </div>
    <div id="lib-home" hidden></div>
    <ul class="m-list" id="lib-list"></ul>
    <div class="m-empty hidden" id="lib-empty">No tracks yet — add a folder in Settings on desktop.</div>
    <div class="m-loading hidden" id="lib-loading">Loading…</div>
  `;

  const groupBar  = root.querySelector('#lib-groups');
  const crumbBar  = root.querySelector('#lib-crumb');
  const crumbText = root.querySelector('#lib-crumb-text');
  const backBtn   = root.querySelector('#lib-back');
  const listEl    = root.querySelector('#lib-list');
  const emptyEl   = root.querySelector('#lib-empty');
  const loadEl    = root.querySelector('#lib-loading');
  const stickyEl  = root.querySelector('#lib-sticky');
  const findKey   = root.querySelector('#lib-ffind');
  const filterRow = root.querySelector('#lib-ffilter');
  const filterIn  = root.querySelector('#lib-ffilter-input');
  const filterNum = root.querySelector('#lib-ffilter-count');
  const headEl    = root.querySelector('#lib-fhead');
  const headPlay  = root.querySelector('#lib-fplay');
  const headShuf  = root.querySelector('#lib-fshuf');
  const headMore  = root.querySelector('#lib-fmore');
  const headText  = root.querySelector('#lib-fhead-text');
  const gFilterRow = root.querySelector('#lib-gfilter');
  const gFilterIn  = root.querySelector('#lib-gfilter-input');
  const gFilterNum = root.querySelector('#lib-gfilter-count');
  const azEl       = root.querySelector('#lib-az');
  const azBubble   = azEl.querySelector('.m-az-bubble');
  const homeEl     = root.querySelector('#lib-home');
  const viewKeyG   = root.querySelector('#lib-view-g');
  const viewKeyH   = root.querySelector('#lib-view-h');
  const gKeys      = root.querySelector('#lib-gkeys');
  const gSingle    = root.querySelector('#lib-gsingle');
  const gNames     = root.querySelector('#lib-gnames');
  const vs         = ctx.viewScope || null;    // (app.js: the page's View — scope_key.js)
  let genreMeta    = null;                     // the genres list's {total, single, namesShown}
  let groupRaw     = null;                     // the group list's reply (the genres': drawn again from it)
  let allScope     = {};                       // All's View params (scopeTrackParams): its list, count, queue

  // ── Virtual list ─────────────────────────────────────────────────────
  // The list starts below the (sticky) chip bar and the crumb bar; both are
  // read once per list shown, not per frame.  Inside a folder the chip bar
  // steps aside and the folder bar (with the filter under it) is what sticks.
  // A group list's filter row sticks under the chips (its top: their height).
  let listTop = 0, barH = 0;
  function measureChrome() {
    const chipsH = groupBar.offsetHeight;
    const gf = !gFilterRow.classList.contains('hidden');
    if (gf) gFilterRow.style.top = `${chipsH}px`;
    listTop = listEl.offsetTop;
    barH = inFolder() ? stickyEl.offsetHeight : chipsH + (gf ? gFilterRow.offsetHeight : 0);
    placeAz();
  }

  // One row shell for every kind of row; fillRow shows the parts a kind uses.
  function makeRow() {
    const row = document.createElement('div');
    row.className = 'm-row';
    row.innerHTML = `
      <div class="m-row-content">
        <div class="m-row-art"><span></span><img alt="" decoding="async"></div>
        <div class="m-row-meta"><div class="m-row-title"></div><div class="m-row-artist"></div></div>
        <span class="m-row-album"></span>
        <span class="m-row-artist m-row-trail"></span>
        <span class="m-row-chev" aria-hidden="true">›</span>
        <div class="m-row-handle">☰</div>
      </div>`;
    // No cover (204) / not decoded: the img stays transparent over the glyph.
    const img = row.querySelector('img');
    // (``img.__seenId``: the track of a row without an embedded cover —
    // remembered once it shows one, cover_status.js)
    img.onload  = () => { img.classList.add('loaded'); if (img.__seenId) noteCoverShown(img.__seenId); };
    img.onerror = () => { img.classList.remove('loaded'); if (img.__seenId) noteCoverGone(img.__seenId); };
    return row;
  }

  function show(el, on) { el.style.display = on ? '' : 'none'; }

  // A list request failed (and its view is still the one shown): say so, with
  // Try again — which runs by itself too, once, when the connection comes
  // back, the page is shown again or the Library is (``autoRetry`` below).
  function showLoadError(gen, retry = () => render()) {
    if (gen !== viewGen) return;
    showError('Couldn’t load this list. Check the connection, then try again.', 'Try again', retry);
  }
  function showError(text, key, retry) {
    const p = document.createElement('div');
    p.textContent = text;
    const parts = [p];
    let b = null;
    if (retry) {
      b = retryKey(key, () => retry());
      parts.push(b);
    }
    _errRetry = key === 'Try again' ? retry : null;
    emptyEl.replaceChildren(...parts);
    emptyEl.dataset.kind = 'error';          // (shown red on the display, mobile.css)
    emptyEl.classList.remove('hidden');
    takeRetryFocus(b);
  }
  // A Try again key: pressed, the focus it held goes to a key that stays (the
  // Back key, else the chip shown) — and back to the next Try again should
  // the same list fail again (``_retryFocusGen``: that list's render).
  let _retryFocusGen = -1;
  function steadyKey() {
    return !crumbBar.classList.contains('hidden') ? backBtn : groupBar.querySelector('.m-group-chip.active');
  }
  function retryKey(label, run) {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'm-retry';
    b.textContent = label;
    b.addEventListener('click', () => {
      const had = retryFocus(b, steadyKey);
      run();
      if (had) _retryFocusGen = viewGen;
    });
    return b;
  }
  function takeRetryFocus(b) {
    if (!b || _retryFocusGen !== viewGen) return;
    _retryFocusGen = -1;
    try { b.focus({ preventScroll: true }); } catch (_) { /* gone */ }
  }
  autoRetry(root, () => !!_errRetry && emptyEl.dataset.kind === 'error'
                         && !emptyEl.classList.contains('hidden'), () => _errRetry && _errRetry());

  // ``id``: the row's track carries no embedded cover — its image is asked
  // only when the batched status request (cover_status.js) does not know it
  // to have none.  ``row.__artSrc`` is set either way, so an ``art_ready``
  // for it asks the image (``reaskArt``, _common.js).
  function setArt(row, glyph, src, id = null) {
    const art = row.querySelector('.m-row-art');
    art.firstElementChild.textContent = glyph;
    const img = art.lastElementChild;
    if (row.__artSrc === src) return;
    row.__artSrc = src;
    img.__seenId = id || null;
    img.classList.remove('loaded');
    if (!src) { img.removeAttribute('src'); return; }
    if (!id) { img.src = src; return; }
    img.removeAttribute('src');
    askCoverWhenUseful(id, () => {
      if (row.__artSrc === src && !img.getAttribute('src')) img.src = src;
    });
  }

  function setTitle(row, text, health = null, offline = '') {
    const title = row.querySelector('.m-row-title');
    row.classList.toggle('track-offline', !!offline);
    // Health badge for a known playback defect, "offline" for a track that
    // can't play right now — only badged rows (rare) take the flex layout so the
    // common path keeps its plain ellipsised text.
    if (health || offline) {
      title.classList.add('m-row-title--badged');
      const ttlText = document.createElement('span');
      ttlText.className = 'm-row-title-text';
      ttlText.textContent = text;
      const parts = [ttlText];
      if (health) parts.push(health);
      if (offline) parts.push(offlineBadge(offline));
      title.replaceChildren(...parts);
    } else {
      title.classList.remove('m-row-title--badged');
      title.textContent = text;
    }
  }

  // Pool callback: paint row ``idx`` of whatever the list shows.  A forced
  // render (``fresh`` false) leaves a row that already shows the same item.
  // A row shows a folder, or something else (the pool reuses rows for both).
  function setFolderRow(row, label) {
    row.classList.toggle('m-row--folder', label != null);
    if (label != null) {
      row.setAttribute('role', 'button');
      row.setAttribute('aria-label', `Folder, ${label}`);
      row.tabIndex = 0;                    // (a keyboard reaches it: see the keydown on the list)
    } else if (row.hasAttribute('role')) {
      row.removeAttribute('role');
      row.removeAttribute('aria-label');
      row.removeAttribute('tabindex');
    }
  }

  // A folder row: its name on up to two lines, the chevron.
  function paintFolderRow(row, f, fresh) {
    if (!f) return;
    if (!fresh && row.__item === f) return;
    row.__item = f;
    const label = folderLabel(f.name);
    setFolderRow(row, label);
    delete row.dataset.trackId;
    row.classList.remove('playing', 'track-offline');
    setArt(row, isArchiveFolder(f.name) ? '🗜' : '📁', '');
    setTitle(row, label);
    row.querySelector('.m-row-meta .m-row-artist').textContent = '';
    row.querySelector('.m-row-album').textContent = '';
    show(row.querySelector('.m-row-trail'), false);
    show(row.querySelector('.m-row-chev'), true);
    show(row.querySelector('.m-row-handle'), false);
  }

  function fillRow(row, idx, fresh) {
    const content = row.firstElementChild;
    if (fresh && content.style.transform) { content.style.transform = ''; content.style.transition = ''; }
    row.dataset.idx = idx;
    if (mode === 'folder') {
      // The open folder: its subfolders, then its own tracks.
      const lv = curLevel();
      const nf = lv ? lv.shown.length : 0;
      if (idx < nf) { paintFolderRow(row, lv.shown[idx], fresh); return; }
      paintTrackRow(row, tracks[idx - nf], fresh);
      return;
    }
    if (mode === 'groups') {
      const item = groupItems[idx];
      if (!item) return;
      if (!fresh && row.__item === item) return;
      row.__item = item;
      const { display } = groupValue(item);
      setFolderRow(row, null);
      delete row.dataset.trackId;
      row.classList.remove('playing', 'track-offline');
      setArt(row, emojiFor(group), '');
      setTitle(row, display);
      row.querySelector('.m-row-meta .m-row-artist').textContent = item.count ? countTracks(item.count) : '';
      row.querySelector('.m-row-album').textContent = '';
      show(row.querySelector('.m-row-trail'), false);
      show(row.querySelector('.m-row-chev'), true);
      show(row.querySelector('.m-row-handle'), false);
      return;
    }
    paintTrackRow(row, tracks[idx], fresh);
  }

  function paintTrackRow(row, t, fresh) {
    if (!t) return;
    row.classList.toggle('playing', !!t.id && t.id === _nowPlayingId());
    if (!fresh && row.__item === t) return;
    row.__item = t;
    setFolderRow(row, null);
    if (t.id) row.dataset.trackId = t.id; else delete row.dataset.trackId;
    if (mode === 'tracks' && isAlbumCrumb()) {
      // An album's page: the track's number in the bezel (one cover for all
      // of them says nothing a row's number doesn't).
      setArt(row, trackNumberLabel(t, crumbMulti), '');
    } else {
      // Art: the emoji placeholder always paints; the cover fades in over it.
      setArt(row, artPlaceholderEmoji(t), freshArt(staticArtUrl(t.cover_art) || (t.id ? `/api/art/${t.id}/sm.jpg?fallback=none` : '')),
             t.cover_art ? null : t.id);
    }
    setTitle(row, t.title || '—', healthBadge(t), offlineKind(t));
    // (a party's list: the compo and place beside the artist)
    const compo = crumb && crumb.field === 'party' ? compoLabel(t, { party: false }) : '';
    const who = t.artist || t.album_artist || '';
    row.querySelector('.m-row-meta .m-row-artist').textContent = compo ? (who ? `${compo} · ${who}` : compo) : who;
    row.querySelector('.m-row-album').textContent = t.album || '';
    const trail = row.querySelector('.m-row-trail');
    trail.textContent = fmtDur(t.duration);
    show(trail, true);
    show(row.querySelector('.m-row-chev'), false);
    // Drag handle to reorder — only for regular (hand-editable) playlists.
    show(row.querySelector('.m-row-handle'),
         mode === 'pltracks' && !!crumb && !crumb.smart && !crumb.readOnly);
  }

  const vl = createVirtualList({
    scroller: root, host: listEl, buffer: 8, rowHeight: 61, autoScroll: true,
    make: makeRow,
    fill: fillRow,
    keyOf: (i) => (mode === 'groups' ? groupItems[i] : mode === 'folder' ? folderItem(i) : tracks[i]),
    spacer: () => { const d = document.createElement('div'); d.className = 'm-vl-spacer'; return d; },
    setSpacer: (el, px) => { el.style.height = px + 'px'; },
    offset: () => listTop,
    topInset: () => barH,
    onResize: measureChrome,
  });

  function showList(kind, count) {
    mode = kind;
    // The album column (a wide list): not for groups, nor inside one album.
    listEl.dataset.album = (kind === 'groups' || isAlbumCrumb()) ? 'off' : 'on';
    // (an album's page: numbers in the bezels — mobile.css)
    listEl.dataset.num = kind === 'tracks' && isAlbumCrumb() ? 'on' : 'off';
    measureChrome();
    vl.setCount(count);
    vl.render(true);
  }

  // Gestures for every virtual row, by what the list shows at the time.
  attachListGestures(listEl, (row) => {
    const idx = parseInt(row.dataset.idx, 10);
    if (!Number.isFinite(idx)) return null;
    if (mode === 'groups') {
      const item = groupItems[idx];
      return item ? { onTap: () => openGroup(item) } : null;
    }
    if (mode === 'folder') {
      // A subfolder opens on a tap (no swipe: a swipe that queued a whole
      // folder would be too easy to set off); a long-press offers it whole.
      const lv = curLevel();
      const nf = lv ? lv.shown.length : 0;
      if (idx < nf) {
        const f = lv.shown[idx];
        return f ? { onTap: () => openFolder(f), onLongPress: () => folderSheet(f.path, folderLabel(f.name)) } : null;
      }
      const ti = idx - nf;
      const ft = tracks[ti];
      if (!ft) return null;
      return {
        onTap: () => playFolderFrom(ti),
        onLongPress: () => ctx.showSheet({ title: ft.title || 'Track', actions: trackActions(ft, gctx) }),
        onSwipeAction: () => { Player.addToQueue(ft); ctx.toast('Added to queue'); },
        swipeLabel: '+ Queue',
        swipeBgClass: 'queue',
      };
    }
    const t = tracks[idx];
    if (!t) return null;
    if (mode === 'tracks') {
      return {
        onTap: () => playFrom(idx),
        onLongPress: () => {
          ctx.showSheet({ title: t.title || 'Track', actions: trackActions(t, gctx) });
        },
        onSwipeAction: () => {
          Player.addToQueue(t);
          ctx.toast('Added to queue');
        },
        swipeLabel: '+ Queue',
        swipeBgClass: 'queue',
      };
    }
    if (mode === 'pltracks') {
      // Smart (query-driven) and imported (someone else's, read-only)
      // playlists can't be hand-edited.
      const smart = !!(crumb && (crumb.smart || crumb.readOnly));
      const actions = trackActions(t, gctx);
      if (!smart) {
        actions.push({ label: '✕ Remove from playlist', danger: true,
                       onSelect: () => removeFromPlaylist(idx) });
      }
      return {
        onTap: () => Player.setQueue(tracks, idx),
        onLongPress: () => ctx.showSheet({ title: t.title || 'Track', actions }),
        // Smart (query-driven) playlists can't be hand-edited, so no swipe-remove.
        onSwipeAction: smart ? undefined : () => removeFromPlaylist(idx),
        swipeLabel: 'Remove',
        swipeBgClass: 'danger',
      };
    }
    return null;
  });

  // The scene browse chips (Composers / Games / Platforms / Parties) show once
  // the library has an entry for them (GET /api/library/counts; a null count:
  // the server is still building what it reads after a start — asked again).
  const SCENE_CHIPS = ['composers', 'games', 'platforms', 'parties'];
  async function revealSceneChips(tries = 0) {
    let c = null;
    try {
      const res = await fetch('/api/library/counts');
      c = res.ok ? await res.json() : null;
    } catch (_) { /* offline: the chips stay as they are */ }
    if (!c) return;
    let unknown = false;
    for (const g of SCENE_CHIPS) {
      const n = c[g];
      if (n === null) { unknown = true; continue; }
      const chip = groupBar.querySelector(`.m-group-chip[data-g="${g}"]`);
      if (chip && Number.isFinite(n)) chip.classList.toggle('hidden', n <= 0 && group !== g);
    }
    clearTimeout(chipRetry);                 // (one retry chain at a time)
    if (unknown && tries < 20) chipRetry = setTimeout(() => revealSceneChips(tries + 1), 3000);
  }
  let chipRetry = null;

  // ── Group chip switching ─────────────────────────────────────────────
  groupBar.addEventListener('click', (e) => {
    const chip = e.target.closest('.m-group-chip');
    if (!chip) return;
    chooseChip(chip.dataset.g);
    render();
  });
  // Another chip: its list from the top, without the last one's filter; the
  // choice is kept on the device (the Library opens on it next time).
  // (``remember`` false: a group another view opened here — the chip the user
  // chose stays the one kept)
  const CHIP_KEY = 'sb_m_lib_chip';
  function chooseChip(g, { remember = true } = {}) {
    group = g;
    crumb = null;
    homeFolder = null;
    groupSnap = null;
    gFilter = '';
    gFilterIn.value = '';
    [...groupBar.children].forEach(c => c.classList.toggle('active', c.dataset.g === g));
    if (remember) { try { localStorage.setItem(CHIP_KEY, g); } catch (_) { /* storage off: not kept */ } }
    saveFolders();
  }

  // Back: one level up.  While a history entry stands for the level (see
  // "History" below), Back goes through it, so the system Back and this key
  // walk the same way.
  backBtn.addEventListener('click', () => {
    if (armed()) { try { history.back(); return; } catch (_) { /* go up here */ } }
    up();
  });

  // A playback problem reported / cleared here (health.js): the list's copies
  // of those tracks take the new fields and their rows repaint in place.
  document.addEventListener('soniqboom:health-changed', (e) => {
    const d = (e && e.detail) || {};
    const want = new Set(Array.isArray(d.ids) ? d.ids : []);
    if (!want.size || !Array.isArray(tracks)) return;
    let hit = false;
    for (const t of tracks) if (t && want.has(t.id)) { Object.assign(t, d.fields || {}); hit = true; }
    if (!hit) return;
    for (const row of vl.rows()) row.__item = null;
    vl.render(true);
  });

  // A tune's length became known (the player measured it, or the server stored
  // its render's): the open list's rows show it.  A picked tune keeps its own.
  function _takeLengths(map) {
    if (!Array.isArray(tracks)) return;
    const got = new Set();
    for (const t of tracks) {
      if (!t || Number.isInteger(t.subsong) || !(map[t.id] > 0)) continue;
      t.duration = map[t.id];                  // (maybe the queue's own object: repainted all the same)
      got.add(t);
    }
    if (!got.size) return;
    for (const row of vl.rows()) if (got.has(row.__item)) row.__item = null;
    vl.render(true);
  }
  document.addEventListener('soniqboom:durations-probed', (e) => {
    _takeLengths((e && e.detail && e.detail.durations) || {});
  });
  document.addEventListener('soniqboom:track-refreshed', (e) => {
    const d = (e && e.detail) || {};
    if (d.id && d.fields && d.fields.duration > 0) _takeLengths({ [d.id]: d.fields.duration });
  });

  // Rows of an online collection that left the library (a package with no
  // tune in it — app.js _tracksLeft): the open list drops them in place.  The
  // server's list shrank with it: the next page starts that many rows earlier.
  document.addEventListener('soniqboom:tracks-left', (e) => {
    const ids = new Set(((e && e.detail) || {}).ids || []);
    if (!ids.size || (mode !== 'tracks' && mode !== 'pltracks' && mode !== 'folder')) return;
    const before = tracks.length;
    tracks = tracks.filter((t) => !(t && ids.has(t.id)));
    const gone = before - tracks.length;
    if (!gone) return;
    if (mode === 'tracks') offset = Math.max(0, offset - gone);
    if (mode === 'folder') folderTracksLeft(gone);
    for (const row of vl.rows()) row.__item = null;
    vl.setCount(listCount());
    vl.render(true);
  });

  // Which tracks can play changed (a drive came back / went away, a track
  // became one that can't be played or stopped being one, or the "Tracks on
  // unavailable drives" / "Tracks that can't be played" setting).  Either Hide
  // (now or before): the lists change length — re-read the open one.  Mark /
  // Show: the same rows — their flags are re-read in place, the scroll kept.
  document.addEventListener('soniqboom:availability-changed', (e) => {
    const d = (e && e.detail) || {};
    snapStale();                               // (the group list kept for Back: its counts may move)
    if (d.mode === 'hide' || d.prevMode === 'hide' || d.removed
        || d.unplayable === 'hide' || d.prevUnplayable === 'hide') { render(); return; }
    // (a folder lists every file — tracks that can't play are marked there,
    // never left out: its rows are re-read in place)
    if (mode !== 'tracks' && mode !== 'pltracks' && mode !== 'folder') return;
    const list = tracks;
    Promise.resolve(Offline.recheckRows?.(list)).then(() => {
      if (tracks !== list) return;
      for (const row of vl.rows()) row.__item = null;      // (repaint rows showing the same track)
      vl.render(true);
    }).catch(() => {});
  });

  // Tracks took fields without a scan (app.js _catalogueChanged — an online
  // collection's unplayed tunes filled from the song database, a catalogue
  // built, refreshed or removed, a library restored): the open list reads
  // what it shows again IN PLACE — the scroll position stays, and only the
  // rows whose fields changed repaint.  A track list asks for its loaded rows
  // by id (rows no longer in the library leave it; rows the library gained
  // show once the list is opened again); a group list is read again whole.
  // Events in a burst are answered once.
  let _rereadTimer = null, _rereading = false, _rereadAgain = false;
  document.addEventListener('soniqboom:catalogue-changed', () => {
    snapStale();                               // (a group list kept for Back: read again once shown)
    clearTimeout(_rereadTimer);
    _rereadTimer = setTimeout(rereadInPlace, 600);
  });

  // [m-reread:begin] — tests/js/mobile_reread.test.mjs runs this region as is
  const _same = (a, b) => a === b
    || (a && b && typeof a === 'object' && typeof b === 'object'
        && JSON.stringify(a) === JSON.stringify(b));
  // A list row leaves out the fields a track has no value for; the row read
  // back by id spells each of them out with its empty default.  A field the
  // list row lacks and the fresh row holds empty is the same field: no change.
  const _empty = (v) => v == null || v === '' || v === 0 || v === false
    || (typeof v === 'object' && !Object.keys(v).length);
  // The fresh row's fields go into the list row ``t``; true when one differed.
  function _takeFresh(t, row) {
    let changed = false;
    for (const k in row) {
      // (a length found here for a row the server has none for stays)
      if (k === 'duration' && !(row.duration > 0) && t.duration > 0) continue;
      if (!(k in t) && _empty(row[k])) continue;
      if (!_same(t[k], row[k])) { t[k] = row[k]; changed = true; }
    }
    return changed;
  }
  // The rows read back by id (``fresh``: id → row) go into the rows of
  // ``list`` that were asked for: {changed: the rows that took a field,
  // gone: how many of them the library no longer holds}.
  function _applyFresh(list, asked, fresh, playing) {
    const changed = new Set();
    let gone = 0;
    for (const t of list) {
      if (!t || !asked.has(t.id)) continue;               // (a page that arrived meanwhile)
      const row = fresh.get(t.id);
      if (!row) { gone++; continue; }
      // The playing tune of an online collection not read yet is the player's
      // to read again (app.js: what changed there brings its package's other
      // tunes, and a row may be the queue's own object) — its row waits.
      if (playing && t.id === playing.id && !((playing.mtime || 0) > 0)) continue;
      if (_takeFresh(t, row)) changed.add(t);
    }
    return { changed, gone };
  }
  /** The rows of a further page the list does not hold yet.  Pages are cut by
   *  position, so a list whose order moved between two requests (a track
   *  gained its artist) can hand a row out a second time. */
  function _unseen(have, page) {
    const ids = new Set();
    for (const t of have) if (t && t.id) ids.add(t.id);
    return page.filter(t => !t || !t.id || (!ids.has(t.id) && !!ids.add(t.id)));
  }
  // [m-reread:end]

  async function rereadInPlace() {
    if (_rereading) { _rereadAgain = true; return; }
    _rereading = true;
    try {
      if (!crumb && !inFolder()) revealSceneChips();
      if (mode === 'tracks' || mode === 'pltracks' || mode === 'folder') await rereadTracks();
      else if (mode === 'groups') await rereadGroups();
    } catch (err) {
      console.error('Library re-read failed', err);     // (the list stays as it is)
    } finally {
      _rereading = false;
      if (_rereadAgain) { _rereadAgain = false; rereadInPlace(); }
    }
  }

  async function rereadTracks() {
    const gen = viewGen, list = tracks, kind = mode;
    const ids = [...new Set(list.filter((t) => t && t.id).map((t) => t.id))];
    if (!ids.length) return;
    const fresh = new Map();
    for (let i = 0; i < ids.length; i += 5000) {          // (the server's cap per request)
      const r = await fetch('/api/tracks/meta/batch', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ids: ids.slice(i, i + 5000), fields: 'list' }), credentials: 'same-origin',
      });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      for (const row of (await r.json()) || []) if (row && row.id) fresh.set(row.id, row);
      if (gen !== viewGen || tracks !== list) return;     // the listener moved on meanwhile
    }
    const asked = new Set(ids);
    const { changed, gone } = _applyFresh(list, asked, fresh, Player.currentTrack);
    // A track list (and a folder's tracks) drops the rows that left the
    // library (the server's list shrank with them: the next page starts that
    // many rows earlier); a playlist keeps its entries — it is the server's to
    // say what it holds.
    if (gone && (kind === 'tracks' || kind === 'folder')) {
      if (gone === list.filter((t) => t && asked.has(t.id)).length) {
        if (kind === 'folder') forgetFolder(curLevel());      // (read the folder again)
        render();
        return;
      }
      tracks = list.filter((t) => !(t && asked.has(t.id) && !fresh.has(t.id)));
      if (kind === 'tracks') offset = Math.max(0, offset - gone);
      else folderTracksLeft(gone);
      for (const row of vl.rows()) row.__item = null;
      vl.setCount(listCount());
      vl.render(true);
      return;
    }
    if (!changed.size) return;
    for (const row of vl.rows()) if (changed.has(row.__item)) row.__item = null;
    vl.render(true);
  }

  async function rereadGroups() {
    const gen = viewGen, all = groupAll;
    const got = await readGroupList(group);
    const items = got.rows;
    if (gen !== viewGen || groupAll !== all || mode !== 'groups') return;
    groupRaw = got.raw;
    if (got.genre) { genreMeta = got.genre; paintGenreKeys(); }
    if (!Array.isArray(items) || _same(items, all)) return;
    if (!items.length) { render(); return; }              // (nothing left: the empty note)
    // The rows already showing an entry that did not change keep their paint
    // (and the filter shows the new list through the same text).
    const before = new Map(all.map((it) => [JSON.stringify(it), it]));
    groupAll = items.map((it) => before.get(JSON.stringify(it)) || it);
    groupItems = filterItems(groupAll, groupName, gFilter);
    vl.setCount(groupItems.length);
    vl.render(true);
    paintGroupFilter();
    paintGroupEmpty();
    paintAz();
  }

  // ── Render dispatcher ────────────────────────────────────────────────
  // ``restore``: a group list kept when one of its groups was opened (Back
  // shows it again — groupSnap) or the playlists' place: no request for the
  // group list, its filter and scroll as they were.
  function render({ restore = null } = {}) {
    // (Home drawn again in place — a re-read, its chip pressed again: where
    // it was scrolled)
    const homeStay = group === 'home' && !crumb && home && home.visible && !restore ? home.state() : null;
    cleanupGestures();
    // The same folder (or the Folders home) drawn again in place — a re-read,
    // a drive that came back — keeps its scroll position.
    noteFolderStay();
    viewGen++;
    syncHistory();
    // (the top of a list — a scan or an enrichment may have brought the
    // first Scene entries since: the chips are asked again)
    if (!crumb && !inFolder()) revealSceneChips();
    delete emptyEl.dataset.kind;
    _errRetry = null;
    vl.reset();
    mode = null;
    shownLevel = undefined;
    listEl.innerHTML = '';
    root.scrollTop = 0;
    tracks = [];
    groupItems = [];
    offset = 0;
    exhausted = false;
    // (Folders' own bar, filter and Play keys show only inside a folder)
    const inF = inFolder();
    root.classList.toggle('m-lib-folder', inF);
    if (!inF) {
      findKey.classList.add('hidden');
      filterRow.classList.add('hidden');
      headEl.classList.add('hidden');
      plainCrumb(crumb ? crumb.label : '');
    }
    // (the ⋯ of the Play / Shuffle head: a folder's only)
    headMore.classList.toggle('hidden', !inF);
    // The group filter: a group list's only; the A–Z strip: once a list by
    // name is shown (paintAz).
    const groupList = !inF && !crumb && group !== 'all' && group !== 'home' && group !== 'folders' && group !== 'playlists';
    gFilterRow.classList.toggle('hidden', !groupList);
    genreMeta = null;
    groupRaw = null;
    paintGenreKeys(false);
    paintViewKeys();
    azShow(false);
    crumbMulti = false;

    // Home (views/home.js): kept mounted, its shelves where they were left;
    // the top bar says HOME over it.
    const atHome = group === 'home' && !crumb;
    listEl.classList.toggle('hidden', atHome);
    ctx.setTitle?.(atHome ? 'Home' : null);
    ctx.setHomeShown?.(atHome);
    if (atHome) {
      crumbBar.classList.add('hidden');
      headEl.classList.add('hidden');
      emptyEl.classList.add('hidden');
      loadEl.classList.add('hidden');
      homeView().show({ restore: (restore && restore.home) || homeStay });
      return;
    }
    if (home) home.hide();

    if (group === 'folders') {
      crumbBar.classList.toggle('hidden', !inF);
      if (inF) loadFolder(); else loadFolderHome();
      return;
    }

    if (group === 'playlists') {
      if (crumb && crumb.playlistId) {
        crumbBar.classList.remove('hidden');
        crumbText.textContent = crumb.label;
        loadPlaylistTracks();
      } else {
        crumbBar.classList.add('hidden');
        loadPlaylistList(restore);
      }
      return;
    }

    if (group === 'all' || crumb) {
      crumbBar.classList.toggle('hidden', !crumb);
      if (crumb) crumbText.textContent = crumb.label;
      // All, a group's tracks: Play / Shuffle head them (hidden again when none
      // come; an album picked by one of its tracks: once its rows are here —
      // its Play / Shuffle queue them).
      if (crumb && crumb.of) paintListHead(0);
      else paintListHead(crumb ? crumb.count : null);
      loadTrackPage();
    } else {
      crumbBar.classList.add('hidden');
      if (restore && restore.group === group && Array.isArray(restore.all)) restoreGroupList(restore);
      else loadGroupList();
    }
  }

  function isAlbumCrumb() { return !!(crumb && crumb.field === 'album' && !crumb.url); }
  function snapStale() { if (groupSnap) groupSnap.stale = true; }
  document.addEventListener('sb:m-playlists-changed', snapStale);

  // ── Playlists (CRUD) ─────────────────────────────────────────────────
  // Back from a playlist: the list kept when it was opened (``restore.pls``)
  // shows again where it was, with no request — unless something changed it
  // meanwhile (``stale``: a playlist edited or added to here, a smart one
  // opened — playing moves what it holds —, the library changed).
  async function loadPlaylistList(restore = null) {
    const gen = viewGen;
    if (restore && restore.group === 'playlists' && Array.isArray(restore.pls) && !restore.stale) {
      renderPlaylistList(restore.pls);
      root.scrollTop = restore.scrollTop || 0;
      return;
    }
    loadEl.classList.remove('hidden');
    try {
      const res = await fetch('/api/playlists');
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const pls = await res.json();
      if (gen !== viewGen) return;
      renderPlaylistList(Array.isArray(pls) ? pls : (pls.playlists || []));
      // (Back from a playlist: where the list was)
      if (restore && restore.group === 'playlists') root.scrollTop = restore.scrollTop || 0;
    } catch (err) {
      console.error('Playlist load failed', err);
      showLoadError(gen);
    } finally {
      if (gen === viewGen) loadEl.classList.add('hidden');
    }
  }

  // The (short) list of playlists is plain rows, not the virtual list.
  let _plShown = null;                 // (the playlists listed: kept for a Back)
  function renderPlaylistList(pls) {
    _plShown = pls;
    emptyEl.classList.add('hidden');
    // "New playlist" affordance always at the top.
    const newRow = document.createElement('div');
    newRow.className = 'm-row m-pl-new';
    newRow.innerHTML = `<div class="m-row-content">
        <div class="m-row-art"><span>＋</span></div>
        <div class="m-row-meta"><div class="m-row-title">New playlist…</div></div>
      </div>`;
    newRow.addEventListener('click', createPlaylist);
    listEl.appendChild(newRow);
    // The playlists other users share: tick to import (read-only).
    const impRow = document.createElement('div');
    impRow.className = 'm-row m-pl-import';
    impRow.innerHTML = `<div class="m-row-content">
        <div class="m-row-art"><span>⇩</span></div>
        <div class="m-row-meta"><div class="m-row-title">Import shared playlists…</div></div>
      </div>`;
    impRow.addEventListener('click', importSheet);
    listEl.appendChild(impRow);
    // A playlist file (M3U, M3U8, XSPF): a new playlist of the tracks found.
    const fileRow = document.createElement('div');
    fileRow.className = 'm-row m-pl-import';
    fileRow.innerHTML = `<div class="m-row-content">
        <div class="m-row-art"><span>⇩</span></div>
        <div class="m-row-meta"><div class="m-row-title">Import a playlist file…</div>
          <div class="m-row-artist">M3U, M3U8 or XSPF</div></div>
      </div>
      <input type="file" accept=".m3u,.m3u8,.xspf,audio/x-mpegurl,audio/mpegurl,application/xspf+xml" hidden>`;
    const fileInput = fileRow.querySelector('input');
    fileRow.addEventListener('click', (e) => { if (e.target !== fileInput) fileInput.click(); });
    fileInput.addEventListener('change', () => {
      const f = fileInput.files && fileInput.files[0];
      fileInput.value = '';
      if (f) importFile(f);
    });
    listEl.appendChild(fileRow);

    pls.forEach(p => {
      const row = document.createElement('div');
      row.className = 'm-row';
      const sub = p.subscribed
        ? ` · by ${esc(p.owner_name || '?')} · read-only`
        : (p.shared ? ' · shared' : '');
      row.innerHTML = `
        <div class="m-row-content">
          <div class="m-row-art"><span>${p.smart ? '⚡' : '🎵'}</span></div>
          <div class="m-row-meta">
            <div class="m-row-title">${esc(p.name || 'Playlist')}</div>
            <div class="m-row-artist">${p.smart ? 'Smart playlist' : countTracks(p.track_count || 0)}${sub}</div>
          </div>
          <span class="m-row-chev" aria-hidden="true">›</span>
        </div>`;
      const cleanup = attachRowGestures(row, {
        onTap: () => {
          groupSnap = { group: 'playlists', scrollTop: root.scrollTop, pls: _plShown, stale: !!p.smart };
          crumb = { label: p.name, playlistId: p.id, smart: !!p.smart, readOnly: !!p.read_only };
          render();
        },
        onLongPress: () => ctx.showSheet({ title: p.name || 'Playlist', actions: [
          { label: '⇪ Export as M3U', onSelect: () => exportPlaylist(p, 'm3u8') },
          { label: '⇪ Export as XSPF', onSelect: () => exportPlaylist(p, 'xspf') },
          ...(p.subscribed ? [
            { label: '✕ Remove from my list', danger: true, onSelect: () => setSubscribed(p, false) },
          ] : [
            { label: '✎ Rename', onSelect: () => renamePlaylist(p) },
            { label: '🗑 Delete', danger: true, onSelect: () => deletePlaylist(p) },
          ]),
        ]}),
      });
      _gestureCleanups.push(cleanup);
      listEl.appendChild(row);
    });
  }

  async function setSubscribed(p, subscribed) {
    try {
      const r = await fetch(`/api/playlists/${encodeURIComponent(p.id)}/subscription`, {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ subscribed }),
      });
      if (!r.ok) throw new Error();
      ctx.toast(subscribed ? `Imported "${p.name}"` : `Removed "${p.name}"`);
      if (!subscribed && crumb && crumb.playlistId === p.id) crumb = null;
      render();
    } catch { ctx.toast('Could not change the import', 'error'); }
  }

  // A checkbox list (☑ imported / ☐ not) of the playlists other users share;
  // a tap toggles one and opens the list again.
  async function importSheet() {
    let rows = [];
    try {
      const r = await fetch('/api/playlists/shared');
      if (!r.ok) throw new Error();
      rows = await r.json();
    } catch { ctx.toast("Couldn't load the shared playlists", 'error'); return; }
    if (!rows.length) { ctx.toast('No other user shares a playlist yet'); return; }
    ctx.showSheet({ title: 'Import shared playlists', actions: rows.map(p => ({
      label: `${p.subscribed ? '☑' : '☐'}  ${p.name}  ·  by ${p.owner_name || '?'}`,
      onSelect: async () => { await setSubscribed(p, !p.subscribed); importSheet(); },
    }))});
  }

  // The playlist as a file to save (GET /api/playlists/{id}/export).
  async function exportPlaylist(p, format) {
    let blob, name = `playlist.${format}`;
    try {
      const res = await fetch(`/api/playlists/${encodeURIComponent(p.id)}/export?format=${format}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const cd = res.headers.get('content-disposition') || '';
      const m = cd.match(/filename\*=UTF-8''([^;]+)/i) || cd.match(/filename="([^"]+)"/i);
      if (m) { try { name = decodeURIComponent(m[1]); } catch (_) { name = m[1]; } }
      blob = await res.blob();
    } catch { ctx.toast("Couldn't export the playlist", 'error'); return; }
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 10000);
  }

  // A new playlist from a playlist file (POST /api/playlists/import): its
  // text as UTF-8, else Windows-1252 (an older M3U).
  async function importFile(file) {
    if (file.size > 5 * 1024 * 1024) { ctx.toast('This file is too large to be a playlist', 'error'); return; }
    let res, body;
    try {
      const buf = await file.arrayBuffer();
      const b = new Uint8Array(buf, 0, Math.min(2, buf.byteLength));
      let content;
      if (b.length === 2 && ((b[0] === 0xff && b[1] === 0xfe) || (b[0] === 0xfe && b[1] === 0xff))) {
        content = new TextDecoder(b[0] === 0xff ? 'utf-16le' : 'utf-16be').decode(buf);
      } else {
        try { content = new TextDecoder('utf-8', { fatal: true }).decode(buf); }
        catch (_) { content = new TextDecoder('windows-1252').decode(buf); }
      }
      res = await fetch('/api/playlists/import', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ filename: file.name, content }),
      });
      body = await res.json().catch(() => null);
    } catch { ctx.toast("Couldn't import the file", 'error'); return; }
    if (!res.ok) {
      const d = body && body.detail;
      ctx.toast(typeof d === 'string' ? d : (d && d.message) || "Couldn't import the file", 'error');
      return;
    }
    ctx.toast(`Made "${body.playlist.name}": ${body.matched} of ${body.total} found`);
    render();
    // The entries not found, in a sheet (reason beside each).
    if (body.unmatched_count) {
      const more = body.unmatched_count - body.unmatched.length;
      ctx.showSheet({ title: `Not found (${body.unmatched_count})`, actions: [
        ...body.unmatched.map(u => ({ label: `${u.entry} — ${u.reason}`, onSelect: () => {} })),
        ...(more > 0 ? [{ label: `…and ${more} more`, onSelect: () => {} }] : []),
      ]});
    }
  }

  async function createPlaylist() {
    const name = (window.prompt('New playlist name') || '').trim();
    if (!name) return;
    try {
      const r = await fetch('/api/playlists', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name, track_ids: [] }),
      });
      if (!r.ok) throw new Error();
      ctx.toast(`Created "${name}"`);
      render();
    } catch { ctx.toast('Could not create playlist', 'error'); }
  }

  async function renamePlaylist(p) {
    const name = (window.prompt('Rename playlist', p.name || '') || '').trim();
    if (!name || name === p.name) return;
    try {
      const r = await fetch(`/api/playlists/${encodeURIComponent(p.id)}`, {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name }),
      });
      if (!r.ok) throw new Error();
      ctx.toast('Renamed');
      render();
    } catch { ctx.toast('Could not rename', 'error'); }
  }

  async function deletePlaylist(p) {
    if (!window.confirm(`Delete "${p.name}"? This can’t be undone.`)) return;
    try {
      const r = await fetch(`/api/playlists/${encodeURIComponent(p.id)}`, { method: 'DELETE' });
      if (!r.ok) throw new Error();
      ctx.toast('Deleted');
      crumb = null;
      render();
    } catch { ctx.toast('Could not delete', 'error'); }
  }

  async function loadPlaylistTracks() {
    const gen = viewGen;
    loadEl.classList.remove('hidden');
    try {
      const res = await fetch(`/api/playlists/${encodeURIComponent(crumb.playlistId)}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const pl = await res.json();
      if (gen !== viewGen) return;
      const plTracks = (pl && (pl.tracks || pl.items)) || [];
      // (its count in the list kept for Back no longer right — changed on
      // another device, say: that list is read again on Back)
      const shown = groupSnap && Array.isArray(groupSnap.pls)
        ? groupSnap.pls.find((x) => x && x.id === crumb.playlistId) : null;
      if (shown && Number(shown.track_count || 0) !== plTracks.length) snapStale();
      renderPlaylistTracks(plTracks);
    } catch (err) {
      console.error('Playlist tracks load failed', err);
      showLoadError(gen);
    } finally {
      if (gen === viewGen) loadEl.classList.add('hidden');
    }
  }

  function renderPlaylistTracks(plTracks) {
    tracks = plTracks;
    if (!plTracks.length) {
      emptyEl.textContent = 'This playlist is empty — add tracks from the ♫ menu on any song.';
      emptyEl.classList.remove('hidden');
      return;
    }
    emptyEl.classList.add('hidden');
    paintListHead(tracks.length);
    showList('pltracks', tracks.length);
    // Drag-handle reorder (regular playlists only) — the drag snaps the row back,
    // so onReorder re-renders in the new order and persists it.  The rows are a
    // window of the list, so the indexes come from the rows themselves.
    if (!crumb.smart && !crumb.readOnly && !_dragCleanup) {
      _dragCleanup = attachDragReorder(listEl, {
        onReorder: reorderPlaylist,
        getRows: () => vl.rows(),
        indexOf: (row) => parseInt(row.dataset.idx, 10),
      });
    }
  }

  async function reorderPlaylist(from, to) {
    if (from === to) return;
    const moved = tracks.splice(from, 1)[0];
    tracks.splice(to, 0, moved);
    // Repaint locally in the new order (attachDragReorder only reports indices).
    vl.render(true);
    try {
      const r = await fetch(`/api/playlists/${encodeURIComponent(crumb.playlistId)}`, {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ track_ids: tracks.map(playlistEntry) }),
      });
      if (!r.ok) throw new Error();
    } catch { ctx.toast('Could not save order', 'error'); render(); }   // revert from server
  }

  async function removeFromPlaylist(idx) {
    // Rebuild the entry list minus the removed index and PUT it — precise
    // (order-preserving, handles duplicates) unlike a remove-by-id.
    const entries = tracks.filter((_, i) => i !== idx).map(playlistEntry);
    try {
      const r = await fetch(`/api/playlists/${encodeURIComponent(crumb.playlistId)}`, {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ track_ids: entries }),
      });
      if (!r.ok) throw new Error();
      ctx.toast('Removed');
      snapStale();                           // (its count in the list kept for Back)
      render();
    } catch { ctx.toast('Could not remove', 'error'); }
  }

  // ── Track list (flat or filtered) ─────────────────────────────────────
  // A list Home opened that is read whole (``crumb.whole``: a folder's own
  // tracks, History / Most played / Top rated): one list, no pages.
  async function loadWhole() {
    const gen = viewGen, c = crumb;
    loadingGen = gen;
    loadEl.classList.remove('hidden');
    try {
      const rows = await c.whole(() => gen === viewGen);   // (a list left: no further page)
      if (gen !== viewGen) return;
      exhausted = true;
      offset = rows.length;
      if (!rows.length) {
        emptyEl.textContent = c.emptyText || 'No tracks here.';
        emptyEl.classList.remove('hidden');
        paintListHead(0);
        return;
      }
      emptyEl.classList.add('hidden');
      rows.forEach((t, i) => { if (t && typeof t === 'object') _posOf.set(t, i); });
      appendTracks(_unseen([], rows));
      setListSize(tracks.length);
    } catch (err) {
      console.error('Library load failed', err);
      if (gen === viewGen) { paintListHead(0); showLoadError(gen); }
    } finally {
      if (loadingGen === gen) loadingGen = -1;
      if (gen === viewGen) loadEl.classList.add('hidden');
    }
  }

  async function loadTrackPage() {
    if (loadingGen === viewGen || exhausted) return;
    if (crumb && crumb.of) { loadAlbumOf(); return; }
    if (crumb && crumb.whole) { loadWhole(); return; }
    const gen = viewGen;
    const first = offset === 0;
    loadingGen = gen;
    if (offset === 0) loadEl.classList.remove('hidden');

    let url;
    if (crumb) {
      const params = new URLSearchParams({ ...crumbOrdered(), limit: String(PAGE_SIZE), offset: String(offset),
                                           fields: 'list' });
      url = `${crumb.url || '/api/search/filter'}?${params}`;
    } else {
      // (All: narrowed by the View — its ``q``, none for Everything)
      const sp = vs ? scopeTrackParams({}, await vs.ready()) : {};
      if (gen !== viewGen) { if (loadingGen === gen) loadingGen = -1; return; }
      allScope = sp;                     // (its count, Play / Shuffle and the queue ask the same)
      const params = new URLSearchParams({ ...sp, limit: String(PAGE_SIZE), offset: String(offset), fields: 'list' });
      url = `/api/tracks?${params}`;
    }

    let again = false;
    try {
      const res = await fetch(url);
      const page = res.ok ? await res.json() : null;
      if (gen !== viewGen) return;            // the listener moved to another list meanwhile
      if (!Array.isArray(page)) throw new Error(`HTTP ${res.status}`);
      if (page.length === 0) {
        exhausted = true;
        if (offset === 0) {
          // Reset the context text — another view (e.g. an empty playlist) may
          // have left its own message in this shared element.
          const sc = !crumb && vs && vs.shown() ? vs.scope() : 'all';
          emptyEl.textContent = crumb ? 'No tracks here.'
            : sc === 'mine' ? 'Nothing in My music right now — View: All shows the rest.'
            : sc === 'online' ? 'Nothing online right now — View: All shows the rest.'
            : 'No tracks yet — add music from the desktop app.';
          emptyEl.classList.remove('hidden');
          paintListHead(0);
        }
      } else {
        emptyEl.classList.add('hidden');
        // (where each row stands in the server's order, for "play from here")
        page.forEach((t, i) => { if (t && typeof t === 'object') _posOf.set(t, offset + i); });
        const rows = _unseen(tracks, page);   // (only the rows the list does not hold)
        noteAlbumRows(rows);
        if (rows.length) appendTracks(rows);
        offset += page.length;
        if (page.length < PAGE_SIZE) exhausted = true;
        if (first) noteListSize(gen);
        // A page that added nothing moved no row into view: no scroll will
        // ask for the next one.
        again = !rows.length && !exhausted;
      }
    } catch (err) {
      console.error('Library load failed', err);
      if (offset === 0 && gen === viewGen) { paintListHead(0); showLoadError(gen); }
    } finally {
      if (loadingGen === gen) loadingGen = -1;
      if (gen === viewGen) loadEl.classList.add('hidden');
    }
    if (again && gen === viewGen) loadTrackPage();
  }

  // An album found to be on several discs: its numbers say the disc too (the
  // rows painted before repaint).
  function noteAlbumRows(rows) {
    if (!isAlbumCrumb() || crumbMulti || !isMultiDisc(rows)) return;
    crumbMulti = true;
    for (const r of vl.rows()) r.__item = null;
  }

  // An album opened by one of its tracks that has no album artist
  // (``crumb.of``): every track of the name, in album order, and the album
  // the desktop's Album link opens — a compilation folder whole, else the
  // track's artist's own (../lists.js albumOfTrack).  Its rows are the whole
  // list (Play / Shuffle / a row's tap queue them as a playlist's are).  A
  // name on more tracks than one read holds is read page after page
  // (readAlbumPages); only a name on ALBUM_MAX tracks or more lists the
  // track's artist's tracks of it, page by page (the desktop does the same).
  const ALBUM_READ = 2000;                 // (/api/search/filter's cap)
  const ALBUM_MAX = 100000;                // (the desktop's _COMPOSER_MAX)
  // [m-album-read:begin] — tests/js/m_album_scope.test.mjs runs this region as is
  // Every track of an album name: ``first`` (its first read), then page after
  // page of ``read(offset)`` while a page comes back full (``page`` rows), up
  // to ``max`` rows — in the server's album order.  null when ``live()`` turned
  // false meanwhile (another list opened: no more pages).
  async function readAlbumPages(first, read, page, max, live) {
    const all = first.slice();
    let last = first;
    while (last.length >= page && all.length < max) {
      last = await read(all.length);
      if (!live()) return null;
      if (!Array.isArray(last)) throw new Error('bad page');
      all.push(...last);
    }
    return all;
  }
  // [m-album-read:end]
  async function loadAlbumOf() {
    const gen = viewGen, c = crumb, of = c.of;
    let handed = false;                    // (to loadTrackPage: its load now)
    loadingGen = gen;
    loadEl.classList.remove('hidden');
    try {
      const params = new URLSearchParams({ album: c.value, order: 'album', fields: 'list',
                                           limit: String(ALBUM_READ) });
      const readAt = async (off) => {
        params.set('offset', String(off));
        const res = await fetch(`/api/search/filter?${params}`);
        const rows = res.ok ? await res.json() : null;
        if (gen === viewGen && !Array.isArray(rows)) throw new Error(`HTTP ${res.status}`);
        return rows;
      };
      const first = await readAt(0);
      if (gen !== viewGen) return;
      const all = await readAlbumPages(first, readAt, ALBUM_READ, ALBUM_MAX, () => gen === viewGen);
      if (!all || gen !== viewGen) return;
      const artist = String(of.artist || '').trim();
      if (all.length >= ALBUM_MAX) {
        delete c.of;
        delete c.count;                    // (the album's: this list's is counted)
        if (artist) {
          c.extraField = 'artist';
          c.extraValue = artist;
          c.label = `${artist} \u2014 ${c.value}`;
          crumbText.textContent = c.label;
        }
        loadingGen = -1;
        handed = true;
        loadTrackPage();
        return;
      }
      // (the track's own row — its folder, its numbers — when the read has it)
      const me = all.find((t) => t && t.id === of.id) || of;
      const pick = albumOfTrack(me, all);
      c.label = pick.whole || !artist ? c.value : `${artist} \u2014 ${c.value}`;
      crumbText.textContent = c.label;
      c.count = pick.rows.length;
      exhausted = true;
      offset = pick.rows.length;
      if (!pick.rows.length) {
        emptyEl.textContent = 'No tracks here.';
        emptyEl.classList.remove('hidden');
        paintListHead(0);
        return;
      }
      emptyEl.classList.add('hidden');
      pick.rows.forEach((t, i) => { if (t && typeof t === 'object') _posOf.set(t, i); });
      noteAlbumRows(pick.rows);
      appendTracks(pick.rows);
      paintListHead(c.count);
    } catch (err) {
      console.error('Library load failed', err);
      if (gen === viewGen) paintListHead(0);
      showLoadError(gen);
    } finally {
      if (!handed) {
        if (loadingGen === gen) loadingGen = -1;
        if (gen === viewGen) loadEl.classList.add('hidden');
      }
    }
  }

  // The size said under Play / Shuffle of a list opened without one (All; a
  // group Now Playing or the Search opened): the list itself when it came
  // whole in its first page, else the server's count of the same filter.
  function noteListSize(gen) {
    if (gen !== viewGen || (crumb && (crumb.playlistId || crumb.of || crumb.whole))) return;
    if (crumb && typeof crumb.count === 'number' && crumb.count > 0) return;
    if (exhausted) { setListSize(offset); return; }
    const p = new URLSearchParams(crumbFilter()).toString();
    fetch(`/api/tracks/count${p ? `?${p}` : ''}`)
      .then((r) => (r.ok ? r.json() : null))
      .then((j) => { if (gen === viewGen && j && Number(j.visible) > 0) setListSize(Number(j.visible)); })
      .catch(() => { /* not said */ });
  }
  function setListSize(n) {
    if (crumb) crumb.count = n;
    paintListHead(n);
  }

  // "Play from here": build the queue as a bounded forward WINDOW fetched from
  // the track's GLOBAL position, so playback continues past the pages the user
  // happened to scroll in.  Was setQueue(tracks, idx) — only the loaded rows,
  // so "play from here" stopped at the last paged-in page (correctness bug).
  //
  // The window is only the player's STARTING rows: it carries a queue source, so
  // the shared Player extends it on its own — forwards through this list, or,
  // with shuffle on, through a seeded shuffle of EVERY track matching the filter
  // (a fixed 500-row window made shuffle pick only among those 500).
  const QUEUE_WINDOW = 100;
  const HEAD_SETTLE_MS = 500;     // (paintListHead)
  // A group's filter (the shuffle's params), and the same in the list's order
  // (an album's: ``order=album`` — the page, the queue and Play alike).
  function crumbFilter() {
    if (!crumb) return { ...allScope };      // (All: the View's ``q``)
    const filter = {};
    if (crumb && crumb.field) {
      filter[crumb.field] = crumb.value;
      if (crumb.extraField) filter[crumb.extraField] = crumb.extraValue;
    }
    return filter;
  }
  function crumbOrdered() {
    const base = isAlbumCrumb() ? { ...crumbFilter(), order: 'album' } : crumbFilter();
    // (a list Home opened in its shelf's order: the newest added first)
    return crumb && crumb.sort ? { ...base, ...crumb.sort } : base;
  }
  // The queue source of the list shown (All, or a group's tracks).
  function listSource() {
    const filter = crumbFilter();
    return {
      ordered: { url: crumb ? (crumb.url || '/api/search/filter') : '/api/tracks', params: crumbOrdered() },
      shuffle: { url: '/api/tracks/shuffled', params: filter },
      // (the player's total ends the list's paging — the group's count is
      // only said: ``count``)
      total: null,
      count: crumb && typeof crumb.count === 'number' && crumb.count > 0 ? crumb.count : null,
      label: crumb ? crumb.label : 'All Tracks',
    };
  }
  async function playFrom(startIdx) {
    // (an album picked by one of its tracks: its rows are the whole list)
    if (crumb && crumb.of) { Player.setQueue(tracks, startIdx); return; }
    if (crumb && crumb.whole) { Player.setQueue(tracks, startIdx); return; }   // (a list read whole)
    const base = listSource();
    const orderedUrl = base.ordered.url;
    const filter = base.ordered.params;
    const source = { ...base, total: null, offset: startIdx };
    const pick = tracks[startIdx];
    // The window starts where the row stood in the server's order when its
    // page came — further on than its place in this list once repeated rows
    // of a page were left out (_unseen) — and, when the track is not there,
    // at its place in this list (rows that left the list moved it back).  The
    // picked track is looked for in the window by id: the order may have
    // moved since.  In neither window: the loaded rows play, from the picked one.
    const starts = [pick ? _posOf.get(pick) : undefined, startIdx]
      .filter((n, i, all) => Number.isInteger(n) && n >= 0 && all.indexOf(n) === i);
    try {
      for (const from of starts) {
        const params = new URLSearchParams({ ...filter, limit: String(QUEUE_WINDOW), offset: String(from) });
        const win = await fetch(`${orderedUrl}?${params}`).then(r => (r.ok ? r.json() : null));
        if (!Array.isArray(win)) break;
        const at = pick ? win.findIndex(t => t && t.id === pick.id) : -1;
        if (at >= 0) { Player.setQueue(win, at, { source: { ...source, offset: from } }); return; }
      }
    } catch { /* fall through to the loaded slice */ }
    Player.setQueue(tracks, startIdx);   // fallback — never worse than before
  }

  function appendTracks(page) {
    tracks.push(...page);
    if (mode === 'tracks') { vl.setCount(tracks.length); vl.render(true); }
    else showList('tracks', tracks.length);
    // Background-fill real AdLib/IMF lengths for this page's placeholder rows.
    const gen = viewGen;
    probeAdlibDurations(page).then(map => {
      if (gen !== viewGen) return;
      for (const id in map) {
        const sec = map[id];
        if (!(sec > 0)) continue;
        const t = page.find(x => x && x.id === id);
        if (t) t.duration = sec;
        for (const row of vl.rows()) {
          if (row.dataset.trackId === id) row.querySelector('.m-row-trail').textContent = fmtDur(sec);
        }
      }
    });
  }

  // Infinite scroll
  root.addEventListener('scroll', () => {
    if (mode === 'folder') {             // (a folder's own tracks come page by page)
      if (root.scrollTop + root.clientHeight >= root.scrollHeight - 200) loadFolderPage();
      return;
    }
    if (mode !== 'tracks') return;       // playlists / groups load in full — no pagination
    if (exhausted || loadingGen === viewGen) return;
    if (root.scrollTop + root.clientHeight >= root.scrollHeight - 200) {
      loadTrackPage();
    }
  }, { passive: true });

  // ── Group list (Artists / Albums / Genres / Years) ───────────────────
  const fieldMap = {
    artists:       'artist',
    album_artists: 'album_artist',
    albums:        'album',
    genres:        'genre',
    years:         'year_min',
    composers:     'composer',
    games:         'game',
    platforms:     'platform',
    parties:       'party',
  };
  const GROUP_ENDPOINTS = {
    artists:       '/api/library/artists',
    album_artists: '/api/library/album-artists',
    albums:        '/api/library/albums',
    genres:        '/api/library/genres',
    years:         '/api/library/years',
    composers:     '/api/library/composers',
    games:         '/api/library/games',
    platforms:     '/api/library/platforms',
    parties:       '/api/library/parties',
  };
  // A group list as the View narrows it (and the genres as their keys say):
  // ``{rows, genre, raw}``.
  async function readGroupList(g) {
    const scope = vs ? await vs.ready() : 'all';
    const names = g === 'genres' && !!vs && readGenreNames(vs.prefs);
    const res = await fetch(groupListUrl(GROUP_ENDPOINTS[g], g, scope, names));
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const raw = await res.json();
    return { ...groupReplyRowsOf(g, raw, readShowAllGenres()), raw };
  }
  async function loadGroupList() {
    const gen = viewGen;
    groupField = fieldMap[group];
    paintGroupFilter();
    loadEl.classList.remove('hidden');
    try {
      const got = await readGroupList(group);
      if (gen !== viewGen) return;
      groupRaw = got.raw;
      genreMeta = got.genre;
      groupAll = got.rows;
      groupItems = filterItems(groupAll, groupName, gFilter);
      renderGroupItems();
    } catch (err) {
      console.error('Group load failed', err);
      showLoadError(gen);
    } finally {
      if (gen === viewGen) loadEl.classList.add('hidden');
    }
  }

  // Back from a group's tracks: the list as it was left — no request; a list
  // the library changed under meanwhile is read again in place after.
  function restoreGroupList(snap) {
    groupField = fieldMap[group];
    gFilter = snap.filter || '';
    groupAll = snap.all;
    groupRaw = snap.raw || null;
    genreMeta = snap.genre || null;
    groupItems = filterItems(groupAll, groupName, gFilter);
    renderGroupItems();
    root.scrollTop = snap.scrollTop || 0;
    vl.render(false);
    placeAz();
    if (snap.stale) rereadGroups().catch((err) => console.error('Library re-read failed', err));
  }
  function groupName(item) { return groupValue(item).display; }

  // Each aggregation uses a slightly different schema.
  function groupValue(item) {
    const value = item[groupField === 'year_min' ? 'year' : groupField] ?? item.label ?? '';
    return { value, display: item.label || String(value || '[Untagged]') };
  }

  function renderGroupItems() {
    paintGroupFilter();
    paintGenreKeys();
    if (!groupAll.length) {
      emptyEl.classList.remove('hidden');
      emptyEl.textContent = 'Nothing here yet.';
      azShow(false);
      return;
    }
    showList('groups', groupItems.length);
    paintGroupEmpty();
    paintAz();
  }

  // ── The filter over a group list ──
  // What is typed must begin a word of the name (folders.js: case and accents
  // don't count; a script without spaces matches anywhere).  It filters the
  // list as it is (no request) and is kept with it across a group opened and
  // Back; another chip starts without it.
  const FILTER_WHAT = {
    artists: 'artists', album_artists: 'album artists', albums: 'albums', genres: 'genres',
    years: 'years', composers: 'composers', games: 'games', platforms: 'platforms', parties: 'parties',
  };
  function paintGroupFilter() {
    const what = FILTER_WHAT[group] || 'this list';
    const ph = `Filter ${what}`;
    if (gFilterIn.placeholder !== ph) { gFilterIn.placeholder = ph; gFilterIn.setAttribute('aria-label', ph); }
    if (gFilterIn.value !== gFilter && !_gComposing) gFilterIn.value = gFilter;
    gFilterNum.textContent = gFilter && groupAll.length
      ? `${groupItems.length.toLocaleString()} of ${groupAll.length.toLocaleString()}` : '';
  }
  function paintGroupEmpty() {
    if (gFilter && groupAll.length && !groupItems.length) {
      emptyEl.textContent = `Nothing here matches “${gFilter.trim()}”.`;
      emptyEl.classList.remove('hidden');
    } else if (mode === 'groups') {
      emptyEl.classList.add('hidden');
    }
  }
  function applyGroupFilter() {
    if (gFilterIn.value === gFilter) return;
    gFilter = gFilterIn.value;
    // (typed while the list loads: it applies when the list comes)
    if (mode !== 'groups') return;
    groupItems = filterItems(groupAll, groupName, gFilter);
    for (const row of vl.rows()) row.__item = null;
    vl.setCount(groupItems.length);
    root.scrollTop = 0;
    vl.render(true);
    paintGroupFilter();
    paintGroupEmpty();
    paintAz();
  }
  let _gComposing = false;
  gFilterIn.addEventListener('compositionstart', () => { _gComposing = true; });
  gFilterIn.addEventListener('compositionend', () => { _gComposing = false; applyGroupFilter(); });
  gFilterIn.addEventListener('input', (e) => { if (_gComposing || e.isComposing) return; applyGroupFilter(); });
  gFilterIn.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') { e.preventDefault(); gFilterIn.value = ''; applyGroupFilter(); }
    else if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); gFilterIn.blur(); }
  });

  // ── The View key (All and the group lists) ──
  // "View: All / My music / Online" beside All's Play / Shuffle and a group
  // list's filter, while the account sees both kinds of music (scope_key.js
  // shown()): a sheet of the three; the pick is the account's ``view_scope``
  // (the desktop's switch too).  A change draws the list again from its top.
  function paintViewKeys() {
    const place = viewKeyPlace({ group, crumb: !!crumb, inFolder: inFolder(), shown: !!(vs && vs.shown()) });
    const txt = viewKeyText(vs ? vs.scope() : 'all');
    for (const [el, at] of [[viewKeyG, 'filter'], [viewKeyH, 'head']]) {
      el.classList.toggle('hidden', place !== at);
      if (el.textContent !== txt) el.textContent = txt;
      el.setAttribute('aria-label', `${txt}. Choose the music the lists show`);
    }
  }
  function openViewSheet() {
    if (!vs) return;
    const cur = vs.scope();
    const word = (k) => (k.scope === 'all' ? 'All music' : k.label);
    ctx.showSheet({
      title: 'View',
      text: 'The music All and these lists show. Search always looks in all of it.',
      actions: VIEW_KEYS.map((k) => ({
        label: `${k.scope === cur ? '\u2713 ' : ''}${word(k)}`,
        onSelect: () => {
          if (k.scope === cur) return;
          vs.pick(k.scope).then((ok) => { if (!ok) ctx.toast('Couldn\u2019t save the View \u2014 try again.', 'error'); });
        },
      })),
    });
  }
  viewKeyG.addEventListener('click', openViewSheet);
  viewKeyH.addEventListener('click', openViewSheet);
  if (vs) {
    // (the switch drawn or not: the two kinds' sizes came, a scan ended)
    vs.onChange(() => paintViewKeys());
    // Another View: the list on screen from its top; a group list kept for
    // Back is read again when shown.
    document.addEventListener('sb:view-scope', () => {
      snapStale();
      if (crumb || inFolder()) return;
      if (group === 'all' || SCOPED_GROUPS.has(group)) render();
    });
    // Another account's prefs read: the genres as its names switch has them.
    document.addEventListener('sb:m-prefs-read', () => {
      if (mode === 'groups' && group === 'genres' && !crumb && !inFolder()) render();
    });
  }

  // ── The genres' keys: "Hide N one-track genres" / "Show all N genres"
  // (genre_list.js — this browser's ``sb_genres_all``, as the desktop's) and
  // "Games, groups, parties" (the account's ``genre_names_web``; only while
  // the server makes such names: ``names_available``). ──
  function paintGenreKeys(on = true) {
    const was = !gKeys.classList.contains('hidden');
    const show = on && group === 'genres' && !crumb && !!genreMeta;
    let any = false;
    if (show) {
      const t = genreToggleText(genreMeta, readShowAllGenres());
      gSingle.hidden = !t;
      if (t) { gSingle.textContent = t.text; gSingle.title = t.title; any = true; }
      const n = namesSwitchText(readGenreNames(vs && vs.prefs));
      gNames.hidden = !genreMeta.namesShown;
      gNames.textContent = n.text;
      gNames.title = n.title;
      gNames.setAttribute('aria-pressed', n.pressed ? 'true' : 'false');
      if (genreMeta.namesShown) any = true;
    }
    gKeys.classList.toggle('hidden', !any);
    if (was !== any && mode) { measureChrome(); vl.render(true); }
  }
  gSingle.addEventListener('click', () => {
    if (group !== 'genres' || !groupRaw) return;
    saveShowAllGenres(!readShowAllGenres());
    const got = groupReplyRowsOf('genres', groupRaw, readShowAllGenres());
    genreMeta = got.genre;
    groupAll = got.rows;
    groupItems = filterItems(groupAll, groupName, gFilter);
    for (const row of vl.rows()) row.__item = null;
    if (mode === 'groups') { vl.setCount(groupItems.length); vl.render(true); }
    else renderGroupItems();
    paintGroupFilter();
    paintGroupEmpty();
    paintGenreKeys();
    paintAz();
  });
  gNames.addEventListener('click', async () => {
    if (!vs || gNames.getAttribute('aria-busy') === 'true') return;
    const want = !readGenreNames(vs.prefs);
    gNames.setAttribute('aria-busy', 'true');
    const ok = await vs.putPrefs({ [GENRE_NAMES_PREF]: want });
    gNames.removeAttribute('aria-busy');
    if (!ok) { ctx.toast('Couldn\u2019t save the setting \u2014 try again.', 'error'); return; }
    if (group === 'genres' && !crumb) render();
  });

  // ── The A–Z strip ──
  // At the right edge of a long group list by name: a finger on it (or a
  // drag along it) brings the first row of that letter to the top — the
  // nearest letter after it when none files under it (lists.js).  Letters
  // with no row are dimmed.  The letter under the finger shows large beside
  // the strip while it is held.
  let _azInitials = null;          // groupItems' letters (per list shown)
  let _azWanted = false;           // a list the strip belongs beside (placeAz: room for it)
  const AZ_MIN_PX = 27 * 11;       // (less: letters too close to read or hit — a landscape phone)
  function azInitials() {
    if (!_azInitials || _azInitials.items !== groupItems) {
      _azInitials = { items: groupItems, list: groupItems.map((it) => azKeyOf(groupName(it))) };
    }
    return _azInitials.list;
  }
  function azShow(on) {
    if (!on) _azWanted = false;
    azEl.classList.toggle('hidden', !on);
    root.classList.toggle('m-az-on', on);
    if (!on) azBubble.classList.remove('on');
  }
  function paintAz() {
    const on = mode === 'groups' && AZ_GROUPS.has(group) && groupItems.length > AZ_MIN_ROWS;
    if (!on) { azShow(false); return; }
    _azWanted = true;
    const have = new Set(azInitials());
    for (const b of azEl.querySelectorAll('.m-az-letter')) b.classList.toggle('m-az-off', !have.has(b.dataset.ch));
    placeAz();
  }
  // The strip spans the list's part of the screen: under the chips and the
  // filter, down to the view's foot — where that is tall enough for its letters.
  function placeAz() {
    if (!_azWanted) return;
    const r = root.getBoundingClientRect();
    if (!(r.height > 0)) return;
    const room = r.bottom - (r.top + barH);
    const fits = room >= AZ_MIN_PX;
    azEl.classList.toggle('hidden', !fits);
    root.classList.toggle('m-az-on', fits);
    if (!fits) { azBubble.classList.remove('on'); return; }
    azEl.style.top = `${Math.round(r.top + barH)}px`;
    azEl.style.bottom = `${Math.max(0, Math.round(window.innerHeight - r.bottom))}px`;
  }
  function azJump(ch) {
    const idx = indexForLetter(azInitials(), ch);
    azBubble.textContent = ch;
    azBubble.classList.add('on');
    if (idx >= 0) vl.scrollToIndex(idx, 'start');
  }
  let _azPointer = null, _azLast = '';
  function azLetterAt(clientY) {
    const r = azEl.getBoundingClientRect();
    return letterAt(clientY - r.top, r.height);
  }
  azEl.addEventListener('pointerdown', (e) => {
    if (e.button > 0) return;
    e.preventDefault();
    _azPointer = e.pointerId;
    try { azEl.setPointerCapture(e.pointerId); } catch (_) { /* old engine */ }
    _azLast = azLetterAt(e.clientY);
    azJump(_azLast);
  });
  azEl.addEventListener('pointermove', (e) => {
    if (e.pointerId !== _azPointer) return;
    const ch = azLetterAt(e.clientY);
    if (ch !== _azLast) { _azLast = ch; azJump(ch); }
  });
  const azEnd = (e) => {
    if (e.pointerId !== _azPointer) return;
    _azPointer = null;
    azBubble.classList.remove('on');
  };
  azEl.addEventListener('pointerup', azEnd);
  azEl.addEventListener('pointercancel', azEnd);
  azEl.addEventListener('lostpointercapture', azEnd);
  // (a screen reader's double tap, a switch: a click on a letter's key)
  azEl.addEventListener('click', (e) => {
    const b = e.target.closest && e.target.closest('.m-az-letter');
    if (!b || _azPointer != null || e.detail > 0) return;
    azJump(b.dataset.ch);
    setTimeout(() => azBubble.classList.remove('on'), 600);
  });
  window.addEventListener('resize', placeAz);

  // ── Home (views/home.js) ─────────────────────────────────────────────
  // Mounted at its first showing and kept: Back from a level it opened shows
  // it again with no request, scrolled where it was, each shelf too.
  let home = null;
  let homeNotice = false;     // D9's one-time line: (plays) => due? (set at the landing, below)
  function homeView() {
    if (!home) {
      home = mountHome(homeEl, {
        scroller: root, toast: ctx.toast, showSheet: ctx.showSheet, sheetOpen: ctx.sheetOpen,
        navigate: ctx.navigate, gctx, open: openFromHome,
        allTracks: () => { chooseChip('all'); render(); },
        shown: () => isActive() && group === 'home' && !crumb,
        newHomeNotice: homeNotice,
      });
    }
    return home;
  }
  // A card or a row's link on Home: {view: 'album' | 'composer' | 'search' |
  // 'whole', …} → that level, as a crumb under Home (its Back: Home again).
  function openFromHome(t) {
    if (!t || group !== 'home') return;
    if (t.view === 'folder') { openHomeFolder(t); return; }
    let c = null;
    if (t.view === 'album') {
      const name = String(t.album || '');
      if (!name.trim()) return;
      const aa = String(t.album_artist || '').trim(), ar = String(t.artist || '').trim();
      // (as openGroup opens an album by one of its tracks)
      if (aa) c = { label: `${aa} \u2014 ${name}`, field: 'album', value: name, extraField: 'album_artist', extraValue: aa };
      else if (t.track_id) c = { label: name, field: 'album', value: name, of: { id: String(t.track_id), album: name, artist: ar } };
      else if (ar) c = { label: `${ar} \u2014 ${name}`, field: 'album', value: name, extraField: 'artist', extraValue: ar };
      else c = { label: name, field: 'album', value: name };
    } else if (t.view === 'composer' && String(t.name || '').trim()) {
      c = { label: String(t.name), field: 'composer', value: String(t.name) };
    } else if (t.view === 'search' && String(t.q || '').trim()) {
      c = { label: t.label || 'Tracks', field: 'q', value: String(t.q), url: '/api/tracks', sort: t.sort || null };
    } else if (t.view === 'whole' && typeof t.load === 'function') {
      c = { label: t.label || 'Tracks', whole: t.load, emptyText: t.emptyText || '' };
    }
    if (!c) return;
    if (Number(t.count) > 0) c.count = Number(t.count);
    groupSnap = crumb || !home ? null : { group: 'home', home: home.state() };
    crumb = c;
    render();
    requestAnimationFrame(() => {
      const a = document.activeElement;
      if (!a || a === document.body || !a.offsetParent) backBtn.focus({ preventScroll: true });
    });
  }

  // A folder card on Home (PLAN §3.4 ``openFolder``): that folder in the
  // Folders browse — its music folder and the folders between as the levels
  // above it (each read when shown) — and Back at that level comes to Home
  // again, scrolled and focused as it was (``homeFolder``).  A folder no
  // music folder holds (or the music folders can't be read): ``t.whole``,
  // the folder's own tracks as a list under Home.
  async function openHomeFolder(t) {
    let roots = fRoots;
    if (!roots || Date.now() - fRootsAt > ROOTS_FRESH_MS) {
      try { roots = await loadRoots(); } catch (_) { roots = fRoots; }
    }
    if (group !== 'home' || crumb || !home) return;            // (Home was left meanwhile)
    const at = levelsTo(t.path, roots || []);
    if (!at.length) { if (t.whole) openFromHome(t.whole); return; }
    const snap = { group: 'home', home: home.state() };
    // (the Folders as they were — open levels, Continue, the place kept on
    // this device and not yet opened — come back with Home; meanwhile the
    // kept place is set aside, so the top of the path lists the music folders)
    let saved = null;
    try { saved = localStorage.getItem(FOLDERS_KEY); } catch (_) { /* storage off */ }
    const prev = { stack: fStack, last: fLast, pending: fPending, lastPending: fLastPending, saved };
    fPending = null;
    fLastPending = null;
    chooseChip('folders', { remember: false });                // (the chip the user chose stays the one kept)
    fStack = levelsOf(at);
    fLast = fStack.slice();
    homeFolder = { depth: fStack.length, snap, prev };
    saveFolders();
    render();
    requestAnimationFrame(() => {
      const a = document.activeElement;
      if (!a || a === document.body || !a.offsetParent) backBtn.focus({ preventScroll: true });
    });
  }
  // Back from the folder Home opened (``top``: the Library key again — Home
  // from its top): the Folders as they were, Home as it was left.
  function homeFromFolder({ top = false } = {}) {
    const hf = homeFolder;
    const leaving = curLevel();
    if (leaving && shownLevel === leaving && mode === 'folder') leaving.scrollTop = root.scrollTop;
    const p = hf.prev;
    fStack = p.stack;
    fLast = p.last;
    fPending = p.pending;
    fLastPending = p.lastPending;
    chooseChip('home', { remember: false });
    // (saveFolders, just run, wrote the place it knows: the one kept before goes back as it was)
    try { if (p.saved == null) localStorage.removeItem(FOLDERS_KEY); else localStorage.setItem(FOLDERS_KEY, p.saved); } catch (_) { /* storage off */ }
    render({ restore: top ? null : hf.snap });
  }

  function openGroup(item) {
    const { value, display } = groupValue(item);
    // The list as it is left: Back shows it again (no request).
    groupSnap = mode === 'groups' && groupAll.length
      ? { group, all: groupAll, filter: gFilter, scrollTop: root.scrollTop, stale: false,
          raw: groupRaw, genre: genreMeta } : null;
    if (groupField === 'year_min') {
      // Exact-year filter via year_min + year_max
      crumb = {
        label: String(value), field: 'year_min', value: String(value),
        extraField: 'year_max', extraValue: String(value),
      };
    } else if (item.label && !String(value).trim()) {
      // "[No Artist]" / "[No Album Artist]" / "[No Album]" / "[No Genre]": the
      // tracks whose tag is blank — the rows the bucket counts.  (``artist=``
      // with no value is no filter at all: it listed, played and shuffled the
      // whole library.)
      crumb = { label: display, field: 'untagged', value: groupField, url: '/api/tracks' };
    } else if (groupField === 'album' && item.of && typeof item.of === 'object') {
      // One album of the name, by one of its tracks (Now Playing's "Go to
      // album", a Search album row) — as the desktop's Album link opens it:
      // by the track's album artist when it has one; else every track of the
      // name is read and ``albumOfTrack`` picks the album (loadAlbumOf).
      const aa = String(item.of.album_artist || '').trim();
      crumb = aa
        ? { label: `${aa} \u2014 ${display}`, field: 'album', value: String(value),
            extraField: 'album_artist', extraValue: aa }
        : { label: display, field: 'album', value: String(value), of: item.of };
    } else if (groupField === 'artist' && item.composer) {
      // An Artists row of a scene musician folds every spelling of his name
      // (the server's composer identity): its tracks are the composer's —
      // the rows the row counts.
      crumb = { label: display, field: 'composer', value: String(item.composer) };
    } else {
      crumb = { label: display, field: groupField, value: String(value) };
    }
    // (said under Play / Shuffle: the group's count)
    crumb.count = Number(item.count) || null;
    render();
  }

  function emojiFor(g) {
    return ({
      artists: '🎤', album_artists: '🎤', albums: '💿', genres: '🏷', years: '📅',
      composers: '🎼', games: '🎮', platforms: '🕹', parties: '🎉',
    })[g] || '🎵';
  }

  function cleanupGestures() {
    _gestureCleanups.forEach(fn => fn());
    _gestureCleanups = [];
    if (_dragCleanup) { _dragCleanup(); _dragCleanup = null; }
  }

  // Now-playing row highlight.  Mobile library rows subscribed to nothing, so
  // the .m-row.playing style (mobile.css) only ever lit up in the Queue view —
  // you could stare at the playing track and get zero feedback.  One listener;
  // rows filled later take the state in fillRow.
  function markPlaying() {
    if (mode !== 'tracks' && mode !== 'pltracks' && mode !== 'folder') return;
    const cur = _nowPlayingId();
    for (const row of vl.rows()) {
      row.classList.toggle('playing', !!cur && row.dataset.trackId === cur);
    }
  }
  Player.on('trackchange', markPlaying);
  Player.on('statechange', markPlaying);       // (a start that failed: no row is lit)

  // ── Folders ──────────────────────────────────────────────────────────
  // The Folders key lists the music folders (GET /api/library/dirs), named by
  // their alias (GET /api/ui-config) or, a collection, by its label: a band
  // for the folders on drives and shares, one for the online collections.  A
  // healthy one shows no lamp; one that can't be reached is greyed, with a red
  // lamp and the note that its tracks are kept, and isn't opened (no request
  // goes to it).  An online collection that is offline still opens: it is
  // listed from its index.
  //
  // A folder opens on a screen of its own: its subfolders (GET
  // /api/fstree/children, in the server's order — numbers as numbers), then
  // its own tracks (GET /api/fstree/tracks-with-meta, page by page; the server
  // applies "Hide duplicates when browsing folders" and marks the tracks that
  // can't play).  Play and Shuffle head the list and say what they cover: a
  // folder's own tracks, or — a folder of folders — everything under it, as
  // the desktop's folder view plays it, through the same queue source.  A
  // folder of many subfolders opens with its filter field.
  //
  // Opening a folder here never asks the server to read the disk or the share
  // again (the desktop's folder view does): browsing on a phone doesn't make a
  // NAS rescan.

  const KIND_TEXT = { drive: 'Drive', share: 'Network share', collection: 'Online collection' };
  const FILTER_OPEN_AT = 50;       // subfolders: the filter field shows at once
  const QUEUE_ADD_MAX  = 500;      // tracks "Add to Queue" takes from a folder at most
  const FOLDERS_KEY    = 'sb_m_folders';

  function curLevel() { return fStack.length ? fStack[fStack.length - 1] : null; }
  function inFolder() { return group === 'folders' && fStack.length > 0; }
  function rootInfo(path) { return (fRoots || []).find((r) => r.path === path) || null; }
  // What row ``i`` of the open folder shows: a subfolder, then its tracks.
  function folderItem(i) {
    const lv = curLevel();
    if (!lv) return undefined;
    return i < lv.shown.length ? lv.shown[i] : tracks[i - lv.shown.length];
  }
  // (while its filter holds text, a folder lists only the matching subfolders)
  function folderCount(lv) { return lv ? lv.shown.length + (lv.filter ? 0 : lv.tracks.length) : 0; }
  function listCount() {
    return mode === 'folder' ? folderCount(curLevel()) : mode === 'groups' ? groupItems.length : tracks.length;
  }
  function newLevel(path, rootPath, name) {
    return { path, root: rootPath, name, children: null, shown: [], tracks: [], total: null, offset: 0,
             exhausted: false, loading: false, deep: null, filter: '', filterOpen: null,
             scrollTop: 0, from: null, restore: null, blocked: false };
  }
  // A folder read again from the server the next time it is drawn.
  function forgetFolder(lv) {
    if (lv) Object.assign(lv, { children: null, shown: [], tracks: [], total: null, offset: 0,
                                exhausted: false, deep: null });
  }
  // Rows the open folder's tracks lost (they left the library): the server's
  // list lost them too, so the next page starts that many rows earlier.
  function folderTracksLeft(gone) {
    const lv = curLevel();
    if (!lv) return;
    lv.tracks = tracks;
    lv.offset = Math.max(0, lv.offset - gone);
    if (typeof lv.total === 'number') lv.total = Math.max(0, lv.total - gone);
  }
  // The folder (or the home) on screen is about to be drawn again in place:
  // it comes back where it is scrolled.
  function noteFolderStay() {
    if (group !== 'folders') return;
    const lv = curLevel();
    if (lv && shownLevel === lv && mode === 'folder' && !lv.restore) {
      lv.scrollTop = root.scrollTop; lv.restore = 'stay';
    } else if (!lv && shownLevel === null && !fHome.restore) {
      fHome.scrollTop = root.scrollTop; fHome.restore = 'stay';
    }
  }

  // ── History ──
  // Going into a folder or a group puts ONE entry in the browser's history
  // (the desktop library does the same): the system Back — Android's, Safari's
  // edge swipe, a browser's — takes it out, and the view goes one level up and
  // puts a new entry in while it is still below the top.  The on-screen Back
  // goes through the same entry, so both walk alike; an open action sheet
  // closes first.  A tab switch keeps the entry (app.js keeps history.state);
  // Back from another tab returns to the Library, at the same folder.  Only an
  // entry this page put in counts (``_pushed``: a reload keeps history.state).
  const SENTINEL = 'sbLib';
  let _pushed = false, _consume = false;
  function isActive() { return root.classList.contains('active'); }
  function inDrill() { return inFolder() || !!crumb; }
  function armed() {
    try { return _pushed && !!(history.state && history.state[SENTINEL]); } catch (_) { return false; }
  }
  function arm() {
    if (!isActive() || !inDrill() || armed()) return;
    try { history.pushState({ [SENTINEL]: true }, ''); _pushed = true; } catch (_) { /* no history */ }
  }
  // The history follows the view: an entry while it is below the top, none at
  // the top (an entry left over is taken out — quietly).
  function syncHistory() {
    if (!isActive()) return;
    // (an entry of ours an earlier page load put in, reached after this view
    // mounted — a reload on Now Playing opened from inside a group, then its
    // tab: ours, taken out below unless a level stands for it)
    try {
      if (!_pushed && history.state && history.state[SENTINEL] && !history.state.sbSheet) _pushed = true;
    } catch (_) { /* no history */ }
    if (inDrill()) { arm(); return; }
    if (armed()) { _consume = true; try { history.back(); } catch (_) { _consume = false; } }
  }
  window.addEventListener('popstate', (e) => {
    if (e && e.sbSheet) return;            // (the action sheet's own entry: app.js closed it)
    // (a view's entry — Now Playing, Settings: app.js switched views; one this
    // view's own Back led to is no longer awaited)
    if (e && e.sbView) { _consume = false; return; }
    if (_consume) { _consume = false; arm(); return; }
    if (!isActive()) return;
    if (ctx.sheetOpen && ctx.sheetOpen()) { ctx.hideSheet(); arm(); return; }
    up();
    arm();
  });
  // A reload keeps the current entry's state: an entry this view put in before
  // is still there — it counts as ours (a group or a folder that doesn't come
  // back takes it out at the first render, one that does uses it).
  try { if (history.state && history.state[SENTINEL]) _pushed = true; } catch (_) { /* no history */ }
  // Back on the Library from another tab: its level gets its entry again (or
  // one left over — the folder went away meanwhile — is taken out).
  root.addEventListener('viewactive', () => {
    syncHistory();
    // (app.js wrote the view's name in the top bar: Home says HOME)
    const atHome = group === 'home' && !crumb;
    ctx.setTitle?.(atHome ? 'Home' : null);
    ctx.setHomeShown?.(atHome);
    if (atHome && home) home.show();
  });
  // The Library key pressed again while the Library shows: to the top of the
  // chosen list (the Folders home, the artists …), and then to its first row.
  root.addEventListener('viewreselect', () => {
    if (inFolder()) { if (homeFolder) homeFromFolder({ top: true }); else goToDepth(0); return; }
    if (crumb && group === 'home') { crumb = null; groupSnap = null; render(); return; }   // (Home, from its top)
    if (crumb) { crumb = null; render({ restore: groupSnap && { ...groupSnap, scrollTop: 0 } }); return; }
    if (group === 'home' && home) { home.reselect(); return; }
    try { root.scrollTo({ top: 0, behavior: 'smooth' }); } catch (_) { root.scrollTop = 0; }
  });

  // One level up: the folder it was opened from (or the home, or out of a group).
  function up() {
    if (inFolder()) {
      if (homeFolder && fStack.length <= homeFolder.depth) { homeFromFolder(); return true; }
      goToDepth(fStack.length - 1);
      return true;
    }
    if (crumb) {
      // (the list it was opened from, as it was left — groupSnap; a group
      // another view opened with a way back — the Search's rows — goes back
      // there, the chip's list under it)
      const snap = groupSnap && groupSnap.group === group ? groupSnap : null;
      const back = crumb.back;
      crumb = null;
      render({ restore: snap });
      if (back) back();
      return true;
    }
    return false;
  }

  // Another view opens a group here (Now Playing's "Go to artist / album"):
  // {kind: 'artist' | 'album_artist' | 'album' | 'genre', value} → that chip,
  // (``composer``: an Artists row of a scene musician — his tracks; ``of``:
  // the track an album is opened by — that one album, not every album of the
  // name; ``count``: the group's size, when the caller knows it)
  // that group's tracks; Back goes to the chip's list — or, with ``back`` (a
  // function: the Search's rows), there.  The caller shows the Library first
  // (ctx.navigate).  The open folders stay kept (as with a chip's tap).
  const KIND_CHIP = { artist: 'artists', album_artist: 'album_artists', album: 'albums', genre: 'genres' };
  document.addEventListener('sb:m-open-group', (e) => {
    const d = (e && e.detail) || {};
    const g = KIND_CHIP[d.kind];
    const value = d.value == null ? '' : String(d.value);
    if (!g || !value.trim()) return;
    chooseChip(g, { remember: false });     // (the chip the user chose stays the one kept)
    groupField = fieldMap[g];
    mode = null;                             // (no group list is left: Back reads it)
    openGroup({ [groupField]: value, ...(d.label ? { label: String(d.label) } : {}),
                ...(g === 'artists' && d.composer ? { composer: String(d.composer) } : {}),
                ...(g === 'albums' && d.of && typeof d.of === 'object' ? { of: d.of } : {}),
                ...(Number(d.count) > 0 ? { count: Number(d.count) } : {}) });
    if (crumb && typeof d.back === 'function') crumb.back = d.back;
    // (focus was on the other view's key, hidden now: the Back key takes it)
    requestAnimationFrame(() => {
      const a = document.activeElement;
      if (!a || a === document.body || !a.offsetParent) backBtn.focus({ preventScroll: true });
    });
  });
  // Straight to the level ``n`` folders down (0: the Folders home): it comes
  // back where it was scrolled, the folder you came from flashing.
  function goToDepth(n) {
    if (n < 0 || n >= fStack.length) return;
    if (homeFolder && n < homeFolder.depth) homeFolder = null;   // (above it: the Folders' own way now)
    // (the folder left keeps its place: Continue on the home goes back there)
    const leaving = curLevel();
    if (leaving && shownLevel === leaving && mode === 'folder') leaving.scrollTop = root.scrollTop;
    if (n === 0) fHome.from = fStack[0].path;     // (also after a reload: the home never opened it)
    fStack.length = n;
    const lv = curLevel();
    if (lv) lv.restore = 'back'; else fHome.restore = 'back';
    saveFolders();
    render();
  }

  // ── Kept on this device ──
  // The music folder's hash and the names of the folders below it (never a
  // share's address); and whether the Folders key was the one chosen.
  function saveFolders() {
    try {
      // (a folder found gone is not kept: the folders above it are)
      const gone = fStack.findIndex((l) => l.gone);
      const keep = gone >= 0 ? fStack.slice(0, gone) : fStack;
      const at = fRoots ? savePath(keep, fRoots) : fPending;
      const last = fRoots ? savePath(fLast || [], fRoots) : fLastPending;
      localStorage.setItem(FOLDERS_KEY, JSON.stringify({ open: group === 'folders', at: at || null, last: last || null }));
    } catch (_) { /* storage off: not kept */ }
  }
  // Levels for kept folders ([{path, name}]); each knows the one below it.
  function levelsOf(at) {
    const levels = at.map((e) => newLevel(e.path, at[0].path, e.name));
    levels.forEach((l, i) => { if (i + 1 < levels.length) l.from = levels[i + 1].path; });
    return levels;
  }
  function loadSavedFolders() {
    try {
      const v = JSON.parse(localStorage.getItem(FOLDERS_KEY) || 'null');
      return v && typeof v === 'object' ? v : null;
    } catch (_) { return null; }
  }

  // ── The music folders ──
  async function loadRoots() {
    const [dRes, cRes] = await Promise.all([
      fetch('/api/library/dirs'),
      fetch('/api/ui-config').catch(() => null),
    ]);
    if (!dRes.ok) throw new Error(`HTTP ${dRes.status}`);
    const dirs = (((await dRes.json()) || {}).dirs || []).filter((d) => d && typeof d.path === 'string' && d.path);
    let aliases = {};
    try { if (cRes && cRes.ok) aliases = ((await cRes.json()) || {}).folder_aliases || {}; } catch (_) { /* names from the paths */ }
    fRoots = dirs.map((d) => ({
      path: d.path, hash: d.path_hash || '', name: rootLabel(d, aliases), kind: rootKind(d),
      status: d.status === 'unavailable' ? 'unavailable' : 'ok', catalogue: d.catalogue || '',
      count: Number(d.track_count) || 0,
    }));
    fRootsAt = Date.now();
    return fRoots;
  }
  // A folder is opened with its music folder's status at most this old (the
  // server answers from a probe it keeps a few seconds).
  const ROOTS_FRESH_MS = 15000;
  // The music folder a path lies in can't be reached (an online collection
  // still opens): what to say instead of asking for it.
  function blockedNote(path) {
    const r = rootOf(path, fRoots);
    if (!r || r.status !== 'unavailable' || r.catalogue) return '';
    return `${r.name} can’t be reached right now. Its tracks are kept — reconnect the `
           + `${r.kind === 'drive' ? 'drive' : 'share'} to browse it.`;
  }

  async function loadFolderHome() {
    const gen = viewGen;
    shownLevel = null;
    loadEl.classList.remove('hidden');
    try {
      const roots = await loadRoots();
      if (gen !== viewGen) return;
      if (fLastPending) {                  // (the home's Continue, as kept on this device)
        const last = restorePath(fLastPending, roots);
        fLastPending = null;
        fLast = last.length ? levelsOf(last) : null;
      }
      if (fPending) {                      // (where the Folders key was left on this device)
        const at = restorePath(fPending, roots);
        fPending = null;
        if (at.length) {
          fStack = levelsOf(at);
          if (!fLast) fLast = fStack.slice();
          render();
          return;
        }
        saveFolders();
      }
      renderFolderHome(roots);
      syncHistory();                       // (a kept folder that didn't come back: no entry left)
    } catch (err) {
      console.error('Folders load failed', err);
      showLoadError(gen);
    } finally {
      if (gen === viewGen) loadEl.classList.add('hidden');
    }
  }

  // The home is a short list: plain rows, not the virtual list.
  function renderFolderHome(roots) {
    if (!roots.length) {
      emptyEl.textContent = 'No music folders yet — add one in Settings on the desktop page.';
      emptyEl.classList.remove('hidden');
      return;
    }
    emptyEl.classList.add('hidden');
    let from = null;
    // Continue: back to the last folder opened (below a music folder) — the
    // selector keys step aside inside a folder, so this is the way back to it
    // from another list.
    const last = fLast && fLast.length >= 2 && roots.some((r) => r.path === fLast[0].path) ? fLast : null;
    if (last) {
      const band = document.createElement('div');
      band.className = 'm-fband';
      band.setAttribute('role', 'heading');
      band.setAttribute('aria-level', '2');
      band.textContent = 'Continue';
      listEl.appendChild(band);
      listEl.appendChild(continueRow(last));
    }
    for (const [title, list] of [['Your folders', roots.filter((r) => r.kind !== 'collection')],
                                 ['Online collections', roots.filter((r) => r.kind === 'collection')]]) {
      if (!list.length) continue;
      const band = document.createElement('div');
      band.className = 'm-fband';
      band.setAttribute('role', 'heading');
      band.setAttribute('aria-level', '2');
      band.textContent = title;
      listEl.appendChild(band);
      for (const r of list) {
        const row = rootRow(r);
        if (r.path === fHome.from) from = row;
        listEl.appendChild(row);
      }
    }
    const how = fHome.restore;
    fHome.restore = null;
    if (how) root.scrollTop = fHome.scrollTop || 0;
    if (how === 'back' && from) pulseRow(from);
  }

  function rootRow(r) {
    const off = r.status === 'unavailable';
    const blocked = off && !r.catalogue;
    // (the badge says it can't be reached; a tap says what to do)
    const sub = blocked ? 'Its tracks are kept'
      : `${KIND_TEXT[r.kind]}${r.count ? ` · ${countTracks(r.count)}` : ''}`;
    const row = document.createElement('div');
    row.className = `m-row m-froot${blocked ? ' m-froot--off' : ''}`;
    row.innerHTML = `
      <div class="m-row-content">
        <div class="m-row-art"><span>${r.kind === 'drive' ? '📁' : '🌐'}</span></div>
        <div class="m-row-meta"><div class="m-row-title">${esc(r.name)}</div><div class="m-row-artist">${esc(sub)}</div></div>
        ${off ? `<span class="m-froot-badge">${r.catalogue ? 'offline' : 'unavailable'}</span><span class="m-froot-lamp" aria-hidden="true"></span>` : ''}
        ${blocked ? '' : '<span class="m-row-chev" aria-hidden="true">›</span>'}
      </div>`;
    row.setAttribute('role', 'button');
    row.tabIndex = 0;
    row.setAttribute('aria-label', `${r.name}, ${off ? (r.catalogue ? 'offline, ' : 'can’t be reached, ') : ''}${sub}`);
    _gestureCleanups.push(attachRowGestures(row, {
      onTap: () => openRoot(r),
      onLongPress: blocked ? undefined : () => folderSheet(r.path, r.name),
    }));
    // (a keyboard: Enter / Space opens it, the menu key or Shift+F10 its sheet)
    row.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openRoot(r); }
      else if (!blocked && (e.key === 'ContextMenu' || (e.shiftKey && e.key === 'F10'))) {
        e.preventDefault(); folderSheet(r.path, r.name);
      }
    });
    return row;
  }

  function continueRow(last) {
    const lv = last[last.length - 1];
    const name = folderLabel(lv.name);
    const above = parentsText(last.slice(0, -1).map((l) => l.name), 3);
    const row = document.createElement('div');
    row.className = 'm-row m-froot m-fcontinue';
    row.innerHTML = `
      <div class="m-row-content">
        <div class="m-row-art"><span>${isArchiveFolder(lv.name) ? '🗜' : '📁'}</span></div>
        <div class="m-row-meta"><div class="m-row-title">${esc(name)}</div><div class="m-row-artist">${esc(above)}</div></div>
        <span class="m-row-chev" aria-hidden="true">›</span>
      </div>`;
    row.setAttribute('role', 'button');
    row.tabIndex = 0;
    row.setAttribute('aria-label', `Continue in ${name}, in ${above}`);
    const go = () => {
      fStack = last.slice();
      const at = curLevel();
      at.restore = 'stay';                 // (as it was left)
      saveFolders();
      render();
    };
    _gestureCleanups.push(attachRowGestures(row, { onTap: go }));
    row.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); go(); } });
    return row;
  }

  function openRoot(r) {
    if (r.status === 'unavailable' && !r.catalogue) {
      ctx.toast(`${r.name} can’t be reached right now. Its tracks are kept — reconnect the `
                + `${r.kind === 'drive' ? 'drive' : 'share'} to browse it.`);
      return;
    }
    fHome.scrollTop = root.scrollTop;
    fHome.from = r.path;
    fStack = [newLevel(r.path, r.path, r.name)];
    fLast = fStack.slice();
    saveFolders();
    render();
  }

  function openFolder(f) {
    const lv = curLevel();
    if (!lv || !f || !f.path) return;
    lv.scrollTop = root.scrollTop;
    lv.from = f.path;
    lv.restore = null;
    fStack.push(newLevel(f.path, lv.root, f.name));
    fLast = fStack.slice();
    saveFolders();
    render();
  }

  // The bar: Back, the folder's name under the folders above it (tap it: a
  // sheet to go straight up to any of them), the filter key.
  function paintFolderBar(lv) {
    const parents = fStack.slice(0, -1).map((l) => l.name);
    const name = folderLabel(lv.name);
    const small = document.createElement('small');
    small.className = 'm-crumb-parent';
    small.textContent = `${parents.length ? parentsText(parents) : 'Folders'} ›`;
    const big = document.createElement('span');
    big.className = 'm-crumb-name';
    big.textContent = name;
    // (a button in the heading: a keyboard reaches the sheet too)
    const path = document.createElement('button');
    path.type = 'button';
    path.className = 'm-crumb-path';
    path.setAttribute('aria-label', parents.length ? 'Go to a folder above' : 'Go to the Folders list');
    path.setAttribute('aria-haspopup', 'dialog');
    path.append(small, big);
    crumbText.replaceChildren(path);
    crumbText.classList.add('m-crumb-text--path');
    crumbText.setAttribute('role', 'heading');
    crumbText.setAttribute('aria-level', '2');
    crumbText.setAttribute('aria-label', [name, ...parents.slice().reverse().map(folderLabel)].join(', in '));
    crumbText.tabIndex = -1;
    backBtn.setAttribute('aria-label', `Back to ${parents.length ? folderLabel(parents[parents.length - 1]) : 'Folders'}`);
    crumbBar.classList.remove('hidden');
  }
  // A group's crumb: its name only.
  function plainCrumb(label) {
    if (crumbText.classList.contains('m-crumb-text--path')) {
      crumbText.classList.remove('m-crumb-text--path');
      for (const a of ['role', 'aria-level', 'aria-label', 'tabindex']) crumbText.removeAttribute(a);
    }
    crumbText.textContent = label || '';
    backBtn.setAttribute('aria-label', 'Back');
  }
  crumbText.addEventListener('click', () => {
    if (!inFolder()) return;
    const lv = curLevel();
    ctx.showSheet({ title: folderLabel(lv.name), actions: [
      { label: '↑ Folders', onSelect: () => goToDepth(0) },
      ...fStack.slice(0, -1).map((l, i) => ({ label: `↑ ${folderLabel(l.name)}`, onSelect: () => goToDepth(i + 1) })),
    ]});
  });

  async function loadFolder() {
    const lv = curLevel();
    const gen = viewGen;
    shownLevel = lv;
    paintFolderBar(lv);
    // Its music folder's status first — read again when older than
    // ROOTS_FRESH_MS (or not read yet: a folder kept on this device).
    if (!fRoots || Date.now() - fRootsAt > ROOTS_FRESH_MS) {
      try { await loadRoots(); } catch (_) { /* as it was known */ }
      if (gen !== viewGen) return;
    }
    const r = rootInfo(lv.root);
    lv.blocked = !!(r && r.status === 'unavailable' && !r.catalogue);
    if (lv.blocked) { folderNote(lv, 'unavailable'); return; }
    if (lv.children) { paintFolder(lv); return; }       // (read before: as it was)
    loadEl.classList.remove('hidden');
    try {
      const q = (o) => new URLSearchParams(o).toString();
      const [cRes, tRes] = await Promise.all([
        fetch(`/api/fstree/children?${q({ path: lv.path, root: lv.root })}`),
        fetch(`/api/fstree/tracks-with-meta?${q({ path: lv.path, recursive: 'false', offset: '0', limit: String(PAGE_SIZE), fields: 'list' })}`),
      ]);
      if (gen !== viewGen) return;
      if (cRes.status === 404 || tRes.status === 404) {
        // (moved, renamed or deleted since it was opened or kept)
        lv.gone = true;
        saveFolders();
        folderNote(lv, 'gone');
        return;
      }
      if (!cRes.ok || !tRes.ok) throw new Error(`HTTP ${cRes.status} / ${tRes.status}`);
      const c = await cRes.json();
      const t = await tRes.json();
      if (gen !== viewGen) return;
      lv.children = Array.isArray(c && c.children)
        ? c.children.filter((x) => x && typeof x.path === 'string' && typeof x.name === 'string') : [];
      takeFolderPage(lv, t, 0);
      paintFolder(lv);
      if (!lv.total && lv.children.length && lv.deep == null) countDeep(lv);
    } catch (err) {
      console.error('Folder load failed', err);
      if (gen === viewGen) folderNote(lv, 'error');
    } finally {
      if (gen === viewGen) loadEl.classList.add('hidden');
    }
  }

  // A page of the open folder's own tracks (``at``: the place of its first row).
  function takeFolderPage(lv, j, at) {
    const page = Array.isArray(j) ? j : (j && Array.isArray(j.tracks) ? j.tracks : []);
    if (j && !Array.isArray(j) && typeof j.total === 'number') lv.total = j.total;
    else if (lv.total == null) lv.total = page.length;
    page.forEach((t, i) => { if (t && typeof t === 'object') _posOf.set(t, at + i); });
    const rows = _unseen(lv.tracks, page);
    lv.offset = at + page.length;
    lv.exhausted = !page.length || lv.offset >= lv.total;
    if (rows.length) lv.tracks.push(...rows);
    return rows.length;
  }

  async function loadFolderPage() {
    const lv = curLevel();
    if (!lv || mode !== 'folder' || lv.exhausted || lv.loading || lv.filter) return;
    if (blockedNote(lv.path)) return;      // (its music folder went away: the note follows the event)
    lv.loading = true;
    const gen = viewGen;
    let again = false;
    try {
      const q = new URLSearchParams({ path: lv.path, recursive: 'false', offset: String(lv.offset), limit: String(PAGE_SIZE), fields: 'list' });
      const r = await fetch(`/api/fstree/tracks-with-meta?${q}`);
      const j = r.ok ? await r.json() : null;
      if (gen !== viewGen || curLevel() !== lv) return;
      if (!j) throw new Error(`HTTP ${r.status}`);
      const added = takeFolderPage(lv, j, lv.offset);
      if (added) { vl.setCount(folderCount(lv)); vl.render(true); }
      paintFolderHead(lv);                 // (its length, once every track is read)
      again = !added && !lv.exhausted;     // (no row came into view: no scroll asks for more)
    } catch (err) {
      console.error('Folder page failed', err);
    } finally {
      lv.loading = false;
    }
    if (again && gen === viewGen) loadFolderPage();
  }

  // A folder of folders: how many tracks lie under it (Play all / Shuffle all).
  async function countDeep(lv) {
    if (blockedNote(lv.path)) return;
    try {
      const q = new URLSearchParams({ path: lv.path, recursive: 'true', offset: '0', limit: '1' });
      const r = await fetch(`/api/fstree/tracks-with-meta?${q}`);
      const j = r.ok ? await r.json() : null;
      if (j && typeof j.total === 'number') lv.deep = j.total;
    } catch (_) { return; }
    if (curLevel() === lv && mode === 'folder') paintFolderHead(lv);
  }

  function paintFolder(lv) {
    const m = folderMatcher(lv.filter);
    lv.shown = lv.filter ? lv.children.filter((f) => m(f.name)) : lv.children;
    tracks = lv.tracks;                    // (the shared track code reads ``tracks``)
    if (lv.filterOpen == null) lv.filterOpen = lv.children.length > FILTER_OPEN_AT;
    paintFilter(lv);
    paintFolderHead(lv);
    if (!lv.children.length && !lv.tracks.length) {
      emptyEl.textContent = 'No music in this folder.';
      emptyEl.classList.remove('hidden');
      return;
    }
    paintFilterEmpty(lv);
    showList('folder', folderCount(lv));
    const how = lv.restore;
    lv.restore = null;
    if (how) { root.scrollTop = lv.scrollTop || 0; vl.render(false); }
    if (how === 'back' && lv.from) {
      // Back from a subfolder: it flashes (and takes the focus).
      const i = lv.shown.findIndex((f) => f.path === lv.from);
      if (i >= 0) {
        vl.scrollToIndex(i, 'nearest');
        const row = vl.rowFor(i);
        if (row) pulseRow(row);
      }
    } else if (!how) {
      // A folder just opened: the focus (a screen reader, a keyboard) starts at its name.
      try { crumbText.focus({ preventScroll: true }); } catch (_) { /* old engine */ }
    }
  }

  function pulseRow(row) {
    row.classList.remove('m-row--pulse');
    void row.offsetWidth;                  // (the flash starts again)
    row.classList.add('m-row--pulse');
    setTimeout(() => row.classList.remove('m-row--pulse'), 2600);
    if (!row.hasAttribute('tabindex')) row.tabIndex = -1;
    try { row.focus({ preventScroll: true }); } catch (_) { /* old engine */ }
  }

  // A folder that can't be listed: why, and Try again.
  function folderNote(lv, kind) {
    mode = null;
    headEl.classList.add('hidden');
    findKey.classList.add('hidden');
    filterRow.classList.add('hidden');
    const r = rootInfo(lv.root);
    const what = r && r.kind === 'drive' ? 'drive' : 'share';
    const name = r ? r.name : 'This music folder';
    const msg = kind === 'unavailable'
      ? `${name} can’t be reached right now. Its tracks are kept — reconnect the ${what} to browse it.`
      : kind === 'gone' ? 'This folder isn’t there any more — it was moved, renamed or deleted.'
      : r && r.kind === 'collection' ? `Couldn’t list this folder of ${name}. Try again in a moment.`
      : `Couldn’t list this folder. The ${what} may be unreachable — its tracks are kept.`;
    const p = document.createElement('div');
    p.textContent = msg;
    const retry = kind === 'gone'
      ? retryKey('Go up', () => { if (armed()) history.back(); else up(); })
      : retryKey('Try again', () => { forgetFolder(lv); refreshFolders(); });
    emptyEl.replaceChildren(p, retry);
    emptyEl.dataset.kind = 'error';
    emptyEl.classList.remove('hidden');
    if (kind !== 'gone') takeRetryFocus(retry);
    // (the connection back, the page shown again: tried again by itself — autoRetry)
    _errRetry = kind === 'gone' ? null : () => { forgetFolder(lv); return refreshFolders(); };
  }

  // The music folders read again (a drive or a share came back or went away,
  // a music folder was removed): the home and the open folder follow.
  async function refreshFolders() {
    if (group !== 'folders') return;
    const gen = viewGen;
    let roots;
    try { roots = await loadRoots(); } catch (_) { return; }
    if (gen !== viewGen || group !== 'folders') return;
    if (!fStack.length) { render(); return; }
    const r = roots.find((x) => x.path === fStack[0].path);
    if (!r) { fStack = []; saveFolders(); render(); return; }   // (its music folder was removed)
    const lv = curLevel();
    const blocked = r.status === 'unavailable' && !r.catalogue;
    if (blocked !== lv.blocked || !lv.children) {
      const back = lv.blocked && !blocked;
      render();
      if (back) recheckSoon(lv);
    }
  }
  document.addEventListener('soniqboom:availability-changed', () => { refreshFolders(); });
  // A music folder that came back: which of its tracks can play follows on the
  // server a moment after its status (its watch, every 10 s) — the rows read in
  // between still say "offline", so they are asked again, twice.
  function recheckSoon(lv) {
    for (const ms of [2500, 12000]) {
      setTimeout(() => {
        if (curLevel() !== lv || mode !== 'folder') return;
        const list = tracks;
        Promise.resolve(Offline.recheckRows?.(list)).then((changed) => {
          if (!changed || tracks !== list) return;
          for (const row of vl.rows()) row.__item = null;
          vl.render(true);
        }).catch(() => {});
      }, ms);
    }
  }

  // ── Play and Shuffle ──
  function folderScopeOf(lv) {
    let seconds = null;
    if (lv.exhausted && lv.tracks.length === lv.total) {
      seconds = 0;
      for (const t of lv.tracks) {
        const d = Number(t && t.duration) || 0;
        if (!(d > 0)) { seconds = null; break; }
        seconds += d;
      }
    }
    return folderScope({ direct: lv.total, folders: lv.children ? lv.children.length : 0, deep: lv.deep, seconds });
  }
  function paintFolderHead(lv) {
    const sc = folderScopeOf(lv);
    const on = !lv.filter && sc.scope !== 'none';
    const was = !headEl.classList.contains('hidden');
    headEl.classList.toggle('hidden', !on);
    if (on) {
      headPlay.lastElementChild.textContent = sc.play;
      headShuf.lastElementChild.textContent = sc.shuffle;
      headText.textContent = sc.text;
    }
    if (was !== on && mode === 'folder') { measureChrome(); vl.render(true); }
  }
  // The queue source of a folder (the desktop folder view's): page by page in
  // folder order, or a seeded shuffle of all of it.
  function folderSource(path, recursive, label, total = null) {
    const params = { path, recursive: String(!!recursive) };
    return { ordered: { url: '/api/fstree/tracks-with-meta', params },
             shuffle: { url: '/api/fstree/tracks-with-meta', params, seedParam: 'shuffle_seed' },
             total: typeof total === 'number' ? total : null, label };
  }
  async function startSource(src, shuffle, key = null) {
    if (fBusy) return;                     // (a second tap while the first one starts)
    const note = src.ordered.params.path ? blockedNote(src.ordered.params.path) : '';
    if (note) { ctx.toast(note); return; }
    fBusy = true;
    if (key) key.setAttribute('aria-busy', 'true');
    try {
      const ok = shuffle ? await Player.playSource(src, { shuffle: true })
                         : await Player.playSource(src, { offset: 0, explicit: false });
      if (ok && shuffle) {
        const total = Player.queueSource?.total ?? src.total ?? src.count;
        ctx.toast(`Shuffling ${typeof total === 'number' && total > 0 ? countTracks(total) : 'every track'} · ${src.label}`);
      } else if (ok === false && !Player.lastStartAllOffline) {
        ctx.toast(shuffle ? 'Couldn’t start shuffle — try again.' : 'Couldn’t start playback — try again.', 'error');
      }
    } catch (_) {
      ctx.toast('Couldn’t start playback — try again.', 'error');
    } finally {
      fBusy = false;
      if (key) key.removeAttribute('aria-busy');
    }
  }
  function playOpenFolder(shuffle, key) {
    const lv = curLevel();
    if (!lv) return;
    const sc = folderScopeOf(lv);
    if (sc.scope === 'none') return;
    const deep = sc.scope === 'deep';
    startSource(folderSource(lv.path, deep, folderLabel(lv.name), deep ? lv.deep : lv.total), shuffle, key);
  }
  // All, a group's tracks or a playlist's: Play / Shuffle head them too (the
  // ⋯ is a folder's).  ``n``: how many (the group's count), for the line under.
  // (shown by a row's tap: the click that follows the finger's release lands
  // on whatever is under it now — Play or Shuffle — and is not a press of it)
  let _headAt = 0;
  function paintListHead(n) {
    // (All narrowed by the View with nothing in it: the head stays for its
    // View key — the way back — with no Play / Shuffle)
    const none = n === 0 && !crumb && group === 'all' && !inFolder() && !!vs && vs.shown() && vs.scope() !== 'all';
    const on = !inFolder() && (!!crumb || group === 'all') && (n == null || n > 0 || none);
    const was = !headEl.classList.contains('hidden');
    if (on && !was) _headAt = performance.now();
    headEl.classList.toggle('hidden', !on);
    headPlay.classList.toggle('hidden', none);
    headShuf.classList.toggle('hidden', none);
    if (on) {
      headPlay.lastElementChild.textContent = 'Play';
      headShuf.lastElementChild.textContent = 'Shuffle';
      headText.textContent = typeof n === 'number' && n > 0 ? countTracks(n) : '';
    }
    if (was !== on && mode) { measureChrome(); vl.render(true); }
  }
  // A list Home opened that was read whole (a folder's tracks, a ranking):
  // its rows are the queue.
  function playWhole(shuffle) {
    if (!tracks.length) return;
    const ok = shuffle ? Player.setQueue(tracks, 0, { shuffle: true })
                       : Player.setQueue(tracks, 0, { explicit: false });
    if (ok !== false && shuffle) ctx.toast(`Shuffling ${countTracks(tracks.length)} · ${crumb.label}`);
  }
  function playList(shuffle, key) {
    if (inFolder()) { playOpenFolder(shuffle, key); return; }
    if ((!crumb && group !== 'all') || performance.now() - _headAt < HEAD_SETTLE_MS) return;
    if (crumb && crumb.whole) { playWhole(shuffle); return; }
    if (crumb && (crumb.playlistId || crumb.of)) {
      // (a playlist is read whole, and an album picked by one of its tracks:
      // its rows are the queue)
      if (!tracks.length) return;
      const ok = shuffle ? Player.setQueue(tracks, 0, { shuffle: true })
                         : Player.setQueue(tracks, 0, { explicit: false });
      if (ok !== false && shuffle) ctx.toast(`Shuffling ${countTracks(tracks.length)} · ${crumb.label}`);
      return;
    }
    startSource(listSource(), shuffle, key);
  }
  headPlay.addEventListener('click', () => playList(false, headPlay));
  headShuf.addEventListener('click', () => playList(true, headShuf));
  headMore.addEventListener('click', () => {
    const lv = curLevel();
    if (!lv) return;
    const sc = folderScopeOf(lv);
    const name = folderLabel(lv.name);
    const both = sc.scope === 'direct' && lv.children && lv.children.length > 0;
    const actions = [];
    if (both) {
      const all = () => folderSource(lv.path, true, name, lv.deep);
      actions.push({ label: '▶︎ Play all, with subfolders', onSelect: () => startSource(all(), false) },
                   { label: '⇄ Shuffle all, with subfolders', onSelect: () => startSource(all(), true) });
    }
    actions.push({ label: '+ Add to Queue', onSelect: () => queueFolder(lv.path, name, sc.scope === 'deep') });
    if (both) actions.push({ label: '+ Add to Queue, with subfolders', onSelect: () => queueFolder(lv.path, name, true) });
    ctx.showSheet({ title: name, actions });
  });

  // A subfolder or a music folder held down: it, whole.
  function folderSheet(path, label) {
    ctx.showSheet({ title: label, actions: [
      { label: '▶︎ Play', onSelect: () => startSource(folderSource(path, true, label), false) },
      { label: '⇄ Shuffle', onSelect: () => startSource(folderSource(path, true, label), true) },
      { label: '+ Add to Queue', onSelect: () => queueFolder(path, label, true) },
    ]});
  }

  // "Add to Queue" for a folder: its tracks when there are no more than
  // QUEUE_ADD_MAX (a queue of 80,000 rows would be read row by row) — else
  // Play or Shuffle, which read the folder as they go.
  async function queueFolder(path, label, recursive) {
    const note = blockedNote(path);
    if (note) { ctx.toast(note); return; }
    let j = null;
    try {
      const q = new URLSearchParams({ path, recursive: String(!!recursive), offset: '0', limit: String(QUEUE_ADD_MAX) });
      const r = await fetch(`/api/fstree/tracks-with-meta?${q}`);
      j = r.ok ? await r.json() : null;
    } catch (_) { j = null; }
    const rows = j && Array.isArray(j.tracks) ? j.tracks.filter((t) => t && t.id) : null;
    if (!rows) { ctx.toast('Couldn’t read this folder — try again.', 'error'); return; }
    const total = typeof j.total === 'number' ? j.total : rows.length;
    if (!rows.length) { ctx.toast(`${label} has no tracks to add.`); return; }
    if (total > QUEUE_ADD_MAX) {
      ctx.toast(`${label} holds ${countTracks(total)} — more than the ${QUEUE_ADD_MAX} that can be added at once. Use Play or Shuffle.`);
      return;
    }
    Player.addAllToQueue(rows);
    ctx.toast(`Added ${countTracks(rows.length)} to the queue`);
  }

  // A track of the open folder tapped: the folder plays from there and on
  // (the same window as "play from here" in a track list, from the folder).
  async function playFolderFrom(ti) {
    const lv = curLevel();
    if (!lv) return;
    const note = blockedNote(lv.path);
    if (note) { ctx.toast(note); return; }
    const pick = tracks[ti];
    const src = folderSource(lv.path, false, folderLabel(lv.name), lv.total);
    const starts = [pick ? _posOf.get(pick) : undefined, ti]
      .filter((n, i, all) => Number.isInteger(n) && n >= 0 && all.indexOf(n) === i);
    try {
      for (const from of starts) {
        const q = new URLSearchParams({ path: lv.path, recursive: 'false', offset: String(from), limit: String(QUEUE_WINDOW) });
        const j = await fetch(`/api/fstree/tracks-with-meta?${q}`).then((r) => (r.ok ? r.json() : null));
        const win = Array.isArray(j) ? j : (j && Array.isArray(j.tracks) ? j.tracks : null);
        if (!win) break;
        const at = pick ? win.findIndex((t) => t && t.id === pick.id) : -1;
        if (at >= 0) { Player.setQueue(win, at, { source: { ...src, offset: from } }); return; }
      }
    } catch (_) { /* the loaded rows, below */ }
    Player.setQueue(tracks, ti);
  }

  // ── The filter ──
  // A key in the bar opens a field over the folder's subfolders: what is typed
  // must begin a word of the name (any part of it in Japanese, Chinese, Korean
  // or Thai).  While it holds text, the folder lists only the matching
  // subfolders, and Play / Shuffle (which would play the whole folder) step
  // aside.  Typing with an input method is read once a word is composed.
  function paintFilter(lv) {
    const n = lv.children ? lv.children.length : 0;
    const can = n >= 2;
    findKey.classList.toggle('hidden', !can);
    const open = can && !!lv.filterOpen;
    findKey.setAttribute('aria-pressed', open ? 'true' : 'false');
    filterRow.classList.toggle('hidden', !open);
    if (!open) return;
    if (filterIn.value !== lv.filter) filterIn.value = lv.filter;
    filterNum.textContent = lv.filter ? `${lv.shown.length.toLocaleString()} of ${countNoun(n, 'folder')}`
                                      : countNoun(n, 'folder');
  }
  function paintFilterEmpty(lv) {
    if (lv.filter && !lv.shown.length) {
      emptyEl.textContent = `No folder here matches “${lv.filter.trim()}”.`;
      emptyEl.classList.remove('hidden');
    } else {
      emptyEl.classList.add('hidden');
    }
  }
  function refilter(lv) {
    const m = folderMatcher(lv.filter);
    lv.shown = lv.filter ? lv.children.filter((f) => m(f.name)) : lv.children;
    paintFilter(lv);
    paintFolderHead(lv);
    paintFilterEmpty(lv);
    for (const row of vl.rows()) row.__item = null;
    if (mode !== 'folder') showList('folder', folderCount(lv));
    else { measureChrome(); vl.setCount(folderCount(lv)); }
    root.scrollTop = 0;
    vl.render(true);
  }
  function applyFilter() {
    const lv = curLevel();
    if (!lv || !lv.children || lv.blocked) return;
    if (filterIn.value === lv.filter) return;
    lv.filter = filterIn.value;
    refilter(lv);
  }
  let _composing = false;
  filterIn.addEventListener('compositionstart', () => { _composing = true; });
  filterIn.addEventListener('compositionend', () => { _composing = false; applyFilter(); });
  filterIn.addEventListener('input', (e) => { if (_composing || e.isComposing) return; applyFilter(); });
  filterIn.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') { e.preventDefault(); filterIn.value = ''; applyFilter(); }
    else if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); filterIn.blur(); }
  });
  findKey.addEventListener('click', () => {
    const lv = curLevel();
    if (!lv || !lv.children) return;
    lv.filterOpen = !lv.filterOpen;
    if (!lv.filterOpen && lv.filter) { lv.filter = ''; filterIn.value = ''; refilter(lv); }
    paintFilter(lv);
    measureChrome();
    vl.render(true);
    if (lv.filterOpen) { try { filterIn.focus(); } catch (_) { /* old engine */ } }
  });

  // A keyboard on a folder row: Enter / Space opens it, the menu key (or
  // Shift+F10) its sheet.
  listEl.addEventListener('keydown', (e) => {
    if (mode !== 'folder') return;
    const row = e.target && e.target.closest ? e.target.closest('.m-row--folder') : null;
    if (!row || !listEl.contains(row)) return;
    const lv = curLevel();
    const f = lv && lv.shown[parseInt(row.dataset.idx, 10)];
    if (!f) return;
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openFolder(f); }
    else if (e.key === 'ContextMenu' || (e.shiftKey && e.key === 'F10')) {
      e.preventDefault(); folderSheet(f.path, folderLabel(f.name));
    }
  });

  // Where the Folders key was left on this device: back there once the music
  // folders are known (the Folders key chosen, or at its next press).  The
  // chip chosen last opens (``sb_m_lib_chip``; before it was kept, only
  // Folders was — ``sb_m_folders.open``).
  {
    const saved = loadSavedFolders();
    if (saved && saved.at) fPending = saved.at;
    if (saved && saved.last) fLastPending = saved.last;
    const chipOf = (g) => (g ? groupBar.querySelector(`.m-group-chip[data-g="${CSS.escape(g)}"]`) : null);
    // Settings › Library › Open on: Home, or the chip kept ([m-landing])
    let store = null;
    try { store = localStorage; } catch (_) { /* storage off: Home */ }
    // D9: Home is new and this device kept another chip — Home says once
    // where "Open on" is (read before anything keeps a chip)
    if (store) {
      const kept = libraryKept(store);
      homeNotice = (plays) => homeNoticeDue(kept, store, { plays });
    }
    group = libraryLanding(store);
    if (!chipOf(group)) group = 'home';
    {
      const on = chipOf(group);
      [...groupBar.children].forEach((c) => c.classList.toggle('active', c === on));
      if (on && group !== 'home') {
        on.classList.remove('hidden');     // (a Scene chip: shown while chosen — revealSceneChips)
        requestAnimationFrame(() => {
          const left = on.offsetLeft - 12;
          if (left + on.offsetWidth > groupBar.clientWidth) groupBar.scrollLeft = left;
        });
      }
    }
  }

  // First render
  render();
}
