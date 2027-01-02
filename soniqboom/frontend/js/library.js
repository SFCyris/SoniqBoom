// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * library.js — Library browser: artists / albums / genres / years / all tracks.
 * Exports: Library singleton
 */
import { Player } from './player.js';
import { isSettingsHash, urlWithoutSettings } from './settings_link.js';
import { parseRoute, routeHash, trackLink, trackLinkIds, clockText, copyText } from './routes.js';
import { openSettings, fillWithSettingsLinks, isAdminNow } from './settings_open.js';
import { artTier, staticArtUrl, artPlaceholderEmoji, ADLIB_FORMAT_NAMES, CHIP_FORMAT_NAMES, isRenderOnlyDuration, probeAdlibDurations, surroundLabel, parseLRC, compoLabel, compoPlaceLabel } from './utils.js';
import { esc, fmtDur as _fmtDur } from './utils.js';
import { createVirtualList } from './vlist.js';
import { offlineKind, offlineBadge, Offline } from './offline.js';
import { listTuneCount, tunesBadge } from './tunes.js';
import { healthBadge, canReport, mark as healthMark, isUnplayable } from './health.js';
import { onUiStyleChange } from './ui_style.js';
import { FolderTree } from './foldertree.js';
import { genreRows, genreToggleText, readShowAllGenres, saveShowAllGenres,
         GENRE_NAMES_PREF, readGenreNames, namesSwitchText, namesSwitchShown, genreReplyRows } from './genre_list.js';
import { listInitial, listScopeParam } from './view_scope.js';
import { createViewScope, mountViewSwitch, scopeTrackParams } from './scope_key.js';
import { sortsOf, readSort, saveSort, sortParams, sortIsAlpha, newSeed } from './browse_sort.js';
import { rootLabel, rootKind, rootOf, folderLabel } from './mobile/folders.js';
import { foldersCrumb, folderParent, folderTrail, rootBlockedText } from './folders_view.js';
import { askCoverWhenUseful, knownNoCover, noteCoverShown, noteCoverGone } from './cover_status.js';
import { buildCorrectedNote, buildNoMatchHelp, correctedText } from './search_help.js';
import { openServiceOff, openShareDialog, serviceEntry, shareItems, sharingOn } from './share_link.js';
import { savableTunes, sourceOffered, exportOptions, logicOffered, midiOffered, midiLabel } from './export_audio.js';
import { voicesOffered, trackerOffered } from './voices/warm.js';
import { formatBadgeLabel } from './format_short.js';
import { loadHome } from './lazy_panels.js';

// A failed request rejects — an error body (``{detail: …}``) must never pass for
// data (a windowed chunk stored it and its rows stayed on the shimmer for good).
const API = (path, q = {}) => {
  const qs = new URLSearchParams(q).toString();
  return fetch(`/api${path}${qs ? '?' + qs : ''}`).then((r) => {
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    return r.json();
  });
};
// The same, with the library generation the answer was served at (the
// ``X-SB-Lib-Gen`` header; null when absent): ``{ data, gen }``.
const APIgen = (path, q = {}) => {
  const qs = new URLSearchParams(q).toString();
  return fetch(`/api${path}${qs ? '?' + qs : ''}`).then((r) => {
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const gen = (r.headers && r.headers.get('X-SB-Lib-Gen')) || null;
    return r.json().then((data) => ({ data, gen }));
  });
};

// A browse view's data request: a failure is said in place of the view's
// loading rows (with a Retry) when that view is still the one asked for, and
// resolves to null; the caller then stops.  (Without this a failed request left
// the loading shimmer up for good.)  An in-place reload (reloadCurrentView)
// that fails keeps the rows already on screen.
async function _viewData(gen, request, retry) {
  try {
    return await request;
  } catch (err) {
    if (gen === _browseNavGen && !_reloadingView) _showViewError(retry, err);
    return null;
  }
}

// ── DOM refs ──────────────────────────────────────────────────────────────────
const tbody            = document.getElementById('track-tbody');
const emptyEl          = document.getElementById('track-empty');
// Capture the default empty-state markup at module load.  Per-call
// customisations (``_setViewEmpty`` for the smart and duplicates views,
// ``_showViewError`` for a view that failed to load) overwrite
// ``emptyEl.innerHTML``; the next view puts this snapshot back
// (``_clearViewMessage``, and ``renderTracks`` for any non-empty result)
// so the customised markup doesn't leak into unrelated views.
const _EMPTY_DEFAULT_HTML = emptyEl.innerHTML;
// Set by showAll() when the WHOLE library is empty (total === 0); consumed once
// by renderTracks() to decide whether the empty state shows the "add a folder"
// CTA (genuinely-empty library) vs neutral "no matches" copy (a filter/search
// that merely returned nothing).  Reset to false after each render.
let _showAddFolderCta = false;
// Whether the library (what the account sees) is empty: true / false, null
// while not known — from the sidebar counts and All Tracks' count.  The empty
// group lists (Albums, Artists, …) read it for their words (_paintEmptyCopy).
let _libEmpty = null;

// ── Background freshness-refresh per folder navigation ────────────────
//
// Schedule POST /api/fstree/refresh for ``path`` so the backend walks
// that subtree and indexes newly-added files in parallel with the
// user's browsing.  We debounce per-path: rapid nav (prev/next, quick
// drill-in-then-out) batches into the most recent path only.  Each
// in-flight request is also tracked so we never have two outstanding
// refreshes for the same path; the scanner's own queue dedups
// concurrent requests across paths.
const _bgRefreshState = {
  pendingTimer: null,
  pendingPath: null,
  recentlyScanned: new Map(), // path → timestamp; suppresses duplicates within window
};
const _BG_REFRESH_DEBOUNCE_MS = 400;
const _BG_REFRESH_TTL_MS      = 30_000;
// Don't auto-refresh huge archive subtrees (e.g. modarchive's ~100K ZIPs) on
// drill-down — re-walking them over SMB is expensive and they're static.  The
// folders the user actually edits (albums) are far below this.  Re-index from
// Settings still covers everything.
const FRESHNESS_MAX_TRACKS    = 5000;

// RE-ENABLED: POST /api/fstree/refresh now runs the dedicated
// refresh_subtree_under_root() pass — it scans the clicked folder under its
// EXISTING scan root (no upsert_scan_dir, no re-rooting), upserts new/changed
// files, prunes vanished ones (capped, never on a missing mount), and emits a
// silent scan_progress completion so the open folder refreshes in place.
const FRESHNESS_DRILLDOWN_ENABLED = true;

function _scheduleBackgroundRefresh(path) {
  if (!FRESHNESS_DRILLDOWN_ENABLED) return;
  if (!path) return;
  // Local-paths only (remote shares are auto-polled by remote_freshness).
  if (/^(smb|ftp|webdav|webdavs|https?):\/\//.test(path)) return;
  // Skip if we just refreshed this path — keeps the load light while
  // the user clicks back-and-forth between siblings.
  const now = performance.now();
  const last = _bgRefreshState.recentlyScanned.get(path);
  if (last && (now - last) < _BG_REFRESH_TTL_MS) return;

  _bgRefreshState.pendingPath = path;
  if (_bgRefreshState.pendingTimer) clearTimeout(_bgRefreshState.pendingTimer);
  _bgRefreshState.pendingTimer = setTimeout(() => {
    _bgRefreshState.pendingTimer = null;
    const target = _bgRefreshState.pendingPath;
    _bgRefreshState.pendingPath = null;
    if (!target) return;
    _bgRefreshState.recentlyScanned.set(target, performance.now());
    fetch('/api/fstree/refresh', {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: target }),
    }).catch(() => { /* fire-and-forget — silent on error */ });
  }, _BG_REFRESH_DEBOUNCE_MS);
}

// ── Current browse-folder state (drives in-place freshness refresh) ───────────
// When the user is viewing a folder we remember which one (+ whether it's the
// recursive/windowed view).  A scan that finishes touching this folder can then
// refresh it IN PLACE — preserving scroll — instead of the old behaviour of
// resetting the whole tree to root on every scan completion.
let _currentBrowsePath = null;
let _currentBrowseRecursive = false;
let _currentFolderOpts = null;    // showFolder's { back, label } (the Folders view's crumbs)
// The Folders view (showFolders): the music folders as last read, and the Play
// all / Shuffle of the level of subfolders on screen ({ gen, src }).
let _fvRoots = null;
let _fvRootsAt = 0;
let _folderPlay = null;
let _folderPlayBusy = false;

function isInFolderView() { return _currentBrowsePath != null; }

// True if any of the just-scanned resolved dirs overlaps the open folder
// (scan-root is a parent of the folder → re-index case; or the folder is a
// parent of a scanned subfolder → drill-down case; or they're equal).
function currentFolderAffectedBy(dirs) {
  if (!_currentBrowsePath || !Array.isArray(dirs)) return false;
  const cur = _currentBrowsePath.replace(/\/+$/, '');
  for (const d of dirs) {
    if (!d) continue;
    const dd = String(d).replace(/\/+$/, '');
    if (cur === dd || cur.startsWith(dd + '/') || dd.startsWith(cur + '/')) return true;
  }
  return false;
}

// [folder-refresh:begin] — tests/js/folder_refresh.test.mjs runs this region as is
// Cheap "did the folder change shape?" check for the in-place refresh: same
// length and same track ids in the same order (and the same offline marks).
// The fields can still differ — see _sameRow.
function _sameTrackList(a, b) {
  if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
  for (let i = 0; i < a.length; i++) {
    if ((a[i] && a[i].id) !== (b[i] && b[i].id)) return false;
    if (offlineKind(a[i]) !== offlineKind(b[i])) return false;
  }
  return true;
}

// Values the page learnt LIVE that the server's cached folder rows don't follow
// (those writes don't re-shape them): a problem report or an unplayable mark
// (health.js / ``track_updated`` → patchTrack) and a render-only row's length
// learnt by playing or probing it (patchTrackDuration) — id → { field: value }.
// Folder rows get them as they arrive (_keepLive), so a re-read neither puts
// the cached value back nor counts it as a change; a value is forgotten once
// the server's row says the same, and the server's word counts again.
const _LIVE_FIELDS = new Set(['health', 'health_note', 'health_by', 'health_at', 'health_renderer',
                              'defect', 'defect_detail', 'defect_renderer', 'defect_at', 'duration']);
const _liveVals = new Map();
function _recordLive(id, fields) {
  if (!id || !fields) return;
  let rec = null;
  for (const k of Object.keys(fields)) {
    if (!_LIVE_FIELDS.has(k)) continue;
    rec = rec || _liveVals.get(id) || {};
    rec[k] = fields[k];
  }
  if (rec) _liveVals.set(id, rec);
}

const _sameVal = (a, b) => {
  a = a ?? null; b = b ?? null;
  if (a === b) return true;
  if (typeof a !== 'object' || typeof b !== 'object' || a === null || b === null) return false;
  return JSON.stringify(a) === JSON.stringify(b);
};

// The page's live values onto folder rows just read (in place; returns them).
// Once per row object: a second pass must not read the page's own value back
// as "the server caught up".
const _liveSeen = new WeakSet();
function _keepLive(rows) {
  if (!_liveVals.size || !Array.isArray(rows)) return rows;
  for (const r of rows) {
    if (!r || typeof r !== 'object' || _liveSeen.has(r)) continue;
    _liveSeen.add(r);
    const rec = _liveVals.get(r.id);
    if (!rec) continue;
    for (const k of Object.keys(rec)) {
      if (_sameVal(r[k], rec[k])) delete rec[k];   // the server caught up
      else r[k] = rec[k];
    }
    if (!Object.keys(rec).length) _liveVals.delete(r.id);
  }
  return rows;
}

// Does the row on screen (``shown``) still say what the server's fresh row
// (after _keepLive) says?  Every field of either row is compared: a track
// record can lose a key when a re-tag clears it, so a field only the shown row
// has counts as a change when it holds a value (missing, null, '' and [] are
// all "no value").  Keys the page itself puts on its rows are not the
// server's: ``_``-prefixed ones (DOM/view bookkeeping) and _PAGE_KEYS — a
// picked tune (player.js _TUNE_KEYS), ``offline`` (compared through
// offlineKind above) and the fields a ``fields=list`` row never carries
// (core/search_sets.py LIST_DROP), which Track Info reads onto the row it shows.
const _PAGE_KEYS = new Set(['offline', 'subsong', 'subsongTotal', 'subsongStart', 'subsongLabel',
  'embedding', 'stil', 'instruments', 'patterns', 'sid_md5', 'file_md5', 'songdb_fields', 'scene_use',
  'dir_hash', 'scan_root_hash', 'index_vals', 'index_fields']);
const _noVal = (v) => v == null || v === '' || (Array.isArray(v) && !v.length);
function _sameRow(fresh, shown) {
  if (!fresh || !shown || fresh.id !== shown.id) return false;
  if (offlineKind(fresh) !== offlineKind(shown)) return false;
  for (const k of Object.keys(fresh)) if (!_sameVal(fresh[k], shown[k])) return false;
  for (const k of Object.keys(shown)) {
    if (k in fresh || k[0] === '_' || _PAGE_KEYS.has(k)) continue;
    if (!_noVal(shown[k])) return false;
  }
  return true;
}

// Every chunk ``fresh`` (a windowed store) holds says what ``shown``'s chunk of
// the same index says — and ``shown`` has each of them.
function _sameChunks(fresh, shown) {
  for (const [c, arr] of fresh._chunks) {
    const old = shown._chunks.get(c);
    if (!old || old.length !== arr.length) return false;
    for (let j = 0; j < arr.length; j++) if (!_sameRow(arr[j], old[j])) return false;
  }
  return true;
}
// [folder-refresh:end]

// Re-read the open folder in place (a scan finished in it, an admin pass
// changed tags, availability changed): an unchanged folder repaints nothing, a
// changed one is repainted keeping the user's place (showFolder({quiet})).
// One refresh at a time, like All Tracks': a request arriving meanwhile runs
// once more after it (up to twice), and one for a folder the user opened
// meanwhile runs for that folder — so a change isn't lost behind a refresh.
// [folder-quiet:begin] — tests/js/folder_refresh.test.mjs runs this region as is
let _folderRun = null, _folderAgain = false;
function refreshCurrentFolderInPlace() {
  if (!_currentBrowsePath) return Promise.resolve();
  if (_folderRun) { _folderAgain = true; return _folderRun; }
  _folderRun = (async () => {
    let moved = false;
    try {
      for (let i = 0; i < 3; i++) {                    // (bounded: a refresh can't chase itself)
        _folderAgain = false;
        const path = _currentBrowsePath, rec = _currentBrowseRecursive;
        if (path == null) break;                       // the user went elsewhere
        const wrap = document.getElementById('track-list-wrap');
        const scrollY = wrap ? wrap.scrollTop : 0;
        try {
          await showFolder(path, rec, { quiet: true }); // no skeleton flash, no re-schedule
        } catch (_) { break; }
        // A list rendered anew at the top (a windowed folder whose size changed,
        // or a list whose rows weren't on screen to keep place by): put the
        // scroll offset back.  Every other quiet render keeps the user's place
        // itself — by track — and is left alone.
        if (wrap && scrollY > 0 && wrap.scrollTop === 0) {
          requestAnimationFrame(() => {
            try { if (_currentBrowsePath === path && wrap.scrollTop === 0) wrap.scrollTop = scrollY; } catch (_) {}
          });
        }
        if (_currentBrowsePath !== path) { moved = _folderAgain && _currentBrowsePath != null; break; }
        if (!_folderAgain) break;
      }
    } finally {
      _folderRun = null;                               // (in the same step as the last check)
    }
    if (moved) await refreshCurrentFolderInPlace();    // asked for the folder now open
  })();
  return _folderRun;
}
// [folder-quiet:end]

// ── Refresh All Tracks in place ───────────────────────────────────────────────
// The library changed under an open All-Tracks list (a scan finished, the page
// reconnected after missing a change, tags or availability changed): read it
// again and keep the user's place — the rows on screen are re-filled at the
// same scroll offset, with no loading rows and no jump to the top
// (showAll({quiet})).  One refresh at a time: a request arriving meanwhile
// runs once more after it, and so does a refresh another All-Tracks render (a
// column sort) superseded — so the newest data always lands.
// [quiet-refresh:begin] — tests/js/row_repaint.test.mjs runs this region as is
let _quietRun = null, _quietAgain = false;
function refreshAllTracksInPlace() {
  if (!_viewIsAllTracks) return Promise.resolve();
  if (_quietRun) { _quietAgain = true; return _quietRun; }
  _quietRun = (async () => {
    for (let i = 0; i < 3; i++) {                      // (bounded: a refresh can't chase itself)
      _quietAgain = false;
      const res = await showAll({ quiet: true });
      if (!_viewIsAllTracks) break;                    // the user went elsewhere
      if (!_quietAgain && res !== 'superseded') break;
    }
  })().finally(() => { _quietRun = null; });
  return _quietRun;
}
// [quiet-refresh:end]

// ── Reload the open group / drill / search view in place ──────────────────────
// An admin action changed tags (a retro-album toggle, "Read game names", a
// Modland / Demozoo apply): the Albums, Album Artists, Genres, … lists and the
// drills and searches under them re-read their data, keeping the scroll
// position and the group filter text.  Each such view records how to open
// itself again once it has rendered (``_setViewReload``); every view entry
// clears the record first (setGroupHeader, restoreFullHeader, renderTracks,
// showFolder, showSearch), so it names the view on screen or nothing.
let _viewReload = null;          // { key, fn, keepsPlace, resort }
let _reloadingView = false;      // a reload is running: no skeleton flash, no focus grab
// ``keepsPlace``: the reload keeps the user's place itself (by track id — the
// search view's in-place re-read), so the scroll offset is not put back after it.
// ``resort(sort)``: the view opens again sorted by ``{key, asc}`` (an exact
// drill: a column click keeps it the view, its reload and Back in that order).
// ``scoped``: a list the View narrows (a drill into one name, an album, a
// composer): a View change opens it again (_reenterForScope).
function _setViewReload(key, fn, { keepsPlace = false, resort = null, scoped = false } = {}) { _viewReload = { key, fn, keepsPlace, resort, scoped }; }
async function reloadCurrentView() {
  const r = _viewReload;
  if (!r || _reloadingView) return false;
  const stations = document.getElementById('stations-view');
  if (stations && !stations.hidden) return false;        // the stations view covers the library
  const scrollers = ['track-list-wrap', 'album-grid'].map((id) => document.getElementById(id)).filter(Boolean);
  const tops = scrollers.map((el) => el.scrollTop);
  const filter = (groupFilterBar && !groupFilterBar.hidden && groupFilterInput) ? groupFilterInput.value : '';
  _reloadingView = true;
  // (the same view read again: its entry, never a new one — _routeAs)
  try { await _routeAs('keep', () => r.fn()); } catch (_) { return false; } finally { _reloadingView = false; }
  if (!_viewReload || _viewReload.key !== r.key) return false;   // the listener moved on meanwhile
  if (filter && groupFilterInput && groupFilterBar && !groupFilterBar.hidden) {
    groupFilterInput.value = filter;
    groupFilterInput.dispatchEvent(new Event('input'));
  }
  if (r.keepsPlace) return true;
  // The list can reach its full height a frame or two late (rows are
  // measured on their first paint): keep asking until it is tall enough
  // again (or ~0.5 s passed).
  scrollers.forEach((el, i) => {
    const y = tops[i];
    if (!(y > 0)) return;
    let tries = 0;
    const put = () => {
      if (!_viewReload || _viewReload.key !== r.key) return;
      el.scrollTop = y;
      if (el.scrollTop < y - 1 && ++tries < 30) requestAnimationFrame(put);
    };
    requestAnimationFrame(put);
  });
  return true;
}

const loadingEl        = document.getElementById('track-loading');
const browseHdr        = document.getElementById('browse-header');
const browseCrumb      = document.getElementById('browse-crumb');
const browseBack       = document.getElementById('browse-back');
const simPanel         = document.getElementById('similar-panel');
const simList          = document.getElementById('similar-list');
const simBtn           = document.getElementById('btn-similar');
const browseFilterWrap  = document.getElementById('browse-filter-wrap');
const browseFilter      = document.getElementById('browse-filter');
const groupFilterBar    = document.getElementById('group-filter-bar');
const sceneTabsEl       = document.getElementById('scene-tabs');
const groupFilterLabel  = document.getElementById('group-filter-label');
const groupFilterInput  = document.getElementById('group-filter-input');
let _groupFilterDigitsAreText = false;   // the list shown is filtered by digits (Years): no 1–6 view keys
// The panel over a list (the composer page, the compo winners, On this day,
// a search's composers — "The panel over a list" further down).
const scenePanel        = document.getElementById('scene-panel');
let _scenePanelKeepNext = false;   // (the next renderTracks keeps it)
let _scenePanelReopen = null;      // (how the view with it opens again)
let _scenePanelClick = null;       // (the view's click handler, one listener)

// The Scene view's lists (showScene, further down) — read by _applyCounts and
// renderGroupList too.
const _FACETS = {
  composer:    { url: 'composers',    count: 'composers',    title: 'Composer',    label: 'Composers' },
  game:        { url: 'games',        count: 'games',        title: 'Game',        label: 'Games' },
  platform:    { url: 'platforms',    count: 'platforms',    title: 'Platform',    label: 'Platforms' },
  party:       { url: 'parties',      count: 'parties',      title: 'Party',       label: 'Parties' },
  scene_group: { url: 'scene-groups', count: 'scene_groups', title: 'Scene group', label: 'Scene groups', tab: 'Groups' },
  // the sound chips (``chip:``) and the Discover list (compo winners, on this
  // day, parties coming up, preset searches) — a key always shown
  chip:        { url: 'chips',        count: 'chips',        title: 'Chip',        label: 'Chips' },
  discover:    { url: 'discover',     count: null,           title: 'Discover',    label: 'Discover', always: true },
};
const _SCENE_TAB_KEY = 'sb_scene_tab';
let _sceneCounts = {};       // the lists' sizes from the last counts reply
let _sceneTab = null;        // the Scene list the group view on screen shows (null: none)

// ── The View switch: My music · Online · All (scope_key.js) ─────────────────
// The scope All Tracks, the group lists (and an artist's albums), their
// sidebar counts, Recently Added and the lists' Play all / Shuffle are asked
// with (``q=source:…`` for the track lists, ``scope=`` for the group lists —
// view_scope.js); a search and a drill into one name are not narrowed.  Each
// of those view entries waits for the account's choice once (ready()), then
// reads it at once.  A change opens the view on screen again through its own
// view entry (``sb:view-scope`` below, _reenterForScope).
const ViewScope = createViewScope({ doc: document, signedIn: () => !!window.__sbAuth?.user,
                                    authReady: () => window.__sbAuth?.ready });
let _viewSwitch = null;
try {
  const wrap = document.querySelector('#header .search-wrap');
  if (wrap) _viewSwitch = mountViewSwitch(document, wrap, ViewScope);
} catch (e) { console.warn('[library] view switch', e); }
// The ``scope=`` of a group list (none for Everything).
function _scopeQ(scope) {
  const p = listScopeParam(scope);
  return p ? { scope: p } : {};
}

// ── State ─────────────────────────────────────────────────────────────────────
let currentTracks = [];
// True ONLY while the canonical All-Tracks list is the current main view — set
// by showAll(), cleared by every other render (renderTracks default + the group
// list).  Distinguishes All Tracks from a search result, a group drill, or a
// format filter (all of which also flow through renderTracks / a windowed
// store), so a post-scan refresh can update All Tracks in place without yanking
// the user out of any other view.  Read via Library.isInAllTracksView().
let _viewIsAllTracks = false;
// Cross-view navigation generation.  Every async view-entry (group lists +
// All Tracks) bumps this at its start and captures the value; after its fetch
// resolves it bails if a NEWER view was requested meanwhile, so a slow first
// fetch can't overwrite a faster second view's content (repro: click Artists
// then Genres before /library/artists resolves — the late artist render used
// to paint artist rows under the "Genre" header).  renderTracks bumps it too,
// so navigating to any track view also invalidates a still-loading group list.
let _browseNavGen = 0;
// Identity of the smart view currently on screen, for refreshSmartOnPlay's
// auto-refresh — recorded as the nav token at render time + the view key, so a
// play-record refreshes ONLY the genuine History/Most-Played view, not a folder
// or album that merely happens to share the "Most Played" crumb text.
let _smartViewToken = -1;
let _smartViewKey = null;
let _smartViewLabel = '';
let sortKey = null;
let sortAsc = true;
let _bestMatchBtn = null;     // the search view's "Best match" header button (_paintBestMatchBtn)
// Extra query params for the windowed track view (the chunked /tracks fetcher
// merges these in).  null = the plain All-Tracks view; {format:'MIDI'} = the
// Galaxy per-format browse.  Preserved across sort-clicks so re-sorting a
// format view keeps filtering by that format.
let _windowedFilter = null;
let _windowedLabel = null;    // the queue's name for a windowed drill's list (null: All Tracks / Format)
let activeRow = null;

// ── Queue source of the CURRENT track view ────────────────────────────────────
// When the list on screen is only part of a larger server-side result set (the
// windowed All-Tracks / format / folder stores, or a drill-down / search that hit
// its fetch cap), this describes that whole set to the player:
//
//   ordered : { url, params }  — page the view's own order (offset/limit)
//   shuffle : { url, params, seedParam? } — page a seeded permutation of the SAME
//             filter (see /api/tracks/shuffled)
//   total   : result-set size when known
//
// Player keeps only a small window queued and extends it from here, so Play-all,
// auto-advance and — crucially — SHUFFLE cover every matching track instead of
// the rows this list happens to hold.  ``null`` = the array on screen IS the
// complete set (playlist, album, small folder…): the player handles it locally.
// Cleared by renderTracks(); each view re-asserts it after rendering.
let _viewQueueSource = null;
const SHUFFLE_URL = '/api/tracks/shuffled';
const QUEUE_WINDOW = 100;     // rows handed to the player up front (it extends itself)

// Source for a drill-down / search list fetched with a cap: only attached when
// the list is actually truncated — a complete array needs no server round-trips.
function _setCappedSource(shown, cap, total, shuffleParams, orderedSpec, label) {
  const truncated = total > 0 ? shown < total : shown >= cap;
  if (!truncated) { _viewQueueSource = null; return; }
  _viewQueueSource = {
    ordered: orderedSpec || null,
    shuffle: { url: SHUFFLE_URL, params: shuffleParams },
    total: total > 0 ? total : null,
    label: label || '',
  };
}

// ── Windowed track store (large-library viewing) ──────────────────────────────
//
// For libraries above the /tracks page cap (5000) we replace the plain
// Array assigned to ``currentTracks`` with a Proxy that LOOKS like an
// array (numeric indexing + ``.length``) but only keeps a sliding window
// of chunks loaded.  The scrollbar reflects the FULL library size; rows
// the user scrolls into are fetched in the background and rendered when
// they land.  This is the Apple Photos / Spotify model — one logical
// list, bounded memory footprint, no pagination chrome.
//
// Why a Proxy and not a class with explicit ``get(i)`` calls: every
// existing call site uses ``currentTracks[i]`` and ``currentTracks.length``.
// Replacing 27 call sites would be invasive and bug-prone; intercepting
// the access at the variable boundary keeps the refactor localised here.
//
// Tunables:
//   * CHUNK_SIZE = 2000 — one round-trip per ~75 rows × 27 visible per
//     viewport ≈ ~4 viewports of headroom before the next fetch fires.
//     Small enough that re-sort or jump-to-unfetched-region pays only
//     2000 rows of latency, not the full 5000.
//   * MAX_CHUNKS = 10 — keeps ~20 000 tracks (≈ 10 MB at our row size)
//     in memory at any time, evicting least-recently-touched chunks.
// [windowed-store:begin] — tests/js/windowed_store.test.mjs runs this region as is
const CHUNK_SIZE = 2000;
const MAX_CHUNKS = 10;
// Rows a search list reads ahead of (and behind) its window, so the next chunk
// is there by the time it scrolls in.  The range it covers is what a re-read
// of the list loads in one answer (``_searchReread``): at most two chunks.
const SEARCH_READ_AHEAD = CHUNK_SIZE / 4;
// A chunk whose fetch fails is asked again after these pauses (its rows keep the
// loading shimmer meanwhile); once they are used up its rows say so and offer
// Retry, and scrolling back to them after the last pause asks once more.
const CHUNK_RETRY_MS = [1000, 3000, 15000];

function createWindowedStore(total, fetcher, opts = {}) {
  const chunks  = new Map();   // chunkIdx → Track[]
  const pending = new Map();   // chunkIdx → Promise (dedup)
  const failed  = new Map();   // chunkIdx → { tries, retryAt, timer } (fetch failed)
  const lru     = [];          // chunkIdx access order, oldest first
  let onChunkLoad = null;      // called with chunkIdx when a fetch lands (or fails)
  // Sort metadata is carried on the store so callers (e.g. column-header
  // click) can read the current key+direction back without re-deriving it
  // from the persisted localStorage state.  Mutation of these fields
  // requires ``invalidate()`` from the caller — the store does not auto-
  // refetch on its own (showAll owns the lifecycle).
  const target = {
    _isWindowedStore: true,
    _total: total,
    _chunks: chunks,
    _pending: pending,
    _sortBy: opts.sortBy || null,
    _sortOrder: opts.sortOrder || null,
    setOnChunkLoad(cb) { onChunkLoad = cb; },
    // Fetch every chunk that overlaps [start, end).  Callers fire this
    // from the scroll handler so the data shows up before the user
    // gets to it.
    ensureRange(start, end) {
      if (end <= start) return;
      const first = Math.max(0, Math.floor(start / CHUNK_SIZE));
      const last  = Math.min(
        Math.ceil(total / CHUNK_SIZE) - 1,
        Math.floor((end - 1) / CHUNK_SIZE),
      );
      for (let c = first; c <= last; c++) fetchChunk(c);
    },
    // ``Array.findIndex``-compat: search only loaded chunks.  Returns
    // ``-1`` for tracks outside the loaded window — callers already have
    // a graceful fallback when the search fails (the queue-from-now-
    // playing button hits ``Player.playTrack(t)`` as the alternative).
    findIndex(pred) {
      for (const [c, arr] of chunks) {
        const localIdx = arr.findIndex(pred);
        if (localIdx >= 0) return c * CHUNK_SIZE + localIdx;
      }
      return -1;
    },
    // Rows already in hand for chunk ``chunkIdx`` (the first page of a search
    // came with its answer): stored as if fetched — only a whole chunk (a short
    // one is the last chunk only), so no row of it is left unloaded.
    prime(chunkIdx, arr) {
      const offset = chunkIdx * CHUNK_SIZE;
      if (!Array.isArray(arr) || offset < 0 || offset >= total) return false;
      if (arr.length !== Math.min(CHUNK_SIZE, total - offset)) return false;
      chunks.set(chunkIdx, arr);
      const ix = lru.indexOf(chunkIdx);
      if (ix >= 0) lru.splice(ix, 1);
      lru.push(chunkIdx);
      while (lru.length > MAX_CHUNKS) {
        const evict = lru.shift();
        if (evict !== chunkIdx) chunks.delete(evict);
      }
      return true;
    },
    // Row ``i`` if its chunk is loaded — no fetch, no LRU touch (reading what a
    // list shows without changing what it keeps).
    peek(i) {
      if (i < 0 || i >= total) return undefined;
      const arr = chunks.get(Math.floor(i / CHUNK_SIZE));
      return arr ? arr[i - Math.floor(i / CHUNK_SIZE) * CHUNK_SIZE] : undefined;
    },
    // Discard every chunk + any in-flight fetches.  Used when the user
    // changes sort (the existing data is in a different order now) or
    // switches off this view entirely.
    invalidate() {
      chunks.clear();
      pending.clear();
      for (const f of failed.values()) clearTimeout(f.timer);
      failed.clear();
      lru.length = 0;
    },
    // Row ``i`` could not be loaded: its chunk failed every automatic attempt
    // and is not being fetched right now.
    isFailed(i) {
      const c = Math.floor(i / CHUNK_SIZE);
      const f = failed.get(c);
      return !!f && f.tries >= CHUNK_RETRY_MS.length && !pending.has(c) && !chunks.has(c);
    },
    // The Retry button: ask for every failed chunk again as soon as it is shown.
    retryFailed() {
      for (const f of failed.values()) { clearTimeout(f.timer); f.timer = null; f.retryAt = 0; }
    },
    // Slice-like helper for cases where the caller needs the currently
    // loaded contiguous window starting at idx (Player.setQueue path).
    // Returns at most ``count`` loaded entries; stops at the first
    // unloaded slot so the queue is dense, not sparse.
    loadedSliceFrom(idx, count) {
      const out = [];
      for (let i = idx; i < total && out.length < count; i++) {
        const t = readSlot(i);
        if (!t) break;
        out.push(t);
      }
      return out;
    },
    // Iterator yielding only the LOADED tracks across all chunks, in
    // their chunk-index order.  Lets ``[...store]`` work without
    // crashing (it'd otherwise throw "is not iterable" on the Proxy)
    // and gives reasonable behaviour to any incidental iteration
    // (selection-bar batch helpers, dev-console inspection).  Callers
    // who need a fully-loaded array must use loadedSliceFrom + extend
    // or push every chunk to load first; iteration over the proxy
    // never triggers fetches by design.
    *[Symbol.iterator]() {
      const sorted = [...chunks.keys()].sort((a, b) => a - b);
      for (const c of sorted) {
        for (const t of chunks.get(c)) yield t;
      }
    },
  };

  function fetchChunk(chunkIdx) {
    if (chunks.has(chunkIdx) || pending.has(chunkIdx)) return;
    const offset = chunkIdx * CHUNK_SIZE;
    const limit  = Math.min(CHUNK_SIZE, total - offset);
    if (limit <= 0) return;
    const fail = failed.get(chunkIdx);
    if (fail && Date.now() < fail.retryAt) return;     // backing off
    const p = Promise.resolve().then(() => fetcher(offset, limit)).then(arr => {
      if (pending.get(chunkIdx) !== p) return;          // invalidated meanwhile
      // Only an array is a chunk — anything else (an error body) is a failure.
      if (!Array.isArray(arr)) throw new Error('not a track list');
      const f = failed.get(chunkIdx);
      if (f) { clearTimeout(f.timer); failed.delete(chunkIdx); }
      chunks.set(chunkIdx, arr);
      pending.delete(chunkIdx);
      // LRU bookkeeping — push then trim from the front, skipping the
      // chunk we just loaded so a single-chunk window can't evict
      // itself.
      const ix = lru.indexOf(chunkIdx);
      if (ix >= 0) lru.splice(ix, 1);
      lru.push(chunkIdx);
      while (lru.length > MAX_CHUNKS) {
        const evict = lru.shift();
        if (evict !== chunkIdx) chunks.delete(evict);
      }
      if (onChunkLoad) {
        try { onChunkLoad(chunkIdx); } catch (_) { /* listener isolation */ }
      }
    }).catch(() => {
      // Don't keep the failed chunk in ``pending`` forever, and don't ask again
      // on every frame either: back off, then repaint so the rows still on
      // screen ask once more (or, after the last pause, show the failure).
      if (pending.get(chunkIdx) !== p) return;          // invalidated meanwhile
      pending.delete(chunkIdx);
      const prev = failed.get(chunkIdx);
      if (prev) clearTimeout(prev.timer);
      const tries = (prev ? prev.tries : 0) + 1;
      const wait = CHUNK_RETRY_MS[Math.min(tries, CHUNK_RETRY_MS.length) - 1];
      const rec = { tries, retryAt: Date.now() + wait, timer: null };
      failed.set(chunkIdx, rec);
      const repaint = () => {
        if (onChunkLoad) { try { onChunkLoad(chunkIdx); } catch (_) { /* listener isolation */ } }
      };
      if (tries < CHUNK_RETRY_MS.length) rec.timer = setTimeout(() => { rec.timer = null; repaint(); }, wait);
      else repaint();                                    // out of attempts: show it
    });
    pending.set(chunkIdx, p);
  }

  function readSlot(i) {
    if (i < 0 || i >= total) return undefined;
    const chunkIdx = Math.floor(i / CHUNK_SIZE);
    const arr = chunks.get(chunkIdx);
    if (arr) {
      // Touch LRU on access so a chunk we're actively rendering doesn't
      // get evicted by a jump-to-far-away chunk fetch.
      const ix = lru.indexOf(chunkIdx);
      if (ix >= 0) { lru.splice(ix, 1); lru.push(chunkIdx); }
      return arr[i - chunkIdx * CHUNK_SIZE];
    }
    fetchChunk(chunkIdx);  // trigger background fetch on first access
    return undefined;
  }

  // Proxy presents the store as an array-shaped object: numeric indexing
  // returns the track (or undefined while loading), ``.length`` reports
  // the FULL library size, and named members (ensureRange, invalidate,
  // findIndex, etc.) pass through unchanged.
  return new Proxy(target, {
    get(t, prop) {
      if (prop === 'length') return total;
      if (typeof prop === 'string') {
        // Convert numeric-string indexes ("0", "47", …) into reads.
        // ``Number.isInteger`` accepts the parsed integer; non-numeric
        // string props ("length", "ensureRange", "_chunks", etc.) fall
        // through to the target.
        const n = Number(prop);
        if (Number.isInteger(n) && n >= 0 && String(n) === prop) {
          return readSlot(n);
        }
      }
      return t[prop];
    },
    has(t, prop) {
      if (prop === 'length') return true;
      if (typeof prop === 'string') {
        const n = Number(prop);
        if (Number.isInteger(n) && n >= 0) return n < total;
      }
      return prop in t;
    },
  });
}
// [windowed-store:end]
let _infoCallback = null;
let _focusedIdx = -1;   // keyboard-navigated row index (J/K navigation)
let _dupViewActive = false;  // true while in duplicates view (forces Location column visible)
// Sub-view filter state
let _groupItems     = [];   // raw list for current group view
let _groupNameKey   = '';   // which field to filter on
let _groupCountKey  = '';
let _groupLabel     = '';
let _groupOnClick   = null;

// ── Virtual scroll state ───────────────────────────────────────────────────────
// The track rows and the group rows (Artists / Albums / …) are pooled virtual
// lists (vlist.js) sharing #track-list-wrap + tbody — only the one on screen
// has rows in the tbody.  Row heights are measured from the first real row.
const VS_BUF = 10;   // rows to render above/below viewport

let _vsStart = 0;    // first rendered data index
let _vsEnd   = 0;    // one past last rendered data index

// ── Multi-select state ─────────────────────────────────────────────────────────
let _selected     = new Set();
let _lastClickIdx = -1;

// ── Grid view state ────────────────────────────────────────────────────────────
// (the grid unless this browser chose the list: decision D23 — a saved "0" is kept)
let _gridView = (() => { try { return localStorage.getItem('sb_grid_view') !== '0'; } catch (_) { return true; } })();

// ── Column visibility state ────────────────────────────────────────────────────
const ALL_COLS = ['col-num','col-cover','col-title','col-album-artist','col-artist','col-album','col-compo','col-track','col-year','col-dur','col-format','col-location','col-rating'];
const COL_LABELS = {
  'col-num':          '#',
  'col-cover':        'Cover',
  'col-title':        'Title',
  'col-album-artist': 'Album Artist',
  'col-artist':       'Artist',
  'col-album':        'Album',
  'col-compo':        'Compo',
  'col-track':        'Track',
  'col-year':         'Year',
  'col-dur':          'Duration',
  'col-format':       'Type',
  'col-location':     'Location',
  'col-rating':       '★',
};

// ── Ratings cache (loaded per view) ───────────────────────────────────────
let _ratingsCache = {};  // track_id → rating (0-5)
let _hiddenCols = new Set(JSON.parse(localStorage.getItem('sb_hidden_cols') || '["col-location"]'));
// A list loaded whole (a folder, a playlist): a column empty in every row is
// left out — Album Artist for a folder of chip tunes; a paged list (All
// Tracks, a search) keeps its columns, so they don't come and go as it scrolls.
const _EMPTY_COL_FIELDS = { 'col-album-artist': 'album_artist', 'col-album': 'album', 'col-track': 'track_number', 'col-year': 'year' };
let _emptyCols = new Set();
// The Compo column (the Demozoo party competition and place): by default
// ('auto') shown in a list loaded whole that has a track with a party; the
// column menu turns it on everywhere ('on' — paged lists too) or off
// ('off').  A party's own list groups its rows by compo (showFacetTracks).
const COMPO_COL_KEY = 'sb_compo_col';
let _compoHas = false;        // the list on screen (loaded whole) has a party's track
let _compoGrouped = false;    // the list on screen is a party's, grouped by compo
let _compoGroupNext = false;  // (set by showFacetTracks for the renderTracks it calls)
let _platformGrouped = false;   // the list on screen is a composer's, grouped by platform
let _platformGroupNext = false; // (set by showComposer for the renderTracks it calls)
function _compoPref() {
  try { return localStorage.getItem(COMPO_COL_KEY) || 'auto'; } catch (_) { return 'auto'; }
}
function _compoColHidden() {
  const p = _compoPref();
  return p === 'off' || (p !== 'on' && !_compoHas);
}
function _emptyColumns(tracks) {
  const out = new Set();
  if (!Array.isArray(tracks) || !tracks.length || tracks._isWindowedStore) return out;
  for (const [cls, f] of Object.entries(_EMPTY_COL_FIELDS)) {
    if (tracks.every((t) => !t || t[f] == null || t[f] === '')) out.add(cls);
  }
  return out;
}

// ── Location / alias state ──────────────────────────────────────────────────
let _aliasMap = {};           // { "/abs/path": "alias", ... }
let _exposeLocalFiles = true; // true = show full file path, false = show alias-based path

export function setAliasMap(map) { _aliasMap = map || {}; _repaintTrackRows(); }
export function setExposeLocalFiles(v) { _exposeLocalFiles = v; _repaintTrackRows(); }

// The rows on screen were painted under other settings (the Location column's
// path form): paint them again.
function _repaintTrackRows() {
  if (!_trackVL.active) return;
  _forgetPaintedRows(_trackVL);
  _vsRender(true);
}

function _displayPath(fullPath) {
  if (!fullPath) return '';
  if (_exposeLocalFiles) return fullPath;
  // Mode OFF: replace scan-root prefix with alias (longest prefix match)
  let bestRoot = '', bestAlias = '';
  for (const [root, alias] of Object.entries(_aliasMap)) {
    if (fullPath.startsWith(root) && root.length > bestRoot.length) {
      bestRoot = root;
      bestAlias = alias;
    }
  }
  if (bestRoot && bestAlias) {
    return bestAlias + fullPath.slice(bestRoot.length);
  }
  return fullPath;
}

// Register a callback: cb(tracks, idx) called when user requests info for a track
export function onInfo(cb) { _infoCallback = cb; }

// ── Render helpers ─────────────────────────────────────────────────────────────
function fmtDur(sec) {
  return _fmtDur(sec, { empty: '—' });
}

/** Map audio format to a CSS class suffix for colour-coded badges. */
function _fmtClass(fmt) {
  if (!fmt) return 'unknown';
  const f = fmt.toUpperCase();
  if (f === 'FLAC' || f === 'ALAC' || f === 'WAV' || f === 'WAVE' || f === 'AIFF')
    return 'lossless';
  if (f === 'MP3') return 'mp3';
  if (f.includes('OGG') || f.includes('VORBIS') || f === 'OPUS') return 'ogg';
  if (f === 'AAC' || f === 'M4A') return 'aac';
  if (f === 'SID' || f === 'PSID') return 'sid';
  if (f === 'MIDI' || f === 'MID' || f === 'RIFF MIDI' || f === 'XMIDI' || f === 'DMX MUS'
      || f === 'HMI MIDI' || f === 'HMP MIDI' || f === 'GMF MIDI' || f === 'KLM') return 'midi';
  // Tracker formats
  if (['MOD','S3M','XM','IT','MTM','MED','OCT','669','AHX','HVL'].includes(f))
    return 'tracker';
  return 'other';
}

function _renderStars(rating) {
  // The radiogroup pattern requires exactly one ``aria-checked="true"``
  // child at a time — the *current value*, not "all the stars up to it".
  // Visual fill is still cumulative; only the screen-reader marker is
  // single-selected.  Tabindex goes on whichever star is currently
  // checked (or the first star when rating is 0) so Tab lands there.
  const checkedIdx = rating > 0 ? rating : 1;
  let html = `<span class="star-group" role="radiogroup" aria-label="Rating, ${rating} of 5 stars">`;
  for (let i = 1; i <= 5; i++) {
    const filled = i <= rating;
    const cls = filled ? 'star star-filled' : 'star star-empty';
    const glyph = filled ? '★' : '☆';
    const isChecked = i === checkedIdx && rating > 0;
    const tabindex = i === checkedIdx ? 0 : -1;
    html += (
      `<span class="${cls}" role="radio" tabindex="${tabindex}"`
      + ` data-val="${i}" aria-checked="${isChecked}"`
      + ` aria-label="${i} star${i === 1 ? '' : 's'}">${glyph}</span>`
    );
  }
  html += '</span>';
  return html;
}

// ── Skeleton loading rows ─────────────────────────────────────────────────────
function _showSkeletonRows(count = 18) {
  _leaveHome();                    // (as the Galaxy below: a list view takes the pane — also
                                   // while a reload of Home itself is still reading)
  if (_reloadingView) return;      // the rows on screen stay until the fresh ones replace them
  // The header (Play all / Shuffle) can already be showing the NEW view while its
  // rows are still being fetched — without this the buttons play the previous list.
  currentTracks = [];
  _viewQueueSource = null;
  _searchCtx = null;
  // …and no selection: the selection bar's actions index ``currentTracks``, and a
  // bar left over from the previous view queued ``undefined`` rows (→ playback crash).
  _selected.clear(); _lastClickIdx = -1; _focusedIdx = -1; _updateSelectionBar();
  _hideAlbumGrid();
  // Restore the track-list scroll container in case we're arriving from the
  // Galaxy view (which sets it display:none).  Without this the skeleton —
  // and then the loaded rows — would paint into a hidden wrapper, so clicking
  // a galaxy cluster chip showed a blank screen for the whole fetch.
  const galaxyView = document.getElementById('galaxy-view');
  if (galaxyView && !galaxyView.hidden) galaxyView.hidden = true;
  const wrap = document.getElementById('track-list-wrap');
  if (wrap) wrap.style.display = '';
  document.getElementById('track-table').style.display = '';
  // The skeleton view replaces the entire tbody contents: both virtual lists
  // let go of their rows (the next render starts a fresh pool).
  _resetLists();
  tbody.innerHTML = '';
  _clearViewMessage();
  emptyEl.hidden = true;
  loadingEl.hidden = true;
  for (let i = 0; i < count; i++) {
    const tr = document.createElement('tr');
    tr.className = 'skeleton';
    tr.innerHTML = `
      <td class="col-num"><span class="skel-bar" style="width:${16 + Math.random() * 8|0}px"></span></td>
      <td class="col-cover"><span class="skel-bar skel-cover"></span></td>
      <td class="col-title"><span class="skel-bar" style="width:${80 + Math.random() * 80|0}px"></span></td>
      <td class="col-album-artist"><span class="skel-bar" style="width:${50 + Math.random() * 50|0}px"></span></td>
      <td class="col-artist"><span class="skel-bar" style="width:${40 + Math.random() * 50|0}px"></span></td>
      <td class="col-album"><span class="skel-bar" style="width:${50 + Math.random() * 60|0}px"></span></td>
      <td class="col-compo"><span class="skel-bar" style="width:${50 + Math.random() * 50|0}px"></span></td>
      <td class="col-track"><span class="skel-bar" style="width:20px"></span></td>
      <td class="col-year"><span class="skel-bar" style="width:28px"></span></td>
      <td class="col-dur"><span class="skel-bar" style="width:32px"></span></td>
      <td class="col-format"><span class="skel-bar" style="width:36px"></span></td>
      <td class="col-location"><span class="skel-bar" style="width:${60 + Math.random() * 80|0}px"></span></td>
      <td class="col-rating"><span class="skel-bar" style="width:44px"></span></td>`;
    tbody.appendChild(tr);
  }
}

// ── Sidebar count badges ──────────────────────────────────────────────────────
// ``truncated`` = the value was capped at the API page-size and the real
// total may be higher.  We append a literal ``+`` to communicate "at least
// this many" instead of misleading the user with a hard ceiling.  The
// All-Tracks view uses /tracks?limit=5000 and hits the cap on big libraries
// — without the ``+`` a 50 000-track library looks like exactly 5 000.
function _updateNavBadge(view, count, truncated = false) {
  const li = document.querySelector(`#nav-library li[data-view="${view}"]`);
  if (!li) return;
  let badge = li.querySelector('.nav-count');
  if (!badge) {
    badge = document.createElement('span');
    badge.className = 'nav-count';
    li.appendChild(badge);
  }
  if (count == null) {
    badge.textContent = '';
  } else {
    badge.textContent = count.toLocaleString() + (truncated ? '+' : '');
  }
}

async function _refreshTrackCount() {
  try {
    // ``visible`` = what the All-Tracks list serves (duplicate primaries only when
    // "hide duplicates" is on); ``count`` is the raw index size.
    const { count, visible } = await API('/tracks/count');
    _updateNavBadge('all', visible ?? count);
  } catch {}
}

// The sidebar badges (All Tracks, Artists … Years, Scene groups) at page load
// and after a scan — not only once each view was opened.  One small request
// (``GET /api/library/counts``, ETag'd) instead of the lists themselves: a list
// is read only when its view opens.  A list's "[No Artist]" bucket row
// (``label``) is not an artist, so it isn't counted (here or in the views).
const _NAV_COUNT_KEYS = ['artists', 'album_artists', 'albums', 'genres', 'years'];
const _navCount = (rows) => rows.filter(r => !r.label).length;

// (A counts reply is not a sync point for the WebSocket snapshot check —
// lib_sync.js: it re-reads only the badges, not the open view.)
function _applyCounts(c, scope = 'all') {
  if (!c || typeof c !== 'object') return;
  // (whether the library is empty — the empty lists' words: _paintEmptyCopy;
  // a narrowed View is drawn only beside music of both kinds)
  if (scope === 'all' && Number.isFinite(c.tracks)) _libEmpty = c.tracks === 0;
  else if (scope !== 'all') _libEmpty = false;
  const all = c.visible ?? c.tracks;
  if (Number.isFinite(all)) _updateNavBadge('all', all);
  for (const k of _NAV_COUNT_KEYS) if (Number.isFinite(c[k])) _updateNavBadge(k, c[k]);
  // The Scene view shows once the library has an entry in any of its lists
  // (composers, games, platforms, parties, scene groups), and goes again when
  // the last one goes — unless it is open.  A null count: not known yet (the
  // server is still building what it reads after a start) — asked again.
  let unknown = false, any = false;
  for (const f of Object.values(_FACETS)) {
    const n = c[f.count];
    if (n === null) { unknown = true; continue; }
    if (!Number.isFinite(n)) continue;
    _sceneCounts[f.count] = n;
    if (n > 0) any = true;
  }
  const li = document.querySelector('#nav-library li[data-view="scene"]');
  if (li && (any || !unknown)) li.hidden = !any && !li.classList.contains('active');
  if (_sceneTab && !groupFilterBar.hidden) _paintSceneTabs();
  if (unknown && _facetCountRetries < 20) {
    _facetCountRetries++;
    setTimeout(() => _refreshNavCounts({ reuse: true }), 3000);
  } else if (!unknown) {
    _facetCountRetries = 0;
  }
}
let _facetCountRetries = 0;

// Resolves to the counts (or null on failure); one request at a time, and one
// more after it when asked again meanwhile — unless ``reuse``: then a request
// in flight answers (a caller that only reads the numbers).
// The badges are the View's (``scope=``), the Genres one as the Genres list
// counts (``names=1`` while the account lists the names too, else ``names=0``); a later
// refresh (a scan ended, …) first reads again whether the account has music
// of both kinds (ViewScope.refreshKinds — the switch).
let _navCountsRun = null, _navCountsAgain = false, _navCountsRuns = 0;
function _refreshNavCounts({ reuse = false } = {}) {
  if (_navCountsRun) { if (!reuse) _navCountsAgain = true; return _navCountsRun; }
  const later = _navCountsRuns++ > 0 && !reuse;
  _navCountsRun = ViewScope.ready()
    .then(() => (later ? ViewScope.refreshKinds() : ViewScope.scope()))
    .then((scope) => {
      const q = _scopeQ(scope);
      q.names = readGenreNames(ViewScope.prefs) ? '1' : '0';    // (always explicit)
      return API('/library/counts', q).then((c) => { _applyCounts(c, scope); return c; });
    })
    .catch(() => null)
    .finally(() => {
      _navCountsRun = null;
      if (_navCountsAgain) { _navCountsAgain = false; _refreshNavCounts(); }
    });
  return _navCountsRun;
}

function _refreshBadges() {
  return _refreshNavCounts();
}

// External catalogue tunes on screen whose tune count no index has (SC68,
// SNDH, console rips): with the Modland setting "Read details of tunes not
// played yet: For tunes shown in lists", their ids go to the server, which
// reads them one at a time (POST /api/tracks/catalogue-reads).  Off by
// default — then only a play, the next-track prewarm or a Track Info open
// fetches a catalogue file.
const _CATALOGUE_READ_RE = /\.(sc68|sndh|nsf|nsfe|gbs|hes|kss|ay|sap)$/i;
const _catalogueReadSent = new Set();
let _catalogueReadPending = new Set();
let _catalogueReadTimer = null;
function _noteCatalogueRow(t) {
  const cfg = window.__sbConfig || {};
  if (!cfg.catalogue_list_reads || !t || !t.id || _catalogueReadSent.has(t.id)) return;
  if ((t.subsongs || 0) > 1 || (t.mtime || 0) > 0) return;
  const p = String(t.path || '');
  if (!_CATALOGUE_READ_RE.test(p)) return;
  if (!(cfg.catalogue_roots || []).some((r) => p.startsWith(r + ':/'))) return;
  _catalogueReadPending.add(t.id);
  clearTimeout(_catalogueReadTimer);
  _catalogueReadTimer = setTimeout(() => {          // the list settled on screen
    const ids = [..._catalogueReadPending].slice(-40);
    _catalogueReadPending = new Set();
    ids.forEach((id) => _catalogueReadSent.add(id));
    fetch('/api/tracks/catalogue-reads', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ids }), credentials: 'same-origin',
    }).catch(() => {});
  }, 800);
}

// ── Make a single track row element ───────────────────────────────────────────
//
// Rows are produced by ``_makeRowSkeleton`` (no data) and filled via
// ``_fillTrackRow``.  All event handling is delegated to ``tbody`` (see the
// listener block below ``_vsRender``) — that lets the virtual-scroll loop
// reuse a fixed pool of DOM nodes instead of attaching ~7 listeners per row
// on every scroll frame.
const _CANONICAL_ROW_HTML = `
    <td class="col-num"><button type="button" class="row-play-btn" aria-label="Play" title="Play from here" tabindex="-1">▶</button><span class="row-num"></span></td>
    <td class="col-cover"><div class="col-cover-frame"><span class="art-placeholder row-art-placeholder"></span><img class="row-cover-img" decoding="async" alt=""></div></td>
    <td class="col-title"></td>
    <td class="col-album-artist"></td>
    <td class="col-artist"></td>
    <td class="col-album"></td>
    <td class="col-compo"></td>
    <td class="col-track"></td>
    <td class="col-year"></td>
    <td class="col-dur"></td>
    <td class="col-format"><span class="fmt-badge"></span><span class="surround-badge" hidden></span></td>
    <td class="col-location"></td>
    <td class="col-rating"></td>`;

function _makeRowSkeleton() {
  const tr = document.createElement('tr');
  tr.setAttribute('draggable', 'true');
  tr.innerHTML = _CANONICAL_ROW_HTML;
  return tr;
}

// [row-repaint:begin] — tests/js/row_repaint.test.mjs runs this region as is
// Pool callback (vlist.js): paint row ``i``.  ``fresh`` = the row showed another
// index before; a forced render (``fresh`` false: a chunk landed, the row height
// changed) repaints only a row whose content is out of date — a row that already
// shows this track keeps its cover, stars, focus and now-playing bars untouched.
function _fillTrackRowAt(tr, i, fresh) {
  const moved = !!tr.__vlMoved;
  tr.__vlMoved = false;
  const t = currentTracks[i];
  if (!t) {
    if (currentTracks._isWindowedStore && currentTracks.isFailed(i)) _fillFailedRow(tr, i);
    else _fillSkeletonRow(tr, i, moved);
    return;
  }
  if (!fresh && tr.__tid === t.id) return;
  _fillTrackRow(tr, t, i);
}

// The rows on screen hold data that changed under the same track ids (an
// in-place refresh, other display settings): forget what they show, so the
// next forced render paints every one of them again.
function _forgetPaintedRows(vl) {
  for (const row of vl.rows()) row.__tid = undefined;
}
// [row-repaint:end]

// The .skel-bar shimmer's period — keep equal to app.css ``skel-shimmer 1.4s``.
const SKEL_SHIMMER_MS = 1400;

// Windowed-store skeleton: the row at global index ``i`` hasn't been fetched
// yet.  A row-shaped shimmer (the same height as a track row, so the layout
// stays put) holds its place until the chunk lands and the store's onChunkLoad
// repaints it.  A row that already shimmers only takes the new index — its
// markup (and the running shimmer) stays.
const _SKELETON_ROW_HTML = `
      <td class="col-num"><span class="skel-bar" style="width:24px"></span></td>
      <td class="col-cover"><span class="skel-bar skel-cover"></span></td>
      <td class="col-title"><span class="skel-bar" style="width:120px"></span></td>
      <td class="col-album-artist"><span class="skel-bar" style="width:80px"></span></td>
      <td class="col-artist"><span class="skel-bar" style="width:80px"></span></td>
      <td class="col-album"><span class="skel-bar" style="width:90px"></span></td>
      <td class="col-compo"><span class="skel-bar" style="width:80px"></span></td>
      <td class="col-track"><span class="skel-bar" style="width:20px"></span></td>
      <td class="col-year"><span class="skel-bar" style="width:28px"></span></td>
      <td class="col-dur"><span class="skel-bar" style="width:32px"></span></td>
      <td class="col-format"><span class="skel-bar" style="width:36px"></span></td>
      <td class="col-location"><span class="skel-bar" style="width:80px"></span></td>
      <td class="col-rating"><span class="skel-bar" style="width:44px"></span></td>`;
function _fillSkeletonRow(tr, i, moved = false) {
  tr.removeAttribute('data-id');
  tr.dataset.idx = i;
  tr.__tid = '';
  const shimmering = tr.className === 'skeleton';
  // A shimmer that (re)starts — new bars, or a row moved in the DOM — starts at
  // the phase every other shimmer is in, so the rows don't run out of step.
  // (A row left in place keeps its running shimmer untouched.)
  if (moved || !shimmering) tr.style.setProperty('--skel-phase', `${-(performance.now() % SKEL_SHIMMER_MS)}ms`);
  if (shimmering) return;
  tr.className = 'skeleton';
  tr.innerHTML = _SKELETON_ROW_HTML;
}

// The row's chunk failed every automatic attempt (see createWindowedStore).
function _fillFailedRow(tr, i) {
  tr.removeAttribute('data-id');
  tr.dataset.idx = i;
  tr.__tid = '';
  if (tr.className === 'vs-load-failed') return;
  tr.className = 'vs-load-failed';
  tr.innerHTML = `
      <td class="col-num"></td>
      <td class="col-cover"><span class="vs-fail-frame"></span></td>
      <td class="col-title">Couldn’t load these tracks <button type="button" class="vs-retry">Retry</button></td>
      <td class="col-album-artist"></td><td class="col-artist"></td><td class="col-album"></td>
      <td class="col-compo"></td><td class="col-track"></td><td class="col-year"></td><td class="col-dur"></td>
      <td class="col-format"></td><td class="col-location"></td><td class="col-rating"></td>`;
}

// Now-playing marker: the row tint + the animated bars in the number cell.
// Added / removed only when the state changes, so the bars keep running.
function _setRowPlaying(tr, on) {
  if (tr.classList.contains('playing') !== on) tr.classList.toggle('playing', on);
  const numCell = tr.cells[0];
  if (!numCell) return;
  const eq = numCell.querySelector('.row-eq');
  if (on && !eq) {
    const bars = document.createElement('span');
    bars.className = 'row-eq';
    bars.setAttribute('aria-hidden', 'true');
    bars.innerHTML = '<i></i><i></i><i></i>';
    numCell.appendChild(bars);
  } else if (!on && eq) {
    eq.remove();
  }
}

// Star cell: repainted only when the rating it shows changes.
function _paintStars(td, rating) {
  if (td.__r === rating) return;
  td.innerHTML = _renderStars(rating);
  td.__r = rating;
}

// The row cover frame's side (app.css ``.col-cover .col-cover-frame``) — the
// cover size it asks for follows it (``artTier``).
const ROW_ART_CSS_PX = 28;
// [art-tier:begin] — tests/js/art_tier.test.mjs runs this region as is
// When the device pixel ratio changes (browser zoom, the window moved to
// another screen) the rows showing a cover ask it in the size that now fits;
// a row still waiting for its cover (scroll settle, cover_status.js) asks the
// URL it has, and its next fill the new size (``dataset.tier``).
function _retierRowArt() {
  const tier = artTier(ROW_ART_CSS_PX);
  for (const img of document.querySelectorAll('img.row-cover-img[data-tier]')) {
    const src = img.getAttribute('src');
    if (img.dataset.tier === tier || !src) continue;
    img.dataset.tier = tier;
    img.src = src.replace(/\/(xs|sm)\.jpg(?=[?#]|$)/, `/${tier}.jpg`);
  }
}
function _watchPixelRatio() {
  if (typeof matchMedia !== 'function') return;
  const mq = matchMedia(`(resolution: ${window.devicePixelRatio || 1}dppx)`);
  const on = () => { mq.removeEventListener?.('change', on); _retierRowArt(); _watchPixelRatio(); };
  mq.addEventListener?.('change', on);
}
// [art-tier:end]
_watchPixelRatio();
function _fillTrackRow(tr, t, i) {
  // If the row was previously rendered as a skeleton / failed row (different
  // cell structure — shimmer bars instead of row-num / cover-frame / etc.),
  // restore the canonical layout so the field assignments below find
  // the elements they ``querySelector`` for.
  if (tr.classList.contains('skeleton') || tr.classList.contains('vs-load-failed')) {
    tr.innerHTML = _CANONICAL_ROW_HTML;
  }
  tr.dataset.id  = t.id;
  tr.dataset.idx = i;
  tr.__tid = t.id;

  // Reset class list to base + apply state-dependent classes.  ``dragging``
  // stays off; ``kb-focused`` and ``playing`` follow the current state.
  tr.className = '';
  if (_selected.has(i)) tr.classList.add('multi-selected');
  if (i === _focusedIdx) tr.classList.add('kb-focused');
  if (t._scanned === false) tr.classList.add('unscanned');
  if (t._dupGroupFirst) tr.classList.add('dup-group-first');
  if (t._dupIsPrimary)  tr.classList.add('dup-primary');
  if (t._dupGroupId && !t._dupIsPrimary) tr.classList.add('dup-variant');
  // Can't play right now (its drive / share is offline): dimmed + badge below.
  const offKind = offlineKind(t);
  if (offKind) tr.classList.add('track-offline');
  _setRowPlaying(tr, _nowPlayingIs(t.id));

  const disc = t.disc_number != null ? `D${t.disc_number}` : '';
  const trk  = t.track_number != null ? String(t.track_number).padStart(2, '0') : '';
  const trackStr = disc && trk ? `${disc}-${trk}` : (trk || disc || '');

  const rating = _ratingsCache[t.id] || 0;
  const unscan = t._scanned === false;
  const hasAA = !unscan && t.album_artist;
  const hasAr = !unscan && t.artist;
  const hasAl = !unscan && t.album;

  const cells = tr.children;
  // col-num: the ▶ key (named after its track for a screen reader) + numbered span
  const numSpan = cells[0].querySelector('.row-num');
  if (numSpan) numSpan.textContent = String(i + 1);
  const playKey = cells[0].firstElementChild;
  if (playKey && playKey.classList.contains('row-play-btn')) {
    const name = `Play ${t.title || 'this track'}`;
    if (playKey.getAttribute('aria-label') !== name) playKey.setAttribute('aria-label', name);
  }

  // col-cover: format-aware emoji placeholder sitting under a lazy <img>.
  // The placeholder is always painted (matching the bottom-left player and
  // the mobile row) so a missing cover never shows a broken-image glyph.
  // On successful load the <img> picks up ``.loaded`` and its opacity goes
  // to 1, hiding the placeholder behind it.  ``onerror`` keeps the
  // placeholder visible so missing art (204) still reads as the format icon.
  const coverCell  = cells[1];
  const coverFrame = coverCell.firstElementChild;
  const coverPh    = coverFrame?.firstElementChild;
  const coverImg   = coverFrame?.lastElementChild;
  if (coverPh) coverPh.textContent = artPlaceholderEmoji(t);
  if (coverImg) {
    // ``fallback=none`` is the cheap way to ask "is there real art?"
    // — when there isn't, the server returns a cacheable 204 (no
    // body) and IMG.onerror fires, leaving the format emoji visible.
    // Earlier revisions tried to read the X-SoniqBoom-Art header via
    // fetch+blob+ObjectURL, which lost the browser image pipeline's
    // bitmap-cache coalescing and image-priority queue — folder-open
    // went from ~50 ms to multiple seconds on big SID/MOD folders
    // (regression D14).  NOTE: the request bound is the virtual-scroll
    // WINDOWING (only visible rows + buffer are ever filled), NOT a
    // ``loading="lazy"`` attribute — that attribute was REMOVED from the
    // row <img> because, set after the row was built inside the scroll
    // subtree, the browser deferred the load past the visible window and
    // never re-fired it, so covers silently never requested.  The grid
    // (_loadAlbumCardArt) sidesteps the same trap with a detached Image().
    // ``xs`` (64 px) where the 28 px frame takes at most 64 device pixels
    // (DPR ≤ 2.28), else ``sm`` (utils.js artTier).
    const tier = artTier(ROW_ART_CSS_PX);
    const wantedSrc = t.id ? `/api/art/${t.id}/${tier}.jpg?fallback=none` : '';
    // If a background art-fill (play / on-demand extract / backfill) landed for
    // this track while its row was scrolled out of view, the bare URL would
    // reuse the browser-cached placeholder.  ``__sbArtPending`` (set by the
    // art_ready WS handler in app.js) flags those ids so we bust them once on
    // the render that brings the row back into view.
    const pendingBust = !!(t.id && window.__sbArtPending && window.__sbArtPending.has(t.id));
    // Guard on the TRACK id, not the exact URL: a recycled row (new track) or a
    // pending bust re-fetches; a re-render of the SAME track keeps whatever it
    // already loaded (so we never revert a just-busted cover back to the bare,
    // still-cached placeholder URL).
    // (a tier change — browser zoom, another screen — asks the other size)
    if (coverImg.dataset.tid !== (t.id || '') || pendingBust || coverImg.dataset.tier !== tier) {
      if (pendingBust) window.__sbArtPending.delete(t.id);
      coverImg.dataset.tid = t.id || '';
      coverImg.dataset.tier = tier;
      // Bust cache-busting token: per-track (art_ready) or the library-wide
      // epoch (art_refresh, e.g. Use Folder Art changed) so a recycled row does
      // not reuse the immutable-cached cover via the bare URL.
      const bust = pendingBust ? Date.now() : (window.__sbArtEpoch || 0);
      const src = wantedSrc ? (bust ? `${wantedSrc}&_t=${bust}` : wantedSrc) : '';
      coverImg.dataset.src = src;
      coverImg.removeAttribute('src');     // (a recycled row's pending load is dropped)
      coverImg.classList.remove('loaded');
      coverImg.__artStart = null;
      if (src) {
        // (a track WITHOUT an embedded cover that shows one is remembered, so
        // its row asks its image at once next time — cover_status.js)
        const seenId = t.cover_art ? null : t.id;
        coverImg.onload  = () => { coverImg.classList.add('loaded'); if (seenId) noteCoverShown(seenId); };
        coverImg.onerror = () => { coverImg.classList.remove('loaded'); if (seenId) noteCoverGone(seenId); };
        const id = t.id;
        // ``waited``: asked after the scroll settled — its URL is worked out
        // again now, as a fill would (an art_refresh epoch or a pending bust
        // that came meanwhile).  A row an art_ready / art_refresh already asked
        // (app.js _askSkippedArt: rows with a URL and no ``src``) keeps that.
        const start = (waited = false) => {
          if (coverImg.dataset.tid !== id || coverImg.dataset.src !== src) return;   // recycled since
          if (coverImg.getAttribute('src')) return;                                  // asked already
          let url = src, now = pendingBust || Boolean(t.cover_art);
          if (waited) {
            const late = !!(window.__sbArtPending && window.__sbArtPending.has(id));
            if (late) window.__sbArtPending.delete(id);
            const b = late ? Date.now() : (pendingBust ? 0 : (window.__sbArtEpoch || 0));
            if (late || !pendingBust) url = b ? `${wantedSrc}&_t=${b}` : wantedSrc;
            coverImg.dataset.src = url;
            now = now || late;
          }
          if (now) {
            coverImg.src = url;            // an embedded cover (or one just found): ask now
          } else {
            // No embedded cover: one batched "which of these have any cover?"
            // request for the paint (cover_status.js); a track known to have
            // none never asks its image.  The row may have been recycled to
            // another track by the time the answer is in — then it does not ask.
            askCoverWhenUseful(id, () => {
              if (coverImg.dataset.tid === id && coverImg.dataset.src === url
                  && !coverImg.getAttribute('src')) coverImg.src = url;
            });
          }
        };
        // While the list scrolls, rows only take their cover's URL; the rows
        // on screen when it settles ask (_flushVisibleArt).
        if (_scrollSettled) start(); else coverImg.__artStart = start;
      }
    }
  }

  // col-title
  const titleTd = cells[2];
  titleTd.textContent = t.title || '—';   // wipes any badge from a recycled row
  titleTd.title = t.title || '';
  // Health badge — a playback problem a listener reported (broken / glitched)
  // or one found at scan (corrupt / partial — health.js) gets a small tag after
  // the title.  Re-created per fill (rare) so recycled rows never carry a stale
  // badge.
  _noteCatalogueRow(t);
  const health = healthBadge(t);          // (a reported problem, or a defect found at scan)
  const tunes = listTuneCount(t);
  if (health || offKind || tunes) {
    // A badged title: the title text ellipsises, the badges keep their room
    // (a long title must not push them out of the cell).
    const line = document.createElement('span');
    line.className = 'title-badged';
    const txt = document.createElement('span');
    txt.className = 'title-text';
    txt.textContent = t.title || '—';
    line.appendChild(txt);
    if (tunes) line.appendChild(tunesBadge(tunes));
    if (health) line.appendChild(health);
    if (offKind) line.appendChild(offlineBadge(offKind));
    titleTd.textContent = '';
    titleTd.appendChild(line);
  }

  // col-album-artist
  const aaTd = cells[3];
  aaTd.classList.toggle('col-empty', !unscan && !hasAA);
  aaTd.title = t.album_artist || '';
  if (unscan) {
    aaTd.textContent = '';
  } else if (hasAA) {
    aaTd.innerHTML = `<span class="cell-link" data-action="album-artist">${esc(t.album_artist)}</span>`;
  } else {
    aaTd.textContent = '—';
  }

  // col-artist
  const arTd = cells[4];
  arTd.classList.toggle('col-empty', !unscan && !hasAr);
  arTd.title = t.artist || '';
  if (unscan) {
    arTd.textContent = '';
  } else if (hasAr) {
    arTd.innerHTML = `<span class="cell-link" data-action="artist">${esc(t.artist)}</span>`;
  } else {
    arTd.textContent = '—';
  }

  // col-album
  const alTd = cells[5];
  alTd.classList.toggle('col-empty', !unscan && !hasAl);
  alTd.title = t.album || '';
  if (unscan) {
    alTd.textContent = '';
  } else if (hasAl) {
    alTd.innerHTML = `<span class="cell-link" data-action="album">${esc(t.album)}</span>`;
  } else {
    alTd.textContent = '—';
  }

  // col-compo: "Revision 2019 · Oldskool Music · 2nd of 9" (in a party's own
  // list without the party); the first of a compo's rows starts its group
  const cpTd = cells[6];
  const cp = unscan ? '' : compoLabel(t, { party: !_compoGrouped });
  cpTd.title = cp;
  if (cp && t.scene_compo) {
    // the competition's name opens that compo's tracks (_showCompoTracks)
    const place = compoPlaceLabel(t);
    cpTd.innerHTML = (_compoGrouped ? '' : `${esc(t.scene_party)} \u00b7 `)
      + `<span class="cell-link" data-action="compo">${esc(t.scene_compo)}</span>`
      + (place ? ` \u00b7 ${esc(place)}` : '');
  } else {
    // (a party's track whose competition isn't known: a dash)
    cpTd.textContent = cp || (!unscan && t.scene_party ? '—' : '');
  }
  tr.classList.toggle('compo-group-first', !!t._compoGroupFirst && _compoGrouped);
  tr.classList.toggle('platform-group-first', !!t._platformFirst && _platformGrouped);

  // col-track / col-year
  cells[7].textContent = trackStr;
  cells[8].textContent = t.year || '';

  // col-dur
  const durTd = cells[9];
  durTd.classList.toggle('col-empty', !unscan && !t.duration);
  durTd.textContent = unscan ? '' : fmtDur(t.duration);

  // col-format
  const fmtBadge = cells[10].firstElementChild;
  fmtBadge.className = `fmt-badge fmt-${_fmtClass(t.format)}`;
  // A name too long for the column: its short name, the whole one as the
  // tooltip and for screen readers (Modern — css/app.css; Retro shows the
  // whole name as before: format_short.js)
  const fmtFull = t.format || '';
  const fmtShort = formatBadgeLabel(fmtFull, t.path);
  if (fmtShort === fmtFull) {
    fmtBadge.textContent = fmtFull;
  } else {
    const full = document.createElement('span');
    full.className = 'fmt-full';
    full.textContent = fmtFull;
    const short = document.createElement('span');
    short.className = 'fmt-short';
    short.setAttribute('aria-hidden', 'true');
    short.title = fmtFull;
    short.textContent = fmtShort;
    fmtBadge.replaceChildren(full, short);
  }
  // Surround marker (5.1 / 7.1 / …) — only real multichannel PCM audio, never
  // module "voices" (see surroundLabel).  Inline, so the row height stays fixed
  // for the virtual scroll; always toggled so a pooled row reused for a stereo
  // track drops a prior badge.
  const surBadge = fmtBadge.nextElementSibling;
  if (surBadge) {                                  // defensive: never break the row render
    const surLbl = surroundLabel(t);
    if (surLbl) {
      surBadge.textContent = surLbl;
      surBadge.title = `${surLbl} surround`;
      surBadge.hidden = false;
    } else {
      surBadge.hidden = true;
    }
  }

  // col-location
  const locTd = cells[11];
  locTd.title = _exposeLocalFiles ? (t.path || '') : '';
  locTd.textContent = _displayPath(t.path || '');

  // col-rating — innerHTML required because stars use nested elements
  _paintStars(cells[12], rating);
}

// Persist rating + bring focus back into the star group after a change.
//
// ``preventScroll: true`` on the focus() call is critical — without it the
// browser auto-scrolls the focused star into view, which on a virtualised
// list can land a long way from the user's actual viewport if the row was
// re-keyed during a pending VS render.  The autoscroll then triggers our
// scroll listener, which renders the new window and may end up shifting
// the spacers further; the user perceives this as the list "running away"
// on its own until it bottoms out.
// Monotonic per-track generation: a slow, failed rating PUT must not revert a
// rating the user changed again while it was in flight — only the newest
// request owns the cache/cell.  Shared by the row stars and the context menu.
const _ratingGen = {};
// A rating was saved: Track Info repaints its Rating row (the average moved).
function _ratingSaved(trackId) {
  window.dispatchEvent(new CustomEvent('sb:rating-changed', { detail: { id: trackId } }));
}
function _setRowRating(trackId, newRating, ratingTd) {
  const prevRating = _ratingsCache[trackId] || 0;
  const finalRating = (prevRating === newRating) ? 0 : newRating;
  _ratingsCache[trackId] = finalRating;
  const gen = (_ratingGen[trackId] = (_ratingGen[trackId] || 0) + 1);
  _paintStars(ratingTd, finalRating);
  const focusTarget = ratingTd.querySelector(`.star[data-val="${Math.max(1, finalRating)}"]`);
  if (focusTarget) {
    ratingTd.querySelectorAll('.star').forEach(s => { s.tabIndex = -1; });
    focusTarget.tabIndex = 0;
    focusTarget.focus({ preventScroll: true });
  }
  fetch(`/api/tracks/${trackId}/rating`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ rating: finalRating }),
  }).then((res) => {
    // A silently-dropped rating looks saved but corrupts the Top-Rated smart
    // view — a non-2xx (or a network error) must roll the optimistic change
    // back and tell the user, not vanish.
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    _ratingSaved(trackId);
  }).catch(() => {
    if (_ratingGen[trackId] !== gen) return;  // superseded by a newer rating
    _ratingsCache[trackId] = prevRating;
    // Only repaint the cell if its row still shows THIS track — the
    // virtual-scroll pool may have recycled the TD to another row mid-fetch.
    const row = ratingTd.closest('tr');
    if (row && row.dataset.id === trackId) _paintStars(ratingTd, prevRating);
    window.Toast?.error?.('Couldn’t save rating — change reverted.');
  });
}

// ── Virtual scroll render ──────────────────────────────────────────────────────
//
// Two pooled virtual lists (vlist.js) take turns in the tbody: the track rows
// and the group rows (Artists / Albums / …).  Both keep a row per INDEX — a
// scroll by one row repaints one row, not the whole window — and two spacer TRs
// hold the height of the off-screen ranges.  Whoever empties the tbody first
// hands it over with _resetLists().
const _listWrap = document.getElementById('track-list-wrap');
const _trackThead = document.querySelector('#track-table thead');
// The sticky header covers the first rows; the lists read its height once per
// view (and on resize) instead of on every frame.
let _theadH = 0;
function _measureThead() { _theadH = _trackThead ? _trackThead.offsetHeight : 0; }

// The spacer row spans exactly the shown columns: with table-layout: fixed a
// wider span adds empty columns that take a share of the width (a blank band
// on the right once columns are hidden).  _applyColVisibility keeps it.
let _spacerSpan = 11;
function _makeSpacerRow() {
  const sp = document.createElement('tr');
  sp.className = 'vs-spacer';
  sp.innerHTML = `<td colspan="${_spacerSpan}" style="height:0;padding:0;border:none"></td>`;
  return sp;
}
function _setSpacerRow(sp, px) { sp.firstElementChild.style.height = px + 'px'; }

const _trackVL = createVirtualList({
  scroller: _listWrap, host: tbody, buffer: VS_BUF, rowHeight: 38,
  make: _makeRowSkeleton,
  fill: _fillTrackRowAt,
  keyOf: (i) => { const t = currentTracks[i]; return t ? t.id : undefined; },
  spacer: _makeSpacerRow, setSpacer: _setSpacerRow,
  // A shimmer / failed row can be a pixel off a real one: measure a track row.
  measurable: (tr) => !tr.classList.contains('skeleton') && !tr.classList.contains('vs-load-failed'),
  offset: () => _theadH, topInset: () => _theadH,
  bottomInset: () => _selBarInset(),
  observeResize: true, onResize: _measureThead,
  onRender: (start, end) => {
    _vsStart = start;
    _vsEnd = end;
    // Fetch the chunks the window (and its buffer) reaches into; no-op for a
    // plain array.
    if (currentTracks && typeof currentTracks.ensureRange === 'function') {
      // (a search list reads the next chunk — or the one before — ahead of
      // the window: it is there by the time the rows scroll in)
      const pre = currentTracks._search ? SEARCH_READ_AHEAD : 0;
      currentTracks.ensureRange(Math.max(0, start - pre), Math.min(currentTracks.length, end + pre));
    }
    // Background-fill real lengths for any AdLib/IMF rows now on screen that
    // still show the 180s placeholder (debounced; one-time per track; any view).
    _scheduleDurationProbe();
    // Ratings of rows that came in without a scroll (a chunk landed, a jump);
    // during a scroll both wait for it to settle (_onScrollSettled).
    if (_scrollSettled) { _fetchVisibleRatings(); _flushVisibleArt(); }
  },
});

// Hand the tbody over: both lists drop their rows (the caller empties it).
function _resetLists() {
  _trackVL.reset();
  _groupVL.reset();
  _groupRows = null;
  _vsStart = _vsEnd = 0;
  clearTimeout(_browseFilterTimer);   // a filter keystroke still pending belongs to the list that goes
}

// Render the track window.  ``force``: repaint the rows on screen too (a chunk
// landed / the data under the same indexes changed) — rows that already show
// the right track are left alone (see _fillTrackRowAt).
function _vsRender(force = false) {
  if (!currentTracks.length) return;
  _trackVL.setCount(currentTracks.length);
  _trackVL.render(force);
}

// The row height (and the header's) can change with the theme / font size.
document.addEventListener('themechange', () => {
  _measureThead();
  _trackVL.remeasure();
  _groupVL.remeasure();
});

// ── Search results: the whole result set, paged like All Tracks ──────────────
// A search lists EVERY match.  The server keeps the result set
// (core/search_sets.py): ``GET /api/search/page`` answers its first page with the
// exact total and a handle (``rs``), and later pages — 2,000-row chunks of the
// windowed store, fetched as the list scrolls, like the windowed All Tracks — name
// it.  A column sort orders the WHOLE set on the server (the sorted index All
// Tracks' column sort uses: same keys, ties by id); the default order is Best
// match (core/search_rank.py — newest first for a search without free text,
// ``ranked`` false), which the header's "Best match" button returns to.  Results
// always render as a proper sortable track
// list with the group header / filter chrome cleared, wherever the search was
// launched.  ``_searchCtx`` = the set on screen ``{q, rs, total, sort, order,
// client, ranked, artistFirst}`` (``sort`` / ``order``: the server's column
// order, null = the default; ``ranked``: the default is Best match;
// ``artistFirst``: the default lists album-artist matches first — an
// ``artist:`` search without free text;
// ``client``: ``{key, asc}`` while the list is re-sorted in the browser — a column
// the server can't sort, the whole set in hand; ``gen``: the nav token the list
// was rendered under — any view entry since, a new search included, makes a
// background re-read of it moot); null in every other view (renderTracks clears
// it, the search view sets it again after rendering — ``_putSearchCtx``).
let _searchCtx = null;
const _SEARCH_COL_LABEL = { track_number: 'Track', path: 'Location' };

// [search-set:begin] — tests/js/search_set.test.mjs runs this region as is
// One page of a search's result set (the store's chunk size by default).
// ``exact``: no near matches for a search that finds nothing.
function _searchPage(q, rs, offset, limit, sort, order, exact = false) {
  const p = { q, offset, limit, fields: 'list' };
  if (rs) p.rs = rs;
  if (sort) { p.sort = sort; p.order = order || 'asc'; }
  if (exact) p.exact = 1;
  return API('/search/page', p);
}

// A chunk of the set ``ctx`` names.  An answer from ANOTHER set (the library or
// what the lists leave out changed, the server restarted: ``renewed``) is never
// stored next to rows of this one — the list re-reads itself in place instead
// (``_searchRenewed``), and this chunk counts as not loaded.
async function _searchChunk(ctx, offset, limit) {
  const j = await _searchPage(ctx.q, ctx.rs, offset, limit, ctx.sort, ctx.order, ctx.exact);
  if (!j || !Array.isArray(j.tracks)) throw new Error('not a track list');
  if (j.rs !== ctx.rs) {
    _searchRenewed(ctx, j);
    throw new Error('search renewed');
  }
  return j.tracks;
}

// The set under the list was replaced (``j``: the answer that said so).  One
// re-read at a time; a renewal to a NEWER set noticed while one runs makes it
// run once more (at most three runs), so the newest set always lands — another
// chunk naming the set already being read is no news.
let _searchRefreshRun = null, _searchRefreshAgain = false, _searchRenewRs = null;
function _searchRenewed(ctx, j) {
  // (a list no longer on screen, one a re-read is loading, or one a newer view —
  // another search still fetching its first page — is replacing)
  if (ctx !== _searchCtx || ctx.gen !== _browseNavGen) return;
  const rs = j && j.rs;
  if (_searchRefreshRun) {
    if (rs !== _searchRenewRs) { _searchRefreshAgain = true; _searchRenewRs = rs; }
    return;
  }
  _searchRenewRs = rs;
  _refreshSearchInPlace(j);
}
function _refreshSearchInPlace(seed = null) {
  if (!_searchCtx) return Promise.resolve();
  if (_searchRefreshRun) { _searchRefreshAgain = true; return _searchRefreshRun; }
  _searchRefreshRun = (async () => {
    for (let i = 0; i < 3; i++) {
      _searchRefreshAgain = false;
      const res = await _searchReread(seed);
      seed = null;
      if (!_searchCtx || res === 'gone') break;
      if (!_searchRefreshAgain && res !== 'renewed') break;
    }
    // (the library changed: the artists and albums it names, read again)
    const c = _searchCtx;
    if (c && c.gen === _browseNavGen) { c.names = null; _paintSearchNames(c.q, c); }
  })().catch((err) => { console.debug('search re-read failed', err); })
    .finally(() => { _searchRefreshRun = null; });
  return _searchRefreshRun;
}

// The search list now on screen is ``ctx`` (after its render).
function _putSearchCtx(ctx) {
  ctx.gen = _browseNavGen;
  _searchCtx = ctx;
}
// [search-set:end]

// The header's counts line beside the crumb — "12 in my music · 31 online":
// how the matches split between the account's own music and the online
// collections (two /api/tracks/count?q= reads, scope_key.js searchCounts —
// kept a minute per text), only while the account has music of both kinds
// and the search names no ``source:`` of its own.  A reply for an older
// search is dropped (``_searchSeq``).  Near matches shown: the counts of the
// search they came from.
function _paintSearchCounts(ctx) {
  const el = _searchCountsEl();
  if (!el) return;
  const q = ctx.fixedQ || ctx.q;
  if (!ctx.total) { el.hidden = true; el.textContent = ''; el.dataset.q = ''; return; }
  if (el.dataset.q === q && el.textContent) { el.hidden = false; return; }   // (a re-read: the same line)
  el.hidden = true;
  el.textContent = '';
  el.dataset.q = q;
  const seq = _searchSeq;
  ViewScope.searchCounts(q).then((line) => {
    if (seq !== _searchSeq || el.dataset.q !== q || !_searchCtx) return;
    el.textContent = line || '';
    el.hidden = !line;
  });
}
let _searchCountsNode = null;
function _searchCountsEl() {
  if (_searchCountsNode) return _searchCountsNode;
  if (!browseCrumb || !browseCrumb.parentNode) return null;
  const el = document.createElement('span');
  el.id = 'search-counts';
  el.className = 'search-counts';
  el.hidden = true;
  browseCrumb.after(el);
  _searchCountsNode = el;
  return el;
}

// [search-top:begin] — tests/js/search_top_card.test.mjs runs this region as is
// The search reply's ``top`` (P6, only on a confident match):
// {kind:"track", id, title, artist, platform, year, why:[…]} or {kind:"game",
// name, count}; anything else is no Top result.
function _validTop(top) {
  if (!top || typeof top !== 'object') return null;
  if (top.kind === 'track' && top.id != null && String(top.title || '').trim()) return top;
  if (top.kind === 'game' && String(top.name || '').trim()) return top;
  return null;
}
// The Top result card's words: {title, sub, play, all} — ``sub`` "Original ·
// Rob Hubbard · C64 · 1985" (each part only when known; "Original" when the
// reply says why it is the original), a game "Game · 12 tunes".
function searchTopModel(top) {
  const t = _validTop(top);
  if (!t) return null;
  if (t.kind === 'game') {
    const n = Number(t.count) || 0;
    return { kind: 'game', title: String(t.name), sub: n ? `Game \u00b7 ${n.toLocaleString('en-US')} tune${n === 1 ? '' : 's'}` : 'Game',
             play: `Play ${t.name}`, all: 'Show the game' };
  }
  const why = Array.isArray(t.why) ? t.why : [];
  const year = Number(t.year) > 0 ? String(t.year) : '';
  const sub = [why.includes('original') ? 'Original' : '', String(t.artist || '').trim(),
               String(t.platform || '').trim(), year].filter(Boolean).join(' \u00b7 ');
  return { kind: 'track', title: String(t.title), sub, play: `Play ${t.title}`, all: 'Show all versions' };
}
// [search-top:end]

// The card's markup (over the names the search names, in the panel over the
// results): a cover (its image put in after: _wireSearchTop), the words, ▶
// and "Show all versions".
function _searchTopHtml(ctx) {
  const m = searchTopModel(ctx && ctx.top);
  if (!m) return '';
  const ph = ctx.topRow ? artPlaceholderEmoji(ctx.topRow) : (m.kind === 'game' ? '\ud83c\udfae' : '\u266b');
  return `<div class="scp-best" data-kind="${m.kind}">`
    + `<div class="scp-best-art"><span class="scp-best-ph" aria-hidden="true">${esc(ph)}</span></div>`
    + `<div class="scp-best-info"><span class="scp-k">Top result</span>`
    + `<span class="scp-best-title" title="${esc(m.title)}">${esc(m.title)}</span>`
    + (m.sub ? `<span class="scp-best-sub">${esc(m.sub)}</span>` : '') + `</div>`
    + `<button type="button" class="scp-best-play" data-top="play" aria-label="${esc(m.play)}" title="${esc(m.play)}">\u25b6</button>`
    + `<button type="button" class="scene-tab scp-best-all" data-top="all">${esc(m.all)}</button>`
    + `</div>`;
}
function _wireSearchTop(ctx) {
  const box = scenePanel && scenePanel.querySelector('.scp-best-art');
  const row = ctx && ctx.topRow;
  if (!box || !row || !row.id) return;
  const tier = artTier(48);
  const src = staticArtUrl(row.cover_art, tier) || `/api/art/${encodeURIComponent(row.id)}/${tier}.jpg?fallback=none`;
  const img = new Image();
  img.alt = '';
  img.decoding = 'async';
  img.addEventListener('load', () => { if (img.naturalWidth > 1) box.replaceChildren(img); }, { once: true });
  img.src = src;
}
// ▶ / "Show all versions" of the card on screen.
function _onSearchTop(ctx, what) {
  const top = ctx && ctx.top;
  if (!top) return;
  if (top.kind === 'game') {
    const back = _backHere() || _snapshotCurrentView();
    // (a search's count is the whole library's: what it opens is whole — _drillIn)
    if (what === 'all') { _drillIn('all', () => showFacetTracks('game', top.name, Number(top.count) || 0, back)); return; }
    const params = { game: top.name };
    Player.playSource({ ordered: { url: '/api/tracks', params }, shuffle: { url: SHUFFLE_URL, params: { ...params } },
                        total: Number(top.count) || null, label: `Game: ${top.name}` }, { explicit: true })
      .then((ok) => { if (ok === false && !Player.lastStartAllOffline) window.Toast?.error?.('Couldn\u2019t start playback \u2014 try again.'); });
    return;
  }
  // (the head is in the first page of the results: its row there)
  let idx = -1;
  const list = currentTracks;
  if (list && _searchCtx === ctx) {
    const rows = Array.isArray(list) ? list : list.loadedSliceFrom(0, Math.min(list.length, CHUNK_SIZE));
    idx = rows.findIndex((t) => t && t.id === top.id);
  }
  if (what === 'all') {
    _trackVL.scrollToIndex(Math.max(0, idx));
    const wrap = document.getElementById('track-list-wrap');
    if (wrap) { wrap.scrollIntoView({ block: 'nearest' }); }
    return;
  }
  if (idx >= 0) { playFrom(idx); return; }
  if (ctx.topRow) { Player.setQueue([ctx.topRow], 0, { oneOff: true }); return; }   // (on its own: no autoplay after it)
  API(`/tracks/${encodeURIComponent(top.id)}`).then((t) => { if (t && t.id) Player.setQueue([t], 0, { oneOff: true }); })
    .catch(() => window.Toast?.error?.('Couldn\u2019t start playback \u2014 try again.'));
}

// The header line: the search and its exact number of matches.
function _searchHeadText(q, total) {
  return `Search: ${q} — ${total ? `${total.toLocaleString()} match${total === 1 ? '' : 'es'}` : 'no matches'}`;
}

// The player's view of the set: its own pages for sequential play, and the
// seeded shuffle of the same search (``/api/tracks/shuffled?q=`` — the same
// predicates) — both cover every match.  A list sorted in the browser has no
// server order (``ordered: null``: a plain array that keeps its shuffle).
function _searchSource(ctx) {
  const params = { q: ctx.q, rs: ctx.rs };
  if (ctx.sort) { params.sort = ctx.sort; params.order = ctx.order || 'asc'; }
  if (ctx.exact) params.exact = 1;
  return {
    ordered: ctx.client ? null : { url: '/api/search/page', params },
    // (near matches shown: the shuffle reads the search they came from)
    shuffle: { url: SHUFFLE_URL, params: { q: ctx.fixedQ || ctx.q } },
    total: ctx.total,
    label: `Search: ${ctx.q}`,
  };
}

function _newSearchStore(ctx, head = null) {
  const store = createWindowedStore(ctx.total, (offset, lim) => _searchChunk(ctx, offset, lim),
                                    { sortBy: ctx.sort, sortOrder: ctx.order });
  store._search = ctx;
  if (head && Array.isArray(head.tracks)) {
    // (an answer of one or more whole chunks: each stored as fetched)
    const c0 = Math.floor((head.offset || 0) / CHUNK_SIZE);
    for (let k = 0; k * CHUNK_SIZE < head.tracks.length; k++) {
      store.prime(c0 + k, head.tracks.slice(k * CHUNK_SIZE, (k + 1) * CHUNK_SIZE));
    }
  }
  store.setOnChunkLoad(() => { if (currentTracks === store) _vsRender(true); });
  return store;
}

// Put the set ``ctx`` on screen as ``list`` (its windowed store, or an array).
// ``keepScroll``: an in-place re-read — the user's place carried over by track
// id (renderTracks), the header and its sort arrow as they are.
// ``keepBack``: put back from a view opened from it (a Back): the header's Back
// stays armed, as for a second search (no extra history entry).
function _installSearch(ctx, list, { keepScroll = false, keepBack = false } = {}) {
  if (!keepScroll) {
    // Keep the Back handler of a previous search in place while the header is
    // rebuilt, so a second, third… search does not push another history entry.
    const again = (keepBack && !browseHdr.hidden && !browseBack.hidden)
      || (!browseHdr.hidden && browseCrumb.textContent.startsWith('Search: '));
    hideBrowseHeader();
    if (again) browseHdr.hidden = false;
    _hideGroupFilter();
    _hideGridToggle();
    restoreFullHeader();
    // The search's own order: the default (no column) or the column it is sorted by.
    sortKey = ctx.sort || null;
    sortAsc = ctx.order !== 'desc';
    document.querySelectorAll('th[data-sort]').forEach((t) => t.classList.remove('sorted', 'sorted-asc', 'sorted-desc'));
    if (sortKey) _paintSortIndicator();
  } else {
    restoreFullHeader({ keepHeader: true });
  }
  setBrowseHeader(_searchHeadText(ctx.q, ctx.total), () => leaveSearch(), ctx.total > 0);
  _paintSearchCounts(ctx);
  renderTracks(list, { keepScroll });
  _paintSearchFix(ctx);
  _putSearchCtx(ctx);
  _paintBestMatchBtn(ctx);
  _viewQueueSource = ctx.total > 0 ? _searchSource(ctx) : null;
  _paintShuffleAllTitle();
  _setViewReload(`search\0${ctx.q}`, () => _refreshSearchInPlace(), { keepsPlace: true });
  _updateAzRail();
}

// ── Leaving a search ──────────────────────────────────────────────────────────
// The search's Back, and the search box emptied or cleared (search.js), go back
// to the view the search was started from — its list read again and scrolled
// to where it was — never to All Tracks unless that is where it started.  With
// no search results on screen (and none loading) an emptied box changes
// nothing.  ``_viewReturnPoint`` names the view on screen: one that records its
// reload (the group lists, drills, Folders), a folder, All Tracks, a sidebar
// entry (a smart view, Galaxy, Duplicates), else the list as it is.
let _preSearch = null;        // a _viewReturnPoint(): where the search started
let _searchSeq = 0;           // bumped by every search and by leaving one
let _searchPending = null;    // { mine, prev, gen }: a search's first page is loading (still the view entry: gen)
const _searchLoading = () => !!(_searchPending && _searchPending.gen === _browseNavGen);
// The place in it: the list's scroll offset (``top``), the album grid's
// (``gridTop``, a grid on screen), the group filter's text (``filterQ``) and —
// a track list — the selected rows and the keyboard row (``place``, by track
// id).  ``key``: the reload key of the view, when it has one (its Back only
// scrolls it back while it is still that view).  Grid vs list needs no record:
// the choice is kept (``sb_grid_view``).
// [return-point:begin] — tests/js/return_point.test.mjs runs this region with stubs
function _viewReturnPoint() {
  const wrap = document.getElementById('track-list-wrap');
  const rp = {
    top: wrap ? wrap.scrollTop : 0,
    gridTop: _albumGridEl && !_albumGridEl.hidden ? _albumGridEl.scrollTop : 0,
    filterQ: (groupFilterBar && !groupFilterBar.hidden && groupFilterInput) ? groupFilterInput.value : '',
    place: _trackVL.active && currentTracks && currentTracks.length
      ? { ..._currentListPlace(), n: currentTracks.length } : null,
    key: null,
    open: null,
  };
  if (_viewReload && !String(_viewReload.key).startsWith('search\0')) {
    rp.key = _viewReload.key;
    rp.open = _viewReload.fn;
    return rp;
  }
  // A search's results open again as they are (the rows already read, the
  // search box showing its text), and their own Back still leads to where the
  // search was started from.
  if (_searchCtx && currentTracks && (currentTracks._search === _searchCtx || Array.isArray(currentTracks))) {
    const ctx = _searchCtx, list = currentTracks, pre = _preSearch;
    rp.open = () => _reshowSearch(ctx, list, pre);
    return rp;
  }
  if (_currentBrowsePath != null) {
    const p = _currentBrowsePath, rec = _currentBrowseRecursive, o = _currentFolderOpts;
    rp.open = () => showFolder(p, rec, o || {});
    return rp;
  }
  if (_viewIsAllTracks) { rp.open = () => showAll(); return rp; }
  // A sidebar entry's own view (a root view: no Back) opens again from its entry;
  // anything else (a "Go to …" pivot, a snapshot put back) as the list it is.
  const li = document.querySelector('#nav-library li.active, #nav-smart li.active');
  if (li && (browseHdr.hidden || browseBack.hidden)) { rp.open = () => _clickAndDraw(li); return rp; }
  if (Array.isArray(currentTracks)) { rp.open = _snapshotCurrentView(); return rp; }
  if (li) { rp.open = () => _clickAndDraw(li); return rp; }
  return null;
}

// A sidebar entry's click opens its view without handing back a promise: this
// one settles once the view has drawn its list (a newer view than the click's own,
// the loading rows gone) — or after ~10 s (a view that failed).
function _clickAndDraw(li) {
  li.click();
  const g = _browseNavGen;
  return new Promise((resolve) => {
    let frames = 0;
    const look = () => {
      if ((_browseNavGen !== g && !_viewLoading()) || ++frames > 600) { resolve(); return; }
      requestAnimationFrame(look);
    };
    requestAnimationFrame(look);
  });
}

// The return point being put back (_putBack): its view's group list keeps the
// filter text and leaves the focus where it is (renderGroupList).
let _restoring = null;          // { rp, gen }

// Open the view of return point ``rp`` again and put its place back once it is
// drawn — only while it is still the view on screen (``still``: an extra
// condition, e.g. no search opened meanwhile).
async function _putBack(rp, still = () => true) {
  const mine = { rp, gen: 0 };
  try {
    const opened = rp.open();               // (a view entry: its nav token is taken now)
    mine.gen = _browseNavGen;
    _restoring = mine;
    await opened;
  } catch (_) {
    return;                                 // (the view says what went wrong itself)
  } finally {
    if (_restoring === mine) _restoring = null;
  }
  const g = _browseNavGen;
  // The user scrolling, clicking or pressing a key meanwhile has the last word.
  let user = false;
  const byUser = () => { user = true; };
  const INPUT = ['wheel', 'pointerdown', 'keydown', 'touchstart'];
  INPUT.forEach((t) => document.addEventListener(t, byUser, { capture: true, passive: true }));
  let running = 0;
  const done = () => {
    if (--running <= 0) INPUT.forEach((t) => document.removeEventListener(t, byUser, { capture: true }));
  };
  const here = () => !user && _browseNavGen === g && still()
    && (!rp.key || (_viewReload && _viewReload.key === rp.key));
  if (!here()) { running = 1; done(); return; }
  if (rp.place && _trackVL.active && currentTracks && currentTracks.length) _putBackRows(rp.place);
  const scrollBack = (el, y) => {
    if (!el || !(y > 0)) return;
    running++;
    let waits = 0, tries = 0;
    const put = () => {
      if (!here()) { done(); return; }
      if (_viewLoading() && waits++ < 300) { requestAnimationFrame(put); return; }
      el.scrollTop = y;
      // (a virtual list reaches its full height as its rows are measured: a
      // frame or a few late)
      if (el.scrollTop < y - 1 && tries++ < 60) { requestAnimationFrame(put); return; }
      done();
    };
    requestAnimationFrame(put);
  };
  running++;
  scrollBack(document.getElementById('track-list-wrap'), rp.top);
  if (_albumGridEl && !_albumGridEl.hidden) scrollBack(_albumGridEl, rp.gridTop);
  done();
}

// The selected rows and the keyboard row of a list opened again: by track id —
// a row not in hand (a long list's chunk not read yet) at its old index when
// the list has the same length.
function _putBackRows(place) {
  const list = currentTracks;
  const index = _idIndex(list);
  const sameLen = place.n === undefined || place.n === list.length;
  const at = ([i, id]) => {
    const j = index.get(id);
    if (j !== undefined) return j;
    return sameLen && i < list.length && _peekTrack(list, i) === undefined ? i : -1;
  };
  _selected.clear();
  for (const p of place.sel) { const j = at(p); if (j >= 0) _selected.add(j); }
  _focusedIdx = place.focus && place.focus[1] != null ? at(place.focus) : -1;
  _lastClickIdx = place.last ? at(place.last) : -1;
  _refreshSelectionClasses();
  _updateSelectionBar();
  _paintKbFocus();
}
// [return-point:end]

// A Back handler from a _viewReturnPoint(): that view again, in its place.
// null → the default Back.
function _backToReturnPoint(rp) {
  if (!rp) return null;
  return () => _putBack(rp);
}
// A Back to the view on screen now, in its place (null: none known).
function _backHere() { return _backToReturnPoint(_viewReturnPoint()); }

// The results of a search put back as they were (a Back from a view opened
// from them): its rows, order and Back — and the search box shows its text.
function _reshowSearch(ctx, list, pre) {
  _preSearch = pre;
  document.dispatchEvent(new CustomEvent('sb:search-shown', { detail: { q: ctx.q } }));
  _installSearch(ctx, list, { keepBack: true });
  if (ctx.client) {
    // (sorted in the browser: that column's arrow)
    sortKey = ctx.client.key;
    sortAsc = ctx.client.asc;
    document.querySelectorAll('th[data-sort]').forEach((t) => t.classList.remove('sorted', 'sorted-asc', 'sorted-desc'));
    _paintSortIndicator();
  }
  _paintSearchNames(ctx.q, ctx);
}

// The search's flags put back on the view it started from, still on screen (its
// first page failed, or the search was left while it loaded); a Folders level's
// Play all is that view's again.
function _restorePreSearchFlags(prev) {
  _viewIsAllTracks = prev.all;
  _currentBrowsePath = prev.path;
  _viewReload = prev.reload;
  if (_folderPlay && _folderPlay.gen === prev.gen) _folderPlay.gen = _browseNavGen;
}
async function leaveSearch() {
  const loading = _searchLoading();
  if (!_searchCtx && !loading) return false;       // no search on screen: stay put
  _searchSeq++;                                    // a first page still loading lands nowhere
  const pending = _searchPending;
  _searchPending = null;
  const back = _preSearch;
  _preSearch = null;
  if (!_searchCtx && loading) {
    // The view the search started from is still on screen: its flags come back
    // (and its address).
    _restorePreSearchFlags(pending.prev);
    _routeRestore(pending.prev.route);
    return true;
  }
  if (!back) return true;                          // (nothing known to go back to: stay put)
  _routeRestore(back.sbRoute);
  // Back where it was: its scroll, filter text, grid and selection — once the
  // view is drawn, and only while it is still the one on screen (a newer view,
  // a search, wins).
  try { await _putBack(back, () => !_searchCtx); } catch (_) { return true; }
  return true;
}

// Open the full results of a search (search.js, on Enter).  A view entry: the
// nav token is taken and the All-Tracks / folder flags are cleared before the
// first await; a newer view (another search, a nav click) wins over a late
// answer.  Resolves 'ok' / 'superseded'; rejects when the first page failed and
// this search is still the one asked for (the list on screen stays).
async function showSearch(q, { exact = false } = {}) {
  // (what the list on screen is — put back if this search's first page fails)
  const prev = { all: _viewIsAllTracks, path: _currentBrowsePath, reload: _viewReload, ctx: _searchCtx };
  // The view the search starts from — not another search — is where its Back
  // and an emptied search box return to (leaveSearch).
  // (and its entry: a search that doesn't land gives the entry back to it)
  prev.route = _routeNow();
  if (!_searchCtx && !_searchLoading()) {
    _preSearch = _viewReturnPoint();
    if (_preSearch) _preSearch.sbRoute = prev.route;
  }
  const mine = ++_searchSeq;
  prev.gen = _browseNavGen;
  const gen = ++_browseNavGen;
  _noteRoute('search', { q });
  _searchPending = { mine, prev, gen };
  _viewIsAllTracks = false;
  _currentBrowsePath = null;
  _viewReload = null;
  let head;
  try {
    head = await _searchPage(q, null, 0, CHUNK_SIZE, null, null, exact);
  } catch (err) {
    if (_searchPending && _searchPending.mine === mine) _searchPending = null;
    if (gen !== _browseNavGen || mine !== _searchSeq) return 'superseded';
    // The list on screen stays the view: its flags, its reload and — a search —
    // its token come back, so it still refreshes and re-reads itself.
    _restorePreSearchFlags(prev);
    _routeRestore(prev.route);
    if (prev.ctx && prev.ctx === _searchCtx) prev.ctx.gen = _browseNavGen;
    throw err;
  }
  if (_searchPending && _searchPending.mine === mine) _searchPending = null;
  if (gen !== _browseNavGen || mine !== _searchSeq) return 'superseded';
  const ctx = { q, rs: head.rs, total: head.total || 0, sort: null, order: null, client: null,
                ranked: head.ranked !== false, artistFirst: head.artist_first === true,
                exact: !!exact, corrected: head.corrected || null, fixedQ: head.corrected_q || null,
                // (the Top result — only on a confident match: core/search_rank, P6 — and
                // its row of the first page, for the cover and ▶)
                top: _validTop(head.top), topRow: null };
  if (ctx.top && ctx.top.kind === 'track' && Array.isArray(head.tracks)) {
    ctx.topRow = head.tracks.find((t) => t && t.id === ctx.top.id) || null;
  }
  _installSearch(ctx, ctx.total ? _newSearchStore(ctx, head) : []);
  _paintSearchNames(q, ctx);
  return 'ok';
}

// Re-read the search on screen in place (its set was replaced, an admin action
// changed tags, which tracks can play changed): the new set's rows near the
// viewport are loaded BEFORE they replace the old ones (no loading shimmer), the
// user's place moves with the rows by track id, and a failed read keeps what is
// on screen.  ``seed``: a renewed answer already in hand (its chunk is reused).
async function _searchReread(seed = null) {
  const ctx = _searchCtx;
  // (the list on screen, still under the token it was rendered with: a view
  // entry since — another search loading its first page — wins)
  if (!ctx || ctx.gen !== _browseNavGen) return 'gone';
  const gen = ctx.gen;                        // a background re-read: captured, not bumped
  const old = currentTracks;
  const gone = () => gen !== _browseNavGen || _searchCtx !== ctx;
  if (ctx.client) {
    // A list sorted in the browser: the whole (small) set read again, sorted
    // again; one that grew past what the browser sorts gets the default order.
    const head = await _searchPage(ctx.q, ctx.rs, 0, CHUNK_SIZE, null, null, ctx.exact).catch(() => null);
    if (gone()) return 'gone';
    if (!head || !Array.isArray(head.tracks)) return 'failed';
    const nctx = { ...ctx, rs: head.rs, total: head.total || 0, sort: null, order: null,
                   ranked: head.ranked !== false, artistFirst: head.artist_first === true,
                   corrected: head.corrected || null, fixedQ: head.corrected_q || null };
    if (nctx.total <= CHUNK_SIZE && head.tracks.length === nctx.total) {
      const { key, asc } = ctx.client;
      _installSearch(nctx, _sortRows(head.tracks, key, asc), { keepScroll: true });
      return 'ok';
    }
    nctx.client = null;
    _installSearch(nctx, _newSearchStore(nctx, head));
    return 'ok';
  }
  // The rows on screen and the ones the list reads ahead of them come in ONE
  // answer — whichever set answers it is the newest, and rows of one answer
  // never mix two sets — so once it is installed the list asks for nothing
  // more until it is scrolled (a renewal per scroll, not per read-ahead).  A
  // renewed answer already in hand serves when it holds those chunks.
  const cover = (a, b, total) => {
    const lo = Math.max(0, a - SEARCH_READ_AHEAD);
    const hi = Math.max(lo + 1, Math.min(total, b + SEARCH_READ_AHEAD));
    const c0 = Math.floor(lo / CHUNK_SIZE);
    const c1 = Math.min(c0 + 1, Math.floor((hi - 1) / CHUNK_SIZE));
    return [c0, c1];
  };
  const [c0, c1] = cover(_vsStart, _vsEnd, ctx.total);
  const span = (c1 - c0 + 1) * CHUNK_SIZE;
  let head = seed && seed.offset === c0 * CHUNK_SIZE && Array.isArray(seed.tracks)
    && seed.tracks.length >= Math.min(span, Math.max(0, seed.total - seed.offset)) ? seed : null;
  if (!head) {
    head = await _searchPage(ctx.q, ctx.rs, c0 * CHUNK_SIZE, span, ctx.sort, ctx.order, ctx.exact).catch(() => null);
  }
  if (gone()) return 'gone';
  if (!head || typeof head.total !== 'number' || !Array.isArray(head.tracks)) return 'failed';
  const nctx = { ...ctx, rs: head.rs, total: head.total };
  // (the library changed: the search may find exact matches now, or near ones)
  if ('corrected' in head) { nctx.corrected = head.corrected || null; nctx.fixedQ = head.corrected_q || null; }
  if (typeof head.ranked === 'boolean') nctx.ranked = head.ranked;
  // (whether the default order lists album-artist matches first: read from an
  // answer in that order)
  if (!nctx.sort && typeof head.artist_first === 'boolean') nctx.artistFirst = head.artist_first;
  if (!nctx.total) {
    _installSearch(nctx, [], { keepScroll: true });
    return 'ok';
  }
  const store = _newSearchStore(nctx, (head.sort || null) === (nctx.sort || null) ? head : null);
  // The user's place moves with the rows: the window it moves to (and its
  // read-ahead) is read too — in one answer, kept only when it comes from the
  // same set (else those rows are read, renewing the list once more, when the
  // list asks for them).  Selected rows elsewhere stay selected when loaded.
  const plan = old && old.length ? _planListPlace(_currentListPlace(), _idIndex(store), nctx.total) : null;
  if (plan && plan.shift) {
    const [d0, d1] = cover(_vsStart + plan.shift, _vsEnd + plan.shift, nctx.total);
    if (!store._chunks.has(d0) || !store._chunks.has(d1)) {
      const j = await _searchPage(ctx.q, nctx.rs, d0 * CHUNK_SIZE, (d1 - d0 + 1) * CHUNK_SIZE,
                                  nctx.sort, nctx.order, ctx.exact).catch(() => null);
      if (gone()) return 'gone';
      if (j && j.rs === nctx.rs && Array.isArray(j.tracks)) {
        for (let k = 0; k * CHUNK_SIZE < j.tracks.length; k++) {
          store.prime(d0 + k, j.tracks.slice(k * CHUNK_SIZE, (k + 1) * CHUNK_SIZE));
        }
      }
    }
  }
  _installSearch(nctx, store, { keepScroll: true });
  if (old && old !== store && old._isWindowedStore) old.invalidate();     // (its retry timers)
  return 'ok';
}

// Re-sort the search on screen by a column the server can't sort (track
// number, location) — in the browser, which needs the whole set in hand: a
// list of at most one chunk.  The source then has no server order (shuffle
// still covers the set).
function _sortSearchInBrowser(key, asc) {
  const ctx = _searchCtx;
  const list = currentTracks;
  const rows = Array.isArray(list) ? list : list.loadedSliceFrom(0, list.length);
  const nctx = { ...ctx, client: { key, asc } };
  _scenePanelKeepNext = !!(scenePanel && !scenePanel.hidden);   // (the composers it names)
  renderTracks(_sortRows(rows, key, asc));
  _paintSearchFix(nctx);
  _putSearchCtx(nctx);
  _paintBestMatchBtn(nctx);
  _viewQueueSource = _searchSource(nctx);
  _paintShuffleAllTitle();
  _setViewReload(`search\0${nctx.q}`, () => _refreshSearchInPlace(), { keepsPlace: true });
  _updateAzRail();
}

// Every row of the search on screen is in hand (a browser sort can order it).
function _searchAllInHand() {
  const list = currentTracks;
  if (Array.isArray(list)) return true;
  if (!list || !list._isWindowedStore || list.length > CHUNK_SIZE) return false;
  return list.loadedSliceFrom(0, list.length).length === list.length;
}

// A column header clicked while a search is on screen.
function _onSearchSortClick(th, key) {
  const server = WINDOWED_SORT_KEYS.has(key);
  if (!server && !_searchAllInHand()) {
    window.Toast?.info?.(`Sort by ${(_SEARCH_COL_LABEL[key] || key).toLowerCase()} isn’t available for a search with more than ${CHUNK_SIZE.toLocaleString()} matches.`);
    return;
  }
  if (_viewLoading() || !_searchCtx.total) return;
  if (sortKey === key) sortAsc = !sortAsc; else { sortKey = key; sortAsc = true; }
  document.querySelectorAll('th[data-sort]').forEach((t) => t.classList.remove('sorted', 'sorted-asc', 'sorted-desc'));
  th.classList.add('sorted', sortAsc ? 'sorted-asc' : 'sorted-desc');
  _updateAriaSort(th, sortAsc);
  _saveSortState();
  if (server) _resortSearch(key, sortAsc);
  else _sortSearchInBrowser(key, sortAsc);
}

// "Best match" in the search view's header: lit while the list is in the
// search's default order (Best match — or newest first for a search without
// free text, album-artist matches first for an ``artist:`` one, and then it
// says so); a click on it while a column orders the list
// puts the default order back (the column's arrow goes).  (``_bestMatchBtn``:
// declared with the sort state.)
function _paintBestMatchBtn(ctx) {
  if (!_bestMatchBtn) {
    _bestMatchBtn = document.createElement('button');
    _bestMatchBtn.type = 'button';
    _bestMatchBtn.id = 'btn-best-match';
    _bestMatchBtn.className = 'btn-best-match';
    _bestMatchBtn.addEventListener('click', _onBestMatchClick);
  }
  const b = _bestMatchBtn;
  if (b.parentNode !== browseHdr) browseHdr.insertBefore(b, browseBack);
  const on = !!ctx && !ctx.sort && !ctx.client;
  const label = ctx && ctx.artistFirst ? 'Album artist first'
    : ctx && ctx.ranked === false ? 'Newest first' : 'Best match';
  b.textContent = label;
  b.hidden = !ctx || !ctx.total;
  b.classList.toggle('active', on);
  b.setAttribute('aria-pressed', on ? 'true' : 'false');
  b.title = on ? `Sorted by ${label.toLowerCase()}` : `Sort by ${label.toLowerCase()} (the search’s own order)`;
}
function _hideBestMatchBtn() {
  if (_bestMatchBtn) _bestMatchBtn.remove();
}

// A search that found nothing exactly: the line under the header saying which
// near matches it shows, with "Only exact matches" (search_help.js); one that
// found nothing at all: what to try, with the field chips, in the empty state.
let _searchFixEl = null;
function _paintSearchFix(ctx) {
  _hideSearchFix();
  const shown = ctx && ctx.total ? correctedText({ corrected: ctx.corrected, corrected_q: ctx.fixedQ }) : null;
  if (shown) {
    _searchFixEl = buildCorrectedNote(document, shown, () => {
      showSearch(ctx.q, { exact: true }).catch(() => window.Toast?.error?.('Search failed — check the server log.'));
    }, 'search-fix');
    _searchFixEl.id = 'search-fix';
    browseHdr.after(_searchFixEl);
  }
  if (ctx && !ctx.total) {
    emptyEl.innerHTML = '';
    const icon = document.createElement('span');
    icon.className = 'empty-icon'; icon.setAttribute('aria-hidden', 'true'); icon.textContent = '♫';
    const help = buildNoMatchHelp(document, ctx.q, (op) => {
      document.dispatchEvent(new CustomEvent('sb:search-insert-op', { detail: { op } }));
    }, 'search-nomatch', 'sp-hint-op');
    help.dataset.viewEmpty = '';                 // (the next view puts the default back)
    emptyEl.append(icon, help);
  }
}
function _hideSearchFix() {
  if (_searchFixEl) { _searchFixEl.remove(); _searchFixEl = null; }
}
async function _onBestMatchClick() {
  const ctx = _searchCtx;
  if (!ctx || !ctx.total || _viewLoading()) return;
  if (!ctx.sort && !ctx.client) return;                     // (already)
  // A list sorted in the browser holds the whole (small) set: its Best match
  // rows are read first and replace it in one go (no loading rows meanwhile).
  let head = null;
  if (ctx.client) {
    head = await _searchPage(ctx.q, ctx.rs, 0, CHUNK_SIZE, null, null, ctx.exact).catch(() => null);
    if (_searchCtx !== ctx || ctx.gen !== _browseNavGen) return;      // (another view, a re-read, a sort)
  }
  sortKey = null;
  document.querySelectorAll('th[data-sort]').forEach((t) => t.classList.remove('sorted', 'sorted-asc', 'sorted-desc'));
  _updateAriaSort(null, true);
  _resortSearch(null, true, head);
}

// A column click in the search view: the WHOLE set re-ordered by the server
// (scroll to the top, selection cleared — as All Tracks' windowed sort).  ``key``
// null: back to the default order (Best match); ``head``: its first rows, read
// already (a list sorted in the browser goes back without loading rows).
function _resortSearch(key, asc, head = null) {
  const ctx = _searchCtx;
  if (!ctx || !ctx.total) return;
  const nctx = { ...ctx, sort: key || null, order: key ? (asc ? 'asc' : 'desc') : null, client: null };
  if (head && Array.isArray(head.tracks) && typeof head.total === 'number' && head.total > 0) {
    nctx.rs = head.rs;
    nctx.total = head.total;
    if (typeof head.ranked === 'boolean') nctx.ranked = head.ranked;
    if (!key && typeof head.artist_first === 'boolean') nctx.artistFirst = head.artist_first;
    if (nctx.total !== ctx.total) {                // (answered from a renewed set)
      browseCrumb.textContent = browseCrumb.title = _searchHeadText(nctx.q, nctx.total);
    }
  } else {
    head = null;
  }
  _selected.clear(); _lastClickIdx = -1; _focusedIdx = -1;
  const wrap = document.getElementById('track-list-wrap');
  if (wrap) wrap.scrollTop = 0;
  const old = currentTracks;
  renderTracks(_newSearchStore(nctx, head));
  _paintSearchFix(nctx);
  _putSearchCtx(nctx);
  _paintBestMatchBtn(nctx);
  _viewQueueSource = _searchSource(nctx);
  _paintShuffleAllTitle();
  _setViewReload(`search\0${nctx.q}`, () => _refreshSearchInPlace(), { keepsPlace: true });
  _updateAzRail();
  if (old && old._isWindowedStore) old.invalidate();
}

// ── The user's place across an in-place refresh ───────────────────────────────
// A background re-read (a scan, a reconnect after a missed change) lands new
// rows under the same list: the selection, the keyboard row and the rows on
// screen are carried over BY TRACK ID, not by row index — in the default
// newest-first order every added track moves every row down by one.
// [list-place:begin] — tests/js/list_place.test.mjs runs this region as is
const _PLACE_ROWS = 40;          // rows from the top of the viewport used as the anchor

// The track at ``i`` if the list has it in memory (a windowed store: no fetch).
function _peekTrack(list, i) {
  if (!list || !(i >= 0) || i >= list.length) return undefined;
  return list._isWindowedStore ? list.peek(i) : list[i];
}

// id → index for every row ``list`` has in memory.
function _idIndex(list) {
  const m = new Map();
  if (!list) return m;
  if (list._isWindowedStore) {
    for (const [c, arr] of list._chunks) {
      const base = c * CHUNK_SIZE;
      for (let j = 0; j < arr.length; j++) { const t = arr[j]; if (t && t.id != null) m.set(t.id, base + j); }
    }
  } else {
    for (let i = 0; i < list.length; i++) { const t = list[i]; if (t && t.id != null) m.set(t.id, i); }
  }
  return m;
}

// What the user has in ``list``: selected rows, the keyboard row, the
// shift-click anchor and the rows at the top of the viewport — as [index, id].
function _captureListPlace(list, { selected, focusIdx, lastIdx, first }) {
  const at = (i) => { const t = _peekTrack(list, i); return t && t.id != null ? [i, t.id] : null; };
  const sel = [];
  for (const i of selected) { const p = at(i); if (p) sel.push(p); }
  const vis = [];
  if (first) {
    for (let i = first.idx; i < Math.min(list ? list.length : 0, first.idx + _PLACE_ROWS); i++) {
      const p = at(i); if (p) vis.push(p);
    }
  }
  return { sel, focus: focusIdx >= 0 ? (at(focusIdx) || [focusIdx, null]) : null,
           last: lastIdx >= 0 ? at(lastIdx) : null, first: first || null, vis };
}

// Where that place is in the new rows (``index``: id → new index, see
// _idIndex; ``n``: the new row count).  ``shift``: how many rows the first
// visible track moved — the topmost of the anchor rows still in the list whose
// move is in line with the others' (within half the anchor rows of their
// median), so a re-tagged track that jumped far away doesn't drag the view;
// null when none of them is known.
function _planListPlace(place, index, n) {
  const moved = [];
  for (const [i, id] of place.vis) { const j = index.get(id); if (j !== undefined) moved.push(j - i); }
  let shift = null;
  if (moved.length) {
    const sorted = [...moved].sort((a, b) => a - b);
    const median = sorted[Math.floor((sorted.length - 1) / 2)];
    shift = moved.find((d) => Math.abs(d - median) <= _PLACE_ROWS / 2);
  }
  const selected = [];
  for (const [, id] of place.sel) { const j = index.get(id); if (j !== undefined && j < n) selected.push(j); }
  let focus = -1;
  if (place.focus) {
    const j = place.focus[1] != null ? index.get(place.focus[1]) : undefined;
    // (a keyboard row whose track went away stays at its place on screen)
    focus = j !== undefined ? j : Math.max(-1, Math.min(n - 1, place.focus[0] + (shift || 0)));
  }
  let last = -1;
  if (place.last) { const j = index.get(place.last[1]); if (j !== undefined) last = j; }
  const top = place.first && shift !== null
    ? { idx: Math.max(0, Math.min(n - 1, place.first.idx + shift)), px: place.first.px } : null;
  return { selected, focus, last, shift, top };
}
// [list-place:end]

// The place of the list on screen now (read before its rows are replaced).
function _currentListPlace() {
  return _captureListPlace(currentTracks, {
    selected: _selected, focusIdx: _focusedIdx, lastIdx: _lastClickIdx,
    first: _trackVL.active ? _trackVL.firstVisible() : null,
  });
}

// ``keepScroll`` (an in-place refresh — showAll({quiet}), a folder's quiet
// refresh): render the new data in the row pool on screen — every row is
// painted again, also one that shows the same track (its fields or offline
// mark may have changed) — and keep the user's place: the same rows at the top
// of the viewport, the selection, the keyboard row (see _planListPlace).
async function renderTracks(tracks, { keepScroll = false } = {}) {
  _compoGrouped = _compoGroupNext;     // (a party's list: rows grouped by compo)
  _compoGroupNext = false;
  _platformGrouped = _platformGroupNext;   // (a composer's list: rows grouped by platform)
  _platformGroupNext = false;
  // The panel over the list stays for the view that asked for it (and an
  // in-place refresh of it); any other list goes without.
  if (!(_scenePanelKeepNext || (keepScroll && scenePanel && !scenePanel.hidden))) _hideScenePanel();
  _scenePanelKeepNext = false;
  keepScroll = keepScroll && _trackVL.active && tracks.length > 0;
  const place = keepScroll ? _currentListPlace() : null;
  _leaveGalaxy();          // switching to a table view exits the galaxy
  _leaveHome();            // …and Home
  currentTracks = tracks;
  _browseNavGen++;         // a track view is now rendering → cancel any still-loading group list
  // Default: a bare renderTracks (search result, group drill, format filter, a
  // folder view) is NOT the canonical All-Tracks list — showAll() re-asserts the
  // flag after it renders.  Keeps isInAllTracksView() honest for the post-scan
  // refresh gate.
  _viewIsAllTracks = false;
  _viewQueueSource = null;   // views re-assert their queue source after rendering
  _viewReload = null;        // …and their reload (see reloadCurrentView)
  _searchCtx = null;         // …and the search result set (the search view, after rendering)
  _hideSearchFix();          // …and its near-match line (_paintSearchFix)
  _selected.clear();
  _lastClickIdx = -1;
  _focusedIdx   = -1;

  // The empty-state markup: ``_setViewEmpty`` (the smart views, and
  // ``showDuplicates``'s "No duplicate tracks found.") and ``_showViewError``
  // (a view that failed to load) replace the heading and body for their
  // specific cases.  A list with tracks gets the default snapshot captured at
  // module load back; an empty one first drops the last view's own message
  // (``_clearViewMessage``), then always gets its heading and its CTA shown or
  // hidden below.
  if (tracks.length > 0) {
    if (emptyEl.innerHTML !== _EMPTY_DEFAULT_HTML) emptyEl.innerHTML = _EMPTY_DEFAULT_HTML;
  } else {
    _clearViewMessage();
    // Empty result.  Show the "add a folder" CTA + matching heading ONLY when
    // the whole library is empty (showAll set _showAddFolderCta); a merely
    // filtered/searched-empty view gets neutral copy and no misdirected CTA.
    _paintEmptyCopy(emptyCopy({ libraryEmpty: _showAddFolderCta, admin: _emptyAdmin(),
                                offline: _offlineMode() }));
  }
  _showAddFolderCta = false;   // consume once — defaults off for the next render

  emptyEl.hidden  = tracks.length > 0;
  loadingEl.hidden = true;

  // Hide album grid, show table
  _hideAlbumGrid();
  document.getElementById('track-table').style.display = '';

  if (keepScroll) {
    _forgetPaintedRows(_trackVL);
    if (place) {
      const plan = _planListPlace(place, _idIndex(tracks), tracks.length);
      plan.selected.forEach((j) => _selected.add(j));
      _focusedIdx = plan.focus;
      _lastClickIdx = plan.last;
      if (plan.top && plan.shift) {
        // (the spacers take the new row count first: at the very bottom the
        // list must be able to scroll that far)
        _trackVL.setCount(tracks.length);
        _trackVL.render(false);
        _trackVL.scrollToRow(plan.top.idx, plan.top.px);
      }
    }
  } else {
    // Tear down the pool — switching datasets (and group/track views toggle
    // tbody anyway) so the old DOM nodes don't belong here.
    _resetLists();
    tbody.innerHTML = '';

    // Scroll to top BEFORE the first render (rendering at the previous view's
    // scroll position would fill — and request covers for — rows nobody sees);
    // reset the scroll-throttle cache so the first post-render scroll event isn't
    // dropped by the same-position guard.
    const wrap = document.getElementById('track-list-wrap');
    if (wrap) wrap.scrollTop = 0;
    _scrollLastY = -1;
  }

  if (tracks.length > 0) {
    _measureThead();
    _vsRender(true);               // (ratings of the first rows: _trackVL's onRender)
  }

  _updateSelectionBar();
  _emptyCols = _emptyColumns(tracks);
  _compoHas = Array.isArray(tracks) && !tracks._isWindowedStore && tracks.some((t) => t && t.scene_party);
  _applyColVisibility();
  _updateAzRail();
}

// [empty-copy:begin] — tests/js/empty_library_copy.test.mjs runs this region as is
// The words of an empty list (#track-empty).  ``libraryEmpty``: the library —
// what the account sees — has no track; ``admin``: the account can add a
// music folder (the "Open Music folders settings" key); ``offline``: the
// server's offline mode (no internet radio: no Scene radio key); ``list``: an
// empty group list's name ("albums"), null for a track list; ``filtered``: a
// group list whose filter text matches nothing.  → {heading, line, cta,
// radio} (``line`` '' : no line).
const EMPTY_RADIO_TEXT = 'No music yet? Scene radio plays now \u25b6';
function emptyCopy({ libraryEmpty = false, admin = false, offline = false, list = null, filtered = false } = {}) {
  if (libraryEmpty) {
    return admin
      ? { heading: 'Your library is empty', line: 'Add a music folder to get started.', cta: true, radio: !offline }
      : { heading: 'No music for your account yet',
          line: 'An admin adds the music folders and chooses which ones your account sees.',
          cta: false, radio: !offline };
  }
  if (list && filtered) return { heading: 'No matches', line: 'Try another filter.', cta: false, radio: false };
  if (list) return { heading: list === 'entries' ? 'Nothing here yet' : `No ${list} yet`, line: '', cta: false, radio: false };
  return { heading: 'No tracks found', line: 'Try adjusting your filter or search.', cta: false, radio: false };
}
// [empty-copy:end]

// Only an admin can add a folder; any other account sees what an admin gave
// it (Settings › Users › Library).  (No account yet — the gate still open:
// treated as the admin.)
function _emptyAdmin() { return (window.__sbAuth?.user?.role || 'admin') === 'admin'; }
function _offlineMode() { return window.__sbConfig?.offline === true; }

// Put ``copy`` (emptyCopy) into the default empty markup: the heading, the
// one line, the add-folder key, and under it the "Scene radio plays now" key
// (made here — the default markup has none; ``sb:play-scene-radio`` on
// ``window`` starts it: radio.js).
function _paintEmptyCopy(copy) {
  const heading = emptyEl.querySelector('h4');
  const text = emptyEl.querySelector(':scope > p');
  const addFolder = emptyEl.querySelector('#empty-add-folder');
  if (heading) heading.textContent = copy.heading;
  if (text) { text.textContent = copy.line; text.hidden = !copy.line; }
  if (addFolder) {
    addFolder.hidden = !copy.cta;
    // (the heading says it already)
    const sub = addFolder.querySelector('.empty-sub');
    if (sub) sub.hidden = true;
  }
  let radio = emptyEl.querySelector('#empty-scene-radio');
  if (copy.radio && !radio) {
    radio = document.createElement('button');
    radio.type = 'button';
    radio.id = 'empty-scene-radio';
    radio.className = 'empty-radio-key';
    radio.textContent = EMPTY_RADIO_TEXT;
    radio.title = 'Play the scene radio stations while the library is empty';
    radio.addEventListener('click', () => {
      try { window.dispatchEvent(new CustomEvent('sb:play-scene-radio', { detail: { from: 'empty-library' } })); }
      catch (_) { /* old engine */ }
    });
    emptyEl.appendChild(radio);
  }
  if (radio) radio.hidden = !copy.radio;
  // (painted before ui-config answered: offline not known yet — the key
  // goes once it says the server is offline)
  if (copy.radio && radio && !(window.__sbConfig && 'offline' in window.__sbConfig) && window.__sbConfigP) {
    window.__sbConfigP.then(() => { if (_offlineMode()) radio.hidden = true; }, () => {});
  }
}

// An empty group list's words (its own — never those of the view before it:
// KNOWN-ISSUES "Empty library: an empty group list's text depends on the view
// before it"): the library-empty words while the library is empty, else "No
// albums yet" (…), or "No matches" when only the filter text emptied it.
// While the counts are not in yet the list's own words show, and the counts
// asked for paint them again when the library turns out empty.
const _GROUP_EMPTY_NAMES = {
  artist: 'artists', album_artist: 'album artists', album: 'albums', genre: 'genres',
  year: 'years', folder: 'folders',
};
function _groupEmptyName(nameKey) {
  if (_GROUP_EMPTY_NAMES[nameKey]) return _GROUP_EMPTY_NAMES[nameKey];
  const f = _FACETS[nameKey];
  return f && !f.always ? f.label.toLowerCase() : 'entries';     // (Discover & co: "Nothing here yet")
}
function _paintGroupEmpty() {
  const filtered = !!(_groupItems && _groupItems.length);
  const nameKey = _groupNameKey;
  _paintEmptyCopy(emptyCopy({ libraryEmpty: !filtered && _libEmpty === true, admin: _emptyAdmin(),
                              offline: _offlineMode(), list: _groupEmptyName(nameKey), filtered }));
  if (!filtered && _libEmpty === null) {
    const items = _groupItems;
    _refreshNavCounts({ reuse: true }).then(() => {
      if (_libEmpty === true && _groupItems === items && _groupNameKey === nameKey && !emptyEl.hidden) _paintGroupEmpty();
    });
  }
}

// A view's own message (_showViewError's "Couldn't load this view",
// _setViewEmpty's empty smart / duplicates view) never outlives that view:
// the next one (its loading skeleton, an empty track list, a group list)
// starts from the default markup.
function _clearViewMessage() {
  if (emptyEl.querySelector('[data-view-error], [data-view-empty]')) emptyEl.innerHTML = _EMPTY_DEFAULT_HTML;
}

// [view-error:begin] — tests/js/list_place.test.mjs runs this region as is
// Why a view's data didn't load: no answer at all (a network error), or the
// server's error answer (the ``HTTP <status>`` the fetch helpers throw).
function _viewErrorText(err) {
  const m = /\bHTTP (\d{3})\b/.exec(String((err && err.message) || ''));
  const status = m ? Number(m[1]) : 0;
  if (!status) return 'The server didn’t answer.';
  if (status === 503) return 'The server is busy or restarting (error 503). Try again in a moment.';
  if (status >= 500) return `The server ran into a problem (error ${status}).`;
  return `The server refused the request (error ${status}).`;
}
// [view-error:end]

// A view's data could not be loaded (_viewData): an empty list that says so,
// with a Retry that opens the view again.
function _showViewError(retry, err = null) {
  renderTracks([]);
  emptyEl.innerHTML = `
    <span class="empty-icon" aria-hidden="true">♫</span>
    <h4 data-view-error>Couldn’t load this view</h4>
    <p>${esc(_viewErrorText(err))}</p>
    <p style="margin-top:14px"><button type="button" class="btn-secondary" id="view-error-retry">Retry</button></p>`;
  emptyEl.hidden = false;
  const btn = emptyEl.querySelector('#view-error-retry');
  if (btn && typeof retry === 'function') btn.addEventListener('click', () => { emptyEl.hidden = true; _routeAs('keep', retry); });
  else if (btn) btn.remove();
}

// ── A–Z jump rail ─────────────────────────────────────────────────────────────
const _AZ = ['#','A','B','C','D','E','F','G','H','I','J','K','L','M','N','O','P','Q','R','S','T','U','V','W','X','Y','Z'];
let _azRail = null;
// [az-rail:begin] — tests/js/az_rail.test.mjs runs this region as is
// The column a track list is alphabetical by, or null: only a sort by a name
// column that the view really applied — its header arrow is painted
// (_paintSortIndicator / a header click) — orders it so.  ``sortKey`` alone
// is the remembered choice, which most views don't apply (restoreFullHeader);
// a list's own order — newest added, track number, play count, a search's
// Best match, a folder's file order — is not by title.
function _azSortKey() {
  if (!sortKey || !['title','artist','album','album_artist'].includes(sortKey)) return null;
  return document.querySelector(`th[data-sort="${sortKey}"].sorted`) ? sortKey : null;
}
// A group list is by name, except Years (by number) and the upcoming series (by date).
function _azGroupAlpha(nameKey) {
  return nameKey !== 'year' && nameKey !== 'upcoming';
}
// [az-rail:end]
function _azInitial(t) {
  const k = _azSortKey() || 'title';
  const s = String((t && (t[k] ?? t.title)) || '').trim().toUpperCase();
  const c = s[0] || '';
  return (c >= 'A' && c <= 'Z') ? c : '#';
}
function _ensureAzRail() {
  if (_azRail) return _azRail;
  const wrap = document.getElementById('track-list-wrap');
  if (!wrap || !wrap.parentElement) return null;
  const rail = document.createElement('div');
  rail.id = 'az-rail';
  rail.hidden = true;
  // '#' (titles that start with a digit or sign) at the foot, as on a phone's
  // index — at the head it sat beside the list's own "#" column.
  [..._AZ.slice(1), _AZ[0]].forEach(ch => {
    const b = document.createElement('button');
    b.type = 'button'; b.className = 'az-letter'; b.tabIndex = -1; b.textContent = ch;
    // (blurred: a clicked letter keeps no focus — and no look — into the next view)
    b.addEventListener('click', () => { b.blur(); _jumpToLetter(ch); });
    rail.appendChild(b);
  });
  wrap.parentElement.classList.add('has-az-rail');   // → position: relative (anchor)
  wrap.parentElement.appendChild(rail);
  _azRail = rail;
  return rail;
}
function _azGroupInitial(it, key) {
  const s = String((it && (it[key] ?? it.label ?? it.name)) || '').trim().toUpperCase();
  const c = s[0] || '';
  return (c >= 'A' && c <= 'Z') ? c : '#';
}
// [az-target:begin] — tests/js/az_rail_target.test.mjs runs this region as is
// The row a rail letter goes to, from the rows' keys ('A'–'Z', '#', '' for
// another script, '\u0000' for a label row): the letter's first row, else
// the next letter that has one, else the first row after the last letter
// row (the letters-first lists' other names); '#' its first row, else the
// first label row.  -1: none (the caller goes to the end).  A list sorted
// with its '#' names first (Folders, a name's albums) keeps them where they
// are: only letter rows are searched for the next letter.
function _letterTarget(keys, ch) {
  const at = keys.indexOf(ch);
  if (at >= 0) return at;
  if (ch === '#') return keys.indexOf('\u0000');
  const isLetter = (k) => k.length === 1 && k >= 'A' && k <= 'Z';
  const next = keys.findIndex((k) => isLetter(k) && k > ch);
  if (next >= 0) return next;
  let last = -1;
  keys.forEach((k, i) => { if (isLetter(k)) last = i; });
  return last >= 0 && last + 1 < keys.length ? last + 1 : -1;
}
// [az-target:end]
function _jumpToLetter(ch) {
  const wrap = document.getElementById('track-list-wrap');
  if (!wrap || _viewLoading()) return;
  const trackN = (currentTracks && (currentTracks._total || currentTracks.length)) || 0;
  if (trackN > 0) {
    // Track list.
    let idx = -1;
    if (Array.isArray(currentTracks)) {
      idx = currentTracks.findIndex(t => _azInitial(t) === ch);
      if (idx < 0 && ch !== '#') idx = currentTracks.findIndex(t => _azInitial(t) >= ch);  // nearest ≥
    } else if (currentTracks._isWindowedStore) {
      // No global titles are loaded client-side; jump proportionally across the
      // sorted total (gets you to roughly the letter — good enough at 262k).
      const total = currentTracks._total || currentTracks.length || 0;
      idx = Math.floor((Math.max(0, _AZ.indexOf(ch)) / _AZ.length) * total);
    }
    if (idx >= 0) _trackVL.scrollToIndex(idx);
    return;
  }
  // Group-row list (Artists / Albums / Genres / …): find the first row whose
  // shown name starts with the letter (or the nearest one after it) in the list
  // on screen — filtered or not — and scroll its row to the top.
  // The rows come letters first (the server's order: A–Z, then other
  // scripts, then the '#' names, then a "[No Artist]"-style row): a letter
  // with no row goes to the next letter that has one, else to the first row
  // after the letters; '#' goes to its first row.
  const g = _groupRows;
  if (!g || !g.items.length) return;
  const keys = g.items.map((it) => (it && it.label ? '\u0000' : listInitial(_groupRowName(it, g.nameKey))));
  const target = _letterTarget(keys, ch);
  _groupVL.scrollToIndex(target >= 0 ? target : g.items.length - 1);
}
function _updateAzRail() {
  const rail = _ensureAzRail();
  if (!rail) return;
  const wrap = document.getElementById('track-list-wrap');
  const trackN = (currentTracks && (currentTracks._total || currentTracks.length)) || 0;
  const gridShown  = !document.getElementById('album-grid')?.hidden;
  const tableShown = document.getElementById('track-table').style.display !== 'none';
  // Show for a long, alphabetically-sorted track list OR a long group-row list
  // (Artists / Albums / …) — not for the 2-D album grid.
  const wrapShown  = !!wrap && wrap.style.display !== 'none';   // (Galaxy hides the list)
  let show = false;
  if (!wrapShown) show = false;
  else if (trackN > 0) show = trackN > 40 && !!_azSortKey();
  else if (!gridShown && tableShown && _groupItems && _groupItems.length > 40) show = _azGroupAlpha(_groupNameKey) && _groupSortAlpha;
  rail.hidden = !show;
  if (wrap) {
    wrap.classList.toggle('az-padded', show);
    if (show) rail.style.top = wrap.offsetTop + 'px';   // align to the results area
  }
  _placeSelectionBar();                 // (clear of the rail; gone with the list)
}

// [scroll-settle:begin] — tests/js/scroll_settle_art.test.mjs runs this region as is
// Covers and ratings wait for a scroll to settle: a fling over thousands of
// rows used to ask a cover (and a ratings batch) for every row it passed.
// Each scroll event of the track list or the album grid marks the lists
// unsettled; SCROLL_SETTLE_MS after the last one the rows and cards that are
// on screen ask their covers (a row recycled meanwhile dropped its URL) and
// the rows in the window their ratings.  A render that is not a scroll (a
// view opened, a chunk landed, a resize) asks at once.
const SCROLL_SETTLE_MS = 100;
let _scrollSettled = true;
let _settleTimer = 0;
function _noteListScroll() {
  _scrollSettled = false;
  clearTimeout(_settleTimer);
  _settleTimer = setTimeout(_onScrollSettled, SCROLL_SETTLE_MS);
}
function _onScrollSettled() {
  _settleTimer = 0;
  _scrollSettled = true;
  _flushVisibleArt();
  _flushGridArt();
  _fetchVisibleRatings();
}
// Does ``el`` show inside ``scroller``'s viewport (below ``topInset`` px: the
// sticky header)?
function _inView(el, scroller, topInset = 0) {
  const v = scroller.getBoundingClientRect();
  const r = el.getBoundingClientRect();
  return r.bottom > v.top + topInset && r.top < v.bottom && r.height > 0;
}
// Rows on screen whose cover waits: ask it.
function _flushVisibleArt() {
  if (!_scrollSettled) return;
  for (const row of _trackVL.rows()) {
    const img = row.cells && row.cells[1] && row.cells[1].firstElementChild
      && row.cells[1].firstElementChild.lastElementChild;
    if (!img || !img.__artStart || !_inView(row, _listWrap, _theadH)) continue;
    const start = img.__artStart;
    img.__artStart = null;
    start(true);
  }
}
// Album-grid cards on screen whose cover waits: ask it.
function _flushGridArt() {
  if (!_scrollSettled || !_albumGridEl || _albumGridEl.hidden) return;
  for (const card of _albumGridEl.querySelectorAll('.album-card')) {
    if (!card.__artStart || !_inView(card, _albumGridEl)) continue;
    const start = card.__artStart;
    card.__artStart = null;
    start();
  }
}
// [scroll-settle:end]

// ── Lazy ratings: fetch only for visible rows ─────────────────────────────────
let _ratingsFetchPending = false;
let _ratingsFetchAgain = false;   // asked while a request ran: ask again for the rows on screen then

async function _fetchVisibleRatings() {
  if (!_scrollSettled) return;      // (asked again when the scroll settles)
  if (_ratingsFetchPending) { _ratingsFetchAgain = true; return; }
  const ids = [];
  for (let i = _vsStart; i < _vsEnd && i < currentTracks.length; i++) {
    const t = currentTracks[i];
    if (t && t.id && _ratingsCache[t.id] === undefined) ids.push(t.id);
  }
  if (!ids.length) return;
  _ratingsFetchPending = true;
  const cache = _ratingsCache;      // (replaced when another account signs in: its answer is not this one's)
  try {
    const res = await fetch('/api/tracks/meta/ratings/batch', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ids }),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);   // an error body is not ratings
    const data = await res.json();
    if (cache !== _ratingsCache) throw new Error('another account');
    Object.assign(_ratingsCache, data);
    // Mark fetched IDs that had no rating as 0 so we don't re-fetch
    for (const id of ids) if (_ratingsCache[id] === undefined) _ratingsCache[id] = 0;
    // Patch the rating cell on visible rows in place.  Previously we
    // called ``_vsRender(true)`` here which rebuilt the entire virtual
    // window — any spacer-height or row-pool resize that happened in the
    // forced render could cascade into a scroll-event feedback loop
    // (autoscroll regression).  In-place mutation only touches the cells
    // whose rating actually changed (_paintStars), so the scroll position
    // never moves, the listener never re-fires, and a focused star elsewhere
    // keeps its focus.
    const fetched = new Set(ids);
    for (const row of _trackVL.rows()) {
      const id = row.dataset.id;
      if (!id || !fetched.has(id)) continue;
      const ratingTd = row.querySelector('td.col-rating');
      if (ratingTd) _paintStars(ratingTd, _ratingsCache[id] || 0);
    }
  } catch { /* non-fatal */ }
  _ratingsFetchPending = false;
  if (_ratingsFetchAgain) { _ratingsFetchAgain = false; _fetchVisibleRatings(); }
}

// ── Update multi-selected classes on visible rows without full VS rebuild ─────
function _refreshSelectionClasses() {
  tbody.querySelectorAll('tr[data-idx][data-id]').forEach(row => {
    const idx = parseInt(row.dataset.idx, 10);
    row.classList.toggle('multi-selected', _selected.has(idx));
  });
}

// ── Scroll listener for virtual scroll ────────────────────────────────────────
//
// rAF-throttled with a same-position short-circuit.  Why both:
//
//   1) rAF coalesces — Chrome on macOS fires `scroll` faster than 60 Hz
//      on a trackpad fling, especially after layout shifts.  Without a
//      throttle, _vsRender ran multiple times per frame.  More
//      importantly, any side effect of _vsRender (a spacer-height
//      adjustment, a pool resize) could in turn trigger another scroll
//      event in the same task, and we'd be in a feedback loop that
//      drifted scrollTop in one direction until the list bottomed out
//      — the "phantom autoscroll that only stops at the end" defect.
//
//   2) Same-position short-circuit — even with rAF throttling we can be
//      handed a scroll event where scrollTop hasn't actually changed
//      since the previous render (browsers fire scroll on layout shifts
//      that happen to leave scrollTop alone).  Skipping the re-render
//      keeps _vsStart/_vsEnd stable and the spacer heights untouched,
//      which is what breaks the feedback loop in step 1.
let _scrollRafPending = false;
let _scrollLastY      = -1;
document.getElementById('track-list-wrap').addEventListener('scroll', () => {
  _noteListScroll();               // (covers + ratings wait for the scroll to settle)
  if (_scrollRafPending) return;
  _scrollRafPending = true;
  requestAnimationFrame(() => {
    _scrollRafPending = false;
    const wrap = document.getElementById('track-list-wrap');
    const y = wrap.scrollTop;
    if (y === _scrollLastY) return;
    _scrollLastY = y;
    if (currentTracks.length) {
      _vsRender();                 // (new rows' ratings: _trackVL's onRender)
    } else if (_groupRows) {
      _groupVL.render();
    }
  });
}, { passive: true });

// ── Delegated row event listeners ─────────────────────────────────────────────
//
// All click/dblclick/contextmenu/keydown/dragstart for track rows are
// handled here on ``tbody`` instead of per row.  Saves ~7 listener
// attach/detach pairs per row on every virtual-scroll frame.
function _rowFromEvent(e) {
  return e.target.closest('tr[data-idx]');
}

// [cell-link:begin] — tests/js/cell_link_dblclick.test.mjs runs this region as is
// A click on a row's artist / album link opens it LINK_NAV_DELAY_MS later: the
// second click of a double-click (which plays the row) cancels it, and so do
// the dblclick itself, a play and any view opened meanwhile — by a library
// view (_browseNavGen) or by anything else: every press of the pointer or of a
// key (not a lone modifier), a sidebar pick (sb:library-pick) and a history
// step cancel it (wired below the region).  A click without a count
// (``detail`` 0: keyboard, assistive tech) opens at once.
const LINK_NAV_DELAY_MS = 250;
let _linkNavTimer = 0;
function _cancelLinkNav() {
  if (_linkNavTimer) { clearTimeout(_linkNavTimer); _linkNavTimer = 0; }
}
function _linkNavInputCancels(e) {
  return !(e.type === 'keydown' && /^(Shift|Control|Alt|Meta|CapsLock|Fn)$/.test(e.key || ''));
}
function _onLinkNavInput(e) {
  if (_linkNavTimer && _linkNavInputCancels(e)) _cancelLinkNav();
}
function _linkClick(e, go) {
  _cancelLinkNav();
  if ((e.detail || 0) >= 2) return;               // a double-click: the row plays
  if (!e.detail) { go(); return; }
  const gen = _browseNavGen;
  _linkNavTimer = setTimeout(() => {
    _linkNavTimer = 0;
    if (gen === _browseNavGen) go();
  }, LINK_NAV_DELAY_MS);
}
// [cell-link:end]
// (capture: a handler that stops the event still cancels; the link's own
// first press comes before its click, so it never cancels itself)
document.addEventListener('pointerdown', _onLinkNavInput, true);
document.addEventListener('keydown', _onLinkNavInput, true);
document.addEventListener('sb:library-pick', _cancelLinkNav);
window.addEventListener('popstate', _cancelLinkNav);

// [row-play:begin] — tests/js/row_play_button.test.mjs runs this region as is
// A row's ▶ key (shown on hover / focus, in the # column): a click on it plays
// from that row, as a double-click on the row does, and leaves the selection
// as it was (decision D8); a click anywhere else on the row selects it.  The
// second click of a double-click on the key plays nothing more.
function rowPlayKey(target) {
  return target && typeof target.closest === 'function' ? target.closest('.row-play-btn') : null;
}
function rowPlayClick(e) {
  if (!rowPlayKey(e && e.target)) return null;     // (not the key: the row's own click)
  return (e.detail || 0) >= 2 ? 'ignore' : 'play';
}
// [row-play:end]

tbody.addEventListener('click', (e) => {
  // A chunk that couldn't be loaded: ask for it again.
  if (e.target.closest('.vs-retry')) {
    if (currentTracks && currentTracks._isWindowedStore) {
      currentTracks.retryFailed();
      // The first render asks for the failed chunks again; the second shows
      // their rows loading instead of "Couldn't load" while they're fetched.
      _vsRender(true);
      _vsRender(true);
    }
    return;
  }
  // Group rows (Artists / Albums / …) open their drill-down.
  const gr = e.target.closest('tr[data-gidx]');
  if (gr) {
    const g = _groupRows;
    const item = g && g.items[parseInt(gr.dataset.gidx, 10)];
    if (item) g.onClick(item);
    return;
  }
  const tr = _rowFromEvent(e);
  if (!tr) return;
  const i = parseInt(tr.dataset.idx, 10);
  if (!Number.isFinite(i)) return;
  const t = currentTracks[i];
  if (!t) return;

  // The row's ▶ key: plays from here, the selection untouched.
  const playKey = rowPlayClick(e);
  if (playKey) {
    e.stopPropagation();
    if (playKey === 'play') playFrom(i);
    try { rowPlayKey(e.target).blur(); } catch (_) { /* gone with a repaint */ }
    return;
  }

  // Star rating cell — handle clicks here before the row-select logic.
  const ratingTd = e.target.closest('.col-rating');
  if (ratingTd && tr.contains(ratingTd)) {
    const star = e.target.closest('.star');
    if (star) {
      e.stopPropagation();
      _setRowRating(t.id, parseInt(star.dataset.val, 10), ratingTd);
    }
    return;
  }

  // Clickable metadata cells (album artist / artist / album)
  const cellLink = e.target.closest('.cell-link');
  if (cellLink) {
    e.stopPropagation();
    const action = cellLink.dataset.action;
    _linkClick(e, () => {
      // (from a list the View doesn't narrow: whole — _rowScope / _drillIn)
      const rs = _rowScope();
      if (action === 'album-artist' && t.album_artist) {
        _drillIn(rs, () => showNameAlbums(t.album_artist, _backHere()));
      } else if (action === 'artist' && t.artist) {
        _searchArtist(t.artist);
      } else if (action === 'compo' && t.scene_party && t.scene_compo) {
        _drillIn(rs, () => _showCompoTracks(t.scene_party, t.scene_compo));
      } else if (action === 'album' && t.album) {
        _openAlbumOf(t, _backHere());
      }
    });
    return;
  }

  if (e.shiftKey && _lastClickIdx >= 0) {
    const lo = Math.min(_lastClickIdx, i), hi = Math.max(_lastClickIdx, i);
    if (!e.metaKey && !e.ctrlKey) _selected.clear();
    for (let j = lo; j <= hi; j++) _selected.add(j);
  } else if (e.metaKey || e.ctrlKey) {
    if (_selected.has(i)) _selected.delete(i); else _selected.add(i);
    _lastClickIdx = i;
  } else {
    _selected.clear();
    _selected.add(i);
    _lastClickIdx = i;
    selectRow(tr, i);
  }
  _refreshSelectionClasses();
  _updateSelectionBar();
});

tbody.addEventListener('dblclick', (e) => {
  _cancelLinkNav();                       // (a link's first click: the row plays instead)
  if (rowPlayKey(e.target)) return;       // (the ▶ key played on its first click)
  const tr = _rowFromEvent(e);
  if (!tr) return;
  const i = parseInt(tr.dataset.idx, 10);
  if (Number.isFinite(i)) playFrom(i);
});

// Opens the track menu for row ``tr`` at (x, y) — a right-click, or a long
// press on a touch screen (``touch``).  False when the row holds no track.
function _openRowMenu(tr, x, y, touch = false) {
  const i = parseInt(tr.dataset.idx, 10);
  if (!Number.isFinite(i)) return false;
  // Right-clicking an UNselected row selects just it; right-clicking a row
  // that's already part of a multi-selection keeps the whole selection so the
  // menu acts on all of them.
  if (!_selected.has(i)) {
    _selected.clear(); _selected.add(i); _lastClickIdx = i;
    selectRow(tr, i); _refreshSelectionClasses(); _updateSelectionBar();
  }
  _showTrackContextMenu(x, y, i, { touch });
  return !!_ctxMenu;
}

tbody.addEventListener('contextmenu', (e) => {
  const tr = _rowFromEvent(e);
  if (!tr) return;
  if (!Number.isFinite(parseInt(tr.dataset.idx, 10))) return;
  e.preventDefault();
  // (Android and Windows send contextmenu for a long press as well — while
  // the finger is down or as it lifts: whichever comes first opens the menu,
  // the other is dropped.)
  _lpCancel();
  if (_lpEcho && (_lpDown || performance.now() - _lpEndAt < LP_ECHO_MS)) { _lpEcho = false; return; }
  _lpEcho = false;
  // (under a finger still down: its lift is not a tap on the menu)
  if (_openRowMenu(tr, e.clientX, e.clientY, _lpDown) && _lpDown) _lpHeld = true;
});

// ── Touch: a long press on a row opens its menu ──────────────────────────────
// iOS Safari sends no contextmenu for a long press, so a touch screen had no
// way to the menu (Play next, Add to playlist, the rating, Get info).  One
// finger held half a second without moving opens it at the finger; a moving
// finger (a scroll) or a second finger before then calls it off.
const LP_MS = 500, LP_SLOP = 10, LP_ECHO_MS = 1000;
let _lpTimer = 0, _lpX = 0, _lpY = 0;
let _lpDown = false;           // a finger is on the list
let _lpEndAt = -Infinity;      // when it last lifted
let _lpHeld = false;           // the finger that opened the menu is still down
let _lpEcho = false;           // a long press opened the menu: its contextmenu, if one follows, is dropped
let _lpRow = null;             // the touched row, not draggable while touched
function _lpCancel() {
  if (_lpTimer) { clearTimeout(_lpTimer); _lpTimer = 0; }
}
function _lpRelease() {
  _lpCancel();
  _lpDown = false;
  _lpEndAt = performance.now();
  // (rows are draggable for the mouse; see touchstart)
  if (_lpRow) { _lpRow.setAttribute('draggable', 'true'); _lpRow = null; }
}
tbody.addEventListener('touchstart', (e) => {
  _lpCancel();
  if (e.touches.length !== 1) return;   // (a second finger: no menu, and the first one's lift stays guarded)
  _lpHeld = false;
  _lpEcho = false;
  _lpDown = true;
  const tr = _rowFromEvent(e);
  if (!tr) return;
  // iOS lifts a draggable element for drag-and-drop after about the same
  // hold, and cancels the touch: under a finger the row is not draggable.
  if (_lpRow && _lpRow !== tr) _lpRow.setAttribute('draggable', 'true');
  _lpRow = tr;
  tr.removeAttribute('draggable');
  _lpX = e.touches[0].clientX;
  _lpY = e.touches[0].clientY;
  // (a pooled row can be handed another track while the finger rests on it)
  const idx0 = tr.dataset.idx, id0 = tr.dataset.id;
  _lpTimer = setTimeout(() => {
    _lpTimer = 0;
    if (!tr.isConnected || tr.dataset.idx !== idx0 || tr.dataset.id !== id0) return;
    if (_openRowMenu(tr, _lpX, _lpY, true)) { _lpHeld = true; _lpEcho = true; }
  }, LP_MS);
}, { passive: true });
tbody.addEventListener('touchmove', (e) => {
  if (!_lpTimer) return;
  const t = e.touches[0];
  if (e.touches.length !== 1 || Math.abs(t.clientX - _lpX) > LP_SLOP || Math.abs(t.clientY - _lpY) > LP_SLOP) _lpCancel();
}, { passive: true });
tbody.addEventListener('touchend', (e) => {
  if (e.touches.length) return;          // (another finger is still down)
  _lpRelease();
  // The lifted finger would be read as a tap: a mousedown that closes the menu
  // just opened, and a click on the row or the menu item under it.
  if (_lpHeld) { _lpHeld = false; if (e.cancelable) e.preventDefault(); }
}, { passive: false });
tbody.addEventListener('touchcancel', () => { _lpRelease(); _lpHeld = false; });
// (a touch whose row left the page ends unseen: a mouse press starts afresh)
tbody.addEventListener('mousedown', () => { _lpHeld = false; });
_listWrap.addEventListener('scroll', _lpCancel, { passive: true });

// ── Track context menu ────────────────────────────────────────────────────────
let _ctxMenu = null;
function _closeCtxMenu() {
  if (!_ctxMenu) return;
  _ctxMenu.remove();
  _ctxMenu = null;
  _ctxOpener = null;
  document.removeEventListener('mousedown', _onCtxOutside, true);
  document.removeEventListener('touchstart', _onCtxOutside, true);
  document.removeEventListener('keydown', _onCtxKey, true);
  window.removeEventListener('resize', _closeCtxMenu);
  _listWrap.removeEventListener('scroll', _closeCtxMenu);
}
function _onCtxOutside(e) {
  // Keep the menu open while interacting with the add-to-playlist dropdown it
  // spawned (that dropdown lives outside the menu element).
  if (_ctxMenu && !_ctxMenu.contains(e.target)
      && !e.target.closest('.playlist-add-dropdown')) _closeCtxMenu();
}
// [ctx-keys:begin] — tests/js/ctx_menu_keys.test.mjs runs this region as is
// The menu owns the keyboard while it is open (a capture listener on the
// document, so the global shortcuts never see these keys — ↑/↓ used to change
// the volume, ←/→ seek): ↑/↓ move through its buttons (wrapping), Home/End go
// to the first/last, ←/→ do nothing; Esc closes it and puts the focus back on
// the row it was opened on (``_ctxOpener``: that row's index, and what had the
// focus before).  Keys typed with the focus outside the menu are left alone.
// The rating stars are one stop for ↑/↓ (a roving tabindex: the star with
// tabindex 0 — the current rating's, else the first — is the one reached);
// ←/→ move between the stars (_ratingForKey), Enter / Space rate.
let _ctxOpener = null;
function _ctxButtons() {
  return _ctxMenu ? [..._ctxMenu.querySelectorAll('button:not([disabled]):not([tabindex="-1"])')] : [];
}
function _ctxStarStep(star, key) {
  const row = star.parentNode;
  const stars = row ? [...row.querySelectorAll('.ctx-star')] : [];
  const to = stars[_ratingForKey(Number(star.dataset.val) || 0, key) - 1];
  if (!to || to === star) return;
  for (const s of stars) s.tabIndex = s === to ? 0 : -1;
  to.focus();
}
function _onCtxKey(e) {
  if (!_ctxMenu) return;
  if (e.key === 'Escape') {
    e.preventDefault(); e.stopPropagation();
    const opener = _ctxOpener;
    _closeCtxMenu();
    _refocusCtxOpener(opener);
    return;
  }
  // (the focus taken elsewhere — Tab to a field — keeps its keys)
  const tgt = e.target;
  if (tgt && tgt !== document.body && tgt !== document.documentElement && !_ctxMenu.contains(tgt)) return;
  if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
    e.preventDefault(); e.stopPropagation();
    const star = tgt && tgt.classList && tgt.classList.contains('ctx-star') ? tgt : null;
    if (star) _ctxStarStep(star, e.key);
    return;
  }
  if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp' && e.key !== 'Home' && e.key !== 'End') return;
  e.preventDefault(); e.stopPropagation();
  const items = _ctxButtons();
  if (!items.length) return;
  const at = items.indexOf(document.activeElement);
  let to;
  if (e.key === 'Home') to = 0;
  else if (e.key === 'End') to = items.length - 1;
  else if (at < 0) to = e.key === 'ArrowDown' ? 0 : items.length - 1;
  else to = (at + (e.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length;
  items[to].focus();
}
function _refocusCtxOpener(opener) {
  if (!opener) return;
  const row = tbody.querySelector(`tr[data-idx="${opener.idx}"]`);
  if (row && row.isConnected) {
    if (!row.hasAttribute('tabindex')) row.tabIndex = -1;   // (focusable from script only)
    row.focus({ preventScroll: true });
    return;
  }
  const prev = opener.prev;
  if (prev && prev.isConnected && prev !== document.body && typeof prev.focus === 'function') prev.focus({ preventScroll: true });
}
// [ctx-keys:end]

// The row that shows track ``t`` now: ``hint`` (where it was) if it still
// does, else wherever the list has it in memory; -1 when it isn't there.
function _rowIndexOf(t, hint) {
  if (!t || !currentTracks) return -1;
  const at = _peekTrack(currentTracks, hint);
  if (at && at.id === t.id) return hint;
  return typeof currentTracks.findIndex === 'function'
    ? currentTracks.findIndex((x) => x && x.id === t.id) : -1;
}

// [queue-toast:begin] — tests/js/queue_feedback.test.mjs runs this region as is
// What a queue action says (a toast): ``n`` tracks went in, right after the
// playing one (``how`` 'next') or at the end; one track is named by its title.
function queuedToastText(n, how, title = '') {
  n = Math.max(0, n | 0);
  let name = String(title || '').trim();
  if (name.length > 60) name = name.slice(0, 59) + '…';
  const one = n === 1 && name ? `“${name}”` : '';
  if (how === 'next') {
    if (one) return `${one} plays next.`;
    return n === 1 ? '1 track plays next.' : `${n.toLocaleString()} tracks play next.`;
  }
  if (one) return `Added ${one} to the queue.`;
  return `Added ${n.toLocaleString()} track${n === 1 ? '' : 's'} to the queue.`;
}
// [queue-toast:end]
function _queuedToast(tracks, how) {
  const list = (tracks || []).filter(Boolean);
  if (!list.length) return;
  window.Toast?.ok?.(queuedToastText(list.length, how, list.length === 1 ? list[0].title : ''));
}

// Run a callback for every track the menu targets — the whole selection when
// the right-clicked row is part of a multi-selection, else just that row.
function _ctxTargets(i) {
  if (_selected.size > 1 && _selected.has(i)) {
    return [..._selected].sort((a, b) => a - b).map(j => currentTracks[j]).filter(Boolean);
  }
  return currentTracks[i] ? [currentTracks[i]] : [];
}

function _showTrackContextMenu(x, y, i, { touch = false } = {}) {
  _closeCtxMenu();
  const t = currentTracks[i];
  if (!t) return;
  _ctxOpener = { idx: i, prev: document.activeElement };
  const targets = _ctxTargets(i);
  const multi = targets.length > 1;
  // The menu acts on the tracks it was opened on, even when the list was read
  // again meanwhile (an in-place refresh moves rows): ``t`` / ``targets`` are
  // the tracks, and the row index is looked up again when an item runs.
  const rowNow = () => _rowIndexOf(t, i);

  const menu = document.createElement('div');
  menu.className = 'ctx-menu';
  menu.setAttribute('role', 'menu');

  const addItem = (label, fn, opts = {}) => {
    const el = document.createElement('button');
    el.type = 'button';
    el.className = 'ctx-item' + (opts.cls ? ' ' + opts.cls : '');
    el.setAttribute('role', 'menuitem');
    el.textContent = label;
    el.addEventListener('click', (ev) => {
      ev.stopPropagation();
      const opener = _ctxOpener;
      fn(el, ev);
      // (pressed from the keyboard and the menu gone with the focus in it: back
      // to the row, as Esc — an item that opened a dialog keeps its focus)
      if (ev.detail === 0 && !_ctxMenu && (!document.activeElement || document.activeElement === document.body)) {
        _refocusCtxOpener(opener);
      }
    });
    menu.appendChild(el);
    return el;
  };
  const addSep = () => {
    const s = document.createElement('div');
    s.className = 'ctx-sep';
    menu.appendChild(s);
  };

  addItem(multi ? `Play ${targets.length} tracks` : 'Play', () => {
    if (multi) { Player.setQueue(targets, 0); } else {
      const j = rowNow();
      if (j >= 0) playFrom(j); else Player.setQueue([t], 0, { oneOff: true });   // (not in the list: on its own)
    }
    _closeCtxMenu();
  });
  addItem('Play next', () => {
    // Reverse so the first selected ends up immediately after the current.
    [...targets].reverse().forEach(tr => Player.playNext(tr));
    _closeCtxMenu();
    _queuedToast(targets, 'next');
  });
  addItem('Add to queue', () => {
    Player.addAllToQueue(targets);
    _closeCtxMenu();
    _queuedToast(targets, 'end');
  });
  // A radio from this track (a session that refills: radio_session.js), or
  // the track and 29 like it as a list (no session) — one track only.
  if (!multi) {
    addItem('Radio from here', () => { _closeCtxMenu(); _radioFrom(t); });
    addItem('More like this', () => { _closeCtxMenu(); _moreLikeThis(t); });
  }
  addItem('Add to playlist…', async (el) => {
    const mod = await import('./playlist.js');
    // The tracks the menu was opened on (not whatever is selected now); the
    // selection is cleared once they are added, as from the selection bar.
    mod.Playlist.showAddDropdownForEntries(el, targets.map((x) => x.id), () => clearSelection());
    // showAddDropdownForEntries captured the anchor rect synchronously, so we can drop
    // the parent menu now — the playlist picker takes its place (no lingering).
    _closeCtxMenu();
  });
  // A public link to the tracks (Settings › Services › Public share links;
  // admin / edit accounts) — share_link.js / share_dialog.js.  Sharing off:
  // an admin's entry says how to turn it on.
  // (the dialog gives the focus back to the track's row: the menu is gone by then)
  const shareE = serviceEntry(sharingOn());
  const rowBack = () => {
    const r = tbody.querySelector(`tr[data-idx="${rowNow()}"]`);
    if (r && !r.hasAttribute('tabindex')) r.tabIndex = -1;   // (focusable from script only)
    return { returnFocus: r };
  };
  if (shareE === 'use') {
    addItem('Share a link…', () => {
      _closeCtxMenu();
      openShareDialog(targets.map(shareItems).filter(Boolean), { title: multi ? '' : (t.title || ''), ...rowBack() })
        .catch(() => {});
    });
  } else if (shareE === 'explain') {
    addItem('Share a link…', () => { _closeCtxMenu(); openServiceOff('sharing', rowBack()).catch(() => {}); });
  }
  // This server's own address of the track (a signed-in listener opens it:
  // its album with the row picked — routes.js), for any account.
  if (!multi) addItem('Copy link', () => { _closeCtxMenu(); copyTrackLink(t); });
  // The tune as heard, as a FLAC file (a tune the server renders — export_audio.js).
  if (!multi && Player.isRenderedTrack?.(t)) {
    const save = addItem('Save audio', () => {
      _closeCtxMenu();
      import('./export_audio.js').then((m) => m.saveAudio(t)).catch(() => {});
    });
    // …with its source files, in one ZIP (the accounts and tunes the server's
    // options allow: under Save audio once they are read); then, with the
    // server's switch on, a Logic Pro project and a tracker module's MIDI file
    exportOptions().then((o) => {
      if (!save.isConnected) return;
      let at = save;
      const under = (label, fn) => {
        const el = addItem(label, () => {
          _closeCtxMenu();
          import('./export_audio.js').then((m) => m[fn](t)).catch(() => {});
        });
        at.after(el);
        at = el;
      };
      if (sourceOffered(t, o, voicesOffered)) under('Save audio and source (ZIP)', 'saveAudioWithSource');
      if (logicOffered(t, o)) under('Save Logic Pro project (ZIP)', 'saveLogicProject');
      if (midiOffered(t, o, trackerOffered)) under(`Save ${midiLabel(t, o)}`, 'saveMidi');
      // (placed before these came: kept inside the window)
      const r = at !== save ? menu.getBoundingClientRect() : null;
      if (r && r.bottom > window.innerHeight - 6) menu.style.top = `${Math.max(6, window.innerHeight - 6 - r.height)}px`;
    }).catch(() => {});
  }
  // Several tunes: their FLACs in one ZIP (one savable among them: Save audio).
  if (multi) {
    const s = savableTunes(targets).length;
    if (s) {
      addItem(s === 1 ? 'Save audio' : `Save audio of ${s} tunes (ZIP)`, () => {
        _closeCtxMenu();
        import('./export_audio.js').then((m) => m.saveTunes(targets, { onAccepted: _clearIfStill(targets) }))
          .catch(() => {});
      });
    }
  }
  addSep();
  // Rating row (single track only — a bulk rate is ambiguous).
  if (!multi) {
    const rateRow = document.createElement('div');
    rateRow.className = 'ctx-rate';
    rateRow.setAttribute('role', 'group');
    rateRow.setAttribute('aria-label', 'Rate');
    const cur = _ratingsCache[t.id] || 0;
    for (let s = 1; s <= 5; s++) {
      // A key each (keyboard: one stop, ←/→ between them — _onCtxKey); the
      // current rating's star is checked (choosing it again clears it).
      const star = document.createElement('button');
      star.type = 'button';
      star.className = 'ctx-star' + (s <= cur ? ' on' : '');
      star.dataset.val = String(s);
      star.setAttribute('role', 'menuitemradio');
      star.setAttribute('aria-checked', s === cur ? 'true' : 'false');
      star.setAttribute('aria-label', `${s} star${s === 1 ? '' : 's'}`);
      star.tabIndex = s === Math.max(1, cur) ? 0 : -1;
      star.textContent = s <= cur ? '★' : '☆';
      star.title = `${s} star${s === 1 ? '' : 's'}`;
      star.addEventListener('click', (ev) => {
        ev.stopPropagation();
        const opener = _ctxOpener;
        _rateTrack(t.id, s);
        _closeCtxMenu();
        // (pressed from the keyboard: the focus goes back to the row, as Esc)
        if (ev.detail === 0) _refocusCtxOpener(opener);
      });
      rateRow.appendChild(star);
    }
    menu.appendChild(rateRow);
    // Report a playback problem (health.js) — single track, edit rights; not
    // for one that doesn't play at all (no engine decodes it, a package with
    // no tune in it) unless a report is on it to clear.
    if (canReport() && (!isUnplayable(t) || t.health)) {
      const rep = document.createElement('div');
      rep.className = 'ctx-report';
      rep.setAttribute('role', 'group');
      rep.setAttribute('aria-label', 'Report a playback problem');
      const lbl = document.createElement('span');
      lbl.className = 'ctx-report-lbl';
      lbl.textContent = 'Problem:';
      rep.appendChild(lbl);
      const curH = t.health === 'broken' || t.health === 'glitched' ? t.health : '';
      for (const [state, label] of [['', 'No problem'], ['glitched', 'Glitched'], ['broken', 'Broken']]) {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'ctx-report-btn' + (state === curH ? ' on' : '');
        b.setAttribute('role', 'menuitemradio');
        b.setAttribute('aria-checked', state === curH ? 'true' : 'false');
        b.textContent = label;
        b.title = state === 'broken' ? 'Doesn’t play right — passed by when a list plays through; picking it still plays it'
          : state === 'glitched' ? 'Plays, with wrong sounds — shown with a badge' : 'No playback problem';
        b.addEventListener('click', (ev) => {
          ev.stopPropagation();
          _closeCtxMenu();
          if (state !== curH) healthMark(t, state || null);
        });
        rep.appendChild(b);
      }
      menu.appendChild(rep);
    }
    addSep();
  }
  // Navigation — pivot from this track to its whole artist / album.  Single
  // selection only (a bulk "go to" is ambiguous).  Back returns to this view.
  if (!multi && (t.artist || t.album || _folderOfTrack(t))) {
    if (t.artist) addItem('Go to artist', () => _goToArtist(t));
    if (t.album)  addItem('Go to album',  () => _goToAlbum(t));
    if (_folderOfTrack(t)) {
      addItem('Find folder', () => { _closeCtxMenu(); _findInFolder(t); });
    }
    addSep();
  }
  addItem('Get info', () => {
    const j = rowNow();
    if (_infoCallback) { if (j >= 0) _infoCallback(currentTracks, j); else _infoCallback([t], 0); }
    _closeCtxMenu();
  });

  // Position within the viewport (flip if it would overflow).
  menu.style.cssText = 'position:fixed;visibility:hidden';
  document.body.appendChild(menu);
  const mw = menu.offsetWidth, mh = menu.offsetHeight;
  const px = Math.min(x, window.innerWidth  - mw - 6);
  const py = Math.min(y, window.innerHeight - mh - 6);
  menu.style.left = `${Math.max(6, px)}px`;
  menu.style.top  = `${Math.max(6, py)}px`;
  menu.style.visibility = 'visible';
  _ctxMenu = menu;
  document.addEventListener('mousedown', _onCtxOutside, true);
  // (a tap elsewhere sends no mousedown on iOS unless it lands on something clickable)
  document.addEventListener('touchstart', _onCtxOutside, { capture: true, passive: true });
  document.addEventListener('keydown', _onCtxKey, true);
  window.addEventListener('resize', _closeCtxMenu);
  // The menu is fixed: scrolled, the rows would move away under it.
  _listWrap.addEventListener('scroll', _closeCtxMenu, { passive: true });
  // (opened by a finger, no item is marked — focus paints it as if pressed)
  if (!touch) menu.querySelector('.ctx-item')?.focus();
}

// Persist a rating with optimistic UI + revert-on-failure; repaints the
// visible row cell (shared by the row stars and the context menu).
function _rateTrack(trackId, newRating) {
  const prevRating = _ratingsCache[trackId] || 0;
  const finalRating = (prevRating === newRating) ? 0 : newRating;
  _ratingsCache[trackId] = finalRating;
  const gen = (_ratingGen[trackId] = (_ratingGen[trackId] || 0) + 1);
  _repaintRatingCell(trackId);
  fetch(`/api/tracks/${trackId}/rating`, {
    method: 'PUT', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ rating: finalRating }),
  }).then((res) => { if (!res.ok) throw new Error(`HTTP ${res.status}`); _ratingSaved(trackId); })
    .catch(() => {
      if (_ratingGen[trackId] !== gen) return;  // superseded by a newer rating
      _ratingsCache[trackId] = prevRating;
      _repaintRatingCell(trackId);
      window.Toast?.error?.('Couldn’t save rating — change reverted.');
    });
}
function _repaintRatingCell(trackId) {
  const cell = document.querySelector(
    `#track-table tbody tr[data-id="${CSS.escape(trackId)}"] .col-rating`);
  if (cell) _paintStars(cell, _ratingsCache[trackId] || 0);
}

// ── Hover-intent prefetch (perceived perf 2.2) ────────────────────────────────
// Resting the cursor on a row for ~120 ms warms the player bar's cover and, for the
// server-rendered exotic formats (the ones with a multi-second cold render),
// kicks the render ahead of the click via the existing prewarm endpoint (the
// server caps concurrent background renders, so this can't swamp the box).
let _hoverPrefetchTimer = null;
// id → when it was warmed: a hover prewarm lapses on the server after ~10 s,
// so the same row may warm again once that has passed.
const _hoverPrefetched = new Map();
const _HOVER_REWARM_MS = 10000;
function _hoverWarmed(id) {
  const at = _hoverPrefetched.get(id);
  return at !== undefined && Date.now() - at < _HOVER_REWARM_MS;
}
tbody.addEventListener('mouseover', (e) => {
  const tr = _rowFromEvent(e);
  if (!tr) return;
  const i = parseInt(tr.dataset.idx, 10);
  const t = currentTracks[i];
  // (a track known to have no cover — cover_status.js — has none to warm)
  if (!t || !t.id || _hoverWarmed(t.id) || knownNoCover(t.id)) return;
  clearTimeout(_hoverPrefetchTimer);
  _hoverPrefetchTimer = setTimeout(() => {
    if (_hoverWarmed(t.id)) return;
    _hoverPrefetched.delete(t.id);
    _hoverPrefetched.set(t.id, Date.now());
    // Bound the memo so a long browse session can't grow it without limit.
    if (_hoverPrefetched.size > 1000) {
      _hoverPrefetched.delete(_hoverPrefetched.keys().next().value);
    }
    // The player bar's cover, by the URL the bar asks (app.js: ``sm``), so it
    // paints at once when the row is played.  (Track Info's ``lg`` isn't
    // warmed: a far bigger file, for a panel opened far less often.)
    const im = new Image(); im.decoding = 'async';
    im.src = staticArtUrl(t.cover_art) || `/api/art/${t.id}/sm.jpg?fallback=none`;
    // Only prewarm the renders that are actually slow-cold — native audio
    // needs none, and gating here keeps the server's render slots for the
    // formats that benefit (chiptune/AdLib/UADE exotica).
    // ``pw``: this page's prewarm tag, so the player's retain (which drops
    // prewarms for tracks no longer coming up) — and a play of another track
    // in this page — can drop this one too.  ``hover=1``: the server lets it
    // lapse after a few seconds unless the track is played or queued next.
    if (isRenderOnlyDuration(t)) {
      fetch(`/api/stream/${encodeURIComponent(t.id)}/prewarm?hover=1&pw=${encodeURIComponent(Player.prewarmId || '')}`,
            { method: 'POST' }).catch(() => {});
    }
  }, 120);
});

// [rating-keys:begin] — tests/js/list_place.test.mjs runs this region as is
// The rating an arrow / Home / End key moves ``cur`` (0–5) to: one star at a
// time, clamped to 1–5 — a step past either end stays put (it never clears).
const _RATING_STEP_KEYS = new Set(['ArrowLeft', 'ArrowDown', 'ArrowRight', 'ArrowUp', 'Home', 'End']);
function _ratingForKey(cur, key) {
  cur = Math.max(0, Math.min(5, cur | 0));
  if (key === 'Home') return 1;
  if (key === 'End') return 5;
  if (key === 'ArrowLeft' || key === 'ArrowDown') return Math.max(1, cur - 1);
  if (key === 'ArrowRight' || key === 'ArrowUp') return Math.min(5, cur + 1);
  return cur;
}
// [rating-keys:end]

tbody.addEventListener('keydown', (e) => {
  // Star ratings — the col-rating td contains focusable stars.
  const ratingTd = e.target.closest('.col-rating');
  if (ratingTd) {
    const tr = _rowFromEvent(e);
    if (!tr) return;
    const i = parseInt(tr.dataset.idx, 10);
    const t = currentTracks[i];
    if (!t) return;
    const star = e.target.closest('.star');
    if (!star) return;
    const current = parseInt(star.dataset.val, 10);
    const cur = _ratingsCache[t.id] || 0;
    if (e.key === ' ' || e.key === 'Enter') {
      e.preventDefault(); e.stopPropagation();
      _setRowRating(t.id, current, ratingTd);
    } else if (_RATING_STEP_KEYS.has(e.key)) {
      e.preventDefault(); e.stopPropagation();
      // (_setRowRating toggles a repeated value off: at an end, a step stays put)
      const to = _ratingForKey(cur, e.key);
      if (to !== cur) _setRowRating(t.id, to, ratingTd);
    } else if (e.key === 'Delete' || e.key === 'Backspace') {
      e.preventDefault();
      _ratingsCache[t.id] = 0;
      _paintStars(ratingTd, 0);
      fetch(`/api/tracks/${t.id}/rating`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ rating: 0 }),
      }).then((res) => { if (res.ok) _ratingSaved(t.id); }).catch(() => {});
    }
  }
});

tbody.addEventListener('dragstart', (e) => {
  const tr = _rowFromEvent(e);
  if (!tr) return;
  // (a long press that opened the menu is not the start of a drag — iOS
  // starts one from the same hold)
  if (_lpHeld) { e.preventDefault(); return; }
  const i = parseInt(tr.dataset.idx, 10);
  if (!Number.isFinite(i)) return;
  e.dataTransfer.effectAllowed = 'copy';
  const dragTracks = _selected.size > 1 && _selected.has(i)
    ? [..._selected].sort((a, b) => a - b).map(j => currentTracks[j]).filter(Boolean)
    : [currentTracks[i]];
  e.dataTransfer.setData('application/x-soniqboom-track', JSON.stringify(dragTracks));
  tr.classList.add('dragging');
  if (dragTracks.length > 1) {
    tbody.querySelectorAll('tr.multi-selected').forEach(r => r.classList.add('dragging'));
  }
});

tbody.addEventListener('dragend', () => {
  tbody.querySelectorAll('tr.dragging').forEach(r => r.classList.remove('dragging'));
});

// ── Selection bar ──────────────────────────────────────────────────────────────
const selBar   = document.getElementById('selection-bar');
const selCount = document.getElementById('sel-count');

if (document.getElementById('sel-queue')) {
  document.getElementById('sel-queue').addEventListener('click', () => {
    const picked = [..._selected].map(i => currentTracks[i]).filter(Boolean);
    Player.addAllToQueue(picked);
    _selected.clear(); _refreshSelectionClasses(); _updateSelectionBar();
    _queuedToast(picked, 'end');
  });
}
if (document.getElementById('sel-play')) {
  document.getElementById('sel-play').addEventListener('click', () => {
    const sorted = [..._selected].sort((a, b) => a - b);
    Player.setQueue(sorted.map(i => currentTracks[i]), 0);
    _selected.clear(); _refreshSelectionClasses(); _updateSelectionBar();
  });
}
if (document.getElementById('sel-clear')) {
  document.getElementById('sel-clear').addEventListener('click', () => {
    _selected.clear(); _refreshSelectionClasses(); _updateSelectionBar();
  });
}
// The selected tunes' FLACs in one ZIP (export_audio.saveTunes; one savable
// tune: Save audio) — the selection is cleared once the server took it.
const selSave = document.getElementById('sel-save-audio');
selSave?.addEventListener('click', () => {
  const sel = getSelectedTracks();
  import('./export_audio.js').then((m) => m.saveTunes(sel, { onAccepted: _clearIfStill(sel) }))
    .catch(() => {});
});
// The selection is cleared when the server takes the tunes it held — unless
// it changed meanwhile (a Try again a while later: the new one stays).
function _clearIfStill(sent) {
  const ids = sent.map((t) => t.id).join('\n');
  return () => {
    if (getSelectedTracks().map((t) => t.id).join('\n') === ids) clearSelection();
  };
}

// The bar floats over the foot of the list (app.css), clear of the A–Z rail
// and the scrollbar, so the column header stays free for sorting: placed when
// it shows, when the rail comes or goes (_updateAzRail) and when the list's
// box changes; with the list hidden (Galaxy) it goes too.  It moves no row:
// the list gets room below its last row instead (.sel-bar-room), and gives it
// back only where that moves nothing (not scrolled to the end).
const SEL_BAR_GAP = 8;
function _placeSelectionBar() {
  if (!selBar || !_listWrap) return;
  if (selBar.hidden) { _releaseSelBarRoom(); return; }
  if (_listWrap.style.display === 'none') { selBar.hidden = true; _releaseSelBarRoom(); return; }
  _listWrap.classList.add('sel-bar-room');
  const sb = _listWrap.offsetWidth - _listWrap.clientWidth;      // (a vertical scrollbar)
  selBar.style.top = (_listWrap.offsetTop + _listWrap.clientHeight - selBar.offsetHeight - SEL_BAR_GAP) + 'px';
  selBar.style.left = ((_listWrap.classList.contains('az-padded') ? 26 : 0) + SEL_BAR_GAP) + 'px';
  selBar.style.right = (sb + SEL_BAR_GAP) + 'px';
}
function _releaseSelBarRoom() {
  const w = _listWrap;
  if (!w || !w.classList.contains('sel-bar-room')) return;
  const room = parseFloat(getComputedStyle(w).paddingBottom) || 0;
  if (w.scrollHeight - w.scrollTop - w.clientHeight >= room) w.classList.remove('sel-bar-room');
}
// The foot of the list the bar covers (J / K keep the focused row above it).
function _selBarInset() {
  return selBar && !selBar.hidden ? selBar.offsetHeight + 2 * SEL_BAR_GAP : 0;
}
window.addEventListener('resize', () => _placeSelectionBar(), { passive: true });
// Room kept at the end of the list (the bar went while it was scrolled there):
// given back once scrolling away from the end makes that move nothing.
_listWrap?.addEventListener('scroll', () => {
  if (selBar && selBar.hidden && _listWrap.classList.contains('sel-bar-room')) _releaseSelBarRoom();
}, { passive: true });
if (typeof ResizeObserver === 'function' && _listWrap) {
  new ResizeObserver(() => { if (selBar && !selBar.hidden) _placeSelectionBar(); }).observe(_listWrap);
}
function _updateSelectionBar() {
  if (!selBar) return;
  const n = _selected.size;
  // (the bar going with focus in it — or nowhere: on to the list, where J / K
  // and the next Tab go on from, never <body>)
  const ae = document.activeElement;
  const refocus = !selBar.hidden && n < 2 && (!ae || ae === document.body || selBar.contains(ae));
  selBar.hidden = n < 2;
  _placeSelectionBar();
  if (refocus) _listWrap?.focus({ preventScroll: true });
  if (n >= 2 && selCount) selCount.textContent = `${n} tracks selected`;
  if (n >= 2 && selSave) {
    const s = savableTunes(getSelectedTracks()).length;
    selSave.hidden = s < 1;
    selSave.textContent = s === 1 ? 'Save audio' : 'Save audio (ZIP)';
    selSave.title = s === 1 ? 'The selected tune as FLAC' : 'Save the selected tunes as FLAC files in one ZIP';
  }
  // "More like this" (◆) targets a SINGLE active selection.  Hide it + clear its
  // stamped id whenever the selection isn't exactly one row (deselect, new
  // search, multi-select) so a stale target can't leak into a later search.
  if (simBtn && n !== 1) { simBtn.hidden = true; simBtn.dataset.id = ''; }
}

// ── selectRow (single-click visual highlight) ─────────────────────────────────
function selectRow(tr, idx) {
  activeRow?.classList.remove('selected');
  tr.classList.add('selected');
  activeRow = tr;
  // "More like this" — backed by /search/similar (metadata affinity blended
  // with a loudness-contour cosine where waveform data exists for both
  // tracks, i.e. tracks that have been played at least once).
  simBtn.hidden = false;
  simBtn.dataset.id = currentTracks[idx]?.id;
}

// Move the now-playing marker (row tint + the live equalizer bars in the number
// cell — CSS hides the digit + the static ▶ when .row-eq is present) to the
// rows of the current track.  Only rows whose state changes are touched, so the
// bars of a row that stays the playing one keep running.  Rows filled later
// take the state in _fillTrackRow.
function markPlayingRow() {
  if (!_trackVL.active) return;
  for (const row of _trackVL.rows()) {
    if (row.classList.contains('skeleton') || row.classList.contains('vs-load-failed')) continue;
    _setRowPlaying(row, _nowPlayingIs(row.dataset.id));
  }
}
// Is ``id`` the track the now-playing marker shows?  The current track —
// unless its start failed: then nothing plays and no row is marked
// (``Player.nowPlayingId``; an older cached player.js: the current one).
function _nowPlayingIs(id) {
  const cur = ('nowPlayingId' in Player) ? Player.nowPlayingId : Player.currentTrackId;
  return !!cur && id === cur;
}

// Move the keyboard-focus indicator (J/K, locate) to row ``_focusedIdx``.
function _paintKbFocus() {
  for (const row of _trackVL.rows()) {
    row.classList.toggle('kb-focused', _trackVL.indexOf(row) === _focusedIdx && row.dataset.id != null);
  }
}

// "Locate now-playing": scroll the current track list to the playing row and
// pulse it.  Works for plain arrays and the windowed store (whose findIndex
// searches loaded chunks); if the track isn't in this view, says so.
// The view's rows are still being fetched (skeleton on screen).
function _viewLoading() { return !!tbody.firstElementChild?.classList.contains('skeleton'); }

function locateNowPlaying() {
  const id = Player.currentTrackId;
  if (!id) { window.Toast?.info?.('Nothing is playing.'); return; }
  if (_viewLoading()) { window.Toast?.info?.('Still loading this view \u2014 try again in a moment.'); return; }
  let idx = -1;
  if (currentTracks && typeof currentTracks.findIndex === 'function') {
    idx = currentTracks.findIndex(t => t && t.id === id);
  }
  if (idx < 0) { window.Toast?.info?.('The playing track isn’t in this list.'); return; }
  _focusAndPulse(idx);
}

// Put the keyboard focus on row ``idx``, centre it and pulse it.
function _focusAndPulse(idx) {
  _focusedIdx = idx;
  // Center the row in the viewport (renders the window synchronously).
  _trackVL.scrollToIndex(idx, 'center');
  _paintKbFocus();
  const r = _trackVL.rowFor(idx);
  if (r) {
    r.classList.add('locate-pulse');
    setTimeout(() => r.classList.remove('locate-pulse'), 1400);
  }
}

// The folder track ``t`` lies in, as the folder tree names it: a network
// share's ``root:/dir/file`` is ``root/dir`` there; a file at an archive's top
// is in the archive's folder, one in a folder inside it in ``archive.zip::dir``.
// '' when there is none (no path).
function _folderOfTrack(t) {
  let p = (t && t.path) || '';
  if (!p) return '';
  const scheme = p.indexOf('://');
  if (scheme > 0) {
    const cut = p.indexOf(':/', scheme + 3);       // (the share root's end)
    if (cut > 0) p = p.slice(0, cut) + (p[cut + 2] === '/' ? '' : '/') + p.slice(cut + 2);
  }
  const slash = p.lastIndexOf('/');
  return slash > 0 && slash > scheme + 2 ? p.slice(0, slash) : '';
}

// "Find folder": open the track's folder in the folder tree (each folder on
// the way expanded), show it, and focus + pulse the track's row in it — where
// a search result or a playlist entry lives.
async function _findInFolder(t) {
  const folder = _folderOfTrack(t);
  if (!folder) return;
  let shown = false;
  try { shown = await FolderTree.reveal(folder); } catch (_) { shown = false; }
  if (!shown) await showFolder(folder);           // (the tree doesn't reach it now: the list still does)
  if (_currentBrowsePath !== folder) return;      // (the listener went elsewhere meanwhile)
  const idx = typeof currentTracks?.findIndex === 'function'
    ? currentTracks.findIndex((x) => x && x.id === t.id) : -1;
  if (idx >= 0) _focusAndPulse(idx);
  else if (t.duplicate_group_id) {
    const msg = 'This copy isn’t listed in its folder — a better copy of it may sit next to it '
      + '(Settings › Library options › Hide duplicates when browsing folders).';
    if (isAdminNow()) {
      window.Toast?.action?.(msg, 'Open Library options',
        () => openSettings('library-options', 'setting-dedup-folders'));
    } else window.Toast?.info?.(msg);
  } else window.Toast?.info?.('The track isn’t listed in its folder.');
}

function playFrom(idx, o = {}) {
  _cancelLinkNav();                          // (a pending artist/album link click: the row plays)
  const explicit = o.explicit !== false;     // false: "Play all" — an unplayable first row is skipped, not reported-and-left
  // A view that is only PART of a larger result set (windowed store, capped
  // drill-down / search) hands the player a small window plus its queue source;
  // the player then extends the queue itself — forwards through the list, or
  // through a seeded shuffle of the WHOLE set when shuffle is on.  (It used to
  // get a fixed 500-row slice and nothing else, so shuffle only ever picked
  // inside those 500 and sequential play looped back after them.)
  const src = _viewQueueSource;
  if (currentTracks && currentTracks._isWindowedStore) {
    const slice = currentTracks.loadedSliceFrom(idx, QUEUE_WINDOW);
    if (slice.length) {
      // (false / a promise: "Play all" over rows that can't play — see Player.setQueue)
      const r = Player.setQueue(slice, 0, src ? { source: { ...src, offset: idx }, explicit } : { explicit });
      return r === undefined ? true : r;
    }
    // Row not in memory (chunk evicted, or never scrolled to — e.g. "Play all"
    // after scrolling deep): fetch the window straight from the source instead
    // of silently doing nothing.
    if (src && src.ordered) {
      return Player.playSource(src, { offset: idx, explicit }).then((ok) => {
        // (Every track from here offline: the player's 'offlinequeue' says so.)
        if (ok === false && !Player.lastStartAllOffline) {
          window.Toast?.error?.('Couldn\u2019t start playback \u2014 try again.');
          return null;                               // (said so: callers stay quiet)
        }
        return ok;                                   // null = superseded by a newer click: not an error
      });
    } else {
      currentTracks.ensureRange(idx, idx + QUEUE_WINDOW);
      window.Toast?.info?.('Still loading this view \u2014 try again in a moment.');
    }
    return null;                                     // (said so)
  }
  // Capped list the server can page in this very order (a drill-down as fetched,
  // row index = server offset): same small window as above — not 2,000 rows in the
  // queue panel and in localStorage.
  if (src && src.ordered) {
    const r = Player.setQueue(currentTracks.slice(idx, idx + QUEUE_WINDOW), 0,
                              { source: { ...src, offset: idx }, explicit });
    return r === undefined ? true : r;
  }
  // Otherwise the queue IS the list.  A capped list without an ordered endpoint
  // (search, client-sorted) still carries its source so SHUFFLE reaches every match.
  const r = Player.setQueue(currentTracks, idx, src ? { source: { ...src, offset: 0 }, explicit } : { explicit });
  return r === undefined ? true : r;
}

// ── Sort persistence — save/restore sort column + direction ──────────────────
function _saveSortState() {
  if (sortKey) {
    localStorage.setItem('sb_sort_key', sortKey);
    localStorage.setItem('sb_sort_asc', sortAsc ? '1' : '0');
  }
}

function _updateAriaSort(activeTh, asc) {
  document.querySelectorAll('th[data-sort]').forEach(t => {
    if (!t.dataset.sort) return;
    if (t === activeTh) {
      t.setAttribute('aria-sort', asc ? 'ascending' : 'descending');
    } else {
      t.setAttribute('aria-sort', 'none');
    }
  });
}

function _restoreSortState() {
  const key = localStorage.getItem('sb_sort_key');
  const asc = localStorage.getItem('sb_sort_asc');
  // Default state: every sortable header advertises "none" so screen
  // readers don't claim a column is sorted before the user clicks.
  document.querySelectorAll('th[data-sort]').forEach(t => {
    if (t.dataset.sort) t.setAttribute('aria-sort', 'none');
  });
  // Restore the persisted sort STATE (sortKey/sortAsc) only — do NOT paint the
  // header arrow here.  restoreFullHeader() runs for every flat track view
  // (search, drills, smart, duplicates, format), but only showAll() actually
  // re-applies the persisted sort to the data.  Painting the arrow here would
  // show e.g. a "Year ↑" indicator over a Most-Played list ordered by play
  // count — a lying indicator.  The view that honors the sort paints it via
  // _paintSortIndicator().
  if (key) {
    sortKey = key;
    sortAsc = asc !== '0';
  }
}

// Paint the sort arrow (+ aria) for the CURRENT sortKey/sortAsc.  Called only by
// the view that genuinely renders the data in that order (showAll), never by the
// shared restoreFullHeader — see _restoreSortState.
function _paintSortIndicator() {
  if (!sortKey) return;
  const th = document.querySelector(`th[data-sort="${sortKey}"]`);
  if (th) {
    th.classList.add('sorted', sortAsc ? 'sorted-asc' : 'sorted-desc');
    _updateAriaSort(th, sortAsc);
    _updateAzRail();                  // (the rail follows the order the list really has)
  }
}

// ── Sorting ────────────────────────────────────────────────────────────────────
// [list-sort:begin] — tests/js/list_sort.test.mjs and tests/test_list_sort_parity.py run this region as is
// A list sorted in the browser (a small All Tracks, a small folder or format
// list, a search's Track / Location sort) is in EXACTLY the order the server's
// sorted indexes give a large All Tracks and a search (store.py _SORTED_SPECS):
// the same key per column, ties broken by the track id, descending = ascending
// reversed.  Text columns: trimmed (Python's whitespace), lower-cased, compared
// by code point, a blank value after every other one (U+FFFF).  Year / Duration:
// the number (a numeric string as its number; a YYYYMMDD year as its year),
// no value after every number.  Track (disc, then track number) and Location
// (the path) have no server index: the same rule — Track by disc then number
// with no track number last, Location as text.
const _SORT_BLANK = '\uffff';
const _SORT_NONE = Infinity;
const _PY_SPACE_RE = /^[\t\n\v\f\r\x1c-\x20\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+|[\t\n\v\f\r\x1c-\x20\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+$/g;
const _PY_FLOAT_RE = /^[+-]?(?:(?:\d(?:_?\d)*)(?:\.(?:\d(?:_?\d)*)?)?|\.\d(?:_?\d)*)(?:[eE][+-]?\d(?:_?\d)*)?$/;
const _PY_NONFINITE_RE = /^[+-]?(?:inf|infinity|nan)$/i;

// A text key (store.py _lex_key).
function _lexKey(v) {
  if (!v) return _SORT_BLANK;                                            // ((v or "") — None, "", 0)
  const s = String(v).replace(_PY_SPACE_RE, '').toLowerCase();
  return s || _SORT_BLANK;
}
// A raw value as a number key (store.py _num_key): a number as it is, a numeric
// string as its number, anything else — no value.
function _numKey(v) {
  if (typeof v === 'number') return Number.isFinite(v) ? v : _SORT_NONE;
  if (typeof v === 'boolean') return v ? 1 : 0;
  if (typeof v === 'string') {
    const s = v.replace(_PY_SPACE_RE, '');
    if (_PY_NONFINITE_RE.test(s) || !_PY_FLOAT_RE.test(s)) return _SORT_NONE;
    const f = Number(s.replace(/_/g, ''));
    return Number.isFinite(f) ? f : _SORT_NONE;
  }
  return _SORT_NONE;
}
function _yearKey(v) {
  const y = _numKey(v);
  return (Number.isInteger(y) && y > 9999) ? Math.floor(y / 10000) : y;   // (normalise_year)
}
function _durationKey(v) {
  const d = _numKey(v);
  return d ? d : _SORT_NONE;                                            // (0: no length)
}
function _trackNoKey(t) {
  const n = _numKey(t.track_number);
  if (n === _SORT_NONE) return [_SORT_NONE, _SORT_NONE];
  const d = _numKey(t.disc_number);
  return [d === _SORT_NONE ? 0 : d, n];
}
const _SORT_KEY_OF = {
  title:        (t) => _lexKey(t.title),
  artist:       (t) => _lexKey(t.artist),
  album_artist: (t) => _lexKey(t.album_artist),
  album:        (t) => _lexKey(t.album),
  format:       (t) => _lexKey(t.format),
  path:         (t) => _lexKey(t.path),
  year:         (t) => _yearKey(t.year),
  duration:     (t) => _durationKey(t.duration),
  bpm:          (t) => _numKey(t.bpm),
  added:        (t) => { const a = _numKey(t.added_at); return a && a !== _SORT_NONE ? a : 0; },
  track_number: _trackNoKey,
};
// Python's str order (by code point): UTF-16 units compare the same except a
// surrogate (a character past U+FFFF) against U+E000–U+FFFF.
function _cmpStr(a, b) {
  if (a === b) return 0;
  const n = a.length < b.length ? a.length : b.length;
  for (let i = 0; i < n; i++) {
    let x = a.charCodeAt(i), y = b.charCodeAt(i);
    if (x !== y) {
      if (x >= 0xD800 && y >= 0xD800) {
        x = x >= 0xE000 ? x - 0x800 : x + 0x2000;
        y = y >= 0xE000 ? y - 0x800 : y + 0x2000;
      }
      return x < y ? -1 : 1;
    }
  }
  return a.length < b.length ? -1 : a.length > b.length ? 1 : 0;
}
function _cmpKey(a, b) {
  if (typeof a === 'string') return _cmpStr(a, b);
  if (Array.isArray(a)) {
    for (let i = 0; i < a.length; i++) { const c = _cmpKey(a[i], b[i]); if (c) return c; }
    return 0;
  }
  return a < b ? -1 : a > b ? 1 : 0;
}
// ``rows`` sorted by column ``key`` (a copy; ``asc`` false: the exact reverse).
// An unknown key leaves the order as it is.
function _sortRows(rows, key, asc = true) {
  const keyOf = _SORT_KEY_OF[key];
  if (!keyOf) return [...rows];
  const dec = rows.map((t) => [keyOf(t), String(t.id ?? ''), t]);
  const dir = asc ? 1 : -1;
  dec.sort((a, b) => dir * (_cmpKey(a[0], b[0]) || _cmpStr(a[1], b[1])));
  return dec.map((d) => d[2]);
}
// [list-sort:end]

// Shared sort-click handler — wired here for the initial header render,
// and re-wired by ``restoreFullHeader()`` after a header-rebuild (group
// view / duplicates view exit).  Hoisted into a function so the two
// attach sites can't drift.
function _onSortHeaderClick(th) {
  if (_colResizeSuppressClick) return;   // the click ending a column-resize drag
  const key = th.dataset.sort;
  if (_searchCtx) { _onSearchSortClick(th, key); return; }   // (the whole result set, on the server)

  // Windowed mode: the loaded chunks cover ~20K of N rows, so an in-memory sort
  // would lie about positions outside the loaded window.  We round-trip to the
  // backend, which has pre-computed sorted indexes per column (store.py
  // _SORT_INDEX_MAP) — and sorts a drill by Track / Location too
  // (DRILL_SORT_KEYS).  Keys it can't sort a list by (track_number, path
  // outside a drill) — bail with an explanation FIRST, before touching sort
  // state or header classes, so a non-sortable column doesn't paint a phantom
  // sort arrow (nor clear the real active sort's indicator).
  // Bail FIRST (before touching sort state or header classes) for windowed views
  // that can't be server-sorted, so we don't paint a phantom arrow or clobber the
  // real active sort:
  //   • keys with no backend sort for this list (track_number, path outside a drill), OR
  //   • a FOLDER windowed store — its rows come from /api/fstree, not /api/tracks,
  //     so routing through _rebuildWindowedStore would refetch the WHOLE library
  //     and replace the folder with it.  (Small folders use the in-memory path
  //     below and DO sort correctly.)
  const inFolder = !!(isInFolderView && isInFolderView());
  const serverKeys = currentTracks && currentTracks._drillKey ? DRILL_SORT_KEYS : WINDOWED_SORT_KEYS;
  if (currentTracks && currentTracks._isWindowedStore
      && (!serverKeys.has(key) || inFolder)) {
    if (window.Toast?.info) {
      window.Toast.info(inFolder
        ? 'Sorting isn’t available in a large folder view yet — open it from All Tracks to sort.'
        : currentTracks._drillKey
          ? `Sort by ${({ track_number: 'track', path: 'location' })[key] || key.replace('_', ' ')} isn’t available in a list of more than ${DRILL_ARRAY_MAX.toLocaleString()} tracks.`
          : `Sort by ${key.replace('_', ' ')} isn't available in the full-library view yet.`);
    }
    return;
  }

  // A sort re-renders the CURRENT view reordered — it does NOT change which view
  // we're on.  Capture the All-Tracks flag so we can restore it after the render
  // (both _rebuildWindowedStore→renderTracks and the in-memory renderTracks clear
  // it), or a *sorted* All-Tracks view would silently stop receiving the
  // post-scan in-place refresh (isInAllTracksView would read false).
  const wasAllTracks = _viewIsAllTracks;
  if (_viewLoading()) return;              // nothing to sort yet (would flash "No tracks found")
  // (an exact drill stays the view: its reload and Back open it in the new order)
  const reload = _viewReload && _viewReload.resort ? _viewReload : null;
  const keepDrill = () => {
    if (!reload) return;
    const sort = { key: sortKey, asc: sortAsc };
    _setViewReload(reload.key, () => reload.resort(sort), { resort: reload.resort });
    if (reload.scoped && _viewReload) _viewReload.scoped = true;    // (it still follows the View)
  };

  if (sortKey === key) sortAsc = !sortAsc; else { sortKey = key; sortAsc = true; }
  document.querySelectorAll('th[data-sort]').forEach(t => {
    t.classList.remove('sorted', 'sorted-asc', 'sorted-desc');
  });
  th.classList.add('sorted', sortAsc ? 'sorted-asc' : 'sorted-desc');
  _updateAriaSort(th, sortAsc);
  _saveSortState();

  if (currentTracks && currentTracks._isWindowedStore) {
    const total = currentTracks._total;
    const drillKey = currentTracks._drillKey;
    _rebuildWindowedStore(total, key, sortAsc ? 'asc' : 'desc');
    if (drillKey) currentTracks._drillKey = drillKey;
    _viewIsAllTracks = wasAllTracks;
    keepDrill();
    return;
  }

  // Small-library path: client-side sort over the full in-memory array.
  const keepSrc = _viewQueueSource;
  const sorted = _sortRows(currentTracks, sortKey, sortAsc);
  // (the same list sorted: the panel over it stays — a composer's page, the
  // compo winners' keys — and opens again as it was)
  const panelReopen = scenePanel && !scenePanel.hidden ? _scenePanelReopen : undefined;
  _scenePanelKeepNext = panelReopen !== undefined;
  renderTracks(sorted);
  if (panelReopen !== undefined) _scenePanelReopen = panelReopen;
  _viewIsAllTracks = wasAllTracks;
  keepDrill();
  // A capped list sorted in the browser no longer matches the server's page
  // order, so sequential extension is off — shuffle still covers the whole set.
  if (keepSrc) _viewQueueSource = { ...keepSrc, ordered: null };
}

document.querySelectorAll('#track-table th[data-sort]').forEach(th => {
  // Skip non-sortable columns (#, ★) — they have data-sort="" purely as a
  // marker, but clicking them should be a no-op and they shouldn't look
  // sortable to assistive tech.
  if (!th.dataset.sort) return;
  th.addEventListener('click', () => _onSortHeaderClick(th));
});

// ── Table header helpers ───────────────────────────────────────────────────────
const trackTableHead = document.querySelector('#track-table thead tr');
const FULL_HEADERS = `
  <th class="col-num">#</th>
  <th class="col-cover" aria-label="Cover"></th>
  <th class="col-title"        data-sort="title"        aria-sort="none">Title</th>
  <th class="col-album-artist" data-sort="album_artist" aria-sort="none"><span class="th-full">Album Artist</span><span class="th-short">Alb. Artist</span></th>
  <th class="col-artist"       data-sort="artist"       aria-sort="none">Artist</th>
  <th class="col-album"        data-sort="album"        aria-sort="none">Album</th>
  <th class="col-compo"        title="The party competition — its place in it (Demozoo)">Compo</th>
  <th class="col-track"        data-sort="track_number" aria-sort="none">Track</th>
  <th class="col-year"         data-sort="year"         aria-sort="none">Year</th>
  <th class="col-dur"          data-sort="duration"     aria-sort="none"><span class="th-full">Duration</span><span class="th-short">Time</span></th>
  <th class="col-format"       data-sort="format"       aria-sort="none">Type</th>
  <th class="col-location"     data-sort="path"         aria-sort="none">Location</th>
  <th class="col-rating">★</th>`.trim();

function setGroupHeader(label) {
  // Leaving All Tracks AND any folder view the instant a group view is entered —
  // clear both "which view am I on" flags SYNCHRONOUSLY (before this view's async
  // data load) so a background _refreshMainAfterScan can't see a stale
  // isInAllTracksView()/isInFolderView()===true mid-fetch and fire showAll() /
  // refreshCurrentFolderInPlace(), which would clobber the group nav just made.
  // showAlbums is the only group view that doesn't also call hideBrowseHeader at
  // entry, so without the path clear here a folder→Albums nav could be repainted
  // with the old folder's tracks by its in-flight background scan.
  _viewIsAllTracks = false;
  _currentBrowsePath = null;
  _viewReload = null;          // the view entering records its own reload once rendered
  // Hide the PREVIOUS group view's filter bar synchronously on entering a new
  // group view, so it doesn't linger through this view's async data load —
  // navigating e.g. Scene groups → Genres used to keep the stale "Filter scene
  // groups…" bar on screen for the whole fetch.  renderGroupList re-shows it
  // with this view's own label + count once the data lands.
  if (groupFilterBar) { groupFilterBar.hidden = true; if (groupFilterInput) groupFilterInput.value = ''; }
  _sceneTab = null;            // (showFacet sets it again for a Scene list)
  if (_genreToggleBtn) _genreToggleBtn.hidden = true;   // (showGenres shows it again)
  _hideGenreNamesSwitch();                              // (…and this one)
  _groupSortNext = null;                                // (a list with a menu names it again)
  _hideScenePanel();           // (a group list has no panel over it)
  if (!trackTableHead) return;
  // Same two cells as the group rows below (_makeGroupRow): the label sits right
  // above the names and the count column has a fixed width, instead of one
  // 12-column cell over rows that began with empty number + cover columns.
  trackTableHead.innerHTML = `<th class="group-name" colspan="12" style="font-weight:600;padding:6px 10px">${esc(label)}</th>`
    + '<th class="group-count" aria-label="Count"></th>';
}

// Rebuild the full sortable track-table header (FULL_HEADERS + fresh sort
// listeners + column visibility/resize).  Paints NO sort arrow (the view that
// re-applies the sort paints it) and does NOT clear the folder path — so both a
// non-folder view (via restoreFullHeader) and a folder view (via showFolder) can
// present the same clean, sortable columns instead of inheriting a stale arrow
// or a group colspan header from whatever view came before.
function _rebuildTrackHeader() {
  if (!trackTableHead) return;
  trackTableHead.innerHTML = FULL_HEADERS;
  // Re-attach sort listeners after rebuilding the header.  Uses the same
  // ``_onSortHeaderClick`` as the initial wire-up — single source of truth so
  // the two attach sites can't drift on what counts as a sortable header click.
  trackTableHead.querySelectorAll('th[data-sort]').forEach(th => {
    if (!th.dataset.sort) return;
    th.addEventListener('click', () => _onSortHeaderClick(th));
  });
  _applyColVisibility();
  _initColResize();
}

// ``keepHeader``: an in-place refresh of a view that already shows the full
// header (showAll({quiet})) — the header, its sort arrow and column widths stay
// as they are (no rebuild: the arrow would blink out until the rows land).
function restoreFullHeader({ keepHeader = false } = {}) {
  _dupViewActive = false;  // leaving duplicates view — restore user column prefs
  // Leaving folder context: every non-folder flat-track view (All Tracks, drills,
  // smart views, duplicates, "Go to artist/album" pivots, search results) calls
  // restoreFullHeader, while showFolder does NOT — so this is the one place that
  // reliably clears the folder path.  Without it, navigating folder → Most Played
  // (or a pivot) left _currentBrowsePath set, so isInFolderView() stayed true and
  // a post-scan refresh yanked the user back into the old folder.
  _currentBrowsePath = null;
  // Same reasoning for the All-Tracks flag: a drill / "Go to artist/album" pivot
  // launched FROM All Tracks would otherwise leave _viewIsAllTracks true across its
  // fetch, so a non-silent scan completion would fire showAll() and yank the user
  // back to All Tracks.  showAll re-asserts the flag true after its own render, so
  // clearing it here (before that) is safe.
  _viewIsAllTracks = false;
  _viewReload = null;          // (see reloadCurrentView)
  if (!keepHeader) _hideScenePanel();     // (a view that wants it shows it again)
  if (keepHeader && trackTableHead && trackTableHead.querySelector('th[data-sort]')) return;
  _rebuildTrackHeader();
  _restoreSortState();  // restore sortKey/sortAsc STATE + aria baseline (no paint)
}

// ── Column visibility ──────────────────────────────────────────────────────────
// Sets the spacer rows' span to the columns on screen; true when it changed.
// The stylesheet hides columns too (the narrow-window @media rules), so the
// count is read from the header cells' computed display — a span counting
// those columns left empty ones that took their share of a phone's row.
// ``fallback`` (the hide-col-* count) serves a header without column cells
// (a group list's one-cell header).
function _syncSpacerSpan(table, fallback) {
  const ths = table.querySelectorAll('thead th[class*="col-"]');
  let shown = 0;
  for (const th of ths) if (getComputedStyle(th).display !== 'none') shown++;
  if (!shown) shown = fallback;
  if (shown === _spacerSpan) return false;
  _spacerSpan = shown;
  for (const td of table.querySelectorAll('tr.vs-spacer > td')) td.colSpan = shown;
  return true;
}
// A window resize can cross a breakpoint that hides / shows columns.
let _spanSyncRaf = 0;
window.addEventListener('resize', () => {
  if (_spanSyncRaf) return;
  _spanSyncRaf = requestAnimationFrame(() => {
    _spanSyncRaf = 0;
    const table = document.getElementById('track-table');
    if (!table || !_syncSpacerSpan(table, _spacerSpan)) return;
    _measureThead();
    _trackVL.remeasure();
    _groupVL.remeasure();
  });
});

function _applyColVisibility() {
  // Toggle ``hide-col-*`` classes on the table CONTAINER (12 class writes on one
  // element) instead of scanning + inline-styling every ``.col-*`` cell in the
  // table.  Static CSS (``#track-table.hide-col-x .col-x{display:none}``) then
  // hides descendants, so freshly-pooled virtual-scroll rows inherit the state
  // automatically — no per-frame re-scan.  (Was called every _vsRender frame:
  // 12 full-subtree querySelectorAll ~60×/s on the fling hot path.)
  const table = document.getElementById('track-table');
  if (!table) return;
  let changed = false, shown = 0;
  ALL_COLS.forEach(cls => {
    // In duplicates view, force Location column visible regardless of user prefs.
    const hidden = cls === 'col-compo' ? _compoColHidden()
      : (cls === 'col-location' && _dupViewActive) ? false : (_hiddenCols.has(cls) || _emptyCols.has(cls));
    if (!hidden) shown++;
    if (table.classList.contains('hide-' + cls) !== hidden) {
      table.classList.toggle('hide-' + cls, hidden);
      changed = true;
    }
  });
  if (_syncSpacerSpan(table, shown)) changed = true;
  // A hidden / shown column (the cover above all) changes the row height.
  if (changed) {
    _measureThead();
    _trackVL.remeasure();
    _groupVL.remeasure();
  }
}

// Context menu for column show/hide
const _colMenu = document.createElement('div');
_colMenu.id = 'col-ctx-menu';
_colMenu.style.cssText = 'position:fixed;z-index:999;background:var(--bg3);border:1px solid var(--border-bright);border-radius:8px;padding:6px 0;min-width:160px;display:none;box-shadow:var(--glass-shadow)';
document.body.appendChild(_colMenu);

function _showColMenu(x, y) {
  // (a column left out because it is empty in this list can't be shown here)
  _colMenu.innerHTML = ALL_COLS.map(cls => {
    const empty = _emptyCols.has(cls);
    const shown = cls === 'col-compo' ? !_compoColHidden() : !(_hiddenCols.has(cls) || empty);
    return `
    <label style="display:flex;align-items:center;gap:8px;padding:5px 14px;cursor:${empty ? 'default' : 'pointer'};font-size:var(--fs-12-5, 12.5px);color:var(--${empty ? 'text2' : 'text1'});white-space:nowrap"${empty ? ' title="Empty in this list"' : ''}>
      <input type="checkbox" data-col="${cls}" ${shown ? 'checked' : ''}${empty ? ' disabled' : ''}>
      ${COL_LABELS[cls]}${empty ? ' <span style="font-size:11px">(empty here)</span>' : ''}
    </label>`;
  }).join('');
  _colMenu.querySelectorAll('input').forEach(cb => {
    cb.addEventListener('change', () => {
      if (cb.dataset.col === 'col-compo') {
        // (on: automatic where this list has compos, else shown everywhere;
        // off: hidden everywhere)
        const v = !cb.checked ? 'off' : (_compoHas && _compoPref() !== 'on' ? 'auto' : 'on');
        try { localStorage.setItem(COMPO_COL_KEY, v); } catch (_) { /* private mode */ }
        _applyColVisibility();
        return;
      }
      if (cb.checked) _hiddenCols.delete(cb.dataset.col);
      else _hiddenCols.add(cb.dataset.col);
      localStorage.setItem('sb_hidden_cols', JSON.stringify([..._hiddenCols]));
      _applyColVisibility();
    });
  });
  _colMenu.style.left = x + 'px';
  _colMenu.style.top  = y + 'px';
  _colMenu.style.display = 'block';
}

document.addEventListener('click', () => { _colMenu.style.display = 'none'; });

// Attach right-click to header
if (trackTableHead) {
  trackTableHead.addEventListener('contextmenu', (e) => {
    e.preventDefault();
    _showColMenu(e.clientX, e.clientY);
  });
}

// ── Column resize ──────────────────────────────────────────────────────────────
// True from a resize-handle mousedown until just after its mouseup, so the
// click that ends a drag (it lands on the <th> when the pointer stays inside it)
// doesn't also toggle that column's sort.
let _colResizeSuppressClick = false;

function _initColResize() {
  // (The table stays ``table-layout: fixed`` — the header cells' widths, incl. a
  // dragged px width, set the columns, and long cell text ellipsises instead of
  // widening the table past the pane.  ``auto`` let one long artist stretch it.)
  const ths = trackTableHead.querySelectorAll('th');
  ths.forEach((th, idx) => {
    if (idx === ths.length - 1) return; // skip last col
    // Remove old handle if present
    th.querySelector('.col-resize-handle')?.remove();
    const handle = document.createElement('div');
    handle.className = 'col-resize-handle';
    th.style.position = 'relative';
    th.appendChild(handle);

    let startX = 0, startW = 0;
    handle.addEventListener('mousedown', (e) => {
      if (e.button !== 0) return;          // primary button only
      _colResizeSuppressClick = true;
      startX = e.clientX;
      startW = th.offsetWidth;
      e.preventDefault();
      e.stopPropagation();
      const onMove = (me) => {
        // The mouseup was lost (window switch / dialog mid-drag): end the drag
        // here instead of letting the column follow an unpressed pointer.
        if (me.buttons === 0) { onUp(); return; }
        const newW = Math.max(40, startW + me.clientX - startX);
        th.style.width = newW + 'px';
      };
      const onUp = () => {
        document.removeEventListener('mousemove', onMove);
        document.removeEventListener('mouseup', onUp);
        setTimeout(() => { _colResizeSuppressClick = false; }, 0);
        _saveColWidths();
      };
      document.addEventListener('mousemove', onMove);
      document.addEventListener('mouseup', onUp);
    });
  });
  _restoreColWidths();
}

// Kept by column (``{"col-title": "240px", …}``) — a column added later
// (Compo) moves no other column's width.  A list kept by position (before
// that) is left out.
function _saveColWidths() {
  const widths = {};
  for (const th of trackTableHead.querySelectorAll('th')) {
    const cls = [...th.classList].find((c) => c.startsWith('col-'));
    if (cls && th.style.width) widths[cls] = th.style.width;
  }
  localStorage.setItem('sb_col_widths', JSON.stringify(widths));
}

function _restoreColWidths() {
  try {
    const saved = JSON.parse(localStorage.getItem('sb_col_widths') || '{}');
    if (!saved || Array.isArray(saved)) return;
    for (const th of trackTableHead.querySelectorAll('th')) {
      const cls = [...th.classList].find((c) => c.startsWith('col-'));
      if (cls && saved[cls]) th.style.width = saved[cls];
    }
  } catch (_) {}
}

// Initialize resize on module load
_initColResize();

// ── Views ──────────────────────────────────────────────────────────────────────
function _hideGroupFilter() {
  browseFilterWrap.hidden = true;
  browseFilter.value = '';
  if (groupFilterBar) groupFilterBar.hidden = true;
  if (groupFilterInput) groupFilterInput.value = '';
}

// Sort keys the backend has a pre-computed index for — keys outside this
// set use legacy in-memory sort (which only works in non-windowed mode).
// Mirrors api/tracks.py _ALLOWED_SORT_KEYS exactly; if they drift the API
// silently falls back to default order, but the windowed UX will still
// behave correctly because the spinner shows for ANY remote re-fetch.
const WINDOWED_SORT_KEYS = new Set([
  'title', 'artist', 'album_artist', 'album',
  'year', 'duration', 'format',
]);

// ── All Tracks kept across visits ─────────────────────────────────────────────
// [alltracks-kept:begin] — tests/js/alltracks_kept.test.mjs runs this region as is
// The last All Tracks list (its windowed store, or the array of a library of
// up to 5,000 tracks) stays in hand when another view opens, with what it was
// read at: the library generation of the count that sized it (the server's
// ``X-SB-Lib-Gen`` — it moves with every scan, tag edit, removal, learnt length
// and availability change the lists follow, and with a restricted account's
// access), the availability state (/api/library/availability — in Mark mode a
// drive or share going away moves no generation: the offline marks are added
// to the rows as they are served; playback-problem marks too), the sort, the
// total and the account.  Coming back to All Tracks with every one of them
// unchanged puts the same list back and reads no rows; anything else reads it
// anew.  Each chunk the store loads must have been served at that generation
// (a chunk read after a change makes the list a mix: read anew), and the
// availability state is read before the rows are (rows older than it could
// carry marks it no longer describes).  The kept list is dropped when another
// account signs in and when availability or playback-problem marks change; a
// list read while a drop happened is not kept.  A value written to tracks live
// (an edit, a problem mark, a learnt length) lands on the kept rows as on the
// rows on screen.
let _allKept = null;   // { list, shown, gen, avail, total, sortBy, sortOrder, user }
let _allDrops = 0;     // drops so far: a read that began before one is not kept
const _allChunkGens = new WeakMap();   // windowed store → Set of the generations its chunks were served at

function _noteChunkGen(store, gen) {
  let seen = _allChunkGens.get(store);
  if (!seen) _allChunkGens.set(store, (seen = new Set()));
  seen.add(gen || '');
}

// Keep ``rec`` (``list``: the rows read; ``shown``: the list rendered from
// them — the same store, or the array sorted in memory) — only with a known
// generation and availability state, and only when nothing was dropped since
// the read began (``drops``: _allDrops then).
function _keepAllTracks(rec, drops) {
  _allKept = rec && rec.list && rec.gen && rec.avail && drops === _allDrops ? rec : null;
}

// The kept list when it was read at exactly ``key`` (null: read anew).
function _keptAllTracksFor(key) {
  const k = _allKept;
  if (!k || !key || !key.gen || !key.avail) return null;
  if (k.gen !== key.gen || k.avail !== key.avail || k.total !== key.total
      || k.sortBy !== key.sortBy || k.sortOrder !== key.sortOrder || k.user !== key.user
      || k.scope !== key.scope) return null;
  if (k.list._isWindowedStore) {
    for (const g of _allChunkGens.get(k.list) || []) if (g !== k.gen) return null;
  }
  return k;
}

function _dropKeptAllTracks() { _allKept = null; _allDrops++; }

// A value written to track ``id`` live (``apply(row)`` writes it): the list on
// screen takes it from its writer; a kept list off screen takes it here.
// (A windowed store's evicted chunk is read anew when it's wanted.)
function _liveWriteToRows(id, apply) {
  const k = _allKept;
  if (!k || !id || currentTracks === k.list || currentTracks === k.shown) return;
  const each = (t) => { if (t && t.id === id) apply(t); };
  if (k.list._isWindowedStore) { for (const arr of k.list._chunks.values()) arr.forEach(each); }
  else if (Array.isArray(k.list)) k.list.forEach(each);
}

// The availability state a list's offline / can't-play marks follow
// (null: unknown — nothing is kept or reused).
function _availKey() {
  return fetch('/api/library/availability')
    .then((r) => (r.ok ? r.json() : null))
    .then((j) => (j && typeof j.token === 'string'
      ? [j.mode, j.token, j.unplayable_mode, j.marks, j.removing].join('|') : null))
    .catch(() => null);
}

// The account the page is signed in as ('' when none is known).
function _accountKey() {
  const u = (typeof window !== 'undefined' && window.__sbAuth) ? window.__sbAuth.user : null;
  return u ? `${u.id || ''}\u0000${u.username || ''}\u0000${u.role || ''}` : '';
}
// [alltracks-kept:end]

// [alltracks-kept-events:begin]
// Another account signed in on this page: its list and its ratings are its own.
document.addEventListener('sb:user-changed', () => {
  _dropKeptAllTracks();
  _ratingsCache = {};
  try { _fetchVisibleRatings(); } catch (_) { /* no list yet */ }
});
// Playback-problem marks changed (anyone's): the rows' marks are served anew.
document.addEventListener('soniqboom:marks-changed', _dropKeptAllTracks);
// Tags changed by an admin action, or a page that missed a library change
// re-reads (app.js): the open All Tracks re-reads in place and keeps the new
// list; one off screen is read anew next time.
document.addEventListener('soniqboom:library-changed', () => { if (!_viewIsAllTracks) _dropKeptAllTracks(); });
// [alltracks-kept-events:end]

// ``quiet``: an in-place refresh of All Tracks (refreshAllTracksInPlace — not a
// view entry: the page stays on All Tracks, so the flag stays set) — the rows
// on screen stay up while the data is read again, the new rows render at the
// same scroll offset, and a failed read keeps what is on screen.  Resolves to
// 'superseded' when a newer render took over meanwhile.
async function showAll({ quiet = false } = {}) {
  const _gen = ++_browseNavGen;
  if (!quiet) _noteRoute('all');
  hideBrowseHeader();
  setBrowseHeader('All Tracks', null);      // Play all / Shuffle, no Back (root view)
  _hideGroupFilter();
  _hideGridToggle();
  restoreFullHeader({ keepHeader: quiet });
  if (quiet) _viewIsAllTracks = true;       // (restoreFullHeader cleared it; we never left)
  else _showSkeletonRows();
  _windowedFilter = null;          // plain All-Tracks view (no format filter; the View's q below)
  _windowedLabel = null;
  const limit = 5000;
  // Probe the real total first.  Cheap (one count() in the store) and
  // tells us whether to use the simple-array path (small libraries) or
  // the windowed-store path (large libraries) without round-tripping
  // 5000 rows we may not even render.
  let total = 0, libGen = null;
  // (what a kept list must have been read at: the availability state, read
  // beside the count — before any row is — and nothing dropped meanwhile)
  const drops = _allDrops;
  const availP = _availKey();
  // The View (My music / Online / All): the list, its count, its pages and
  // its shuffle ask with the scope's ``q`` (none for Everything).
  const scope = await ViewScope.ready();
  if (_gen !== _browseNavGen) return 'superseded';
  _noteScopedEntry(_gen, () => showAll());
  const sp = scopeTrackParams({}, scope);
  _windowedFilter = sp.q ? { q: sp.q } : null;
  try {
    // Size the list from ``visible``, not the raw ``count``: with "hide
    // duplicates" on, /tracks only serves primaries, and a store sized from the
    // raw total ends in thousands of rows that can never load.
    const { data: { count, visible }, gen } = await APIgen('/tracks/count', sp);
    total = Number(visible ?? count) || 0;
    libGen = gen;
    if (scope === 'all') _libEmpty = total === 0;
  } catch {
    if (quiet) return _gen === _browseNavGen ? 'failed' : 'superseded';   // keep the rows on screen
    /* fall through to legacy path */
  }
  const avail = await availP;      // (in parallel with the count: no extra round trip)
  if (_gen !== _browseNavGen) return 'superseded';   // a newer view was requested while probing the count
  const keyOf = (sortBy, sortOrder) => ({ gen: libGen, avail, total, sortBy, sortOrder, user: _accountKey(), scope });

  if (total > limit) {
    // Pick up persisted sort state so the windowed view comes back the
    // same way the user left it.  ``sortKey`` and ``sortAsc`` are the
    // module-level state already restored by ``_restoreSortState()``
    // (called inside restoreFullHeader above).  Only keys the backend
    // can drive get honoured — others would silently fall back to
    // default order in the API; better to skip the round-trip and stay
    // on the default explicitly.
    const sortBy    = (sortKey && WINDOWED_SORT_KEYS.has(sortKey)) ? sortKey : null;
    const sortOrder = sortBy ? (sortAsc ? 'asc' : 'desc') : null;
    const key = keyOf(sortBy, sortOrder);
    const kept = quiet ? null : _keptAllTracksFor(key);
    if (kept && kept.list._isWindowedStore) {
      // The list as it was left, read at this very generation: no row is read again.
      _installWindowedStore(kept.list, total, sortBy, sortOrder);
    } else if (quiet && currentTracks && currentTracks._isWindowedStore) {
      // Load the rows on screen into the new store BEFORE it replaces the old
      // one, so the swap paints real rows (no loading shimmer); a failed read
      // keeps the old store.
      const store = _newAllTracksStore(total, sortBy, sortOrder);
      store.ensureRange(_vsStart, Math.min(total, Math.max(_vsEnd, _vsStart + 1)));
      await Promise.all([...store._pending.values()]);
      if (_gen !== _browseNavGen) return 'superseded';
      const first = Math.floor(_vsStart / CHUNK_SIZE), last = Math.floor(Math.max(_vsStart, _vsEnd - 1) / CHUNK_SIZE);
      for (let c = first; c <= Math.min(last, Math.ceil(total / CHUNK_SIZE) - 1); c++) {
        if (!store._chunks.has(c)) return 'failed';
      }
      // The user's place moves with the rows (renderTracks): load the rows it
      // moves to as well — the window after the shift and the selected rows —
      // so the swap still paints real rows.  (Best effort: a row that didn't
      // load is simply not selected any more.)
      const plan = _planListPlace(_currentListPlace(), _idIndex(store), total);
      const shift = plan.shift || 0;
      const want = new Set();
      const span = (a, b) => { for (let c = Math.floor(Math.max(0, a) / CHUNK_SIZE); c <= Math.floor(Math.max(0, Math.min(total, b) - 1) / CHUNK_SIZE); c++) want.add(c); };
      span(_vsStart + shift, _vsEnd + shift);
      for (const i of _selected) span(i + shift, i + shift + 1);
      if (_focusedIdx >= 0) span(_focusedIdx + shift, _focusedIdx + shift + 1);
      const missing = [...want].filter((c) => !store._chunks.has(c)).slice(0, MAX_CHUNKS - 2);
      if (missing.length) {
        missing.forEach((c) => store.ensureRange(c * CHUNK_SIZE, c * CHUNK_SIZE + 1));
        await Promise.all([...store._pending.values()]);
        if (_gen !== _browseNavGen) return 'superseded';
      }
      _installWindowedStore(store, total, sortBy, sortOrder, { keepScroll: true });
    } else {
      _rebuildWindowedStore(total, sortBy, sortOrder, { keepScroll: quiet });
    }
    if (currentTracks && currentTracks._isWindowedStore) _keepAllTracks({ list: currentTracks, shown: currentTracks, ...key }, drops);
    _viewIsAllTracks = true;        // re-assert after renderTracks(store) cleared it
    // Paint the sort arrow ONLY for a key the windowed store actually honors
    // (a WINDOWED_SORT_KEY).  A persisted track_number/path key leaves the store
    // in default order, so no arrow — restoreFullHeader no longer auto-paints it,
    // so there is nothing stale to clear here.
    if (sortBy) _paintSortIndicator();
    _updateNavBadge('all', total);  // exact total, no "+" needed
    return;
  }

  // Small-library path (≤ 5000): legacy single-fetch array — simpler,
  // no chunking overhead, no skeleton rows for unloaded slots.
  // (A quiet refresh that fails keeps the rows on screen.)
  // (The rows are kept in the server's order — any sort is applied in memory —
  // so a kept array is reused whatever the sort.)
  const key = keyOf(null, null);
  const kept = quiet ? null : _keptAllTracksFor(key);
  const read = kept && Array.isArray(kept.list) ? { data: kept.list, gen: libGen }
    : quiet
      ? await APIgen('/tracks', { limit, fields: 'list', ...sp }).catch(() => null)
      : await _viewData(_gen, APIgen('/tracks', { limit, fields: 'list', ...sp }), () => showAll());
  if (_gen !== _browseNavGen) return 'superseded';   // a newer view was requested while fetching the page
  const tracks = read && read.data;
  if (!tracks) return 'failed';         // failed: said so — or, quietly, the old rows stay
  // genuinely-empty library → offer the add-folder CTA (a narrowed View is
  // drawn only beside music of both kinds: its empty list is no empty library)
  _showAddFolderCta = (total === 0) && scope === 'all';
  // Apply the persisted sort in memory so the header arrow (painted by
  // _restoreSortState inside restoreFullHeader) matches the data.  The small-
  // library path renders a plain unsorted array from /tracks; the windowed path
  // sorts server-side, and this is its ≤5000-track equivalent.  Any key works
  // here (in-memory _sortRows), unlike the windowed WINDOWED_SORT_KEYS set.
  const rows = sortKey ? _sortRows(tracks, sortKey, sortAsc) : tracks;
  renderTracks(rows, { keepScroll: quiet });
  // (kept only when the rows were served at the generation the count was:
  // a change between the two makes the pair a mix)
  if (Array.isArray(tracks) && tracks.length < limit && read.gen === libGen) {
    _keepAllTracks({ list: tracks, shown: rows, ...key }, drops);
  } else {
    _keepAllTracks(null);
  }
  _viewIsAllTracks = true;             // re-assert after renderTracks cleared it
  if (sortKey) _paintSortIndicator();  // small path applies ANY key in memory → arrow is honest
  const truncated = tracks.length >= limit;
  _updateNavBadge('all', tracks.length, truncated);
  if (truncated) _refreshTrackCount();
}

// Build (or rebuild) the windowed store for the All Tracks view.  Sort
// re-application calls this with new sort params so the chunked fetcher
// requests pre-sorted pages from the backend instead of trying to sort the
// partial in-memory window (which would only sort the ~20K loaded rows,
// not all 267K).  Track-list container is scrolled to top so the user sees
// the fresh ordering from the start, and selection is cleared because the
// previous selection indexes refer to the old ordering.
function _rebuildWindowedStore(total, sortBy, sortOrder, { keepScroll = false } = {}) {
  _installWindowedStore(_newAllTracksStore(total, sortBy, sortOrder), total, sortBy, sortOrder, { keepScroll });
}

function _newAllTracksStore(total, sortBy, sortOrder) {
  const filter = _windowedFilter ? { ..._windowedFilter } : null;   // (this list's, kept with it)
  const store = createWindowedStore(
    total,
    (offset, lim) => {
      const params = { limit: lim, offset, fields: 'list' };   // (rows without what no list reads)
      if (sortBy)    params.sort  = sortBy;
      if (sortOrder) params.order = sortOrder;
      if (filter) Object.assign(params, filter);  // e.g. {format}, a drill's {genre}
      // (the generation each chunk was served at: a kept All Tracks list is
      // reused only when every chunk it holds was read at the same one)
      return APIgen('/tracks', params).then(({ data, gen }) => { _noteChunkGen(store, gen); return data; });
    },
    { sortBy, sortOrder },
  );
  // When a chunk lands, re-paint the visible window so the skeleton
  // rows we showed get replaced with real data.  ``_vsRender(true)``
  // forces the render even though _vsStart/_vsEnd didn't move.
  // Guard the repaint on the store still being the active view: a late chunk
  // from a windowed store the user (or a boot view-restore) has since navigated
  // away from must NOT overwrite the new view — this is what let a slow initial
  // All-Tracks chunk repaint tracks over a just-restored Scene-groups list.
  store.setOnChunkLoad(() => { if (currentTracks === store) _vsRender(true); });
  return store;
}

// ``keepScroll``: a quiet refresh — same scroll offset (see renderTracks).
function _installWindowedStore(store, total, sortBy, sortOrder, { keepScroll = false } = {}) {
  // Reset scroll + selection — the indexes the user was looking at no
  // longer point at the same tracks.  (An in-place refresh carries them over
  // by track id instead: renderTracks reads them before it resets them.)
  if (!keepScroll) {
    _selected.clear();
    _lastClickIdx = -1;
    _focusedIdx = -1;
  }
  const wrap = document.getElementById('track-list-wrap');
  if (wrap && !keepScroll) wrap.scrollTop = 0;
  renderTracks(store, { keepScroll });
  // The player pages this same list (same sort + filter) for sequential play, and
  // its seeded permutation for shuffle — across ALL ``total`` tracks.
  const viewParams = {};
  if (sortBy)    viewParams.sort  = sortBy;
  if (sortOrder) viewParams.order = sortOrder;
  if (_windowedFilter) Object.assign(viewParams, _windowedFilter);
  _viewQueueSource = {
    ordered: { url: '/api/tracks', params: viewParams },
    shuffle: { url: SHUFFLE_URL, params: _windowedFilter ? { ..._windowedFilter } : {} },
    total,
    label: _windowedLabel || (_windowedFilter?.format ? `Format: ${_windowedFilter.format}` : 'All Tracks'),
  };
}

async function showArtists() {
  const _gen = ++_browseNavGen;
  _noteRoute('artists');
  hideBrowseHeader();
  setGroupHeader('Artist');
  _hideGridToggle();
  _showSkeletonRows(12);
  const scope = await ViewScope.ready();
  if (_gen !== _browseNavGen) return;
  _noteScopedEntry(_gen, () => showArtists());
  const sort = readSort('artists');
  const artists = await _viewData(_gen, API('/library/artists', { ..._scopeQ(scope), ...sortParams('artists', sort) }), () => showArtists());
  if (!artists || _gen !== _browseNavGen) return;   // failed (said so), or superseded by a newer view while fetching
  _groupSortNext = { view: 'artists', sort, again: () => showArtists() };
  _updateNavBadge('artists', _navCount(artists));
  // (each drill's Back: this list as it was left — scroll, filter text)
  renderGroupList(artists, 'artist', 'count', 'Tracks', (item) => {
    const back = _backHere() || (() => showArtists());
    if (item.label || !item.artist) {
      showUntaggedTracks('artist', '[No Artist]', back, item.count);
    } else if (item.composer) {
      // (a scene musician — every spelling of his name in one row: his page)
      showComposer(item.composer, back);
    } else {
      showAlbums(item.artist, null, 'artist', back);
    }
  });
  _setViewReload('artists', () => showArtists());
}

async function showAlbumArtists() {
  const _gen = ++_browseNavGen;
  _noteRoute('album-artists');
  hideBrowseHeader();
  setGroupHeader('Album Artist');
  _hideGridToggle();
  _showSkeletonRows(12);
  const scope = await ViewScope.ready();
  if (_gen !== _browseNavGen) return;
  _noteScopedEntry(_gen, () => showAlbumArtists());
  const sort = readSort('album_artists');
  const albumArtists = await _viewData(_gen, API('/library/album-artists', { ..._scopeQ(scope), ...sortParams('album_artists', sort) }), () => showAlbumArtists());
  if (!albumArtists || _gen !== _browseNavGen) return;   // failed (said so), or superseded by a newer view while fetching
  _groupSortNext = { view: 'album_artists', sort, again: () => showAlbumArtists() };
  _updateNavBadge('album_artists', _navCount(albumArtists));
  renderGroupList(albumArtists, 'album_artist', 'count', 'Tracks', (item) => {
    const back = _backHere() || (() => showAlbumArtists());
    if (item.label || !item.album_artist) {
      // "[No Album Artist]" — show all untagged tracks directly
      showUntaggedTracks('album_artist', '[No Album Artist]', back, item.count);
    } else {
      showAlbums(null, item.album_artist, 'album_artist', back);
    }
  });
  _setViewReload('album-artists', () => showAlbumArtists());
}

// ``back``: the Back of an artist's albums (a return point to the list it was
// opened from); without it, the Artists / Album Artists list (``backView``).
async function showAlbums(artist = null, albumArtist = null, backView = null, back = null) {
  const _gen = ++_browseNavGen;
  _noteRoute(artist ? 'artist' : albumArtist ? 'album-artist' : 'albums', { name: artist || albumArtist });
  const params = {};
  if (artist) params.artist = artist;
  if (albumArtist) params.album_artist = albumArtist;
  setGroupHeader('Album');
  _showSkeletonRows(12);
  const forced = _drillScopeNext;                     // (_drillIn: opened from a track — whole)
  const again = () => _drillIn(forced, () => showAlbums(artist, albumArtist, backView, back));
  const scope = forced || await ViewScope.ready();
  if (_gen !== _browseNavGen) return;
  if (!forced) _noteScopedEntry(_gen, again);
  const sort = readSort('albums');
  Object.assign(params, _scopeQ(scope), sortParams('albums', sort, _albumSeed));
  const albums = await _viewData(_gen, API('/library/albums', params), again);
  if (!albums || _gen !== _browseNavGen) return;   // failed (said so), or superseded by a newer view while fetching
  const backFn = back || (backView === 'album_artist'
    ? () => showAlbumArtists()
    : backView === 'artist'
      ? () => showArtists()
      : null);
  // An artist / album-artist whose tracks carry no album tag yields zero album
  // groups — drilling in would dead-end on an "No tracks found" empty state even
  // though the artist HAS tracks (e.g. loose singles).  Fall back to the flat
  // track list for that artist so the drill is never a dead end.
  // (A "[No Album]" row alone is that same flat list.)
  if (albums.every((a) => a.label) && (artist || albumArtist)) {
    const fbBack = backFn || undefined;
    // (in place of this view, under its address: opened at it, it comes here again)
    if (artist) { _routeAs('keep', () => _drillIn(forced, () => showArtistTracks(artist, fbBack))); return; }
    if (albumArtist) { _routeAs('keep', () => _drillIn(forced, () => showAlbumArtistTracks(albumArtist, fbBack))); return; }
  }
  if (!artist && !albumArtist) _updateNavBadge('albums', _navCount(albums));
  const backLabel = artist || albumArtist || null;
  if (backLabel && backFn) {
    setBrowseHeader(backLabel, backFn, false);   // group/grid view — not a track list
  } else {
    hideBrowseHeader();
  }
  _groupSortNext = { view: 'albums', sort, again };
  // (an artist's albums opened whole — from a search — open whole: _drillIn)
  renderGroupList(albums, 'album', 'count', 'Tracks', (item) => _drillIn(forced, () => {
    // (Back: this list — or grid — as it was left)
    const backTo = _backHere() || again;
    if (item.label || !item.album) {
      // "[No Album]" — the tracks without an album tag (of this artist)
      _openNoAlbum(item, backTo);
    } else {
      showAlbumTracks(item.artist, item.album_artist, item.album, backTo);
    }
  }));
  _setViewReload(`albums\0${artist || ''}\0${albumArtist || ''}${forced ? '\0all' : ''}`, again);
}

// The albums of a name clicked as an album artist (a track list's Album Artist
// cell, the player's "Album Artist" link): the albums whose album artist is
// that name AND the albums whose artist is — many files carry no album-artist
// tag, so the album-artist albums alone are a fraction of what the Artists
// view lists for the same name.  An album in both lists once (the larger
// count), each drilling in by the scope it came from.
// ``back``: its Back (default: the Artists list).
async function showNameAlbums(name, back = null) {
  const _gen = ++_browseNavGen;
  _noteRoute('name', { name });
  setGroupHeader('Album');
  _showSkeletonRows(12);
  const forced = _drillScopeNext;                     // (_drillIn: opened from a track — whole)
  const retry = () => _drillIn(forced, () => showNameAlbums(name, back));
  const up = back || (() => showArtists());
  const scope = forced || await ViewScope.ready();
  if (_gen !== _browseNavGen) return;
  if (!forced) _noteScopedEntry(_gen, retry);
  const [byAa, byArtist] = await Promise.all([
    _viewData(_gen, API('/library/albums', { album_artist: name, ..._scopeQ(scope) }), retry),
    _viewData(_gen, API('/library/albums', { artist: name, ..._scopeQ(scope) }), retry),
  ]);
  if (!byAa || !byArtist || _gen !== _browseNavGen) return;
  const merged = new Map();
  for (const item of [...byArtist, ...byAa]) {
    const key = item.label ? '\0untagged' : String(item.album || '').toLowerCase();
    const have = merged.get(key);
    if (!have || (item.count || 0) > (have.count || 0)) merged.set(key, item);
  }
  // (the "[No Album]" row last, as in the Albums view)
  const albums = [...merged.values()].sort((a, b) => (!!a.label - !!b.label) ||
    String(a.album || '').localeCompare(String(b.album || ''), undefined, { sensitivity: 'base' }));
  // (in place of this view, under its address — opened at it, it comes here
  // again — and in its scope)
  if (albums.length === 0) { _routeAs('keep', () => _drillIn(forced, () => showArtistTracks(name, up))); return; }
  // A lone "[No Album]" row opens by its own scope: the name may be only an album
  // artist, whose tracks the flat artist list would not have.
  if (albums.every((a) => a.label)) { _routeAs('keep', () => _drillIn(forced, () => _openNoAlbum(albums[0], up))); return; }
  setBrowseHeader(name, up, false);   // group/grid view — not a track list
  renderGroupList(albums, 'album', 'count', 'Tracks', (item) => _drillIn(forced, () => {
    const backTo = _backHere() || retry;
    if (item.label || !item.album) {
      _openNoAlbum(item, backTo);       // (by the scope its row came from)
    } else {
      showAlbumTracks(item.artist, item.album_artist, item.album, backTo);
    }
  }));
  _setViewReload(`name-albums\0${name}\0${scope}`, retry, { scoped: !forced });
}

// The scope of a "[No Album]" row: the artist / album artist its list was
// asked for (``/library/albums?artist=…`` puts it on every row), or none.
function _albumRowScope(item) {
  if (item.artist) return { artist: item.artist };
  if (item.album_artist) return { album_artist: item.album_artist };
  return null;
}

function _openNoAlbum(item, backFn) {
  const scope = _albumRowScope(item);
  const who = scope ? (scope.artist || scope.album_artist) : '';
  showUntaggedTracks('album', who ? `${who} — [No Album]` : '[No Album]', backFn, item.count, scope);
}

// The tracks whose ``field`` tag is blank ("[No Artist]", "[No Genre]", an
// artist's "[No Album]" — ``scope``): an exact drill — the rows the bucket's
// count counts (same duplicate / unavailable-drive filtering), every one of them.
async function showUntaggedTracks(field, label, backFn, total = 0, scope = null, sort = null) {
  const _gen = ++_browseNavGen;
  _noteRoute(null, {}, `untagged\0${field}\0${scope ? JSON.stringify(scope) : ''}`);
  _hideGroupFilter();
  _hideGridToggle();
  restoreFullHeader();
  setBrowseHeader(label, backFn);
  _showSkeletonRows();
  await _openExactDrill(_gen, {
    key: `untagged\0${field}\0${scope ? JSON.stringify(scope) : ''}`,
    preds: { ...(scope || {}), untagged: field }, label,
    again: (s) => showUntaggedTracks(field, label, backFn, total, scope, s),
  }, sort);
}

// [album-scope:begin] — tests/js/album_link_scope.test.mjs runs this region as is
// The album a track's Album link (and the row menu's "Go to album") opens when
// the track has no album artist.  ``rows``: every track tagged with the album's
// name (an exact, case-insensitive match).  Tracks of the name whose album
// artist is someone else are that album artist's album and stay out (an album
// artist of the clicked artist, or a track in the clicked track's folder,
// counts: a partly tagged album).  The album folder is the track's folder (a
// disc folder — CD1, Disc 2 — counts as its parent):
//   • a folder of several artists is a compilation: that folder, whole, as the
//     Albums view lists it;
//   • a folder of the clicked artist alone: the artist's tracks of the name in
//     folders of their own (an album split over folders), not their track on a
//     same-named compilation, nor another artist's "Greatest Hits".
// Two artists' tracks with the same disc and track number (the disc folder
// stands in for an untagged disc number) are two albums of the same name in one
// folder: the clicked artist's tracks alone then.  ``whole``: more than one
// artist (the crumb names the album alone).  The rows keep the order they came
// in.
const _DISC_DIR_RE = /^(?:cd|dis[ck])[\s._-]*\d+$/i;
function albumFolderOf(path) {
  const parts = String(path || '').split('/');
  parts.pop();
  if (parts.length > 1 && _DISC_DIR_RE.test(parts[parts.length - 1].trim())) parts.pop();
  return parts.join('/');
}
function albumOfTrack(t, rows) {
  const fold = (s) => String(s == null ? '' : s).trim().toLowerCase();
  const num = (v) => { const n = parseInt(v, 10); return Number.isFinite(n) && n > 0 ? n : 0; };
  const discOf = (r) => {
    const n = num(r.disc_number);
    if (n) return n;
    const parts = String(r.path || '').split('/');
    const dir = (parts[parts.length - 2] || '').trim();
    return _DISC_DIR_RE.test(dir) ? num(dir.replace(/\D+/g, '')) : 0;
  };
  const me = fold(t.artist);
  const folder = albumFolderOf(t.path);
  const pool = rows.filter((r) => r && (!fold(r.album_artist) || fold(r.album_artist) === me
                                        || albumFolderOf(r.path) === folder));
  if (t.id != null && !pool.some((r) => r.id === t.id)) pool.push(t);
  const artistsIn = new Map();     // album folder → its artists
  for (const r of pool) {
    const f = albumFolderOf(r.path);
    if (!artistsIn.has(f)) artistsIn.set(f, new Set());
    artistsIn.get(f).add(fold(r.artist));
  }
  const several = (f) => artistsIn.get(f).size > 1;
  const mine = pool.filter((r) => fold(r.artist) === me);
  const members = several(folder)
    ? pool.filter((r) => albumFolderOf(r.path) === folder)
    : mine.filter((r) => !several(albumFolderOf(r.path)));
  const seen = new Map();          // "disc/track" → the artist with that number
  for (const r of members) {
    const n = num(r.track_number);
    if (!n) continue;
    const k = `${discOf(r)}/${n}`;
    const a = fold(r.artist);
    if (seen.has(k) && seen.get(k) !== a) return { rows: mine, whole: false };
    seen.set(k, a);
  }
  const whole = new Set(members.map((r) => fold(r.artist))).size > 1;
  return { rows: members, whole };
}
// [album-scope:end]

// A track's album, from its Album link or "Go to album": by its album artist when
// it has one (as the Album Artists view opens it), else as albumOfTrack decides.
// (from a list the View doesn't narrow — a search, a folder, the queue — the
// album opens whole, so the track is in it: _rowScope / _drillIn)
function _openAlbumOf(t, back) {
  if (!t || !t.album) return;
  _drillIn(_drillScopeNext || _rowScope(), () => {
    if (t.album_artist) showAlbumTracks(null, t.album_artist, t.album, back);
    else showAlbumTracks(t.artist || '', '', t.album, back, t);
  });
}

// [album-read:begin] — tests/js/album_link_scope.test.mjs runs this region as is
// The album a track without an album artist opens (its Album link, "Go to
// album"): every track of its name — ``first`` (the first page), then page
// after page of ``read(offset)`` while a page comes back full (``page`` rows),
// in the server's album order — and albumOfTrack's pick of them (a
// compilation whole).  ``capped``: the name has ``max`` tracks or more — no
// pick (the caller lists the clicked artist's tracks of it).  null when
// ``live()`` turned false meanwhile (another view opened: no more pages).
async function readAlbumOf(of, first, read, page, max, live = () => true) {
  const all = first.slice();
  let last = first;
  while (last.length >= page && all.length < max) {
    last = await read(all.length);
    if (!live()) return null;
    all.push(...last);
  }
  if (all.length >= max) return { capped: true, rows: all, whole: false };
  return { capped: false, ...albumOfTrack(of, all) };
}
// [album-read:end]

// An album's tracks in album order (disc, track number — none first —, title:
// the server's ``order=album``).  ``of``: the track whose Album link opened an
// album without an album artist — every track of the name is read
// (readAlbumOf) and albumOfTrack picks its album (a compilation opens whole).
async function showAlbumTracks(artist, albumArtist, album, backFn, of = null) {
  const _gen = ++_browseNavGen;
  _noteRoute('album', { name: album, aa: albumArtist || '', artist: albumArtist ? '' : (artist || '') });
  _hideGroupFilter();
  _hideGridToggle();
  restoreFullHeader();
  let label = albumArtist ? `${albumArtist} — ${album}`
    : artist ? `${artist} — ${album}`
    : album;
  const back = backFn || (() => showAlbums());
  setBrowseHeader(label, back);
  _showSkeletonRows();
  // (opened from a track the View may leave out: whole — _drillIn; its
  // reopenings keep that)
  const forcedScope = _drillScopeNext;
  const again = () => _drillIn(forcedScope, () => showAlbumTracks(artist, albumArtist, album, backFn, of));
  const scope = forcedScope || await ViewScope.ready();
  if (_gen !== _browseNavGen) return;
  if (!forcedScope) _noteScopedEntry(_gen, again);
  // Build filter params — omit empty/null values so the API isn't confused
  const params = _scopedFilter({ limit: _DRILL_LIMIT, order: 'album', fields: 'list' }, scope);
  if (albumArtist) params.album_artist = albumArtist;
  else if (artist && !of) params.artist = artist;
  if (album) params.album = album;
  let tracks = await _viewData(_gen, API('/search/filter', params), again);
  if (!tracks || _gen !== _browseNavGen) return;   // failed (said so), or superseded by a newer view while fetching
  const f = { album };
  if (albumArtist) f.album_artist = albumArtist;
  else if (artist) f.artist = artist;
  if (params.q) f.q = params.q;            // (Play all / Shuffle: the View's tracks of it)
  let whole = 0;                           // (the picked album's length: the list is all of it)
  if (of && !albumArtist) {
    const read = (offset) => API('/search/filter', { ...params, offset });
    const pick = await _viewData(_gen, readAlbumOf(of, tracks, read, _DRILL_LIMIT, _COMPOSER_MAX,
                                                    () => _gen === _browseNavGen), again);
    if (!pick || _gen !== _browseNavGen) return;   // failed (said so), or superseded
    if (pick.capped) {
      // (a name on _COMPOSER_MAX tracks or more: the clicked artist's tracks of it)
      tracks = await _viewData(_gen, API('/search/filter', { ...params, artist }), again);
      if (!tracks || _gen !== _browseNavGen) return;
    } else {
      tracks = pick.rows;
      whole = tracks.length;
      if (pick.whole) {
        delete f.artist;
        label = album;
        setBrowseHeader(label, back);
      }
    }
  }
  renderTracks(tracks);
  if (f.album_artist || f.artist) {
    _showHeaderRadio(`album:${_qv(album)} ${f.album_artist ? `album_artist:${_qv(f.album_artist)}` : `artist:${_qv(f.artist)}`}`,
                     album, forcedScope);
  }
  _setCappedSource(tracks.length, _DRILL_LIMIT, whole, f,
                   { url: '/api/search/filter', params: { ...f, order: 'album' } }, label);
  _noteDrillCap(tracks.length, whole);     // (the total unknown — no pick — → generic cue if capped)
  _setViewReload(`album\0${artist || ''}\0${albumArtist || ''}\0${album || ''}\0${of ? of.id : ''}\0${scope}`, again,
                 { scoped: !forcedScope });
}

// "Go to artist" — every track by this artist as a track list.  Used by the
// track context menu so you can pivot from one track to the whole artist.
async function showArtistTracks(artist, backFn, sort = null) {
  const _gen = ++_browseNavGen;
  _noteRoute('artist-tracks', { name: artist });
  _hideGroupFilter();
  _hideGridToggle();
  restoreFullHeader();
  const label = `Artist: ${artist}`;
  setBrowseHeader(label, backFn || (() => showArtists()));
  _showSkeletonRows();
  await _openExactDrill(_gen, { key: `artist\0${artist}`, preds: { artist }, label,
                                again: (s) => showArtistTracks(artist, backFn, s) }, sort);
}

// Flat track list for an album-artist.  Mirrors showArtistTracks; used as the
// zero-album fallback in showAlbums so an album-artist whose tracks have no
// album tag still resolves to its tracks instead of an empty album view.
async function showAlbumArtistTracks(albumArtist, backFn, sort = null) {
  const _gen = ++_browseNavGen;
  _noteRoute('album-artist-tracks', { name: albumArtist });
  _hideGroupFilter();
  _hideGridToggle();
  restoreFullHeader();
  const label = `Album Artist: ${albumArtist}`;
  setBrowseHeader(label, backFn || (() => showAlbumArtists()));
  _showSkeletonRows();
  await _openExactDrill(_gen, { key: `album-artist\0${albumArtist}`, preds: { album_artist: albumArtist }, label,
                                again: (s) => showAlbumArtistTracks(albumArtist, backFn, s) }, sort);
}

// Snapshot the current view so a "Go to …" navigation can offer a Back that
// returns exactly here.  Plain-array views (browse/search/smart/playlist)
// restore from an array copy + the header state; the windowed All-Tracks (or an
// unknown state) falls back to showAll().
function _snapshotCurrentView() {
  // (Home: shown again as it was — its rows are no track list)
  if (isInHomeView()) return () => showHome({ restore: true });
  // (a view with a panel over its list — a composer's page, the compo
  // winners, "On this day" — opens again as it was)
  if (_scenePanelReopen && scenePanel && !scenePanel.hidden) return _scenePanelReopen;
  if (Array.isArray(currentTracks)) {
    const snap = currentTracks.slice();
    const snapSrc = _viewQueueSource;
    const hdrLabel = browseCrumb.textContent;
    const wasHidden = browseHdr.hidden;
    const wasPlayable = !_playAllBtn || !_playAllBtn.hidden;   // a "0 results" header has no Play all / Shuffle
    const backOnClick = browseBack.onclick;
    const grouped = _compoGrouped;        // (a party's list: grouped by compo again)
    return () => {
      _compoGroupNext = grouped;
      renderTracks(snap);
      _viewQueueSource = snapSrc;
      if (wasHidden) hideBrowseHeader();
      else setBrowseHeader(hdrLabel, backOnClick, wasPlayable);
    };
  }
  return () => showAll();
}

// An Artist cell's link: the search box's ``artist:`` search for the name —
// the tracks whose artist or album artist is that name, album artist first
// (search.js runs it, the box showing the query).  A value can't hold a quote.
function _searchArtist(name) {
  const q = `artist:"${String(name).replace(/"/g, ' ').trim()}"`;
  document.dispatchEvent(new CustomEvent('sb:search-for', { detail: { q } }));
}

function _goToArtist(t) {
  if (!t || !t.artist) return;
  const back = _backHere() || _snapshotCurrentView();
  _closeCtxMenu();
  _drillIn(_rowScope(), () => showArtistTracks(t.artist, back));
}
function _goToAlbum(t) {
  if (!t || !t.album) return;
  const back = _backHere() || _snapshotCurrentView();
  _closeCtxMenu();
  _openAlbumOf(t, back);
}

async function showGenres() {
  const _gen = ++_browseNavGen;
  _noteRoute('genres');
  hideBrowseHeader();
  setGroupHeader('Genre');
  _hideGridToggle();
  _showSkeletonRows(12);
  const scope = await ViewScope.ready();
  if (_gen !== _browseNavGen) return;
  _noteScopedEntry(_gen, () => showGenres());
  // Real genres unless the account's "Games, groups, parties" switch is on
  // (``names=``, always sent: without it the reply is the old bare list).
  const names = readGenreNames(ViewScope.prefs);
  const reply = await _viewData(_gen, API('/library/genres', { ..._scopeQ(scope), names: names ? '1' : '0' }),
                                () => showGenres());
  if (!reply || _gen !== _browseNavGen) return;   // failed (said so), or superseded by a newer view while fetching
  const genres = genreReplyRows(reply);
  _updateNavBadge('genres', _navCount(genres));
  // Genres of one track (a game's or group's name in the tag, mostly) are left
  // out unless the filter bar's key shows them all (genre_list.js).
  const open = (item) => {
    const back = _backHere() || (() => showGenres());   // (this list as it was left)
    return (item.label || !item.genre)
      ? showUntaggedTracks('genre', '[No Genre]', back, item.count)
      : showGenreTracks(item.genre, item.count, back);
  };
  const shown = genreRows(genres, readShowAllGenres());
  renderGroupList(shown.rows, 'genre', 'count', 'Tracks', open);
  _paintGenreToggle(genres, shown, open);
  _paintGenreNamesSwitch(reply, names);
  _setViewReload('genres', () => showGenres());
}

// The Genres view's "Show all N genres" / "Hide N one-track genres" key, in the
// group filter bar after its count.  Flipping it lists the other set in place:
// the filter text and the scroll position stay.
let _genreToggleBtn = null;
function _paintGenreToggle(all, shown, open) {
  if (!groupFilterBar) return;
  if (!_genreToggleBtn) {
    _genreToggleBtn = document.createElement('button');
    _genreToggleBtn.type = 'button';
    _genreToggleBtn.id = 'genre-all-toggle';
    _genreToggleBtn.className = 'group-filter-toggle';
    const label = document.getElementById('group-filter-label');
    if (label && label.parentNode === groupFilterBar) label.after(_genreToggleBtn);
    else groupFilterBar.appendChild(_genreToggleBtn);
  }
  const btn = _genreToggleBtn;
  const on = readShowAllGenres();
  const t = genreToggleText(shown, on);
  btn.hidden = !t;
  if (!t) return;
  if (!shown.rows.length) {
    // Every genre names one track: the bar (and its key) stays, with a word
    // on why the list is empty (renderGroupList hides the bar of an empty list).
    groupFilterBar.hidden = false;
    _groupFilterDigitsAreText = false;
    if (groupFilterLabel) groupFilterLabel.textContent = '0 Genres';
    _setViewEmpty('No genre has two tracks or more',
      `${shown.single.toLocaleString()} genre${shown.single === 1 ? '' : 's'} of one track ${shown.single === 1 ? 'is' : 'are'} hidden — “Show all” lists them.`);
  }
  btn.textContent = t.text;
  btn.title = t.title;
  btn.setAttribute('aria-pressed', String(on));
  btn.onclick = () => {
    if (_groupNameKey !== 'genre' || _groupItems === null) return;
    const next = !readShowAllGenres();
    saveShowAllGenres(next);
    const again = genreRows(all, next);
    if (!again.rows.length) {            // (nothing of two tracks or more: the empty list)
      renderGroupList(again.rows, 'genre', 'count', 'Tracks', open);
      _paintGenreToggle(all, again, open);
      return;
    }
    if (!_groupItems.length) {           // (from the empty list: drawn anew)
      renderGroupList(again.rows, 'genre', 'count', 'Tracks', open);
      _paintGenreToggle(all, again, open);
      return;
    }
    _groupItems = again.rows;
    emptyEl.hidden = true;
    if (groupFilterLabel) groupFilterLabel.textContent = `${again.rows.length.toLocaleString()} Genres`;
    _paintGenreToggle(all, again, open);
    // (the filter runs again over the new set — same text: same scroll position)
    browseFilter.value = groupFilterInput ? groupFilterInput.value : browseFilter.value;
    browseFilter.dispatchEvent(new Event('input'));
    _updateAzRail();
  };
}

// The Genres view's "Games, groups, parties" key, after the one-track key:
// pressed, the list also names the games, groups and parties genre
// derivation made genres of (the account's ``genre_names_web``, off by
// default — decision O2).  Drawn only while the server makes such names
// (the reply's ``names_available``) and an account is signed in (the choice
// is the account's).  A press saves the choice and opens the list again.
let _genreNamesBtn = null;
function _paintGenreNamesSwitch(reply, on) {
  if (!groupFilterBar) return;
  if (!_genreNamesBtn) {
    _genreNamesBtn = document.createElement('button');
    _genreNamesBtn.type = 'button';
    _genreNamesBtn.id = 'genre-names-toggle';
    _genreNamesBtn.className = 'group-filter-toggle';
    _genreNamesBtn.addEventListener('click', () => {
      if (_groupNameKey !== 'genre' || _genreNamesBtn.disabled) return;
      const next = !readGenreNames(ViewScope.prefs);
      _genreNamesBtn.disabled = true;
      ViewScope.putPrefs({ [GENRE_NAMES_PREF]: next }).then((ok) => {
        _genreNamesBtn.disabled = false;
        if (!ok) { window.Toast?.error?.('Couldn\u2019t save that \u2014 try again.'); return; }
        _refreshNavCounts();
        if (_groupNameKey === 'genre') _reopenKeepingKeys(() => showGenres(), _genreNamesBtn);
      });
    });
  }
  const btn = _genreNamesBtn;
  const anchor = _genreToggleBtn || document.getElementById('group-filter-label');
  if (anchor && anchor.parentNode === groupFilterBar) {
    if (anchor.nextSibling !== btn) anchor.after(btn);
  } else if (btn.parentNode !== groupFilterBar) groupFilterBar.appendChild(btn);
  const show = namesSwitchShown(reply) && !!ViewScope.prefs;
  btn.hidden = !show;
  if (!show) return;
  const t = namesSwitchText(on);
  btn.textContent = t.text;
  btn.title = t.title;
  btn.setAttribute('aria-pressed', String(t.pressed));
  // (an empty list hides the bar; the key goes back with the list it names)
  if (groupFilterBar.hidden) groupFilterBar.hidden = false;
}
function _hideGenreNamesSwitch() { if (_genreNamesBtn) _genreNamesBtn.hidden = true; }

// Drill-down fetch ceiling — the /search/filter endpoint's `le` bound.  The
// row list is virtual-scrolled (see createWindowedStore / _vsRender), so a full
// facet only holds track dicts in memory, not DOM rows.
const _DRILL_LIMIT = 2000;

// Append an honest capped-list note to the browse crumb when a drill-down is
// bigger than the fetch ceiling, so a giant facet (e.g. a 124K-track "Module"
// genre, or a prolific composer's "every track" pivot) renders a visibly-capped
// list rather than silently dropping the overflow — the count-vs-list mismatch
// the user would otherwise hit after clicking a row whose badge promised far
// more.  Two modes: when the true total is known (facet rows carry a count) the
// note is precise ("of 124,738"); when it isn't (artist/album pivots don't
// pre-know the size) the note fires only once the fetch actually hit the ceiling.
// Scene groups top out well under the ceiling, so this note never shows for them.
function _noteDrillCap(shown, total = 0) {
  let note = '';
  if (total > 0) {
    if (shown >= total) return;
    note = ` — listing first ${shown.toLocaleString()} of ${total.toLocaleString()} · Shuffle covers all matches`;
  } else if (shown >= _DRILL_LIMIT) {
    note = ` — listing first ${shown.toLocaleString()} · Shuffle covers all matches`;
  } else {
    return;
  }
  try { browseCrumb.textContent += note; browseCrumb.title = browseCrumb.textContent; } catch (_) { /* crumb missing — non-fatal */ }
}

// ── Exact drill-downs: every track, sorted on the server ──────────────────────
// A group row's tracks (a genre, a year, an artist, a scene list's entry, a
// chip, an untagged bucket) are exactly the tracks the row counts: GET
// /api/tracks with the drill's predicates (``preds`` — matched as the list
// counts them, never the search box's word-start matching), sized by
// /api/tracks/count's ``visible`` — the rows the list pages through.  Up to
// DRILL_ARRAY_MAX of them come as one list (sorted in the browser by any
// column, in the server's order); a longer one is a windowed store like All
// Tracks, each chunk read as it scrolls in, a column click sorting the whole
// set on the server.  No cap, no "first N" note: Play and Shuffle cover the
// list (the player pages a windowed one, and shuffles it on the server).
// [exact-drill:begin] — tests/js/drill_windowed.test.mjs runs this region as is
const DRILL_ARRAY_MAX = 5000;
// The columns the server sorts a drill by: the sorted-index keys
// (WINDOWED_SORT_KEYS) and Track / Location, which only a drill sorts by on the
// server (api/tracks.py _DRILL_SORT_KEYS) — so every column sorts a drill of
// any length, in the order the browser would give it ([list-sort]).
const DRILL_SORT_KEYS = new Set([
  'title', 'artist', 'album_artist', 'album', 'year', 'duration', 'format',
  'track_number', 'path',
]);
// The order "as the server lists it" asked for explicitly (a reload or a Back
// of a drill shown in that order) — unlike no order given (a first open).
const DRILL_DEFAULT_ORDER = Object.freeze({ key: null, asc: true });
// The order a drill opens in: ``sort`` when one is asked ({key, asc}; the
// default order: DRILL_DEFAULT_ORDER → null); with none asked (a first open)
// the saved column sort ``saved`` ({key, asc} — the last column clicked) when
// the server sorts drills by it, else the default order (null).
function drillOpenSort(sort, saved) {
  if (sort) return sort.key ? sort : null;
  return saved && DRILL_SORT_KEYS.has(saved.key) ? { key: saved.key, asc: saved.asc !== false } : null;
}
// /api/tracks' params for a page of a drill: ``sort`` {key, asc} only for a
// column the server sorts (DRILL_SORT_KEYS).
function drillPageParams(preds, offset, limit, sort) {
  const p = { ...preds, offset, limit, fields: 'list' };
  if (sort) { p.sort = sort.key; p.order = sort.asc ? 'asc' : 'desc'; }
  return p;
}
// The first page holds every row (shorter than a page, or as long as the
// set): a plain list; else the windowed store.
function drillIsWhole(total, firstLen) {
  return firstLen < DRILL_ARRAY_MAX || firstLen >= total;
}
// [exact-drill:end]

// The saved column sort (_saveSortState): {key, asc}, or null.
function _savedSort() {
  try {
    const key = localStorage.getItem('sb_sort_key');
    return key ? { key, asc: localStorage.getItem('sb_sort_asc') !== '0' } : null;
  } catch (_) { return null; }
}

// Open drill ``d`` = { key, preds, label, again(sort) } in order ``sort``
// ({key, asc}; DRILL_DEFAULT_ORDER: the server's default order; null — none
// asked, a first open: the saved column sort — drillOpenSort).  A view
// entry's tail: false when it failed (said so) or a newer view took over.
async function _openExactDrill(gen, d, sort = null) {
  // The View's scope (My music / Online / All) narrows the drill too, so a
  // scoped list's count and what its row opens agree (lead decision on R4) —
  // unless it was opened from a track the View may leave out (_drillIn: whole,
  // and its reopenings too) or names no scoped list (a chip: ``unscoped``).
  const forced = d.unscoped ? 'all' : _drillScopeNext;
  if (forced && !d.unscoped) { const again0 = d.again; d = { ...d, again: (s) => _drillIn(forced, () => again0(s)) }; }
  const scope = forced || await ViewScope.ready();
  if (gen !== _browseNavGen) return false;
  if (!forced) { const again = d.again, s0 = sort; _noteScopedEntry(gen, () => again(s0)); }
  d = _scopedDrill(d, scope);
  sort = drillOpenSort(sort, _savedSort());
  const server = sort && DRILL_SORT_KEYS.has(sort.key) ? sort : null;
  const asked = sort || DRILL_DEFAULT_ORDER;     // (a retry asks the same order again)
  const retry = () => d.again(asked);
  const [cnt, rows] = await Promise.all([
    _viewData(gen, API('/tracks/count', d.preds), retry),
    _viewData(gen, API('/tracks', drillPageParams(d.preds, 0, DRILL_ARRAY_MAX, server)), retry),
  ]);
  if (!cnt || !rows || gen !== _browseNavGen) return false;
  const total = Math.max(Number(cnt.visible ?? cnt.count) || 0, rows.length);
  if (drillIsWhole(total, rows.length)) {
    renderTracks(sort && !server ? _sortRows(rows, sort.key, sort.asc) : rows);
  } else {
    // (a column the server can't sort: the default order)
    if (!server) sort = null;
    const sortBy = server ? server.key : null;
    const sortOrder = server ? (server.asc ? 'asc' : 'desc') : null;
    _windowedFilter = { ...d.preds };
    _windowedLabel = d.label;
    const store = _newAllTracksStore(total, sortBy, sortOrder);
    store._drillKey = d.key;
    for (let c = 0; (c + 1) * CHUNK_SIZE <= rows.length; c++) {
      store.prime(c, rows.slice(c * CHUNK_SIZE, (c + 1) * CHUNK_SIZE));
    }
    // An in-place reload of the same list (reloadCurrentView): the rows on
    // screen are read before the new store replaces the old one — no loading
    // rows, the place kept by track id.
    const old = currentTracks;
    const quiet = _reloadingView && old && old._isWindowedStore && old._drillKey === d.key && old.length === total;
    if (quiet) {
      store.ensureRange(_vsStart, Math.min(total, Math.max(_vsEnd, _vsStart + 1)));
      await Promise.all([...store._pending.values()]);
      if (gen !== _browseNavGen) return false;
    }
    _installWindowedStore(store, total, sortBy, sortOrder, { keepScroll: quiet });
  }
  // The arrow of the order the list is in (none: the default order — and a
  // column's first click sorts it ascending).
  sortKey = sort ? sort.key : null;
  sortAsc = sort ? sort.asc : true;
  if (sort) _paintSortIndicator();
  _setViewReload(d.key, () => d.again(sort || DRILL_DEFAULT_ORDER), { resort: (s) => d.again(s), scoped: !forced });
  return true;
}

// A drill narrowed to the View's ``scope``: ``q`` AND-ed with its predicates
// (view_scope's ``source:`` query), its key telling the scopes apart.  All: as it is.
function _scopedDrill(d, scope) {
  if (d.unscoped) return d;
  const preds = scopeTrackParams(d.preds, scope);
  if (preds.q === d.preds.q) return d;
  return { ...d, preds, key: `${d.key}\0@${scope}` };
}
// The ``q`` of a /search/filter list narrowed to ``scope`` (merged into ``params``).
function _scopedFilter(params, scope) { return scopeTrackParams(params, scope); }

// ``backFn``: the Back (a return point to the Genres list as it was);
// ``sort``: {key, asc} — the order it opens in (a reload, a Back to it).
async function showGenreTracks(genre, total = 0, backFn = null, sort = null) {
  const _gen = ++_browseNavGen;
  _noteRoute('genre', { name: genre });
  _hideGroupFilter();
  _hideGridToggle();
  restoreFullHeader();
  const label = `Genre: ${genre}`;
  setBrowseHeader(label, backFn || (() => showGenres()));
  _showSkeletonRows();
  await _openExactDrill(_gen, { key: `genre\0${genre}`, preds: { genre }, label,
                                again: (s) => showGenreTracks(genre, total, backFn, s) }, sort);
}

async function showYears() {
  const _gen = ++_browseNavGen;
  _noteRoute('years');
  hideBrowseHeader();
  setGroupHeader('Year');
  _hideGridToggle();
  _showSkeletonRows(12);
  const scope = await ViewScope.ready();
  if (_gen !== _browseNavGen) return;
  _noteScopedEntry(_gen, () => showYears());
  const years = await _viewData(_gen, API('/library/years', _scopeQ(scope)), () => showYears());
  if (!years || _gen !== _browseNavGen) return;   // failed (said so), or superseded by a newer view while fetching
  _updateNavBadge('years', years.length);
  renderGroupList(years, 'year', 'count', 'Tracks',
                  (item) => showYearTracks(item.year, item.count, _backHere() || (() => showYears())));
  _setViewReload('years', () => showYears());
}

// ── The Scene view: Composers / Games / Platforms / Parties / Scene groups ──
// One sidebar entry ("Scene", shown once the library has an entry in any of its
// lists — _applyCounts) and a key per list over the group list (#scene-tabs,
// in the group filter bar).  GET /api/library/<url> → [{<facet>: name, count}];
// a row opens its tracks (/api/search/filter?<facet>=name — matched as the
// list counts them).  The list last chosen is kept per device (sb_scene_tab).

// The Scene view at its list: ``facet``, else the one last chosen here, else
// the first the library has entries in.
function showScene(facet) {
  if (!_FACETS[facet]) {
    let saved = null;
    try { saved = localStorage.getItem(_SCENE_TAB_KEY); } catch (_) { /* private mode */ }
    const has = (k) => (_sceneCounts[_FACETS[k].count] || 0) > 0;
    // (before the first counts reply — a reload's restore — the saved list
    // is taken as it is; an empty one still shows the keys to the others)
    const known = Object.keys(_sceneCounts).length > 0;
    facet = (saved && _FACETS[saved] && (has(saved) || !known || _FACETS[saved].always)) ? saved
      : (Object.keys(_FACETS).find(has) || 'composer');
  }
  return showFacet(facet);
}

async function showFacet(facet) {
  const f = _FACETS[facet];
  if (!f) return;
  const _gen = ++_browseNavGen;
  _noteRoute('scene', { tab: facet });
  hideBrowseHeader();
  setGroupHeader(f.title);
  _sceneTab = facet;                       // (setGroupHeader cleared it)
  try { localStorage.setItem(_SCENE_TAB_KEY, facet); } catch (_) { /* private mode */ }
  _hideGridToggle();
  _showSkeletonRows(12);
  const scope = await ViewScope.ready();
  if (_gen !== _browseNavGen) return;
  _noteScopedEntry(_gen, facet === 'chip' || facet === 'discover' ? null : () => showFacet(facet));
  // (the scene lists of the View — not the chips' list nor Discover; the
  // Composers list has the sort menu)
  const q = facet === 'discover' ? { date: _localDay() }
    : facet === 'chip' ? {} : _scopeQ(scope);
  const sort = facet === 'composer' ? readSort('composers') : null;
  if (sort) Object.assign(q, sortParams('composers', sort));
  const rows = await _viewData(_gen, API(`/library/${f.url}`, q), () => showFacet(facet));
  if (!rows || _gen !== _browseNavGen) return;   // failed (said so), or superseded by a newer view while fetching
  if (sort) _groupSortNext = { view: 'composers', sort, again: () => showFacet(facet) };
  if (f.count) _sceneCounts[f.count] = rows.length;
  // (a drill's Back: this list as it was left)
  const back = () => _backHere() || (() => showFacet(facet));
  const open = facet === 'composer' ? (item) => showComposer(item.composer, back())
    : facet === 'chip' ? (item) => _showChipTracks(item.key, item.chip, back())
    : facet === 'discover' ? (item) => _openDiscover(item)
    : (item) => showFacetTracks(facet, item[facet], item.count, back());
  renderGroupList(rows, facet, 'count', 'Tracks', open);
  _setViewReload(`scene\0${facet}`, () => showFacet(facet));
}
// (kept: callers of the Scene groups list before it joined the Scene view)
function showSceneGroups() { return showFacet('scene_group'); }

// One competition of a party (the Compo column's link): its entries in
// placing order; Back opens the whole party.
async function _showCompoTracks(party, compo) {
  const _gen = ++_browseNavGen;
  _noteRoute(null, {}, `compo\0${party}\0${compo}`);
  _hideGroupFilter();
  _hideGridToggle();
  restoreFullHeader();
  setBrowseHeader(`Party: ${party} \u00b7 ${compo}`, () => showFacetTracks('party', party));
  _showSkeletonRows();
  const forced = _drillScopeNext;                     // (_drillIn: opened from a track — whole)
  const again = () => _drillIn(forced, () => _showCompoTracks(party, compo));
  const scope = forced || await ViewScope.ready();
  if (_gen !== _browseNavGen) return;
  if (!forced) _noteScopedEntry(_gen, again);
  const params = _scopedFilter({ party, compo }, scope);
  const tracks = await _viewData(_gen, API('/search/filter', { ...params, limit: _DRILL_LIMIT }), again);
  if (!tracks || _gen !== _browseNavGen) return;   // failed (said so), or superseded by a newer view while fetching
  _compoGroupNext = true;                // (labels without the party: it is in the header)
  renderTracks(tracks);
  _setCappedSource(tracks.length, _DRILL_LIMIT, 0, params,
                   { url: '/api/search/filter', params }, `${party} \u00b7 ${compo}`);
  _setViewReload(`compo\0${party}\0${compo}\0${scope}`, again, { scoped: !forced });
}

// A Scene list's entry: a game, a platform, a scene group — an exact drill; a
// party — its tracks compo by compo (the server's party order, a short list).
async function showFacetTracks(facet, name, total = 0, backFn = null, sort = null) {
  const f = _FACETS[facet];
  if (!f) return;
  const _gen = ++_browseNavGen;
  _noteRoute('scene', { tab: facet, name });
  _hideGroupFilter();
  _hideGridToggle();
  restoreFullHeader();
  const back = backFn || (() => showFacet(facet));
  setBrowseHeader(`${f.title}: ${name}`, back);
  _showSkeletonRows();
  const params = { [facet]: name };
  if (facet !== 'party') {
    await _openExactDrill(_gen, { key: `${facet}\0${name}`, preds: params, label: `${f.title}: ${name}`,
                                  again: (s) => showFacetTracks(facet, name, total, backFn, s) }, sort);
    return;
  }
  // A party: the server's competition order (compo by compo, by place), every
  // entry — page after page (the View's entries: ``q``).
  const again = () => showFacetTracks(facet, name, total, backFn);
  const scope = await ViewScope.ready();
  if (_gen !== _browseNavGen) return;
  _noteScopedEntry(_gen, again);
  Object.assign(params, _scopedFilter({}, scope));
  const first = await _viewData(_gen, API('/search/filter', { ...params, limit: _DRILL_LIMIT, fields: 'list' }), again);
  if (!first || _gen !== _browseNavGen) return;   // failed (said so), or superseded by a newer view while fetching
  const tracks = await _viewData(_gen, _restPages(params, first, total || 0, () => _gen === _browseNavGen), again);
  if (!tracks || _gen !== _browseNavGen) return;
  // (the first of each compo starts its group)
  let prev = null;
  for (const t of tracks) {
    const key = (t && t.scene_compo) || '';
    t._compoGroupFirst = key !== prev;
    prev = key;
  }
  _compoGroupNext = true;
  renderTracks(tracks);
  if (tracks.length >= _COMPOSER_MAX) {
    _setCappedSource(tracks.length, _COMPOSER_MAX, total, params,
                     { url: '/api/search/filter', params }, `${f.title}: ${name}`);
    _noteDrillCap(tracks.length, total);
  }
  _setViewReload(`${facet}\0${name}\0${scope}`, again, { scoped: true });
}

// The keys over a Scene list: one per list with entries (and the open one),
// the open one pressed; ←/→ move between them (a tablist).
function _paintSceneTabs() {
  if (!sceneTabsEl) return;
  if (!_sceneTab) { sceneTabsEl.hidden = true; return; }
  // (a repaint — a counts reply — keeps the keyboard on the key it was on)
  const focused = sceneTabsEl.contains(document.activeElement) ? document.activeElement.dataset.facet : null;
  sceneTabsEl.textContent = '';
  for (const [facet, f] of Object.entries(_FACETS)) {
    const n = f.count ? _sceneCounts[f.count] : undefined;
    if (facet !== _sceneTab && !(n > 0) && !f.always) continue;
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'scene-tab';
    b.setAttribute('role', 'tab');
    b.dataset.facet = facet;
    const on = facet === _sceneTab;
    b.setAttribute('aria-selected', on ? 'true' : 'false');
    b.tabIndex = on ? 0 : -1;
    b.textContent = f.tab || f.label;
    if (Number.isFinite(n)) {
      const c = document.createElement('span');
      c.className = 'scene-tab-count';
      c.textContent = n.toLocaleString();
      b.appendChild(c);
    }
    sceneTabsEl.appendChild(b);
  }
  sceneTabsEl.hidden = false;
  if (focused) sceneTabsEl.querySelector(`.scene-tab[data-facet="${focused}"]`)?.focus();
}
if (sceneTabsEl) {
  sceneTabsEl.addEventListener('click', (e) => {
    const b = e.target.closest('.scene-tab');
    if (b && b.dataset.facet !== _sceneTab) showFacet(b.dataset.facet);
  });
  sceneTabsEl.addEventListener('keydown', (e) => {
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
    const tabs = [...sceneTabsEl.querySelectorAll('.scene-tab')];
    const i = tabs.indexOf(document.activeElement);
    if (i < 0) return;
    e.preventDefault();
    const next = tabs[(i + (e.key === 'ArrowRight' ? 1 : tabs.length - 1)) % tabs.length];
    showFacet(next.dataset.facet).then(() => {
      sceneTabsEl.querySelector(`.scene-tab[data-facet="${next.dataset.facet}"]`)?.focus();
    });
  });
}

// ── The panel over a list, the composer page and scene discovery ──────────
// #scene-panel sits over the track list of the views that have one: a
// musician's page (showComposer), the compo winners' filters (_showWinners),
// "On this day" (_showOnThisDay) and the composers a search names
// with the artists and albums (_paintSearchNames).  A view sets _scenePanelKeepNext right before its
// renderTracks; every other view entry hides it (setGroupHeader,
// restoreFullHeader, hideBrowseHeader, renderGroupList via setGroupHeader,
// renderTracks, Galaxy, Stations).  _scenePanelReopen: how the view opens
// again (a "Go to …" Back — _snapshotCurrentView).
function _hideScenePanel() {
  if (!scenePanel) return;
  if (!scenePanel.hidden) scenePanel.hidden = true;
  if (scenePanel.firstChild) scenePanel.textContent = '';
  scenePanel.className = 'scene-panel';
  _scenePanelReopen = null;
  _scenePanelClick = null;
}
function _showScenePanel(html, kind, reopen, onClick = null) {
  if (!scenePanel) return;
  scenePanel.innerHTML = html;
  scenePanel.className = `scene-panel scene-panel-${kind}`;
  scenePanel.hidden = false;
  _scenePanelReopen = reopen || null;
  _scenePanelClick = onClick;
}
scenePanel?.addEventListener('click', (e) => { if (_scenePanelClick) _scenePanelClick(e); });
// The listener's own day, "MM-DD" (On this day follows the browser's date).
function _localDay(d = new Date()) {
  return `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}
const _safeUrl = (u) => (/^https?:\/\//i.test(String(u == null ? '' : u)) ? String(u) : '');
const _linkChip = (u, label, title = '') => {
  const su = _safeUrl(u);
  return su ? `<a class="scp-link" href="${esc(su)}" target="_blank" rel="noopener"${title ? ` title="${esc(title)}"` : ''}>${esc(label)}</a>` : '';
};
const _yearSpan = (a, b) => (a && b ? (a === b ? String(a) : `${a}–${b}`) : '');

// [composer-groups:begin] — tests/js/composer_page.test.mjs runs this region as is
// The rows of a composer's page, in the server's platform order
// (/search/filter?order=platform): the first row of each platform starts its
// group (``_platformFirst``); ``only``: one platform's rows.
function composerRows(tracks, formatPlatform, only = null) {
  const out = [];
  let prev = null;
  for (const t of tracks) {
    const p = (formatPlatform && formatPlatform[t.format]) || 'Other formats';
    if (only && p !== only) continue;
    t._platformFirst = p !== prev;
    prev = p;
    out.push(t);
  }
  return out;
}
// A placing as the results list shows it: "1st", "=2nd", "3rd–4th" — the
// ranking Demozoo gives (a number, a tie, a range), else as written.
function placeText(rank) {
  const r = String(rank == null ? '' : rank).trim();
  const ord = (n) => {
    const v = n % 100;
    return n + ((v >= 11 && v <= 13) ? 'th' : ({ 1: 'st', 2: 'nd', 3: 'rd' }[n % 10] || 'th'));
  };
  let m = r.match(/^(=?)(\d+)$/);
  if (m) return m[1] + ord(Number(m[2]));
  m = r.match(/^(\d+)\s*-\s*(\d+)$/);
  if (m) return `${ord(Number(m[1]))}–${ord(Number(m[2]))}`;
  return r;
}
// [composer-groups:end]

// One musician's page: who he is (Demozoo: real name, handles, groups, the
// profile's notes and photo — the Track Info Scene tab's sources), his party
// results, the links out, and every tune of his in the library grouped by
// platform (keys over the list narrow it to one), with Play all / Shuffle.
async function showComposer(name, backFn = null, only = null) {
  if (!name) return;
  const _gen = ++_browseNavGen;
  _noteRoute('composer', { name, only: only || '' });
  _hideGroupFilter();
  _hideGridToggle();
  restoreFullHeader();
  const back = typeof backFn === 'function' ? backFn : () => showScene('composer');
  setBrowseHeader(`Composer: ${name}`, back);
  _showSkeletonRows();
  const forced = _drillScopeNext;                     // (_drillIn: opened from a track — whole)
  const again = () => _drillIn(forced, () => showComposer(name, backFn, only));
  const scope = forced || await ViewScope.ready();
  if (_gen !== _browseNavGen) return;
  if (!forced) _noteScopedEntry(_gen, again);
  const sq = _scopedFilter({}, scope).q || null;      // (his tunes the View holds)
  const [page, first] = await Promise.all([
    _viewData(_gen, API('/artist/composer', { name }), again),
    _viewData(_gen, API('/search/filter', _composerPage(name, 0, sq)), again),
  ]);
  if (!page || !first || _gen !== _browseNavGen) return;   // failed (said so), or superseded
  // Every tune, page by page in the platform order (the groups need them all).
  const tracks = await _viewData(_gen, _composerRest(name, first, page.count || 0, () => _gen === _browseNavGen, sq), again);
  if (!tracks || _gen !== _browseNavGen) return;
  if (sq) _scopeComposerPage(page, tracks);
  if (!page.found) {
    setBrowseHeader(`Composer: ${name}`, back, false);
    renderTracks([]);
    _setViewEmpty('No scene tunes credit this name', 'The composer page lists the musicians of retro and scene tunes.');
    return;
  }
  const shown = page.name;
  setBrowseHeader(`Composer: ${shown}`, back);
  _showHeaderRadio(`composer:${_qv(shown)}`, shown, forced);
  const view = { page, tracks, only: null, q: sq };
  // (the platform key pressed is part of the view: a refresh, a search's Back
  // and the panel reopen it with that key)
  const known = (page.platforms || []).some((x) => x.platform === only);
  if (only && known) view.only = only;
  const reopen = () => _drillIn(forced, () => showComposer(shown, back, view.only));
  view.reload = () => _setViewReload(`composer\0${shown}\0${view.only || ''}\0${scope}`, reopen, { scoped: !forced });
  _paintComposerPanel(view, reopen);
  _renderComposerList(view);
  view.reload();
  _loadComposerProfile(page, _gen);
}

// A page of a composer's tunes in the platform order (``/search/filter``).
function _composerPage(name, offset, q = null) {
  const p = { composer: name, order: 'platform', offset, limit: _DRILL_LIMIT, fields: 'list' };
  if (q) p.q = q;
  return p;
}
// A composer's page in a narrowed View: the platform keys and the tune count
// are those of his tunes listed (the profile's own numbers count every tune).
function _scopeComposerPage(page, tracks) {
  const fp = page.format_platform || {};
  const n = new Map();
  for (const t of tracks) { const p = fp[t.format] || 'Other formats'; n.set(p, (n.get(p) || 0) + 1); }
  page.platforms = (page.platforms || []).map((x) => ({ ...x, count: n.get(x.platform) || 0 })).filter((x) => x.count > 0);
  page.count = tracks.length;
  // (which of them are scene tunes is the server's to say — core/composers
  // is_scene_track: the "scene · other" split isn't shown for a narrowed page)
  page.scene = tracks.length;
}
// The rest of a paged /search/filter list after its first page (``params``:
// its predicates and order): the pages ``count`` says there are, read at once,
// then on while a page comes back full (the count can be behind) — up to
// _COMPOSER_MAX rows; ``live()`` false (another view opened meanwhile) stops
// the reading.
const _COMPOSER_MAX = 100000;
async function _restPages(params, first, count, live = () => true) {
  const all = first.slice();
  if (first.length < _DRILL_LIMIT) return all;
  const page = (offset) => API('/search/filter', { ...params, offset, limit: _DRILL_LIMIT, fields: 'list' });
  const pages = Math.min(Math.ceil(count / _DRILL_LIMIT), _COMPOSER_MAX / _DRILL_LIMIT);
  const offsets = [];
  for (let i = 1; i < pages; i++) offsets.push(i * _DRILL_LIMIT);
  const got = await Promise.all(offsets.map(page));
  for (const g of got) all.push(...g);
  let last = got.length ? got[got.length - 1] : first;
  while (last.length >= _DRILL_LIMIT && all.length < _COMPOSER_MAX && live()) {
    last = await page(all.length);
    all.push(...last);
  }
  return all;
}
function _composerRest(name, first, count, live, q = null) {
  return _restPages(q ? { composer: name, order: 'platform', q } : { composer: name, order: 'platform' }, first, count, live);
}

function _renderComposerList(view) {
  const { page, tracks, only } = view;
  const rows = composerRows(tracks, page.format_platform, only);
  _platformGroupNext = true;
  _scenePanelKeepNext = true;
  renderTracks(rows);
  if (only || tracks.length < _COMPOSER_MAX) {
    _viewQueueSource = null;               // (every tune, or the platform's: the list itself)
  } else {
    const cq = view.q ? { q: view.q } : {};
    _setCappedSource(tracks.length, _COMPOSER_MAX, page.count, { composer: page.name, ...cq },
                     { url: '/api/search/filter', params: { composer: page.name, order: 'platform', ...cq } },
                     `Composer: ${page.name}`);
    _noteDrillCap(tracks.length, page.count);
  }
  _paintShuffleAllTitle();
}

function _paintComposerPanel(view, reopen) {
  const p = view.page;
  const sub = [];
  if (p.real_name && p.real_name.toLowerCase() !== p.name.toLowerCase()) sub.push(esc(p.real_name));
  if (p.location) sub.push(esc(p.location));
  const lines = [];
  const handles = (p.handles || []).filter((h) => h && h !== p.name && h !== p.real_name);
  if (handles.length) lines.push(`<div class="scp-line"><span class="scp-k">Handles</span>${esc(handles.slice(0, 8).join(', '))}</div>`);
  if ((p.aliases || []).length) lines.push(`<div class="scp-line"><span class="scp-k">Also credited as</span>${esc(p.aliases.slice(0, 8).join(', '))}</div>`);
  if ((p.groups || []).length) lines.push(`<div class="scp-line"><span class="scp-k">Groups</span>${esc(p.groups.slice(0, 8).join(', '))}</div>`);
  const links = (p.links || []).slice(0, 12).map((l) => _linkChip(l.url, l.label, l.title || '')).filter(Boolean).join('');
  const total = (p.platforms || []).reduce((n, x) => n + x.count, 0);
  const keys = [`<button type="button" class="scene-tab" data-plat="" aria-pressed="${view.only ? 'false' : 'true'}">All<span class="scene-tab-count">${total.toLocaleString()}</span></button>`]
    .concat((p.platforms || []).map((x) => {
      const yrs = _yearSpan(x.year_min, x.year_max);
      const fm = (x.formats || []).slice(0, 4).join(', ');
      return `<button type="button" class="scene-tab" data-plat="${esc(x.platform)}" aria-pressed="${view.only === x.platform ? 'true' : 'false'}"`
        + ` title="${esc(fm)}${yrs ? ` · ${esc(yrs)}` : ''}">${esc(x.platform)}`
        + `<span class="scene-tab-count">${x.count.toLocaleString()}${yrs ? ` · ${esc(yrs)}` : ''}</span></button>`;
    }));
  let results = '';
  if ((p.results || []).length) {
    const items = p.results.map((r) => {
      const where = [r.competition, r.party].filter(Boolean).map(esc).join(' · ');
      const title = _safeUrl(r.url) ? `<a href="${esc(r.url)}" target="_blank" rel="noopener">${esc(r.title)}</a>` : esc(r.title);
      return `<li><span class="scp-place">${esc(placeText(r.rank)) || '—'}</span>${title}<span class="scp-where">${where}${r.year ? ` · ${esc(r.year)}` : ''}</span></li>`;
    }).join('');
    const more = p.results_total > p.results.length ? ` (the newest ${p.results.length})` : '';
    results = `<details class="scp-results"><summary>Party results · ${p.results_total.toLocaleString()}${more}</summary><ol>${items}</ol></details>`;
  }
  const html = `<div class="scp-top">`
    + `<div class="scp-photo" hidden><img alt="" decoding="async"></div>`
    + `<div class="scp-id"><h2 class="scp-name">${esc(p.name)}</h2>`
    + (sub.length ? `<div class="scp-sub">${sub.join(' · ')}</div>` : '')
    + lines.join('')
    + (links ? `<div class="scp-links">${links}</div>` : '')
    + `</div>`
    + `<div class="scp-count"><b>${p.count.toLocaleString()}</b> ${p.count === 1 ? 'tune' : 'tunes'}`
    + (p.scene < p.count ? `<span>${p.scene.toLocaleString()} scene · ${(p.count - p.scene).toLocaleString()} other</span>` : '')
    + `</div></div>`
    + `<p class="scp-notes" hidden></p>`
    + results
    + `<div class="scp-keys" role="group" aria-label="Platforms">${keys.join('')}</div>`;
  _showScenePanel(html, 'composer', reopen, (e) => {
    const b = e.target.closest('.scp-keys button[data-plat]');
    if (!b) return;
    view.only = b.dataset.plat || null;
    // (the key pressed is part of the page's address: a reload opens it so)
    // (only while the composer's entry is the one on screen: a search loading
    // over the panel has its own)
    const on = parseRoute(_routeShown.hash);
    if (on && on.view === 'composer' && !_searchLoading()) {
      _routeAs('replace', () => _noteRoute('composer', { name: view.page.name, only: view.only || '' }));
    }
    for (const k of scenePanel.querySelectorAll('.scp-keys button')) k.setAttribute('aria-pressed', k === b ? 'true' : 'false');
    _renderComposerList(view);
    if (view.reload) view.reload();      // (renderTracks cleared it: this key's view)
  });
}

// The profile's notes and photo — Track Info's own (GET /api/artist/info:
// Demozoo-first for scene music), painted when they come, if the page is
// still the one on screen.
async function _loadComposerProfile(page, gen) {
  // (only for a musician Demozoo knows — the card must be his own profile,
  // never a namesake's article a name lookup would find)
  if (page.releaser_id == null) return;
  let info = null;
  try { info = await API('/artist/info', { name: page.name, retro: 1 }); } catch (_) { return; }
  // (still this page: the panel a composer's, of this name — the nav token
  // moved with its own renderTracks)
  if (!scenePanel || scenePanel.hidden || !scenePanel.classList.contains('scene-panel-composer')) return;
  const name = scenePanel.querySelector('.scp-name');
  if (!name || name.textContent !== page.name) return;
  if (!info || info.source !== 'Demozoo' || !String(info.url || '').endsWith(`/sceners/${page.releaser_id}/`)) return;
  if (info && info.found && info.local_bio && info.bio) {
    const notes = scenePanel.querySelector('.scp-notes');
    if (notes) { notes.textContent = info.bio; notes.hidden = false; }
  }
  const src = info && info.found ? _safeUrl(info.image) : '';
  if (src) {
    const wrap = scenePanel.querySelector('.scp-photo');
    const img = wrap && wrap.querySelector('img');
    if (img) {
      img.addEventListener('load', () => { wrap.hidden = false; }, { once: true });
      img.addEventListener('error', () => { wrap.hidden = true; }, { once: true });
      img.src = src;
    }
  }
}

// Track Info's "Composer page" (and any other view's) — the page, Back
// returning to the view on screen.
document.addEventListener('sb:open-composer', (e) => {
  const n = String(e.detail?.name || '').trim();
  if (!n) return;
  // (from over the Stations view: the library takes the pane back first)
  const st = document.getElementById('stations-view');
  if (st && !st.hidden) window.Stations?.hide?.();
  // Back reopens the view on screen as a view (a group list — Artists, a
  // Folders level — has no track rows a snapshot could hold) at its scroll.
  // (from Track Info, the player bar, a radio: whole — _drillIn)
  _drillIn('all', () => showComposer(n, _backToReturnPoint(_viewReturnPoint())));
});

// What a search names, over its results: the artists and albums whose names its
// words start (GET /api/search/names) and the scene musicians it names (any
// spelling, handle or real name — GET /api/artist/composers).  A row opens what
// the Artists / Albums views open; its Back is the search as it was (the
// results, their scroll, the box's text — _backHere → _reshowSearch).  The
// answer is kept on the search (ctx.names): a Back paints it at once.
// [search-names:begin] — tests/js/search_names_panel.test.mjs runs this region with stubs
// The search's free text: no field operators, no quotes ('' under 2 characters).
function searchNameText(q) {
  const text = String(q || '').replace(/(^|\s)-?\w+:("[^"]*"|\S+)/g, ' ').replace(/"/g, ' ').trim();
  return text.length < 2 ? '' : text;
}
// The panel's rows: Artists, Albums, Composers (a row only when it has chips).
// An artist row that is a scene musician the Composers row names is left out
// (the same page twice).
function searchNamesHtml(names, composers) {
  const artists = (names && names.artists) || [], albums = (names && names.albums) || [];
  const comps = Array.isArray(composers) ? composers : [];
  const compNames = new Set(comps.map((c) => String(c.name).toLowerCase()));
  const count = (n) => `<span class="scene-tab-count">${(Number(n) || 0).toLocaleString()}</span>`;
  const rows = [];
  const ar = artists.map((a, i) => ({ a, i }))
    .filter(({ a }) => !(a.composer && compNames.has(String(a.composer).toLowerCase())));
  if (ar.length) {
    rows.push(`<div class="scp-row scp-hits"><span class="scp-k">Artists</span>${ar.map(({ a, i }) =>
      `<button type="button" class="scene-tab scp-hit" data-kind="artist" data-i="${i}">${esc(a.artist)}${count(a.count)}</button>`).join('')}</div>`);
  }
  if (albums.length) {
    rows.push(`<div class="scp-row scp-hits"><span class="scp-k">Albums</span>${albums.map((a, i) => {
      const by = a.compilation ? 'Various artists' : (a.album_artist || a.artist || '');
      return `<button type="button" class="scene-tab scp-hit" data-kind="album" data-i="${i}">${esc(a.album)}`
        + (by ? ` <span class="scp-also">— ${esc(by)}</span>` : '') + `${count(a.count)}</button>`;
    }).join('')}</div>`);
  }
  if (comps.length) {
    rows.push(`<div class="scp-row"><span class="scp-k">Composers</span>${comps.map((c) =>
      `<button type="button" class="scene-tab scp-composer" data-kind="composer" data-name="${esc(c.name)}"`
      + ` title="${esc(c.real_name || c.name)}">${esc(c.name)}`
      + (c.also ? ` <span class="scp-also">(${esc(c.also)})</span>` : '')
      + `${count(c.count)}</button>`).join('')}</div>`);
  }
  return rows.join('');
}
// Open a row: an artist as the Artists view does (a scene musician's page, else
// the artist's albums), an album as its Album link does (_openAlbumOf: by its
// album artist, a compilation whole), a composer's page.
// (a search doesn't follow the View: the names it found open whole — _drillIn)
function openSearchName(kind, row, back) {
  if (!row) return;
  _drillIn('all', () => _openSearchNameIn(kind, row, back));
}
function _openSearchNameIn(kind, row, back) {
  if (kind === 'composer') { showComposer(row.name, back); return; }
  if (kind === 'artist') {
    if (row.composer) showComposer(row.composer, back);
    else showAlbums(row.artist, null, 'artist', back);
    return;
  }
  if (kind === 'album' && row.of) _openAlbumOf({ ...row.of, album: row.of.album || row.album }, back);
}
// [search-names:end]
async function _paintSearchNames(q, ctx) {
  if (ctx.names) { _showSearchNames(ctx); return; }
  const text = searchNameText(q);
  // (the Top result at once — the names it is shown above when they come)
  if (ctx.top) _showSearchNames(ctx, null);
  if (!text) return;
  const gen = _browseNavGen;     // (Galaxy / Stations leave _searchCtx set: the nav token says)
  const [names, composers] = await Promise.all([
    API('/search/names', { q: text, limit: 6 }).catch(() => null),
    API('/artist/composers', { q: text, limit: 6 }).catch(() => null),
  ]);
  if (_searchCtx !== ctx || gen !== _browseNavGen) return;
  // (kept for a Back — not an answer that failed: asked again then)
  if (names || composers) ctx.names = { names, composers };
  _showSearchNames(ctx, { names, composers });
}
function _showSearchNames(ctx, got = ctx.names) {
  const { names, composers } = got || {};
  const html = _searchTopHtml(ctx) + searchNamesHtml(names, composers);
  if (!html) {
    // (a re-read that names nothing now: the panel it had goes)
    if (scenePanel && !scenePanel.hidden && scenePanel.classList.contains('scene-panel-search')) _hideScenePanel();
    return;
  }
  _showScenePanel(html, 'search', null, (e) => {
    const tb = e.target.closest('button[data-top]');
    if (tb) { _onSearchTop(ctx, tb.dataset.top); return; }
    const b = e.target.closest('button[data-kind]');
    if (!b) return;
    const kind = b.dataset.kind;
    const row = kind === 'composer' ? { name: b.dataset.name }
      : ((names && names[kind === 'artist' ? 'artists' : 'albums']) || [])[Number(b.dataset.i)];
    // (Back: these results, as they are now)
    openSearchName(kind, row, _backHere() || _snapshotCurrentView());
  });
  _wireSearchTop(ctx);
}

// ── Discover ──
function _openDiscover(item) {
  if (!item) return;
  if (item.kind === 'winners') return _showWinners({ placeMax: item.place_max || 1 });
  if (item.kind === 'on-this-day') return _showOnThisDay(item.date || _localDay());
  if (item.kind === 'upcoming') return _showUpcoming(item.weeks || 6);
  if (item.kind === 'search' && item.q) {
    document.dispatchEvent(new CustomEvent('sb:search-for', { detail: { q: item.q } }));
    return;
  }
  if (item.kind === 'needs-index') {
    const msg = 'Refresh the Demozoo index in Settings › Metadata to add the party dates.';
    if (isAdminNow()) window.Toast?.action?.(msg, 'Open Metadata', () => openSettings('metadata', 'md-demozoo-refresh'));
    else window.Toast?.info?.(msg);
  }
}

// A chip's tunes (the chip: search operator) — the Chips list's rows.
async function _showChipTracks(key, label, backFn = null, sort = null) {
  const _gen = ++_browseNavGen;
  _noteRoute('scene', { tab: 'chip', name: key, label: label && label !== key ? label : '' });
  _hideGroupFilter();
  _hideGridToggle();
  restoreFullHeader();
  setBrowseHeader(`Chip: ${label}`, backFn || (() => showFacet('chip')));
  _showSkeletonRows();
  // (the chip: search operator — an exact lookup of the tune's chip)
  // (the chips' list is not the View's: nor is a chip's drill — unscoped)
  await _openExactDrill(_gen, { key: `chip\0${key}`, preds: { q: `chip:${key}` }, label: `Chip: ${label}`, unscoped: true,
                                again: (s) => _showChipTracks(key, label, backFn, s) }, sort);
}

// [winners-query:begin] — tests/js/composer_page.test.mjs runs this region as is
// The compo winners' search: the place, then the chip, the decade and the
// competition the keys over the list chose (the search box's operators).
function winnersQuery(f) {
  const parts = [`place:<=${Math.max(1, Number(f.placeMax) || 1)}`];
  if (f.chip) parts.push(`chip:${f.chip}`);
  if (f.decade) parts.push(`year:${f.decade}-${f.decade + 9}`);
  if (f.compo) parts.push(`compo:"${String(f.compo).replace(/"/g, ' ').trim()}"`);
  return parts.join(' ');
}
// [winners-query:end]

async function _showWinners(f = {}) {
  const filt = { placeMax: f.placeMax || 1, chip: f.chip || '', decade: f.decade || 0, compo: f.compo || '' };
  const _gen = ++_browseNavGen;
  _noteRoute(null, {}, `winners\0${JSON.stringify(filt)}`);
  _hideGroupFilter();
  _hideGridToggle();
  restoreFullHeader();
  const label = filt.placeMax > 1 ? `Top ${filt.placeMax} at every party` : 'Compo winners — every party';
  setBrowseHeader(label, () => showFacet('discover'));
  _showSkeletonRows();
  const q = winnersQuery(filt);
  const again = () => _showWinners(filt);
  const [summary, tracks] = await Promise.all([
    _viewData(_gen, API('/library/compo-summary', { place_max: filt.placeMax }), again),
    _viewData(_gen, API('/search/filter', { q, order: 'compo', limit: _DRILL_LIMIT }), again),
  ]);
  if (!summary || !tracks || _gen !== _browseNavGen) return;
  const key = (attr, val, text, n, on) => `<button type="button" class="scene-tab" data-${attr}="${esc(String(val))}" aria-pressed="${on ? 'true' : 'false'}">${esc(text)}`
    + (n != null ? `<span class="scene-tab-count">${n.toLocaleString()}</span>` : '') + '</button>';
  const places = [1, 3].map((n) => key('place', n, n === 1 ? 'Winners' : 'Top 3', null, filt.placeMax === n)).join('');
  const chips = [key('chip', '', 'Every chip', null, !filt.chip)]
    .concat((summary.chips || []).slice(0, 10).map((c) => key('chip', c.key, c.chip.replace(/\s*\(.*\)$/, ''), c.count, filt.chip === c.key))).join('');
  const decades = {};
  for (const y of summary.years || []) { const d = Math.floor(y.year / 10) * 10; decades[d] = (decades[d] || 0) + y.count; }
  const dec = [key('decade', 0, 'Every year', null, !filt.decade)]
    .concat(Object.keys(decades).map(Number).sort((a, b) => b - a).map((d) => key('decade', d, `${d}s`, decades[d], filt.decade === d))).join('');
  const compos = (summary.compos || []).slice(0, 40).map((c) => `<option value="${esc(c.name)}"></option>`).join('');
  const html = `<div class="scp-row" data-group="place"><span class="scp-k">Place</span>${places}</div>`
    + `<div class="scp-row" data-group="chip"><span class="scp-k">Chip</span>${chips}</div>`
    + `<div class="scp-row" data-group="decade"><span class="scp-k">Years</span>${dec}</div>`
    + `<div class="scp-row"><label class="scp-k" for="scp-compo">Competition</label>`
    + `<input id="scp-compo" class="scp-input" type="search" list="scp-compos" placeholder="Any competition (e.g. Amiga Music)" value="${esc(filt.compo)}">`
    + `<datalist id="scp-compos">${compos}</datalist></div>`;
  _showScenePanel(html, 'winners', again, (e) => {
    const b = e.target.closest('button');
    if (!b) return;
    if (b.dataset.place) _showWinners({ ...filt, placeMax: Number(b.dataset.place) });
    else if (b.dataset.chip !== undefined) _showWinners({ ...filt, chip: b.dataset.chip });
    else if (b.dataset.decade !== undefined) _showWinners({ ...filt, decade: Number(b.dataset.decade) });
  });
  const inp = scenePanel ? scenePanel.querySelector('#scp-compo') : null;
  let asked = filt.compo;                    // (Enter and the change it fires: one request)
  const ask = () => {
    const v = inp.value.trim();
    if (v === asked) return;
    asked = v;
    _showWinners({ ...filt, compo: v });
  };
  inp?.addEventListener('change', ask);
  inp?.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); ask(); } });
  _compoGroupNext = false;
  _scenePanelKeepNext = true;
  renderTracks(tracks);
  _setCappedSource(tracks.length, _DRILL_LIMIT, 0, { q }, { url: '/api/search/filter', params: { q, order: 'compo' } }, label);
  _noteDrillCap(tracks.length, 0);
  _setViewReload(`winners\0${q}`, again);
}

async function _showOnThisDay(date, backFn = null) {
  const _gen = ++_browseNavGen;
  _noteRoute(null, {}, `onthisday\0${date || ''}`);
  _hideGroupFilter();
  _hideGridToggle();
  restoreFullHeader();
  const back = typeof backFn === 'function' ? backFn : () => showFacet('discover');   // (Home hands its own)
  setBrowseHeader('On this day', back);
  _showSkeletonRows();
  const again = () => _showOnThisDay(date, backFn);
  const res = await _viewData(_gen, API('/library/on-this-day', { date }), again);
  if (!res || _gen !== _browseNavGen) return;
  const [mm, dd] = String(res.date || date).split('-').map(Number);
  const day = new Date(2000, (mm || 1) - 1, dd || 1).toLocaleDateString(undefined, { day: 'numeric', month: 'long' });
  setBrowseHeader(`On this day — ${day}`, back);
  const parties = (res.parties || []).map((p) => `<span class="scp-party">${esc(p.name)}<span class="scene-tab-count">${p.count.toLocaleString()}</span></span>`).join('');
  const msg = !res.needs_index ? '' : isAdminNow()
    ? '<span class="scp-note">Refresh the Demozoo index (<button type="button" class="settings-link" data-settings-page="metadata" data-settings-anchor="md-demozoo-refresh">Settings › Metadata</button>) to add the party dates.</span>'
    : '<span class="scp-note">Refresh the Demozoo index (Settings › Metadata) to add the party dates.</span>';
  _showScenePanel(`<div class="scp-row"><span class="scp-k">Parties held on ${esc(day)}</span>${parties || msg || '<span class="scp-note">None in your library.</span>'}</div>`, 'day', again);
  _scenePanelKeepNext = true;
  renderTracks(res.tracks || []);
  // (no server shuffle for several parties: Play / Shuffle take the rows listed)
  _viewQueueSource = null;
  _setViewReload(`day\0${date}`, again);
}

async function _showUpcoming(weeks) {
  const _gen = ++_browseNavGen;
  _noteRoute(null, {}, `upcoming\0${weeks}`);
  hideBrowseHeader();
  setGroupHeader('Party coming up');
  _hideGridToggle();
  _showSkeletonRows(8);
  const res = await _viewData(_gen, API('/library/upcoming-parties', { weeks }), () => _showUpcoming(weeks));
  if (!res || _gen !== _browseNavGen) return;
  const rows = (res.series || []).map((s) => {
    const when = new Date(`${s.date}T12:00:00`).toLocaleDateString(undefined, { day: 'numeric', month: 'long', year: 'numeric' });
    return { ...s, upcoming: `${s.series} — ${s.scheduled ? (s.next || 'next edition') + ', ' : 'expected around '}${when}` };
  });
  setBrowseHeader(`Parties coming up — the next ${weeks} weeks`, () => showFacet('discover'), false);
  renderGroupList(rows, 'upcoming', 'count', 'Tracks', (item) => _showSeriesTracks(item, weeks), rows.length > 0);
  _setViewReload(`upcoming\0${weeks}`, () => _showUpcoming(weeks));
}

async function _showSeriesTracks(item, weeks) {
  const _gen = ++_browseNavGen;
  _noteRoute(null, {}, `series\0${(item && item.series) || ''}\0${weeks}`);
  _hideGroupFilter();
  _hideGridToggle();
  restoreFullHeader();
  const label = `${item.series}: past editions`;
  setBrowseHeader(label, () => _showUpcoming(weeks));
  _showSkeletonRows();
  const res = await _viewData(_gen, API('/library/upcoming-parties', { weeks, series: item.key }), () => _showSeriesTracks(item, weeks));
  if (!res || _gen !== _browseNavGen) return;
  renderTracks(res.tracks || []);
  _viewQueueSource = null;                   // (the rows listed: no server shuffle for a series)
  _setViewReload(`series\0${item.key}`, () => _showSeriesTracks(item, weeks));
}

// ── Home (the landing view: js/home.js, lazily loaded) ──────────────────────
// A view entry like the Galaxy's (memory: view-entry invariants): the nav
// token is taken first and checked after every await; the list's surfaces and
// flags go synchronously, so a scan refresh or a late list reply can't paint
// over Home, and a late Home can't paint over the view picked after it.
// The DOM is kept while hidden: Back from a card's view shows it again as it
// was (scroll, each shelf's offset, the card that opened it focused).
let _home = null;                 // home.js controller (mount)
let _homeShown = false;           // #home-view is the view on screen
let _homeDeps = {};               // what app.js hands Home (Track Info, stations, Settings …)
let _homeBroken = false;          // home.js couldn't be loaded
function setHomeDeps(deps) { _homeDeps = { ..._homeDeps, ...(deps || {}) }; }
// (Stations hides #home-view itself when it takes the pane)
function isInHomeView() { return _homeShown && document.getElementById('home-view')?.hidden === false; }
// Home on screen and able to draw the resume card (player.js setOfferSurface:
// otherwise the offer is the toast, as on every other view)
function homeTakesOffer() { return isInHomeView() && !_homeBroken && !(_home && _home.failed); }
function _leaveHome() {
  if (!_homeShown) return;
  _homeShown = false;
  _viewSwitch?.hide(false);
  const view = document.getElementById('home-view');
  if (view) view.hidden = true;
  if (_listWrap) _listWrap.style.display = '';
  try { _home?.hide(); } catch (_) {}
}
// Home's links into the library: each opens its view with a Back to Home as
// it was, focus on the card that opened it.
function _homeBack(focusKey) { return () => showHome({ restore: true, focusKey }); }
function _homeLibDeps() {
  return {
    Player,
    isShown: () => isInHomeView(),
    openAlbum: (it, focusKey) => {
      const back = _homeBack(focusKey);
      if (it.album_artist) return showAlbumTracks(null, it.album_artist, it.album, back);
      return showAlbumTracks(it.artist || '', '', it.album, back);
    },
    openFolder: (path, focusKey) => showFolder(path, false, { back: _homeBack(focusKey) }),
    openComposer: (name, focusKey) => showComposer(name, _homeBack(focusKey)),
    openOnThisDay: (date, focusKey) => _showOnThisDay(date, _homeBack(focusKey)),
    // (a search started from Home: its Back and an emptied box return here —
    // the return point of the view on screen, _viewReturnPoint → 'home')
    openSearch: (q) => document.dispatchEvent(new CustomEvent('sb:search-for', { detail: { q } })),
    openSmart: (key) => document.querySelector(`#nav-smart li[data-view="${key}"]`)?.click(),
    albumRows: (it) => _homeAlbumRows(it),
    folderRows: (path) => API('/library/by-dir', { path, limit: _DRILL_LIMIT }),
    playAlbum: (it, rows) => playAlbum(it, rows),
    openInfo: (tracks, idx) => _infoCallback?.(tracks, idx),
  };
}
// An album card's tracks, in album order (the request its page makes).
function _homeAlbumRows(it) {
  const params = { limit: _DRILL_LIMIT, order: 'album', fields: 'list', album: it.album };
  if (it.album_artist) params.album_artist = it.album_artist;
  else if (it.artist) params.artist = it.artist;
  return API('/search/filter', params);
}
// ▶ on an album card: the album in album order (its page's list; a capped
// catch-all album hands the player a shuffle source of all of it, as the
// album grid's ▶ does — _playAlbumItem).
async function playAlbum(it, rows = null) {
  try {
    // (rows read on hover: the start happens inside the click)
    const tracks = Array.isArray(rows) && rows.length ? rows : await _homeAlbumRows(it);
    if (!Array.isArray(tracks) || !tracks.length) { window.Toast?.warn?.('No tracks found for this album.'); return false; }
    const filter = { album: it.album };
    if (it.album_artist) filter.album_artist = it.album_artist; else if (it.artist) filter.artist = it.artist;
    const source = tracks.length >= _DRILL_LIMIT
      ? { ordered: null, shuffle: { url: SHUFFLE_URL, params: filter }, total: null, label: it.album } : null;
    Player.setQueue(tracks, 0, source ? { source } : {});
    return true;
  } catch (_) { window.Toast?.error?.('Couldn\u2019t play album.'); return false; }
}
// ``restore``: Back from a view opened on Home — no scroll to the top, and a
// re-read only when the data is stale (home.js).  Never rejects: a failed
// import or fetch draws Home's own error state (the boot restore's fallback
// to All Tracks must not fire for Home).
async function showHome({ restore = false, focusKey = null } = {}) {
  const _gen = ++_browseNavGen;
  _noteRoute('home');
  _leaveGalaxy();
  hideBrowseHeader();
  _hideGroupFilter();
  _hideGridToggle();
  _hideScenePanel();
  _hideAlbumGrid();
  setGroupHeader('Home');               // (clears the view flags and the reload)
  _viewIsAllTracks = false;
  currentTracks = [];
  _viewQueueSource = null;
  _searchCtx = null;
  _selected.clear(); _lastClickIdx = -1; _focusedIdx = -1; _updateSelectionBar();
  _clearViewMessage();
  emptyEl.hidden = true;
  loadingEl.hidden = true;
  const view = document.getElementById('home-view');
  if (_listWrap) _listWrap.style.display = 'none';
  if (view) view.hidden = false;
  _homeShown = true;
  _viewSwitch?.hide(true);              // (Home has its own scope switch)
  _updateAzRail();
  // Back to Home (a search started here, a drill): Home again as it was; an
  // in-place re-read (reloadCurrentView: a tag change, a catalogue change)
  // while it is on screen.
  // (the reload is not awaited: reloadCurrentView's guard must not hold while
  // Home reads — a list view picked meanwhile has to take the pane at once)
  _setViewReload('home', () => {
    if (isInHomeView() && _home) _home.refresh({ reason: 'reload' });
    else showHome({ restore: true });
  });
  if (!view) return;
  let mod = null;
  try { mod = await loadHome({ quiet: false }); } catch (_) { mod = null; }
  if (_gen !== _browseNavGen) return;             // another view was picked meanwhile
  if (!mod) {
    _homeBroken = true;
    view.innerHTML = '';
    const box = document.createElement('div');
    box.className = 'home-error';
    const p = document.createElement('p');
    p.className = 'home-error-text';
    p.textContent = 'Home couldn\u2019t be loaded.';
    // (Try again: the import is asked again — lazy_load.js retries with a
    // fresh URL; a success clears the broken state below)
    const again = document.createElement('button');
    again.type = 'button';
    again.className = 'home-key home-key-lead';
    again.dataset.act = 'retry';
    again.textContent = 'Try again';
    again.addEventListener('click', () => { if (isInHomeView()) showHome(); });
    box.append(p, again);
    view.appendChild(box);
    return;
  }
  if (_homeBroken) {
    // (a later load worked: the error line goes, Home mounts in its place)
    _homeBroken = false;
    if (!_home) view.innerHTML = '';
  }
  try {
    if (!_home) _home = mod.mount(view, { ..._homeLibDeps(), ..._homeDeps });
    // (a reply is drawn while Home is the view on screen: a search that
    // failed or was emptied leaves Home there with a newer nav token)
    await _home.show({ restore, focusKey, current: () => isInHomeView() });
  } catch (err) { console.warn('Home:', err); }
}

// ── Library Galaxy view (viz #6) ──────────────────────────────────────────
let _galaxy = null;
function _leaveGalaxy() {
  const view = document.getElementById('galaxy-view');
  const wrap = document.getElementById('track-list-wrap');
  if (view && !view.hidden) view.hidden = true;
  if (wrap) wrap.style.display = '';
}
async function showGalaxy() {
  // Bump the nav token even though Galaxy renders no track list: a group/drill/
  // smart fetch still in flight when the user clicks Galaxy would otherwise pass
  // its own guard (token unchanged) and its renderGroupList/renderTracks would
  // call _leaveGalaxy(), yanking the user back out of the Galaxy they just opened.
  const _gen = ++_browseNavGen;
  _noteRoute('galaxy');
  _leaveHome();
  hideBrowseHeader();
  _hideGroupFilter();
  _hideGridToggle();
  _hideScenePanel();
  // Galaxy is a canvas viz, not a track list — it never goes through
  // renderTracks(), so clear the All-Tracks flag explicitly.  Otherwise, coming
  // from All Tracks, a post-scan refresh would think we're still on All Tracks
  // and renderTracks/_leaveGalaxy would yank the user out of the Galaxy view.
  _viewIsAllTracks = false;
  setGroupHeader('Galaxy');
  // Hide the table surfaces, reveal the galaxy canvas host.
  const wrap = document.getElementById('track-list-wrap');
  const grid = document.getElementById('album-grid');
  const view = document.getElementById('galaxy-view');
  _hideAlbumGrid();
  if (wrap) wrap.style.display = 'none';
  if (grid) grid.hidden = true;
  if (view) view.hidden = false;
  _updateAzRail();                      // (the list's A–Z rail goes with it)
  // Lazy-mount; clicking a cluster filters the library to that format.
  if (!_galaxy && view) {
    const { mountGalaxy } = await import('./viz/galaxy.js');
    if (_gen !== _browseNavGen) return;   // superseded during the (first-mount) import
    _galaxy = mountGalaxy(view, {
      onPickFormat: (fmt, count) => showFormatTracks(fmt, count),
    });
  } else if (_galaxy) {
    _galaxy.reload();
  }
}
async function showFormatTracks(format, count = 0) {
  const _gen = ++_browseNavGen;
  _noteRoute(null, {}, `format\0${format}`);
  restoreFullHeader();
  setBrowseHeader(`Format: ${format}`, () => showGalaxy());
  _hideGridToggle();
  _showSkeletonRows();
  // Same windowed virtual-scroll path as All Tracks, just filtered by format —
  // so even the giant formats (ProTracker 62K, SID 57K, …) are fully
  // browsable, not capped.  The chunked fetcher reads _windowedFilter.
  _windowedFilter = { format };
  _windowedLabel = null;
  const WINDOW_THRESHOLD = 5000;
  // Resolve an AUTHORITATIVE count from the (cached + ETag'd) formats endpoint
  // before choosing the fetch strategy.  The count handed in by the Galaxy view
  // is only a display hint and can be stale if a scan completed while the galaxy
  // was open: a too-low count would pick the single-fetch branch and silently
  // truncate the tail (or under-size the windowed store), and a too-high count
  // would leave phantom skeleton rows past the real data.  The passed count is
  // used only as an instant fallback when the probe itself fails.
  let total = 0;
  try {
    const fmts = await API('/library/formats');
    const hit = Array.isArray(fmts) ? fmts.find(f => f.format === format) : null;
    total = hit ? Number(hit.count) || 0 : 0;
  } catch { total = Number(count) || 0; /* network error → fall back to the hint */ }
  if (_gen !== _browseNavGen) return;   // superseded by a newer view while probing the count
  if (total > WINDOW_THRESHOLD) {
    const sortBy    = (sortKey && WINDOWED_SORT_KEYS.has(sortKey)) ? sortKey : null;
    const sortOrder = sortBy ? (sortAsc ? 'asc' : 'desc') : null;
    _rebuildWindowedStore(total, sortBy, sortOrder);   // renders the windowed store
    // The store fetched server-SORTED chunks, so paint the arrow to match — same
    // as showAll's windowed branch (restoreFullHeader no longer auto-paints it).
    if (sortBy) _paintSortIndicator();
    _setViewReload(`format\0${format}`, () => showFormatTracks(format, count));
    return;
  }
  // Small format: a single format-filtered fetch (no chunking overhead).  Apply
  // the persisted sort in memory + paint the arrow, mirroring showAll's small
  // path AND the windowed format branch above — so the same "Format:" view sorts
  // consistently regardless of size.
  const tracks = await _viewData(_gen, API('/tracks', { format, limit: WINDOW_THRESHOLD, fields: 'list' }), () => showFormatTracks(format, count));
  if (!tracks || _gen !== _browseNavGen) return;   // failed (said so), or superseded by a newer view while fetching
  const rows = sortKey ? _sortRows(tracks, sortKey, sortAsc) : tracks;
  renderTracks(rows);
  if (sortKey) _paintSortIndicator();
  _setViewReload(`format\0${format}`, () => showFormatTracks(format, count));
}

async function showYearTracks(year, total = 0, backFn = null, sort = null) {
  const _gen = ++_browseNavGen;
  _noteRoute('year', { year });
  _hideGroupFilter();
  _hideGridToggle();
  restoreFullHeader();
  const label = `Year: ${year}`;
  setBrowseHeader(label, backFn || (() => showYears()));
  _showSkeletonRows();
  await _openExactDrill(_gen, { key: `year\0${year}`, preds: { year_min: year, year_max: year }, label,
                                again: (s) => showYearTracks(year, total, backFn, s) }, sort);
}

// ── Grid toggle helpers ────────────────────────────────────────────────────────
// The album lists' grid-or-list choice is kept (per browser, ``sb_grid_view``):
// a drill into an album and its Back — or the next visit — show the albums the
// way they were left.  Hiding the key (a view without albums) keeps it.
const _GRID_KEY = 'sb_grid_view';
function _paintGridToggle(btn) {
  btn.textContent = _gridView ? '☰' : '⊞';
  btn.classList.toggle('active', _gridView);
}
function _showGridToggle() {
  const btn = document.getElementById('btn-grid-toggle');
  if (btn) { _paintGridToggle(btn); btn.hidden = false; }
}
function _hideGridToggle() {
  const btn = document.getElementById('btn-grid-toggle');
  if (btn) btn.hidden = true;
}

// ── The group lists' sort menu (browse_sort.js) ──────────────────────────────
// Albums: Recently added (the default) · Recently played · Most played · A–Z
// · Year · Random; Artists, Album Artists and Composers: A–Z · Most tunes ·
// Most played.  The server orders the rows (``sort=``); the choice is kept
// per browser and list (``sb_sort_<view>``).  A list with a menu names it
// just before it renders (``_groupSortNext`` — {view, sort, again}); every
// other group list has none.  Picking an order opens the list again through
// its view entry (``again``).  The A–Z rail is only for a list in letter
// order (``_groupSortAlpha``).
let _groupSortNext = null;
let _groupSortAlpha = true;
let _albumSeed = newSeed();       // Random's order on this page (a new one each time Random is asked)
let _groupSortEl = null;
function _paintGroupSort(spec) {
  _groupSortAlpha = spec ? sortIsAlpha(spec.view, spec.sort) : true;
  if (!groupFilterBar) return;
  if (!spec) { if (_groupSortEl) _groupSortEl.hidden = true; return; }
  if (!_groupSortEl) {
    const wrap = document.createElement('div');
    wrap.id = 'group-sort';
    wrap.className = 'group-sort';
    const sel = document.createElement('select');
    sel.id = 'group-sort-select';
    sel.className = 'group-sort-select';
    const again = document.createElement('button');
    again.type = 'button';
    again.id = 'group-sort-again';
    again.className = 'group-filter-toggle group-sort-again';
    again.textContent = '\u21bb';
    again.title = 'Another random order';
    again.setAttribute('aria-label', 'Another random order');
    wrap.append(sel, again);
    const pick = (key, from) => {
      const sp = wrap._spec;
      if (!sp) return;
      if (key === 'random') _albumSeed = newSeed();
      saveSort(sp.view, key);
      _reopenKeepingKeys(sp.again, from);
    };
    sel.addEventListener('change', () => pick(sel.value, sel));
    again.addEventListener('click', () => pick('random', again));
    const search = groupFilterBar.querySelector('.group-filter-search');
    groupFilterBar.insertBefore(wrap, search || null);
    _groupSortEl = wrap;
  }
  const wrap = _groupSortEl;
  const sel = wrap.querySelector('select');
  const opts = sortsOf(spec.view);
  if (wrap._view !== spec.view) {
    sel.replaceChildren(...opts.map((o) => {
      const op = document.createElement('option');
      op.value = o.key;
      op.textContent = o.label;
      return op;
    }));
    wrap._view = spec.view;
  }
  sel.value = spec.sort;
  sel.setAttribute('aria-label', 'Sort the list');
  sel.title = 'Sort the list';
  wrap.querySelector('#group-sort-again').hidden = spec.sort !== 'random';
  wrap._spec = spec;
  wrap.hidden = false;
}

// A group list opened again by one of its own keys (a sort, the genre-names
// key): as a reload (reloadCurrentView) — no skeleton, no focus taken, its
// filter text kept — and the keyboard back on the key pressed (a closed
// <select> stepped with the arrow keys fires ``change`` at each step).
async function _reopenKeepingKeys(again, focusEl) {
  if (_reloadingView) { again(); return; }
  const filter = (groupFilterBar && !groupFilterBar.hidden && groupFilterInput) ? groupFilterInput.value : '';
  _reloadingView = true;
  try { await again(); } catch (_) { /* the view says so itself */ } finally { _reloadingView = false; }
  if (filter && groupFilterInput && groupFilterBar && !groupFilterBar.hidden) {
    groupFilterInput.value = filter;
    groupFilterInput.dispatchEvent(new Event('input'));
  }
  if (focusEl && focusEl.isConnected && !focusEl.hidden && !focusEl.closest('[hidden]')) {
    try { focusEl.focus({ preventScroll: true }); } catch (_) { /* gone */ }
  }
}

// ── Album grid rendering ───────────────────────────────────────────────────────
// The grid is a pooled virtual list (vlist.js) of GRID ROWS: each pool row is a
// ``display: contents`` wrapper holding one row's cards, so the CSS grid lays
// the cards out as before while only the rows around the viewport exist.  The
// column count comes from the grid's own resolved columns (re-read on resize).
// Cards are wired via EVENT DELEGATION (one click/keydown listener on the
// grid); the focus ring is pure CSS (.album-card:focus-visible).

// Load a card's cover off-DOM and paint it as the art background.  ``tok``
// guards a recycled card: a late load for its previous album is dropped.
// A card recycled to another album (or asked anew) drops the load it had
// running (``__artImg``) and the cover lookup it was waiting on.
function _cancelCardArt(card) {
  card.__artStart = null;
  const prev = card.__artImg;
  if (prev) { card.__artImg = null; prev.onload = null; prev.src = ''; }
  if (card.__artAbort) { card.__artAbort.abort(); card.__artAbort = null; }
}
function _loadAlbumCardArt(card, trackId, tok) {
  const artEl = card.querySelector('.album-card-art');
  if (!artEl) return;
  _cancelCardArt(card);
  const img = card.__artImg = new Image();
  img.decoding = 'async';
  img.onload = async () => {
    // Decode off the main thread when the API is available —
    // ``backgroundImage`` commits paint atomically once the
    // decode promise resolves, so we never paint a half-decoded
    // bitmap during the card's scroll-in.
    try {
      if (typeof img.decode === 'function') await img.decode();
    } catch (_) { /* fallback to onload-only timing */ }
    if (card.__artTok !== tok) return;
    if (card.__artImg === img) card.__artImg = null;
    artEl.style.backgroundImage = `url("${img.src}")`;
    artEl.style.backgroundSize = 'cover';
    artEl.style.backgroundPosition = 'center';
    const initialsEl = artEl.querySelector('.album-card-initials');
    if (initialsEl) initialsEl.style.display = 'none';
    card.classList.add('album-card-art-loaded');
  };
  // fallback=none so art-less albums keep their letter initials instead
  // of the generic ♪ placeholder JPEG overwriting them as a background.
  // Append the library-wide art epoch (bumped on art_refresh, e.g. Use Folder
  // Art changed) so cards loaded after a setting change re-resolve, matching
  // the track list's _fillTrackRow behavior.
  const _e = window.__sbArtEpoch ? `&_t=${window.__sbArtEpoch}` : '';
  img.src = `/api/art/${encodeURIComponent(trackId)}/sm.jpg?fallback=none${_e}`;
}

let _albumGridItems = [];
let _albumGridOnClick = null;
let _albumGridMeta = { nameKey: 'album', countKey: 'count', countLabel: 'Tracks' };
let _albumGridWired = false;
const _albumGridEl = document.getElementById('album-grid');
let _gridCols = 1;
let _gridGap = 16;
let _gridPadTop = 16;
// Album → representative track id, for rows that carry none (one lookup per
// album per session instead of one per scroll-in).
const _albumArtIds = new Map();

async function _playAlbumItem(item) {
  if (item.label || !item.album) { _playNoAlbum(item); return; }
  const name = item.label || item.album || '—';
  const artist = item.artist || item.album_artist || '';
  try {
    // (in album order: disc, track number — as the album's page lists it)
    const params = new URLSearchParams({ album: name, limit: String(_DRILL_LIMIT), order: 'album' });
    if (artist) params.set('artist', artist);
    const tracks = await fetch(`/api/search/filter?${params}`).then(r => r.json());
    if (Array.isArray(tracks) && tracks.length) {
      // An "album" that hit the fetch cap (a 60K-file catch-all bucket) matched
      // more than it returned — same capped-list source as the album drill-down.
      const filter = { album: name };
      if (artist) filter.artist = artist;
      const source = tracks.length >= _DRILL_LIMIT
        ? { ordered: null, shuffle: { url: SHUFFLE_URL, params: filter }, total: null, label: name }
        : null;
      Player.setQueue(tracks, 0, source ? { source } : {});
      window.Toast?.ok?.(`Playing ${name}`);
    } else {
      window.Toast?.warn?.('No tracks found for this album.');
    }
  } catch (_) { window.Toast?.error?.('Couldn’t play album.'); }
}

// A "[No Album]" card's ▶: the rows its drill-down lists (showUntaggedTracks).
async function _playNoAlbum(item) {
  const scope = _albumRowScope(item);
  const params = { ...(scope || {}), untagged: 'album' };
  const label = scope ? `${scope.artist || scope.album_artist} — [No Album]` : '[No Album]';
  try {
    const tracks = await API('/tracks', { ...params, limit: DRILL_ARRAY_MAX, fields: 'list' });
    if (Array.isArray(tracks) && tracks.length) {
      // (more than one page: the player pages the rest, and shuffles all of them)
      const source = tracks.length >= DRILL_ARRAY_MAX
        ? { ordered: { url: '/api/tracks', params }, shuffle: { url: SHUFFLE_URL, params: { ...params } }, total: null, label }
        : null;
      Player.setQueue(tracks, 0, source ? { source } : {});
      window.Toast?.ok?.(`Playing ${label}`);
    } else {
      window.Toast?.warn?.('No tracks found for this album.');
    }
  } catch (_) { window.Toast?.error?.('Couldn’t play album.'); }
}

function _gridCardFor(i) {
  const row = _gridVL && _gridVL.rowFor(Math.floor(i / _gridCols));
  return row ? row.children[i % _gridCols] || null : null;
}

function _wireAlbumGridDelegation(albumGrid) {
  if (_albumGridWired) return;
  _albumGridWired = true;
  const itemOf = (target) => {
    const card = target.closest('.album-card');
    if (!card || card.dataset.idx == null) return null;
    return _albumGridItems[+card.dataset.idx] || null;
  };
  albumGrid.addEventListener('click', (e) => {
    const item = itemOf(e.target);
    if (!item) return;
    if (e.target.closest('.album-card-play')) { e.stopPropagation(); _playAlbumItem(item); return; }
    _albumGridOnClick?.(item);
  });
  albumGrid.addEventListener('keydown', (e) => {
    if (e.key === 'Tab' && !e.altKey && !e.ctrlKey && !e.metaKey) {
      // Only the cards near the viewport exist: Tab / Shift+Tab past the last /
      // first one brings the next card in and focuses it, so the keyboard still
      // walks every card in order (and leaves the grid after the very last).
      const card = e.target.closest('.album-card');
      if (!card || card.dataset.idx == null) return;
      const to = +card.dataset.idx + (e.shiftKey ? -1 : 1);
      if (to < 0 || to >= _albumGridItems.length || _gridCardFor(to)) return;
      e.preventDefault();
      _gridVL.scrollToIndex(Math.floor(to / _gridCols), 'nearest');
      _gridCardFor(to)?.focus({ preventScroll: true });
      return;
    }
    if (e.key !== 'Enter' && e.key !== ' ') return;
    const item = itemOf(e.target);
    if (item) { e.preventDefault(); _albumGridOnClick?.(item); }
  });
}

// Pluralise a group-row count label: "1 Album" / "2 Albums", "1 Track" /
// "3 Tracks".  countLabel is stored plural; drop the trailing "s" when the
// count is exactly 1 so single-item rows read grammatically.
function _countText(n, countLabel) {
  return `${n} ${n === 1 ? countLabel.replace(/s$/, '') : countLabel}`;
}

function _makeAlbumCard() {
  const card = document.createElement('div');
  card.className = 'album-card';
  // Cards behave like buttons; the focus ring is CSS :focus-visible.
  card.tabIndex = 0;
  card.setAttribute('role', 'button');
  card.innerHTML = `
        <div class="album-card-art">
          <span class="album-card-initials"></span>
        </div>
        <div class="album-card-info">
          <div class="album-card-title"></div>
          <div class="album-card-sub"></div>
        </div>`;
  return card;
}

function _fillAlbumCard(card, i) {
  const item = _albumGridItems[i];
  if (!item) return;
  if (card.__item === item && card.dataset.idx === String(i)) return;   // already this album
  card.__item = item;
  const { nameKey, countKey, countLabel } = _albumGridMeta;
  const name = item.label || item[nameKey] || '—';
  const count = item[countKey] || 0;
  const artist = item.artist || item.album_artist || '';
  // Initials from first 2 words (fallback: first 2 chars).
  const words = name.replace(/[^a-zA-Z0-9 ]/g, '').trim().split(/\s+/);
  const initials = words.length >= 2
    ? (words[0][0] + words[words.length - 1][0]).toUpperCase()
    : name.substring(0, 2).toUpperCase();
  card.dataset.idx = i;                 // delegation key → _albumGridItems[idx]
  card.dataset.name = name;
  card.dataset.album = name;
  card.dataset.artist = artist;
  if (item.track_id) card.dataset.trackId = item.track_id; else delete card.dataset.trackId;
  card.setAttribute('aria-label', `${name}, ${_countText(count, countLabel)}`);
  const artEl = card.firstElementChild;
  const initialsEl = artEl.firstElementChild;
  initialsEl.textContent = initials;
  // Play button: album cards only.
  let play = artEl.querySelector('.album-card-play');
  if (nameKey === 'album' && !play) {
    play = document.createElement('button');
    play.className = 'album-card-play'; play.type = 'button'; play.tabIndex = -1;
    play.title = 'Play album'; play.textContent = '▶';
    artEl.appendChild(play);
  } else if (nameKey !== 'album' && play) {
    play.remove(); play = null;
  }
  if (play) play.setAttribute('aria-label', `Play ${name}`);
  const titleEl = card.lastElementChild.firstElementChild;
  titleEl.textContent = name;
  titleEl.title = name;
  card.lastElementChild.lastElementChild.textContent = _countText(count, countLabel);
  // Cover: the album's representative track (aggregation rows carry one);
  // otherwise one /search/filter lookup per album, remembered.
  const key = item.track_id || `${name}\0${artist}`;
  if (card.__artKey === key) return;
  card.__artKey = key;
  const tok = card.__artTok = (card.__artTok || 0) + 1;
  _cancelCardArt(card);                 // (the previous album's load, if still running)
  artEl.style.backgroundImage = '';
  initialsEl.style.display = '';
  card.classList.remove('album-card-art-loaded');
  if (item.label && !item.track_id) return;   // ("[No Album]": no album to find a cover of)
  const start = () => {
    if (card.__artTok !== tok) return;
    if (item.track_id) { _loadAlbumCardArt(card, item.track_id, tok); return; }
    if (_albumArtIds.has(key)) {
      const id = _albumArtIds.get(key);
      if (id) _loadAlbumCardArt(card, id, tok);
      return;
    }
    const params = new URLSearchParams({ album: name, limit: '1' });
    if (artist) params.set('artist', artist);
    const ac = card.__artAbort = new AbortController();
    fetch(`/api/search/filter?${params}`, { signal: ac.signal })
      .then(r => (r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`))))
      .then(tracks => {
        if (card.__artAbort === ac) card.__artAbort = null;
        const id = Array.isArray(tracks) && tracks.length ? tracks[0].id : null;
        _albumArtIds.set(key, id);               // (a failed lookup is asked again next time)
        if (id && card.__artTok === tok) _loadAlbumCardArt(card, id, tok);
      })
      .catch(() => {});
  };
  // While the grid scrolls, a card only remembers what to ask; the cards on
  // screen when it settles ask (_flushGridArt).
  if (_scrollSettled) start(); else card.__artStart = start;
}

// Pool callback: grid row ``r`` = cards r*cols … r*cols+cols-1.
function _fillGridRow(rowEl, r) {
  const first = r * _gridCols;
  const want = Math.max(0, Math.min(_gridCols, _albumGridItems.length - first));
  while (rowEl.children.length < want) rowEl.appendChild(_makeAlbumCard());
  while (rowEl.children.length > want) rowEl.lastElementChild.remove();
  for (let k = 0; k < want; k++) _fillAlbumCard(rowEl.children[k], first + k);
}

// Columns + gaps as the grid resolves them (auto-fill → the window width).
function _gridMeasureCols() {
  if (!_albumGridEl || _albumGridEl.hidden || !_albumGridEl.clientWidth) return false;   // not laid out
  const cs = getComputedStyle(_albumGridEl);
  const cols = Math.max(1, (cs.gridTemplateColumns || '').split(' ').filter(Boolean).length);
  _gridGap = parseFloat(cs.rowGap) || 0;
  _gridPadTop = parseFloat(cs.paddingTop) || 0;
  const changed = cols !== _gridCols;
  _gridCols = cols;
  if (_gridVL) _gridVL.setCount(Math.ceil(_albumGridItems.length / _gridCols));
  return changed;
}

const _gridVL = _albumGridEl && createVirtualList({
  scroller: _albumGridEl, host: _albumGridEl, buffer: 2, rowHeight: 230,
  autoScroll: true,
  make: () => { const d = document.createElement('div'); d.className = 'album-grid-row'; return d; },
  fill: _fillGridRow,
  keyOf: (r) => _albumGridItems[r * _gridCols],
  // A spacer is a full-width grid row; the grid's row gap after it is part of
  // the height it stands for, and an empty one must not add a gap of its own.
  spacer: () => {
    const d = document.createElement('div');
    d.className = 'album-grid-spacer';
    d.style.display = 'none';
    return d;
  },
  setSpacer: (el, px) => {
    if (px < 1) { el.style.display = 'none'; return; }
    el.style.display = '';
    el.style.height = Math.max(0, px - _gridGap) + 'px';
  },
  measurable: (row) => !!row.firstElementChild,
  measure: (row) => row.firstElementChild.getBoundingClientRect().height + _gridGap,
  offset: () => _gridPadTop,
  onResize: () => { if (_gridMeasureCols()) _gridVL.remeasure(); },
  onRender: () => { if (_scrollSettled) _flushGridArt(); },
});
// (covers wait for a grid scroll to settle: _noteListScroll)
if (_albumGridEl) _albumGridEl.addEventListener('scroll', _noteListScroll, { passive: true });

// The grid takes the whole content pane: the (empty) track-list wrapper beside
// it would otherwise claim half the height.
let _gridHidList = false;
// Leave the grid: hide it and let its pool go (nothing renders into a hidden grid).
function _hideAlbumGrid() {
  if (!_albumGridEl) return;
  _albumGridEl.hidden = true;
  if (_gridHidList) { _listWrap.style.display = ''; _gridHidList = false; }
  if (_gridVL && _gridVL.active) {
    _gridVL.reset();
    _albumGridEl.replaceChildren();
  }
}

// ``keepScroll``: the grid on screen shows a new item list (the filter) at the
// same scroll position — its cards are repainted in place.
function _renderAlbumGrid(items, nameKey, countKey, countLabel, onClick, keepScroll = false) {
  const albumGrid = _albumGridEl;
  if (!albumGrid) return;
  _wireAlbumGridDelegation(albumGrid);
  _albumGridItems = items;
  _albumGridOnClick = onClick;
  _albumGridMeta = { nameKey, countKey, countLabel };
  // The empty-list message lives in #track-list-wrap: keep it shown for an
  // empty grid.
  _clearViewMessage();
  if (!items.length) _paintGroupEmpty();
  emptyEl.hidden = items.length > 0;
  _listWrap.style.display = items.length ? 'none' : '';
  _gridHidList = true;
  if (keepScroll && _gridVL.active && !albumGrid.hidden) {
    _gridVL.setCount(Math.ceil(items.length / _gridCols));
    _gridVL.render(true);
    return;
  }
  _gridVL.reset();
  albumGrid.replaceChildren();
  albumGrid.hidden = false;
  document.getElementById('track-table').style.display = 'none';
  albumGrid.scrollTop = 0;
  _gridMeasureCols();                    // the grid is laid out now (not hidden)
  _gridVL.setCount(Math.ceil(items.length / _gridCols));
  _gridVL.remeasure();
  _gridVL.render(true);
}

// Renders a grouped list (artists/albums/genres/years) into the table
function renderGroupList(items, nameKey, countKey, countLabel, onClick, showFilter = true) {
  _leaveGalaxy();          // switching to a group/list view exits the galaxy
  _leaveHome();            // …and Home
  const sortSpec = _groupSortNext;   // (the menu this list has, named by its view entry)
  _groupSortNext = null;
  // Save state for live filtering
  _groupItems    = items;
  _groupNameKey  = nameKey;
  _groupCountKey = countKey;
  _groupLabel    = countLabel;
  _groupOnClick  = onClick;

  currentTracks = [];
  _viewIsAllTracks = false;   // a group list is not the All-Tracks view
  loadingEl.hidden = true;
  emptyEl.hidden = items.length > 0;
  // A Back to this list (_putBack) puts its filter text back at once: the rows
  // drawn are the filtered ones, so its scroll offset can be put back too.
  const back = (_restoring && _restoring.gen === _browseNavGen) ? _restoring.rp : null;
  const backQ = back && showFilter ? String(back.filterQ || '') : '';
  if (!_reloadingView) _groupFilterQ = backQ.trim().toLowerCase();   // a reload re-applies its filter text (reloadCurrentView)

  // Show grid toggle only for album views
  if (nameKey === 'album') {
    _showGridToggle();
  } else {
    _hideGridToggle();
  }

  // Show/hide the browse filter boxes (sidebar + content area) — a Scene list
  // keeps its bar even when empty: its keys switch to the other lists.
  if (showFilter && (items.length > 0 || _sceneTab)) {
    // Sidebar filter (legacy): stays HIDDEN — the content-area bar below is the
    // one visible filter (it duplicated it, half-clipped in the sidebar).  The
    // input is kept because the bar drives the filter through it (input event).
    browseFilterWrap.hidden = true;
    browseFilter.value = '';
    // Content-area filter bar (more prominent)
    if (groupFilterBar) {
      const viewLabel = nameKey === 'artist' ? 'Artists'
        : nameKey === 'album_artist' ? 'Album Artists'
        : nameKey === 'album' ? 'Albums'
        : nameKey === 'genre' ? 'Genres'
        : nameKey === 'year' ? 'Years'
        : nameKey === 'folder' ? 'Folders'
        : _FACETS[nameKey] ? _FACETS[nameKey].label
        : nameKey.charAt(0).toUpperCase() + nameKey.slice(1);
      groupFilterLabel.textContent = `${items.length.toLocaleString()} ${viewLabel}`;
      groupFilterInput.value = backQ;
      browseFilter.value = backQ;
      _groupFilterDigitsAreText = nameKey === 'year';   // (1–6 are view keys elsewhere)
      groupFilterInput.placeholder = `Filter ${viewLabel.toLowerCase()}…`;
      groupFilterBar.hidden = false;
      // Sync: content filter drives both
      groupFilterInput.oninput = () => {
        browseFilter.value = groupFilterInput.value;
        browseFilter.dispatchEvent(new Event('input'));
      };
      // ``preventScroll`` keeps the freshly-opened group view from
      // jumping if the filter input was previously below the viewport.
      // (Not on a reload: the listener is busy elsewhere, e.g. in Settings.)
      // (Nor when a Scene key has it: ←/→ go on from there.)
      // (Nor on a Back, nor while the listener types elsewhere — the search
      // box emptied goes back to this list with the keyboard still there.)
      if (!_reloadingView && !back) setTimeout(() => {
        if (sceneTabsEl && sceneTabsEl.contains(document.activeElement)) return;
        if (_typingElsewhere(groupFilterInput)) return;
        groupFilterInput.focus({ preventScroll: true });
      }, 50);
    }
    _paintSceneTabs();
  } else {
    browseFilterWrap.hidden = true;
    if (groupFilterBar) groupFilterBar.hidden = true;
  }
  _paintGroupSort(sortSpec);

  const shown = _groupFilterQ ? _filterGroupItems(items, _groupFilterQ, nameKey) : items;
  if (_gridView && nameKey === 'album') {
    // Ensure table is hidden, grid is shown
    document.getElementById('track-table').style.display = 'none';
    _resetLists();
    tbody.innerHTML = '';
    _renderAlbumGrid(shown, nameKey, countKey, countLabel, onClick);
  } else {
    // Ensure grid is hidden, table is shown
    _hideAlbumGrid();
    document.getElementById('track-table').style.display = '';
    _renderGroupRows(shown, nameKey, countKey, countLabel, onClick);
  }
  _updateAzRail();
}

// The group rows whose name holds ``q`` (lower-cased, trimmed).
function _filterGroupItems(items, q, nameKey) {
  return items.filter((item) => String(item.label || item[nameKey] || '').toLowerCase().includes(q));
}

// Focus is in a text field other than ``mine`` (the search box, a dialog's field):
// a view opening does not take the keyboard from it.
function _typingElsewhere(mine) {
  const a = document.activeElement;
  if (!a || a === mine || a === document.body) return false;
  return a.tagName === 'INPUT' || a.tagName === 'TEXTAREA' || a.tagName === 'SELECT' || !!a.isContentEditable;
}

// ── Group rows (Artists / Albums / Genres / … as a list) ───────────────────────
// A pooled virtual list like the track rows, sharing the tbody with them; one
// delegated click listener (tbody, ``tr[data-gidx]``) opens a row's drill-down.
let _groupRows = null;   // { items, nameKey, countKey, countLabel, onClick } on screen
// The keyboard row of a group list (J / K move it, Enter opens it — as on a
// track list's ``_focusedIdx``; ↑ / ↓ stay the volume keys): painted with
// ``kb-focused`` as the rows are filled, so it survives row recycling; -1 none.
let _groupCursor = -1;

// [group-cursor:begin] — tests/js/group_filter_focus.test.mjs runs this region as is
// The row J (+1) / K (−1) moves the cursor to in a list of ``n`` rows: one
// step, clamped to the list (from no row, either key lands on the first).
function groupCursorStep(cur, delta, n) {
  if (!(n > 0)) return -1;
  if (cur < 0 || cur >= n) return 0;
  return Math.max(0, Math.min(n - 1, cur + (delta < 0 ? -1 : 1)));
}
// [group-cursor:end]

// The list on screen is a group list as rows (not the album grid, not tracks).
function _groupListKeys() {
  return !!(_groupRows && _groupVL.active && !(currentTracks && currentTracks.length)
            && _listWrap.style.display !== 'none'                        // (Galaxy hides the list)
            && document.getElementById('track-table')?.style.display !== 'none');
}
function _paintGroupCursor() {
  for (const row of _groupVL.rows()) {
    row.classList.toggle('kb-focused', _groupCursor >= 0 && _groupVL.indexOf(row) === _groupCursor);
  }
}
function _moveGroupCursor(i) {
  if (i < 0) return;
  _groupCursor = i;
  _groupVL.scrollToIndex(i, 'nearest');
  _paintGroupCursor();
}
// Enter: open the cursor's row (as a click on it).
function _openGroupCursor() {
  const g = _groupRows;
  const item = g && _groupCursor >= 0 ? g.items[_groupCursor] : null;
  if (item) g.onClick(item);
}

function _groupRowName(item, nameKey) { return item.label || item[nameKey] || '—'; }

function _makeGroupRow() {
  const tr = document.createElement('tr');
  tr.className = 'group-row';
  // Own column classes (not col-title / col-dur): the track-column widths and the
  // user's hide-col-* choices don't apply to a group list — hiding Duration used
  // to blank the counts.  The header (setGroupHeader) has the same two cells.
  tr.innerHTML = `
      <td class="group-name" colspan="12"></td>
      <td class="group-count"></td>`;
  return tr;
}

function _fillGroupRow(tr, i) {
  const g = _groupRows;
  const item = g && g.items[i];
  if (!item) return;
  tr.dataset.gidx = i;
  tr.classList.toggle('kb-focused', i === _groupCursor);
  const title = tr.cells[0];
  title.textContent = _groupRowName(item, g.nameKey);
  title.classList.toggle('group-untagged', !!item.label);   // "[No Artist]" etc.
  // (the Folders view: a folder that can't be reached is greyed with its note;
  // its own count text — a subfolder has none)
  tr.classList.toggle('group-unavailable', !!item.unavailable);
  tr.title = item.rowTitle || '';
  // (an Artists row of a scene musician opens his composer page)
  title.classList.toggle('group-composer', !!item.composer && g.nameKey === 'artist');
  title.title = item.composer && g.nameKey === 'artist' ? 'Opens the composer page' : '';
  tr.cells[1].textContent = item.countText != null ? item.countText : _countText(item[g.countKey] || 0, g.countLabel);
}

const _groupVL = createVirtualList({
  scroller: _listWrap, host: tbody, buffer: VS_BUF, rowHeight: 26,
  make: _makeGroupRow,
  fill: _fillGroupRow,
  keyOf: (i) => (_groupRows ? _groupRows.items[i] : undefined),
  spacer: _makeSpacerRow, setSpacer: _setSpacerRow,
  offset: () => _theadH, topInset: () => _theadH,
  observeResize: true, onResize: _measureThead,
});

// ``keepScroll``: the group list on screen shows a new item list (the filter)
// at the same scroll position — its rows are repainted in place.
function _renderGroupRows(items, nameKey, countKey, countLabel, onClick, keepScroll = false) {
  const keepItem = keepScroll && _groupRows && _groupCursor >= 0 ? _groupRows.items[_groupCursor] : null;
  _clearViewMessage();
  if (!items.length) _paintGroupEmpty();
  emptyEl.hidden = items.length > 0;
  if (!(keepScroll && _groupRows && _groupVL.active)) {
    // Group rows replace the tbody — the track rows (or a previous group list)
    // let go of it first.
    _resetLists();
    tbody.innerHTML = '';
  }
  _groupRows = { items, nameKey, countKey, countLabel, onClick };
  // (new rows: the keyboard row starts afresh — a list read again in place
  // keeps it on the same item while that is still listed)
  _groupCursor = keepItem ? items.indexOf(keepItem) : -1;
  _groupVL.setCount(items.length);
  _measureThead();
  _groupVL.render(true);
}

// ── Grid toggle button handler ─────────────────────────────────────────────────
const _gridToggleBtn = document.getElementById('btn-grid-toggle');
if (_gridToggleBtn) {
  _gridToggleBtn.addEventListener('click', () => {
    _gridView = !_gridView;
    try { localStorage.setItem(_GRID_KEY, _gridView ? '1' : '0'); } catch (_) { /* private mode */ }
    _paintGridToggle(_gridToggleBtn);
    // Re-render current group list (as the filter has it)
    if (_groupItems.length && _groupOnClick) {
      const shown = _groupFilterQ ? _filterGroupItems(_groupItems, _groupFilterQ, _groupNameKey) : _groupItems;
      if (_gridView && _groupNameKey === 'album') {
        document.getElementById('track-table').style.display = 'none';
        _resetLists();
        tbody.innerHTML = '';
        _renderAlbumGrid(shown, _groupNameKey, _groupCountKey, _groupLabel, _groupOnClick);
      } else {
        _hideAlbumGrid();
        document.getElementById('track-table').style.display = '';
        _renderGroupRows(shown, _groupNameKey, _groupCountKey, _groupLabel, _groupOnClick);
      }
      _updateAzRail();   // the A–Z rail belongs to the list, not the grid
    }
  });
}

// ── Browse filter (live filtering of group lists) ──────────────────────────────
// Debounced (150 ms, the quick-search debounce — under the threshold where the
// pause itself reads as lag).  A filtered list re-renders only its window; new
// filter text starts it from its top, while the same text re-applied (an
// in-place reload, reloadCurrentView) keeps the scroll position.
let _browseFilterTimer = null;
let _groupFilterQ = '';         // the filter text the list on screen was built with
function _applyBrowseFilter() {
  clearTimeout(_browseFilterTimer);
  const q = browseFilter.value.trim().toLowerCase();
  if (!_groupItems.length || !_groupOnClick) return;
  const keepScroll = q === _groupFilterQ;
  _groupFilterQ = q;
  const filtered = q ? _filterGroupItems(_groupItems, q, _groupNameKey) : _groupItems;
  if (_gridView && _groupNameKey === 'album') {
    if (!keepScroll && _albumGridEl) _albumGridEl.scrollTop = 0;
    _renderAlbumGrid(filtered, _groupNameKey, _groupCountKey, _groupLabel, _groupOnClick, true);
  } else {
    if (!keepScroll) { _listWrap.scrollTop = 0; _scrollLastY = -1; }
    _renderGroupRows(filtered, _groupNameKey, _groupCountKey, _groupLabel, _groupOnClick, true);
  }
}
browseFilter.addEventListener('input', () => {
  clearTimeout(_browseFilterTimer);
  _browseFilterTimer = setTimeout(_applyBrowseFilter, 150);
});

browseFilter.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    browseFilter.value = '';
    browseFilter.dispatchEvent(new Event('input'));
  }
});

// [group-filter-keys:begin] — tests/js/group_filter_focus.test.mjs runs this region as is
// The group list's filter box takes the keyboard when a list opens, but an
// empty box lets Space (play / pause), / (the search box) and the 1–6 view keys
// through to the page's shortcuts — the digits not on a list filtered by them
// (``digitsAreText``: Years), nor once something is typed (Shift held: text).
// Esc leaves the box for the list, its text kept.  ↓ goes down into the list
// (its keyboard row on the first row — then J / K move it), Enter with text in
// the box opens the keyboard row, else the first match.
// → 'pass' | 'leave' | 'down' | 'open' | null.
function groupFilterKeyAction(e, value, digitsAreText = false) {
  if (e.metaKey || e.ctrlKey || e.altKey || e.isComposing) return null;
  if (e.key === 'Escape') return 'leave';
  if (e.key === 'ArrowDown' && !e.shiftKey) return 'down';
  if (e.key === 'Enter' && !e.shiftKey && value.trim() !== '') return 'open';
  if (value !== '') return null;
  if (e.code === 'Space' || e.key === ' ' || e.key === '/') return 'pass';
  if (!digitsAreText && !e.shiftKey && /^Digit[1-6]$/.test(e.code || '')) return 'pass';
  return null;
}
// [group-filter-keys:end]
// ↓ / Enter in the filter box (groupFilterKeyAction 'down' / 'open'): into the
// list with its keyboard row on the first row, or open that row.
function _groupFilterNav(act, e) {
  // (the rows as typed so far: a filter still waiting out its debounce runs now)
  if (browseFilter.value !== groupFilterInput.value) browseFilter.value = groupFilterInput.value;
  if (browseFilter.value.trim().toLowerCase() !== _groupFilterQ) _applyBrowseFilter();
  if (!_groupListKeys() || !_groupRows.items.length) return;   // (the album grid: its own keys)
  e.preventDefault(); e.stopPropagation();
  _listWrap.focus({ preventScroll: true });   // (the box goes with the list: J / K / Back go on from the page)
  if (act === 'down') _moveGroupCursor(_groupCursor >= 0 ? _groupCursor : 0);
  else { if (_groupCursor < 0) _groupCursor = 0; _openGroupCursor(); }
}
if (groupFilterInput) {
  groupFilterInput.addEventListener('keydown', (e) => {
    const act = groupFilterKeyAction(e, groupFilterInput.value, _groupFilterDigitsAreText);
    if (!act) return;
    if (act === 'down' || act === 'open') { _groupFilterNav(act, e); return; }
    e.preventDefault();                  // (Esc would empty a search-type box)
    // Esc only leaves the box: app.js's global Esc skips text fields, so an
    // open queue / playlists panel closes on the next Esc (the narrow
    // window's drawer closes on this one).
    if (act === 'leave') { _listWrap.focus({ preventScroll: true }); return; }
    // The key again, from the page: its shortcut runs (this one stops here).
    e.stopPropagation();
    groupFilterInput.blur();
    document.dispatchEvent(new KeyboardEvent('keydown', { key: e.key, code: e.code, bubbles: true, cancelable: true }));
  });
}

// ── Browse header helpers ─────────────────────────────────────────────────────
// ── Play-all / Shuffle-all (browse header) ───────────────────────────────────
// Start playing the CURRENT view's whole result set, optionally shuffled.
//   • Shuffle → the player turns shuffle ON and starts on a RANDOM track drawn
//     from the entire set: server-side for a view with a queue source (any size —
//     all 75 000 tracks of a big library are reachable), locally for a complete
//     array.
//   • Play → from the first track, in list order.
function _playAll(shuffle) {
  if (_folderPlayActive()) { _playFolderLevel(shuffle); return; }   // (a Folders level of subfolders)
  const store = currentTracks;
  const src = _viewQueueSource;
  const playable = store && (store._isWindowedStore || (Array.isArray(store) && store.length));
  if (!playable) { window.Toast?.info?.(_viewLoading() ? 'Still loading this view \u2014 try again in a moment.' : 'Nothing to play in this view.'); return; }
  if (shuffle && src && src.shuffle) {
    // ``rows``: a list without an ordered endpoint can only get its list order
    // back (shuffle switched off later) from the rows shown here.
    const rows = (!src.ordered && Array.isArray(store)) ? store : null;
    // A cold deal of a big library takes a few hundred ms: show that the click
    // registered (and stop a second one) instead of sitting there unchanged.
    // (aria-busy only — the flag is what stops the second click.  ``disabled``
    // drops keyboard focus, and the global [aria-disabled] rule forces a
    // not-allowed cursor + pointer-events:none, which reads as "broken".)
    if (_shuffleDealing) return;
    _shuffleDealing = true;
    if (_shuffleAllBtn) _shuffleAllBtn.setAttribute('aria-busy', 'true');
    const deal = ++_shuffleDealId;
    const release = () => {
      if (deal !== _shuffleDealId) return;      // a newer deal owns the button now
      _shuffleDealing = false;
      if (_shuffleAllBtn) _shuffleAllBtn.removeAttribute('aria-busy');
    };
    // The player gives up on a page that never answers (PAGE_TIMEOUT_MS) and
    // resolves false → the toast below.  This timer is only the backstop for a
    // browser without AbortSignal.timeout: the button must not stay dead for the
    // session.  A second click supersedes the stuck deal (it resolves null).
    let reported = false;
    const bail = setTimeout(() => {
      if (deal !== _shuffleDealId) return;
      reported = true;
      release();
      window.Toast?.error?.('Couldn\u2019t start shuffle \u2014 try again.');
    }, SHUFFLE_DEAL_BAIL_MS);
    Player.playSource(src, { shuffle: true, rows }).then((ok) => {
      if (ok) window.Toast?.ok?.(_shuffleScopeText(src));
      // (Every track here offline: the player's 'offlinequeue' says so instead.)
      else if (ok === false && !reported && !Player.lastStartAllOffline) window.Toast?.error?.('Couldn\u2019t start shuffle \u2014 try again.');
    }).finally(() => { clearTimeout(bail); release(); });
    return;
  }
  // One confirmation, and only once something actually started: playFrom answers
  // true / false, or a promise when it has to fetch the first rows (null = a newer
  // click took over — say nothing).
  let started = true;
  if (store._isWindowedStore || !shuffle) {
    started = playFrom(0, { explicit: false });               // windows the queue where it can
  } else {
    const r = Player.setQueue(store, 0, { shuffle: true });   // a complete list: deal all of it
    started = r === undefined ? true : r;
  }
  Promise.resolve(started).then((ok) => {
    if (!ok) {
      // false: nothing started and nothing said it yet (a failed first page;
      // "everything offline" has its own message).  null: said so already.
      if (ok === false && !Player.lastStartAllOffline) {
        window.Toast?.error?.('Couldn\u2019t start playback \u2014 try again.');
      }
      return;
    }
    // No shuffle source for this view: deal what is queued — but only once the
    // NEW queue is in place (playFrom may have had to fetch its first rows).
    if (shuffle && !Player.shuffle) Player.toggleShuffle();
    if (shuffle) window.Toast?.ok?.('Shuffling this view.');
  });
}

// "Shuffling all 251,026 tracks" — the one place the listener is told that the
// shuffle covers the whole view, not the rows on screen.
function _shuffleScopeText(src) {
  const total = Player.queueSource?.total ?? src?.total;
  const n = typeof total === 'number' && total > 0 ? `${total.toLocaleString()} tracks` : 'every matching track';
  const label = src?.label && src.label !== 'All Tracks' ? ` \u00b7 ${src.label}` : '';
  return `Shuffling ${src?.label === 'All Tracks' ? 'all ' : ''}${n}${label}.`;
}

let _playAllBtn = null, _shuffleAllBtn = null;
let _shuffleDealing = false;       // a "Shuffle all" request is in flight
let _shuffleDealId = 0;
const SHUFFLE_DEAL_BAIL_MS = 25000; // backstop only — the player times a page out after 20 s
function _ensurePlayAllBtns() {
  if (_playAllBtn) return;
  _playAllBtn = document.createElement('button');
  _playAllBtn.id = 'browse-play-all';
  _playAllBtn.className = 'browse-play-btn';
  _playAllBtn.type = 'button';
  _playAllBtn.textContent = '▶ Play all';
  _playAllBtn.setAttribute('aria-label', 'Play all');
  _playAllBtn.title = 'Play all (P)';
  _playAllBtn.addEventListener('click', () => _playAll(false));
  _shuffleAllBtn = document.createElement('button');
  _shuffleAllBtn.id = 'browse-shuffle-all';
  _shuffleAllBtn.className = 'browse-play-btn';
  _shuffleAllBtn.type = 'button';
  _shuffleAllBtn.textContent = '⤮ Shuffle';
  _shuffleAllBtn.setAttribute('aria-label', 'Shuffle all');
  _shuffleAllBtn.title = 'Shuffle all (Shift+P)';
  _shuffleAllBtn.addEventListener('click', () => _playAll(true));
  // The view sets its queue source AFTER the header, so say what Shuffle covers
  // when the pointer / focus gets there.
  _shuffleAllBtn.addEventListener('pointerenter', _paintShuffleAllTitle);
  _shuffleAllBtn.addEventListener('focus', _paintShuffleAllTitle);
  // Lead the header: Play · Shuffle · crumb · … · Back.
  browseHdr.insertBefore(_shuffleAllBtn, browseHdr.firstChild);
  browseHdr.insertBefore(_playAllBtn, browseHdr.firstChild);
}

// ── Addresses: every view has one (routes.js; UX8 item 9, desktop only) ──────
// A view entry names its address right after it takes its nav token
// (``_noteRoute``): a new history entry (pushState) for a new view; the same
// entry (replaceState) for the view on screen opened again (a retry, a
// re-read, the View switch, a sort), for a view opened in place of another (a
// redirect: ``_routeAs('replace', …)``), for the page's first view and for a
// view Back / Forward opened.  Before a new entry goes in, the view left keeps
// its place in its own entry (``sbPlace``: the scroll offsets, the group
// filter's text, the selected rows — what _putBack puts back) and, for this
// page, its return point (``_routeLeft``: how to open it again exactly — a
// search's rows as they are, a snapshot, its own Back).  Back / Forward
// (popstate) open the entry's view from that return point, else (after a
// reload) from its address, the place put back once it is drawn and only
// while it is still the view on screen (_putBack: the nav token).  The browse
// header's Back key walks the same history when the entry before is one of
// this page's views (``sbIdx`` > 0), else it runs the view's own Back.
// [routes:begin] — tests/js/routes.test.mjs runs this region with stubs
let _routeMode = 'push';       // 'push' | 'replace' | 'keep' (a view a track link opens: the link's address stays)
let _routeSeq = 0;             // bumped by every view entry's address: "the listener went elsewhere"
let _routeBooted = false;      // the page's first address takes the place of its entry
let _routeShown = { hash: '', key: '', idx: 0 };   // the entry on screen
const _routeLeft = new Map();  // history index → the return point of the view left there (this page)
const _ROUTE_LEFT_MAX = 200;
const _ROUTE_SEL_MAX = 500;    // selected rows kept in an entry's place (history state stays small)
let _routeDeps = { openStations: null };
let _drillScopeNext = null;     // the scope a drill opened now opens in (null: the View) — _drillIn

// A drill opened from a track somewhere the View doesn't narrow (a search,
// the queue, a folder, Track Info, the player bar, a track link) opens whole
// ('all'), so the track it was opened from is in it; from a list the View
// narrows (All Tracks, a scoped drill) it follows the View (``null``).  Read
// by each drill's entry in its synchronous start; its reopenings keep it.
function _drillIn(scope, fn) {
  const was = _drillScopeNext;
  _drillScopeNext = scope;
  try { return fn(); } finally { _drillScopeNext = was; }
}
function _rowScope() {
  const recent = _smartViewToken === _browseNavGen && _smartViewKey === 'recently-added';
  return _viewIsAllTracks || recent || (_viewReload && _viewReload.scoped) ? null : 'all';
}
function _routeAs(mode, fn) {
  const was = _routeMode;
  _routeMode = mode;
  try { return fn(); } finally { _routeMode = was; }
}
function _histState() {
  try { const s = history.state; return s && typeof s === 'object' ? s : {}; } catch (_) { return {}; }
}
function _histIdx(st = _histState()) { return Number.isInteger(st.sbIdx) && st.sbIdx >= 0 ? st.sbIdx : null; }
// The page's address with ``hash``.  A new entry is pushed with the address
// on screen less any Settings address (``urlWithoutSettings()``: no library
// entry ever carries one), then given its own (``_routeUrl``).  While Settings
// is open its address stays on screen (it is Settings'; on close admin.js puts
// the view's back from ``sbRoute``: settings_link.urlWithoutSettings).
function _plainUrl(hash) { return `${location.pathname}${location.search}${hash || ''}`; }
function _routeUrl(hash) { return isSettingsHash(location.hash) ? _plainUrl(location.hash) : _plainUrl(hash); }
function _pushRoute(state, hash, settingsHash = null) {
  history.pushState(state, '', urlWithoutSettings());
  history.replaceState(state, '', settingsHash ? _plainUrl(settingsHash) : _plainUrl(hash));
}
// What of a return point the history keeps (no functions), and back.
function _placeOf(rp) {
  if (!rp) return null;
  let place = null;
  // (a selection of thousands of rows stays in the page's own return point
  // only — not copied, not written)
  const big = rp.place && Array.isArray(rp.place.sel) && rp.place.sel.length > _ROUTE_SEL_MAX;
  try { place = rp.place ? JSON.parse(JSON.stringify(big ? { ...rp.place, sel: [] } : rp.place)) : null; } catch (_) { place = null; }
  return { top: rp.top || 0, gridTop: rp.gridTop || 0, filterQ: rp.filterQ || '', place };
}
// The place an entry kept, for its route — none for a search (search.js draws
// it later than the open returns: the place would land on the list before it).
function _routePlace(route, st) { return _placeFrom(route && route.view === 'search' ? null : st && st.sbPlace); }
// (a pair [index, id] of a kept row)
const _rowPair = (x) => Array.isArray(x) && x.length === 2 && Number.isInteger(x[0]);
function _placeFrom(p) {
  const o = p && typeof p === 'object' ? p : {};
  // (an entry's place is the history's: one of another shape — an older build,
  // a hand-made entry — is none)
  const pl = o.place;
  const ok = pl && typeof pl === 'object' && Array.isArray(pl.sel) && pl.sel.every(_rowPair)
    && (pl.focus == null || _rowPair(pl.focus)) && (pl.last == null || _rowPair(pl.last));
  return { top: Number(o.top) || 0, gridTop: Number(o.gridTop) || 0,
           filterQ: typeof o.filterQ === 'string' ? o.filterQ : '', place: ok ? pl : null, key: null };
}
// The return point of what is on screen — the Stations view's too (it takes no
// nav token: the library view under it is not what the listener sees).
// (by the entry on screen: a sidebar click hides the Stations view before the
// next view's entry runs — stations.js, app.js sb:library-pick)
function _routeReturnPoint() {
  const r = parseRoute(_routeShown.hash);
  if (r && r.view === 'stations') {
    const sview = r.args.sview;
    return { top: 0, gridTop: 0, filterQ: '', place: null, key: null, stations: true,
             open: () => _openStations(sview) };
  }
  // (a view not drawn yet has no place to keep: Back opens it from its address)
  if (_viewLoading()) return null;
  return _viewReturnPoint();
}

// A view entry's address — call it right after ``++_browseNavGen``.  ``view``
// null: a view with no address (``key`` tells it from itself: opened again, it
// keeps its entry).
function _noteRoute(view, args = {}, key = '') {
  // (keep: a view in place of the one the entry names — a redirect, a re-read —
  // is no new place: the listener didn't go anywhere)
  if (_routeMode === 'keep') return;
  _routeSeq++;
  const hash = view ? (routeHash(view, args) || '') : '';
  const st = _histState();
  const idx = _histIdx(st) ?? 0;
  const same = hash ? hash === st.sbRoute : (!!key && key === st.sbKey && !st.sbRoute);
  const nav = _navMarkNow();
  try {
    if (!_routeBooted || _routeMode === 'replace' || same) {
      history.replaceState({ ...st, sbRoute: hash, sbKey: key, sbIdx: idx, sbNav: nav, sbScope: _drillScopeNext || '' }, '', _routeUrl(hash));
    } else {
      const rp = _routeReturnPoint();
      if (rp) _routeLeft.set(idx, rp); else _routeLeft.delete(idx);
      // (Settings open: the entry left gets its own address again; the new one
      // shows Settings' while it stays open)
      const settingsHash = isSettingsHash(location.hash) ? location.hash : null;
      try {
        if (settingsHash) history.replaceState({ ...st, sbIdx: idx, sbPlace: _placeOf(rp) }, '', _plainUrl(st.sbRoute));
        else history.replaceState({ ...st, sbIdx: idx, sbPlace: _placeOf(rp) }, '');
      } catch (_) { /* (the place not kept: the push below still goes) */ }
      _pushRoute({ sbRoute: hash, sbKey: key, sbIdx: idx + 1, sbPlace: null, sbNav: nav, sbScope: _drillScopeNext || '' }, hash, settingsHash);
      for (const k of [..._routeLeft.keys()]) if (k > idx || k < idx - _ROUTE_LEFT_MAX) _routeLeft.delete(k);
    }
  } catch (_) { /* no history API: the views still open */ }
  _routeBooted = true;
  _routeShown = { hash, key, idx: _histIdx() ?? idx };
}

// The entry on screen's address (``_routeRestore`` puts it back on the entry
// on screen — a search that didn't land: the view it left is still there).
function _routeNow() {
  const st = _histState();
  return { hash: _routeShown.hash, key: _routeShown.key, nav: typeof st.sbNav === 'string' ? st.sbNav : '',
           scope: typeof st.sbScope === 'string' ? st.sbScope : '' };
}
function _routeRestore(r) {
  if (!r || typeof r.hash !== 'string') return;
  _routeSeq++;
  try {
    const st = _histState();
    history.replaceState({ ...st, sbRoute: r.hash, sbKey: r.key || '', sbNav: r.nav || '', sbScope: r.scope || '', sbPlace: null },
                         '', _routeUrl(r.hash));
  } catch (_) { /* no history API */ }
  _routeShown = { hash: r.hash, key: r.key || '', idx: _histIdx() ?? _routeShown.idx };
}

// The browse header's Back key: through the history while the entry before is
// one of this page's views (Back / Forward then walk the same steps), else the
// view's own Back (a page opened at a view's address: one level up).
function _routeBackKey(fn) {
  if (typeof fn !== 'function' || fn._sbRouteBack) return fn;
  const key = function (ev) {
    const idx = _histIdx();
    if (idx !== null && idx > 0 && !window.__sbSettingsOpen?.()) {
      try { history.back(); return undefined; } catch (_) { /* below */ }
    }
    return fn.call(this, ev);
  };
  key._sbRouteBack = true;
  return key;
}

// Back / Forward.
function _onRoutePop(e) {
  const st = e && e.state && typeof e.state === 'object' ? e.state : {};
  let idx = _histIdx(st);
  const route = parseRoute(location.hash);
  // (an entry an older build of this page left in the tab — before views had
  // addresses: its Back went up one level)
  if (idx === null && !route && st.sbBrowse) { _legacyBrowseBack(); return; }
  _routeSeq++;                          // (a track link still drawing: the listener went elsewhere)
  // (an entry no view of ours made, with no address of ours — the skip link's
  // #content: the view on screen stays, and the entry is its, so the history's
  // numbering holds)
  if (idx === null && !route) {
    const rp = _routeReturnPoint();
    if (rp) _routeLeft.set(_routeShown.idx, rp);
    const n = _routeShown.idx + 1;
    for (const k of [..._routeLeft.keys()]) if (k >= n) _routeLeft.delete(k);
    try {
      history.replaceState({ sbRoute: _routeShown.hash, sbKey: _routeShown.key, sbIdx: n, sbPlace: null,
                             sbNav: _navMarkNow(), sbScope: '' }, '', _routeUrl(_routeShown.hash));
      _routeShown = { ..._routeShown, idx: n };
    } catch (_) {}
    return;
  }
  if (window.__sbSettingsOpen?.()) {
    // Settings closes (admin.js, after this) and the view under it stays: its
    // entry goes back in on top.
    try {
      _pushRoute({ sbRoute: _routeShown.hash, sbKey: _routeShown.key, sbIdx: (idx ?? _routeShown.idx) + 1, sbPlace: null,
                   sbNav: _navMarkNow() }, _routeShown.hash);
    } catch (_) { /* no history API */ }
    _routeShown = { ..._routeShown, idx: _histIdx() ?? _routeShown.idx };
    return;
  }
  // The view left: Forward / Back to it opens it again as it was.
  const left = _routeReturnPoint();
  if (left) _routeLeft.set(_routeShown.idx, left);
  let typed = false;
  if (idx === null) {
    // (an address typed into the bar: an entry of its own from now on — the
    // entries that were ahead of the one left are gone, and so are their views)
    typed = true;
    idx = _routeShown.idx + 1;
    for (const k of [..._routeLeft.keys()]) if (k >= idx) _routeLeft.delete(k);
    try { history.replaceState({ ...st, sbRoute: location.hash, sbKey: '', sbIdx: idx, sbPlace: null }, ''); } catch (_) {}
  }
  _routeShown = { hash: typeof st.sbRoute === 'string' ? st.sbRoute : location.hash, key: st.sbKey || '', idx };
  const rp = typed ? null : _routeLeft.get(idx);
  if (!(route && route.view === 'stations') && !(rp && rp.stations)) {
    document.dispatchEvent(new CustomEvent('sb:library-pick'));   // (the Stations view goes)
  }
  // (a view put back from its return point is the one its entry was written
  // for: the entry stays as it is — a track link's stays the link)
  if (rp) _routeAs('keep', () => _putBack(rp));
  else _routeAs('replace', () => {
    if (route) { _putBack({ ..._routePlace(route, st), open: () => _drillIn(st.sbScope === 'all' ? 'all' : null, () => _openRoute(route)) }); return; }
    _openLanding();
  });
  // (the sidebar's mark as it was on that entry: a view reopened from its
  // return point is no sidebar click)
  if (typeof st.sbNav === 'string' && !(route && route.view === 'stations') && !(rp && rp.stations)) _setNavMark(st.sbNav);
}

// The sidebar entry marked now ('library:albums', 'smart:history'; '' for none)
// and back.
function _navMarkNow() {
  const li = document.querySelector('#nav-library li.active, #nav-smart li.active');
  if (!li || !li.dataset.view) return '';
  return `${li.closest('#nav-smart') ? 'smart' : 'library'}:${li.dataset.view}`;
}
function _setNavMark(mark) {
  const [section, view] = String(mark || '').split(':');
  document.querySelectorAll('#nav-library li, #nav-smart li').forEach((x) => {
    x.classList.remove('active'); x.removeAttribute('aria-current');
  });
  const li = view ? _navEntry(section === 'smart' ? 'smart' : 'library', view) : null;
  if (li) { li.classList.add('active'); li.setAttribute('aria-current', 'page'); }
}

// Back onto a pre-addresses entry ({sbBrowse}, left by an older build in this
// tab's history): as that build did — up one level (the view's Back), the entry
// armed again so the next Back walks on.
function _legacyBrowseBack() {
  if (!browseHdr.hidden && typeof browseBack.onclick === 'function') {
    const fn = browseBack.onclick;
    try { history.pushState({ sbBrowse: true }, '', urlWithoutSettings()); } catch (_) {}
    // (Settings open over the view: that Back closes Settings — admin.js — and the view stays)
    if (window.__sbSettingsOpen?.()) return;
    fn();
  }
}

// The view keeps its place in its entry — a reload, or Back to it after one,
// puts it back: written a moment after the listener scrolls, clicks or
// presses a key (a page going away can't be counted on to write it: Chromium
// drops a replaceState made in pagehide), and on pagehide as well.
let _routePlaceTimer = null;
const _ROUTE_PLACE_MS = 500;      // (≤ 2 writes a second: well under the browsers' history-call throttles)
function _onRouteHide() {
  if (_routePlaceTimer) { clearTimeout(_routePlaceTimer); _routePlaceTimer = null; }
  if (!_routeBooted) return;
  try { history.replaceState({ ..._histState(), sbPlace: _placeOf(_routeReturnPoint()) }, ''); } catch (_) {}
}
function _routePlaceSoon() {
  if (!_routeBooted || _routePlaceTimer) return;
  _routePlaceTimer = setTimeout(() => {
    _routePlaceTimer = null;
    const st = _histState();
    // (only the entry of the view on screen: a Back mid-wait has moved on)
    if (_histIdx(st) !== _routeShown.idx || (st.sbRoute || '') !== _routeShown.hash) return;
    try { history.replaceState({ ...st, sbPlace: _placeOf(_routeReturnPoint()) }, ''); } catch (_) {}
  }, _ROUTE_PLACE_MS);
}

const _NAV_VIEW = { home: 'home', all: 'all', folders: 'folders', artists: 'artists', 'album-artists': 'album_artists',
                    albums: 'albums', genres: 'genres', years: 'years', galaxy: 'galaxy' };
const _NAV_FALLBACK = { home: () => showHome(), all: () => showAll(), folders: () => showFolders(),
                        artists: () => showArtists(), 'album-artists': () => showAlbumArtists(), albums: () => showAlbums(),
                        genres: () => showGenres(), years: () => showYears(), galaxy: () => showGalaxy() };
// The sidebar entry a route's view sits under (its highlight, opened from an address).
const _ROUTE_NAV = { album: 'albums', artist: 'artists', 'artist-tracks': 'artists', 'album-artist': 'album_artists',
                     'album-artist-tracks': 'album_artists', name: 'album_artists', composer: 'scene', scene: 'scene',
                     genre: 'genres', year: 'years', 'folders-at': 'folders' };
function _navEntry(section, view) {
  return document.querySelector(section === 'smart' ? `#nav-smart li[data-view="${view}"]`
                                                    : `#nav-library li[data-view="${view}"]`);
}
// A sidebar entry's view, opened as a click opens it (the highlight and the
// kept last view follow); ``fallback`` when the page has no such entry.
function _openNav(section, view, fallback) {
  const li = _navEntry(section, view);
  if (li) return _clickAndDraw(li);
  return fallback ? fallback() : undefined;
}
// The sidebar's highlight on ``view`` of the Library section (none: no entry).
function _markNav(view) {
  document.querySelectorAll('#nav-library li, #nav-smart li').forEach((x) => {
    x.classList.remove('active'); x.removeAttribute('aria-current');
  });
  const li = view ? _navEntry('library', view) : null;
  if (li) { li.classList.add('active'); li.setAttribute('aria-current', 'page'); }
}
function _openLanding() { return _openNav('library', 'home', () => showHome()); }
function _openStations(sview) {
  const fn = _routeDeps.openStations;
  return typeof fn === 'function' ? fn(sview) : undefined;
}

// Open the view of a route (an address: the page's own at load, an entry
// Back / Forward reached after a reload).  → the view entry's promise.
function _openRoute(r) {
  const a = (r && r.args) || {};
  const view = r && r.view;
  if (Object.hasOwn(_NAV_VIEW, view)) return _openNav('library', _NAV_VIEW[view], _NAV_FALLBACK[view]);
  if (view === 'smart') {
    return _openNav('smart', a.key, () => (a.key === 'duplicates' ? showDuplicates() : showSmart(a.key, a.key)));
  }
  if (view === 'stations') return _openStations(a.sview);
  if (view === 'search') {
    if (!_routeBooted) _markNav(null);     // (a page opened at a search: no sidebar entry is its)
    // (search.js: the box shows the text, the full results open)
    document.dispatchEvent(new CustomEvent('sb:search-for', { detail: { q: a.q } }));
    return undefined;
  }
  if (view === 'track') { _markNav(null); return _openTrackLink(a); }
  _markNav(_ROUTE_NAV[view] || null);
  switch (view) {
    case 'scene':
      if (!a.name || a.tab === 'discover') return showFacet(a.tab);
      if (a.tab === 'composer') return showComposer(a.name);
      if (a.tab === 'chip') return _showChipTracks(a.name, a.label || a.name);
      return showFacetTracks(a.tab, a.name);
    case 'album': return showAlbumTracks(a.artist || null, a.aa || null, a.name, null);
    case 'artist': return showAlbums(a.name, null, 'artist');
    case 'album-artist': return showAlbums(null, a.name, 'album_artist');
    case 'artist-tracks': return showArtistTracks(a.name, null);
    case 'album-artist-tracks': return showAlbumArtistTracks(a.name, null);
    case 'name': return showNameAlbums(a.name);
    case 'composer': return showComposer(a.name, null, a.only || null);
    case 'genre': return showGenreTracks(a.name);
    case 'year': return showYearTracks(a.year);
    case 'folders-at': return showFolders(a.path, a.root || null);
    case 'folder': return showFolder(a.path, !!a.recursive);
    default: return _openLanding();
  }
}

// The page opened at a route (app.js, at boot: it beats "Open on"): that view
// in place of the landing, its kept place put back.
function openRoute(r) {
  const st = _histState();
  // (the entry's own scope — a view opened whole — when the entry is this address's)
  const whole = st.sbScope === 'all' && (st.sbRoute === location.hash || isSettingsHash(location.hash));
  const p = _routeAs('replace', () => _putBack({ ..._routePlace(r, st), open: () => _drillIn(whole ? 'all' : null, () => _openRoute(r)) }));
  // (a reload: the sidebar's mark as it was — a search keeps the one it had)
  if (typeof st.sbNav === 'string' && st.sbRoute === location.hash && r && r.view !== 'stations') _setNavMark(st.sbNav);
  return p;
}
// [routes:end]

// ── Track links: ``#/track/<id>?tune=&t=`` ──────────────────────────────────
// The track's album (else its folder) opens with the track's row picked and in
// view, and a notice "▶ Play from 0:42" starts it there.  Only index data is
// read (GET /api/tracks/{id}, the album's list): never Track Info, never a
// prewarm — an online collection's file is fetched once Play is pressed.
async function _openTrackLink(args) {
  const _gen = ++_browseNavGen;
  _noteRoute('track', args);
  const seq = _routeSeq;
  let row = null;
  try { row = await API(`/tracks/${encodeURIComponent(args.id)}`); } catch (_) { row = null; }
  if (_gen !== _browseNavGen || seq !== _routeSeq) return 'superseded';
  if (!row || !row.id) {
    window.Toast?.info?.('That link names a track this library doesn’t have — or one this account can’t see.');
    _routeAs('replace', () => _openLanding());
    return 'missing';
  }
  const folder = _folderOfTrack(row);
  let opened = null;
  _routeAs('keep', () => _drillIn('all', () => {
    if (row.album) {
      opened = row.album_artist ? showAlbumTracks(null, row.album_artist, row.album, null)
        : showAlbumTracks(row.artist || '', '', row.album, null, row);
    } else if (folder) {
      opened = showFolder(folder);
    } else {
      // (no album, no folder: the track on its own)
      _hideGroupFilter();
      _hideGridToggle();
      restoreFullHeader();
      setBrowseHeader(row.title || 'Track', () => showAll());
      opened = renderTracks([row]);
    }
  }));
  // (a newer view — a click, a Back: _routeSeq moves — has the last word; the
  // nav token can't tell, the view's own drawing moves it)
  const seq2 = _routeSeq;
  try { await opened; } catch (_) { return 'failed'; }
  await _whenDrawn();
  if (seq2 !== _routeSeq) return 'superseded';
  let idx = -1;
  for (const id of trackLinkIds(args)) {
    idx = typeof currentTracks?.findIndex === 'function' ? currentTracks.findIndex((x) => x && x.id === id) : -1;
    if (idx >= 0) break;
  }
  if (idx < 0) {
    window.Toast?.info?.('The linked track isn’t in this list now.');
    return 'absent';
  }
  _selected.clear();
  _selected.add(idx);
  _lastClickIdx = idx;
  _refreshSelectionClasses();
  _updateSelectionBar();
  _focusAndPulse(idx);
  const t = _peekTrack(currentTracks, idx);
  // (a place to start from only where the length is known: the seek is by share of it)
  const at = Number.isInteger(args.t) && args.t > 0 && t.duration > 0 && args.t < t.duration ? args.t : 0;
  window.Toast?.action?.(`“${t.title || 'This track'}”`, at ? `▶ Play from ${clockText(at)}` : '▶ Play',
                         () => _playLinked(t, at), 20000);
  return 'ok';
}
// The list on screen has its rows (its loading rows are gone), or ~5 s passed.
function _whenDrawn() {
  return new Promise((resolve) => {
    let n = 0;
    const look = () => { if (!_viewLoading() || ++n > 300) resolve(); else setTimeout(look, 16); };
    look();
  });
}
// A linked track's Play: from its row (the list plays on after it), at ``at``
// seconds once it plays.
function _playLinked(t, at) {
  const j = _rowIndexOf(t, -1);
  if (j >= 0) playFrom(j); else Player.setQueue([t], 0, { oneOff: true });   // (not in the list: on its own)
  if (!(at > 0)) return;
  const dur = Number(t.duration) || 0;
  if (!dur) return;                                   // (no length known: from its start)
  const until = Date.now() + 20000;
  const tick = () => {
    if (Player.currentTrackId === t.id && Player.playing) { Player.seek((at / dur) * 100); return; }
    if (Date.now() < until) setTimeout(tick, 150);
  };
  setTimeout(tick, 150);
}

// "Copy link" (the row menu, Track Info): this server's address of the track
// — the place it plays at when it is the playing one.
function copyTrackLink(t) {
  const sec = t && Player.currentTrackId === t.id ? Player.currentTime : null;
  const link = trackLink(location.origin, t, sec);
  if (!link) return Promise.resolve(false);
  return copyText(link, { clipboard: navigator.clipboard || null, doc: document }).then((ok) => {
    if (ok) window.Toast?.ok?.('Link copied — it opens the track’s album with the track picked.');
    else window.Toast?.error?.(`Couldn’t copy the link: ${link}`);
    return ok;
  });
}

// ── Radio ways in (item 3): the row menu and the header's Radio key ─────────
// "Radio from here": a seeded radio session (app.js ``sb:start-radio``).
function _radioFrom(t) {
  window.dispatchEvent(new CustomEvent('sb:start-radio', { detail: { kind: 'seed', seedTrack: t } }));
}
// "More like this": the track and 29 like it, played as a list (no session:
// it doesn't refill).
async function _moreLikeThis(t) {
  let rows = null;
  try { rows = await API('/smart/radio', { seed: t.id, limit: 29 }); } catch (_) { rows = null; }
  const list = (Array.isArray(rows) ? rows : (rows && Array.isArray(rows.tracks) ? rows.tracks : []))
    .filter((x) => x && x.id).slice(0, 30);
  if (!list.length) { window.Toast?.error?.('Couldn’t find tracks like this one — try again.'); return; }
  const r = Player.setQueue(list, 0);
  Promise.resolve(r === undefined ? true : r).then((ok) => {
    if (ok) window.Toast?.ok?.(`Playing ${list.length} tracks like “${t.title || 'this track'}”.`);
  });
}
// The header's Radio key (a composer's page, an album, a folder): Library
// Radio over the view's tunes (``q``, known operators only — /smart/station).
let _radioKeyBtn = null;
let _headerRadio = null;
// A quoted operator value.  A quote can't be inside one: a value with quotes
// in it gives its longest piece between them ('J.S. Bach: "Open" Goldberg
// Variations' → "Goldberg Variations").  album: / artist: / album_artist:
// match a word start (api/search.py), so an album's radio also deals an album
// whose name starts with this one's ("Greatest Hits II") by the same artist —
// and an album with no artist / album artist to narrow it gets no Radio key.
// A share address with a user name / password in it (ftp://user:pass@host/…):
// never in the page's address, the history or a request's query.
const _hasUserinfo = (p) => /^[a-z][a-z0-9+.-]*:\/\/[^/?#]*@/i.test(String(p || ''));
// (a folder's history key without its address: FNV-1a of the path)
function _pathKey(p) {
  let h = 0x811c9dc5;
  const str = String(p || '');
  for (let i = 0; i < str.length; i++) { h ^= str.charCodeAt(i); h = Math.imul(h, 0x01000193) >>> 0; }
  return h.toString(36);
}
const _RADIO_Q_MAX = 500;      // (/api/smart/station's q limit: _Q_MAX)
const _qv = (v) => {
  const parts = String(v).split('"').map((x) => x.trim()).filter(Boolean);
  const best = parts.reduce((a, b) => (b.length > a.length ? b : a), '');
  return `"${best}"`;
};
function _ensureRadioKey() {
  if (_radioKeyBtn) return;
  _ensurePlayAllBtns();
  const b = document.createElement('button');
  b.id = 'browse-radio';
  b.className = 'browse-play-btn';
  b.type = 'button';
  // (the glyph comes from a fallback font: its own line box would make the key
  // taller than Play all / Shuffle beside it)
  const g = document.createElement('span');
  g.setAttribute('aria-hidden', 'true');
  g.style.lineHeight = '0';
  g.textContent = '◉';
  b.append(g, ' Radio');
  b.hidden = true;
  b.addEventListener('click', () => {
    const d = _headerRadio;
    if (d) window.dispatchEvent(new CustomEvent('sb:start-radio', { detail: { kind: 'library', q: d.q, label: d.label, scope: d.scope || '' } }));
  });
  _shuffleAllBtn.after(b);
  _radioKeyBtn = b;
}
// ``scope``: the view's when it was opened whole ('all'); none — the
// account's View (/smart/station reads it).
function _showHeaderRadio(q, label, scope = null) {
  if (!q || !String(q).trim() || String(q).length > _RADIO_Q_MAX || _hasUserinfo(String(q).replace(/^\w+:"/, ''))) return;
  _ensureRadioKey();
  _headerRadio = { q, label, scope };
  _radioKeyBtn.hidden = false;
  _radioKeyBtn.title = `Radio: an endless mix of ${label}`;
  _radioKeyBtn.setAttribute('aria-label', `Start a radio of ${label}`);
}
function _hideHeaderRadio() {
  _headerRadio = null;
  if (_radioKeyBtn) _radioKeyBtn.hidden = true;
}

window.addEventListener('popstate', _onRoutePop);
window.addEventListener('pagehide', _onRouteHide);
for (const t of ['scroll', 'click', 'keyup']) document.addEventListener(t, _routePlaceSoon, { capture: true, passive: true });

function setBrowseHeader(label, backFn, playable = true) {
  browseHdr.hidden = false;
  browseCrumb.textContent = label;
  browseCrumb.title = label;               // the crumb ellipsises when it is long
  // A root view (All Tracks) has nowhere to go back to: it still gets the header
  // — that is where Play all / Shuffle live — just without the Back button.
  const hasBack = typeof backFn === 'function';
  // (the key goes back through the history when the entry before is one of
  // this page's views — Back / Forward then walk the same way: _routeBackKey)
  browseBack.onclick = hasBack ? _routeBackKey(backFn) : null;
  browseBack.hidden = !hasBack;
  _hideExportBtn();
  _hideBestMatchBtn();          // (the search view puts it back: _paintBestMatchBtn)
  _hideSearchFix();             // (…and its near-match line: _paintSearchFix)
  if (_searchCountsNode) _searchCountsNode.hidden = true;   // (…and its counts line: _paintSearchCounts)
  _ensurePlayAllBtns();
  // Only track-list views are "playable"; group/grid drill-in crumbs are not.
  _playAllBtn.hidden = !playable;
  _shuffleAllBtn.hidden = !playable;
  _paintShuffleAllTitle();
  _hideHeaderRadio();           // (a composer, an album, a folder puts it back: _showHeaderRadio)
}

// Say what Shuffle covers: a capped list shuffles every MATCHING track, not just
// the rows listed (the crumb's "showing first N" describes the list only).
function _paintShuffleAllTitle() {
  if (!_shuffleAllBtn) return;
  // (a Folders level of subfolders: both keys cover everything under it)
  const folder = _folderPlayActive();
  if (_playAllBtn) _playAllBtn.title = folder ? 'Play everything in this folder and its subfolders (P)' : 'Play all (P)';
  if (folder) { _shuffleAllBtn.title = 'Shuffle everything in this folder and its subfolders (Shift+P)'; return; }
  const src = _viewQueueSource;
  const n = src && typeof src.total === 'number' && src.total > 0 ? src.total : 0;
  _shuffleAllBtn.title = (src && src.shuffle)
    ? (n ? `Shuffle all ${n.toLocaleString()} matching tracks (Shift+P)`
         : 'Shuffle all matching tracks (Shift+P)')
    : 'Shuffle all (Shift+P)';
}

// Is a dialog actually ON SCREEN?  Class / attribute tests are not enough: the
// Stations info panel is a permanent role="dialog" that is hidden by its PARENT's
// CSS, and the shortcuts sheet (a role="dialog" too) is hidden by a class.
// (Runs on a keypress only.)
function _modalOpen() {
  for (const el of document.querySelectorAll('.pl-modal-backdrop, [role="dialog"], [role="alertdialog"], #admin-overlay, #shortcuts-overlay')) {
    if (el.getClientRects().length) return true;
  }
  return false;
}

function hideBrowseHeader() { browseHdr.hidden = true; _dupViewActive = false; _hideExportBtn(); _currentBrowsePath = null; _hideScenePanel(); _hideSearchFix(); }

// Keyboard: P = Play all, Shift+P = Shuffle all — whenever a playable track list
// is showing and focus isn't in a text field.
document.addEventListener('keydown', (e) => {
  if ((e.key !== 'p' && e.key !== 'P') || e.metaKey || e.ctrlKey || e.altKey) return;
  const el = document.activeElement;
  if (el && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.tagName === 'SELECT' || el.isContentEditable)) return;
  if (_modalOpen()) return;                // never play "behind" an open dialog
  const playable = _folderPlayActive() || (currentTracks && (currentTracks._isWindowedStore ||
    (Array.isArray(currentTracks) && currentTracks.length)));
  if (!playable) return;
  e.preventDefault();
  _playAll(e.shiftKey);
});

// Locate now-playing — the ⌾ player-bar button and the G key.
document.getElementById('btn-locate')?.addEventListener('click', locateNowPlaying);
document.addEventListener('keydown', (e) => {
  if ((e.key !== 'g' && e.key !== 'G') || e.metaKey || e.ctrlKey || e.altKey) return;
  const el = document.activeElement;
  if (el && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.tagName === 'SELECT' || el.isContentEditable)) return;
  if (_modalOpen()) return;
  e.preventDefault();
  locateNowPlaying();
});

// Export CSV button — injected into browse-header when a view supports it
function _showExportBtn(onClick) {
  _hideExportBtn();
  const btn = document.createElement('button');
  btn.id = 'btn-export-csv';
  btn.className = 'btn-export-csv';
  btn.textContent = 'Export CSV';
  btn.addEventListener('click', onClick);
  browseHdr.insertBefore(btn, browseBack);
}
function _hideExportBtn() {
  const existing = document.getElementById('btn-export-csv');
  if (existing) existing.remove();
}

// ── Panel mutual exclusivity ─────────────────────────────────────────────────
// Any right-side panel fires 'panelopen' when it opens; all others auto-close.
function _firePanelOpen(name) {
  document.dispatchEvent(new CustomEvent('panelopen', { detail: { panel: name } }));
}

function _closeSimilar() {
  if (simPanel && !simPanel.hidden) simPanel.hidden = true;
}
function _closeLyrics() {
  _hideLyricsPanel();
}

// Listen for other panels opening — close ours
document.addEventListener('panelopen', (e) => {
  const who = e.detail?.panel;
  if (who !== 'similar')  _closeSimilar();
  if (who !== 'lyrics')   _closeLyrics();
});

// ── Similar tracks ─────────────────────────────────────────────────────────────
async function showSimilar(trackId) {
  _firePanelOpen('similar');
  simPanel.hidden = false;
  simList.innerHTML = '<li style="color:var(--text2);padding:8px 12px">Loading…</li>';
  try {
    const results = await API(`/search/similar/${trackId}`, { k: 10 });
    simList.innerHTML = '';
    results.forEach(({ track: t, score }) => {
      const li = document.createElement('li');
      li.innerHTML = `
        <span class="sim-score">${(score * 100).toFixed(0)}%</span>
        <div class="sim-title">${esc(t.title)}</div>
        <div class="sim-artist">${esc(t.artist)}</div>`;
      li.addEventListener('dblclick', () => Player.playTrack(t));
      li.addEventListener('click', () => {
        const idx = currentTracks.findIndex(x => x.id === t.id);
        if (idx >= 0) playFrom(idx); else Player.playTrack(t);
      });
      simList.appendChild(li);
    });
  } catch {
    simList.innerHTML = '<li style="color:var(--text2);padding:8px 12px">Semantic search not available.</li>';
  }
}

simBtn.addEventListener('click', () => {
  const id = simBtn.dataset.id;
  if (!id) return;
  if (simPanel.hidden) showSimilar(id); else simPanel.hidden = true;
});

// Update playing highlight when track changes — and when a start fails or
// plays after all (statechange: the marker stands down while nothing plays).
Player.on('trackchange', () => markPlayingRow());
Player.on('statechange', () => markPlayingRow());

// ── Lyrics panel ──────────────────────────────────────────────────────────────
// The looks are css/lyrics-styles.css, keyed on the shared UI style
// (ui_style.js → :root[data-ui-style]) and on #lyrics-panel[data-lyrics]:
//   loading | synced | plain | empty | error | radio
// Retro hi-fi shows synced lyrics as a VFD teleprompter (the current line lit in
// the middle of the window) and plain ones as a printed lyric sheet; Modern is
// the glass panel.  Only lyrics with LRC timestamps follow the music.

const lyricsBtn     = document.getElementById('btn-lyrics');
const lyricsPanel   = document.getElementById('lyrics-panel');
const lyricsBody    = document.getElementById('lyrics-body');
const lyricsContent = document.getElementById('lyrics-content');
const lyricsSource  = document.getElementById('lyrics-source');
const lyricsClose   = document.getElementById('btn-lyrics-close');
const lyricsLive    = document.getElementById('lyrics-live');
const lyricsCounter = document.getElementById('lyrics-counter');
const _lyricsRmq    = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : null;

lyricsBtn.setAttribute('aria-controls', 'lyrics-panel');
lyricsBtn.setAttribute('aria-expanded', 'false');

// ── Lyrics panel resize handle ───────────────────────────────────────────────
// Drag the left edge, or focus it and press ←/→ (16 px a step).
{
  const handle = document.getElementById('lyrics-resize');
  if (handle && lyricsPanel) {
    const MIN_W = 200, MAX_W = 700;
    const setW = (w, save) => {
      w = Math.max(MIN_W, Math.min(MAX_W, Math.round(w)));
      lyricsPanel.style.width = w + 'px';
      handle.setAttribute('aria-valuenow', String(w));
      if (save) { try { localStorage.setItem('sb_lyrics_w', lyricsPanel.style.width); } catch (_) {} }
    };
    handle.setAttribute('aria-valuemin', String(MIN_W));
    handle.setAttribute('aria-valuemax', String(MAX_W));
    let startX, startW;
    handle.addEventListener('pointerdown', (e) => {
      e.preventDefault();
      startX = e.clientX;
      startW = lyricsPanel.offsetWidth;
      handle.classList.add('dragging');
      handle.setPointerCapture(e.pointerId);
    });
    handle.addEventListener('pointermove', (e) => {
      if (!handle.hasPointerCapture(e.pointerId)) return;
      // Dragging left = wider panel (panel is on the right side)
      setW(startW - (e.clientX - startX), false);
    });
    const endDrag = (e) => {
      if (!handle.classList.contains('dragging')) return;
      handle.classList.remove('dragging');
      if (handle.hasPointerCapture(e.pointerId)) handle.releasePointerCapture(e.pointerId);
      setW(lyricsPanel.offsetWidth, true);
    };
    handle.addEventListener('pointerup', endDrag);
    handle.addEventListener('pointercancel', endDrag);
    handle.addEventListener('keydown', (e) => {
      if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
      if (e.altKey || e.metaKey || e.ctrlKey) return;
      e.preventDefault();
      e.stopPropagation();                 // arrows are app-wide shortcuts (volume)
      setW(lyricsPanel.offsetWidth + (e.key === 'ArrowLeft' ? 16 : -16), true);
    });
    // Restore saved width
    let saved = null;
    try { saved = localStorage.getItem('sb_lyrics_w'); } catch (_) {}
    if (saved && parseInt(saved, 10) > 0) setW(parseInt(saved, 10), false);
    else handle.setAttribute('aria-valuenow', '450');
  }
}

// Formats that never have lyrics (rendered/converted, no metadata tags)
const _NO_LYRICS_FMTS = new Set([
  'SID', 'PSID', 'MOD', 'S3M', 'XM', 'IT', 'MTM', 'MED', 'OCT',
  '669', 'DBM', 'AHX', 'HVL', 'ULT', 'STM', 'FAR', 'AMF', 'GDM',
  'IMF', 'OKT', 'SFX', 'WOW', 'DSM', 'MID', 'MIDI',
]);

let _lyricsTrackId   = null;   // track ID we fetched lyrics for
let _lyricsLines     = null;   // array of { time: seconds|null, text }
let _lyricsSynced    = false;  // true if timestamps available
let _lyricsLineEls   = [];     // the .lyrics-line elements, by line index
let _lyricsTimed     = [];     // indexes of the lines that carry a timestamp

// LRC parsing is shared with Track Info's Lyrics tab (utils.js parseLRC).
const _parseLRC = parseLRC;

function _parsePlain(text) {
  return text.split('\n').map(line => ({ time: null, text: line }));
}

function _lyricsRetro() { return document.documentElement.dataset.uiStyle === 'retro'; }

/** Say `msg` to screen readers (one polite line; empty = nothing). */
function _lyricsSay(msg) {
  if (!lyricsLive || lyricsPanel.hidden || !msg) return;
  lyricsLive.textContent = '';
  // a fresh text node after a clear, so the same line said twice is said again
  setTimeout(() => { lyricsLive.textContent = msg; }, 30);
}

/**
 * A state instead of lyrics: loading / empty / error / radio.  `msg` is the
 * line shown (the classes .lyrics-loading / .lyrics-empty as before).
 */
function _setLyricsState(state, msg, say = false) {
  const refocus = _lyricsFocusInText();
  _stopLyricsSync();
  _lyricsLines  = null;
  _lyricsSynced = false;
  _lyricsLineEls = [];
  _lyricsTimed   = [];
  lyricsPanel.dataset.lyrics = state;
  lyricsContent.removeAttribute('role');
  lyricsContent.removeAttribute('aria-label');
  lyricsBody.removeAttribute('tabindex');
  lyricsBody.removeAttribute('role');
  lyricsBody.removeAttribute('aria-label');
  lyricsBody.scrollTop = 0;
  if (lyricsCounter) lyricsCounter.textContent = '';
  lyricsContent.innerHTML = '';
  const div = document.createElement('div');
  div.className = state === 'loading' ? 'lyrics-loading' : 'lyrics-empty';
  div.textContent = msg;
  lyricsContent.appendChild(div);
  if (refocus && lyricsClose) lyricsClose.focus();
  if (say) _lyricsSay(msg);
}

/** True while the keyboard focus is on the lyrics themselves (a line or the
 *  focusable text) — a re-render then hands it on instead of dropping it. */
function _lyricsFocusInText() {
  const a = document.activeElement;
  return !!a && (a === lyricsBody || lyricsContent.contains(a));
}

/**
 * Render lyrics lines into the panel DOM.  `synced` lyrics without a single
 * timed line are shown as plain ones (nothing to follow).
 */
function _renderLyrics(lines, synced, track = null) {
  const refocus = _lyricsFocusInText();
  lyricsContent.innerHTML = '';
  _lyricsLineEls = [];
  _lyricsTimed   = [];

  if (!lines || lines.length === 0) {
    if (refocus && lyricsClose) lyricsClose.focus();
    _setLyricsState('empty', 'No lyrics available', true);
    return;
  }
  synced = !!synced && lines.some(ln => ln.time !== null);
  _lyricsLines  = lines;
  _lyricsSynced = synced;
  lyricsPanel.dataset.lyrics = synced ? 'synced' : 'plain';
  lyricsBody.scrollTop = 0;

  const frag = document.createDocumentFragment();
  if (!synced) {
    // The printed sheet's heading (Retro hi-fi shows it; Modern hides it).
    const head = document.createElement('div');
    head.className = 'lyrics-sheet-head';
    const t = document.createElement('div');
    t.className = 'lyrics-sheet-title';
    t.textContent = (track && track.title) || '';
    const a = document.createElement('div');
    a.className = 'lyrics-sheet-artist';
    a.textContent = (track && (track.artist || track.album_artist)) || '';
    head.append(t, a);
    if (t.textContent || a.textContent) frag.appendChild(head);
  }
  lines.forEach((ln, i) => {
    const div = document.createElement('div');
    const timed = synced && ln.time !== null;
    div.className = 'lyrics-line' + (timed ? ' synced' : '') + (!ln.text ? ' lyrics-gap' : '');
    div.textContent = ln.text || '';
    div.dataset.idx = i;
    if (timed) {
      // A line plays from its time (click, or Enter / Space when focused).
      div.setAttribute('role', 'button');
      div.tabIndex = -1;
      if (!ln.text) div.setAttribute('aria-label', 'Instrumental');
      _lyricsTimed.push(i);
    }
    _lyricsLineEls.push(div);
    frag.appendChild(div);
  });
  lyricsContent.appendChild(frag);

  if (synced) {
    lyricsContent.setAttribute('role', 'group');
    lyricsContent.setAttribute('aria-label', 'Synced lyrics. Up and Down move through the lines, Enter plays from a line.');
    lyricsBody.removeAttribute('tabindex');
    lyricsBody.removeAttribute('role');
    lyricsBody.removeAttribute('aria-label');
    _lyricsLineEls[_lyricsTimed[0]].tabIndex = 0;
    // (lyrics landing after the panel closed start following on the next open)
    if (!lyricsPanel.hidden) _startLyricsSync();
    if (refocus) {
      const to = _lyricsLineEls.find(el => el.tabIndex === 0);
      if (to) to.focus({ preventScroll: true });
    }
  } else {
    lyricsContent.removeAttribute('role');
    lyricsContent.removeAttribute('aria-label');
    // The text scrolls with the keyboard too.
    lyricsBody.tabIndex = 0;
    lyricsBody.setAttribute('role', 'group');
    lyricsBody.setAttribute('aria-label', 'Lyrics text');
    if (lyricsCounter) lyricsCounter.textContent = '';
    if (refocus) lyricsBody.focus({ preventScroll: true });
  }
}

/**
 * Lyrics sync — driven by Player's timeupdate event (fires ~4×/sec) and
 * `seeked` (a seek re-syncs at once).  More reliable than rAF because it uses
 * the exact same time values that drive the seek bar and time display.
 * Pausing stops the ticks, so the lit line stays where the music stopped.
 *
 * Player.on() has no off(), so we register ONE persistent listener per event
 * and gate it with _lyricsSyncActive.
 */
let _lyricsSyncLastActive = -1;
let _lyricsSyncActive     = false;
let _lyricsHoldUntil      = 0;      // the user scrolled / browsed: don't follow until then
let _lyricsRecenter       = false;  // a follow was held back — catch up when the hold ends
let _lyricsSayTimer       = null;

function _lyricsActiveAt(t) {
  // Find the active line: last line whose time <= current playback position
  let active = -1;
  for (let i = 0; i < _lyricsLines.length; i++) {
    if (_lyricsLines[i].time !== null && _lyricsLines[i].time <= t) active = i;
  }
  return active;
}

/** Light the active line: .active, .past, .near (its neighbours), aria-current. */
function _paintLyricsActive(active) {
  for (let i = 0; i < _lyricsLineEls.length; i++) {
    const el = _lyricsLineEls[i];
    const ln = _lyricsLines[i];
    if (!el || !ln) continue;
    const on = i === active;
    el.classList.toggle('active', on);
    el.classList.toggle('past', ln.time !== null && i < active);
    el.classList.toggle('near', !on && active >= 0 && Math.abs(i - active) === 1);
    if (on) el.setAttribute('aria-current', 'true'); else el.removeAttribute('aria-current');
  }
  if (lyricsCounter) {
    const pos = _lyricsTimed.indexOf(active);
    lyricsCounter.textContent = `${pos < 0 ? 0 : pos + 1}/${_lyricsTimed.length}`;
  }
  // The keyboard's way in follows the lit line while focus is elsewhere.
  if (!lyricsContent.contains(document.activeElement)) {
    const target = _lyricsLineEls[active >= 0 && _lyricsLines[active].time !== null ? active : _lyricsTimed[0]];
    for (const i of _lyricsTimed) _lyricsLineEls[i].tabIndex = _lyricsLineEls[i] === target ? 0 : -1;
  }
}

function _lyricsHeld() { return performance.now() < _lyricsHoldUntil; }

/** Scroll `el` to the middle of the window. */
function _lyricsScrollTo(el, behavior) {
  if (!el || lyricsPanel.hidden) return;
  const br = lyricsBody.getBoundingClientRect();
  const er = el.getBoundingClientRect();
  if (!br.height) return;
  const top = lyricsBody.scrollTop + (er.top - br.top) - (lyricsBody.clientHeight - er.height) / 2;
  lyricsBody.scrollTo({ top: Math.max(0, top), behavior });
}

/**
 * Bring the active line (before the first line: the first timed one) to the
 * middle.  `how`: 'tick' (line by line), 'seek', 'snap' (open / look / size —
 * no animation).  Retro glides every line (the teleprompter); Modern keeps
 * its instant line-by-line step and glides only big jumps; reduced motion
 * never glides.
 */
function _lyricsFollow(active, prev, how) {
  if (_lyricsHeld()) { _lyricsRecenter = true; return; }
  _lyricsRecenter = false;
  const idx = active >= 0 ? active : _lyricsTimed[0];
  let behavior;
  if (how === 'snap' || (_lyricsRmq && _lyricsRmq.matches)) behavior = 'instant';
  else if (_lyricsRetro()) behavior = 'smooth';
  else behavior = (prev < 0 || Math.abs(active - prev) >= 3) ? 'smooth' : 'instant';
  _lyricsScrollTo(_lyricsLineEls[idx], behavior);
}

function _lyricsSync(t, how = 'tick') {
  if (!_lyricsSyncActive || !_lyricsLines || !_lyricsSynced) return;
  if (typeof t !== 'number' || isNaN(t)) return;
  const active = _lyricsActiveAt(t);
  if (active === _lyricsSyncLastActive && how === 'tick') {
    if (_lyricsRecenter && !_lyricsHeld()) _lyricsFollow(active, active, 'seek');
    return;
  }
  const prevActive = _lyricsSyncLastActive;
  _lyricsSyncLastActive = active;
  if (active !== prevActive || how === 'snap') _paintLyricsActive(active);
  _lyricsFollow(active, prevActive, how);
}

// Single persistent listeners — registered once, gated by _lyricsSyncActive
Player.on('timeupdate', ({ current }) => _lyricsSync(current, 'tick'));
Player.on('seeked', ({ current }) => {
  if (!_lyricsSyncActive) return;
  _lyricsHoldUntil = 0;                 // a seek always brings the lit line back
  _lyricsSync(current, 'seek');
  // Say the line a seek from the lyrics landed on (Enter / a click on a line) —
  // once it settles, never per tick; other seeks (seek bar, resume, a repeat)
  // leave it to aria-current.
  clearTimeout(_lyricsSayTimer);
  if (!lyricsPanel.contains(document.activeElement)) return;
  _lyricsSayTimer = setTimeout(() => {
    const ln = _lyricsLines && _lyricsLines[_lyricsSyncLastActive];
    if (_lyricsSyncActive && ln && ln.text) _lyricsSay(ln.text);
  }, 450);
});
Player.on('statechange', ({ playing }) => {
  lyricsPanel.classList.toggle('lyr-paused', !playing);
});

function _startLyricsSync() {
  _lyricsSyncLastActive = -1;
  _lyricsSyncActive = true;
  _lyricsHoldUntil = 0;
  _lyricsSync(Player.currentTime, 'snap');
}

function _stopLyricsSync() {
  _lyricsSyncActive = false;
  _lyricsSyncLastActive = -1;
  _lyricsRecenter = false;
  clearTimeout(_lyricsSayTimer);
}

function _lyricsSeekToLine(i) {
  const ln = _lyricsLines && _lyricsLines[i];
  const track = Player.currentTrack;
  if (!ln || ln.time === null || !track || !(track.duration > 0)) return;
  Player.seek((ln.time / track.duration) * 100);
}

// A click on a timed line plays from it.
lyricsContent.addEventListener('click', (e) => {
  const el = e.target.closest('.lyrics-line.synced');
  if (el && _lyricsSynced) _lyricsSeekToLine(+el.dataset.idx);
});

// Keys on the synced lines: ↑/↓ (Home/End) move through them, Enter / Space
// play from the focused one.  Browsing holds the follow for a few seconds.
lyricsContent.addEventListener('keydown', (e) => {
  if (!_lyricsSynced || e.altKey || e.metaKey || e.ctrlKey) return;
  const el = e.target.closest('.lyrics-line.synced');
  if (!el) return;
  const at = _lyricsTimed.indexOf(+el.dataset.idx);
  let next = -1;
  if (e.key === 'ArrowDown') next = Math.min(_lyricsTimed.length - 1, at + 1);
  else if (e.key === 'ArrowUp') next = Math.max(0, at - 1);
  else if (e.key === 'Home') next = 0;
  else if (e.key === 'End') next = _lyricsTimed.length - 1;
  else if (e.key === 'Enter' || e.key === ' ' || e.key === 'Spacebar') {
    e.preventDefault();
    e.stopPropagation();
    _lyricsSeekToLine(+el.dataset.idx);
    return;
  } else return;
  e.preventDefault();
  e.stopPropagation();
  const to = _lyricsLineEls[_lyricsTimed[next]];
  for (const i of _lyricsTimed) _lyricsLineEls[i].tabIndex = _lyricsLineEls[i] === to ? 0 : -1;
  to.focus({ preventScroll: true });
  _lyricsHoldUntil = performance.now() + 4000;
  _lyricsScrollTo(to, (_lyricsRmq && _lyricsRmq.matches) ? 'instant' : 'smooth');
});

// Scrolling by hand (wheel, touch, keys on the plain text) holds the follow.
const _lyricsHold = () => { _lyricsHoldUntil = performance.now() + 3000; };
lyricsBody.addEventListener('wheel', _lyricsHold, { passive: true });
lyricsBody.addEventListener('touchmove', _lyricsHold, { passive: true });
// a press on the body itself (its scrollbar, the space around the lines)
lyricsBody.addEventListener('pointerdown', (e) => { if (e.target === lyricsBody) _lyricsHold(); });
lyricsBody.addEventListener('keydown', (e) => {
  // The focused plain text scrolls natively; keep these keys from the
  // app-wide shortcuts (arrows = volume, Space = play/pause).
  if (e.target !== lyricsBody) return;
  if (['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End', ' ', 'Spacebar'].includes(e.key)) {
    e.stopPropagation();
    _lyricsHold();
  }
});

// Escape closes the panel (focus goes back to the Lyrics button).  Space /
// Enter on the panel's <button>s stay theirs (app.js's Space = play/pause).
lyricsPanel.addEventListener('keydown', (e) => {
  if ((e.key === ' ' || e.key === 'Enter') && e.target.tagName === 'BUTTON') {
    e.stopPropagation();
    return;
  }
  if (e.key !== 'Escape' || e.defaultPrevented) return;
  e.stopPropagation();
  _hideLyricsPanel({ focusBtn: true });
});
lyricsClose?.addEventListener('click', () => _hideLyricsPanel({ focusBtn: true }));

// A look switch, or a new panel size, re-wraps the lines: put the lit one back
// in the middle at once.
const _lyricsResnap = () => {
  if (lyricsPanel.hidden || !_lyricsSyncActive || _lyricsHeld()) return;
  requestAnimationFrame(() => {
    if (_lyricsSyncActive) _lyricsFollow(_lyricsSyncLastActive, _lyricsSyncLastActive, 'snap');
  });
};
onUiStyleChange(_lyricsResnap);
if (typeof ResizeObserver === 'function') new ResizeObserver(_lyricsResnap).observe(lyricsBody);

/**
 * Fetch and display lyrics for the given track.
 */
async function _loadLyrics(track) {
  if (!track) return;
  _lyricsTrackId = track.id;
  lyricsSource.textContent = '';
  if (track.station) {
    // An internet-radio stream has no track to look up.  A station emits
    // trackchange on every song / cover update: say it once.
    if (lyricsPanel.dataset.lyrics !== 'radio') _setLyricsState('radio', 'No lyrics for internet radio', true);
    return;
  }
  _setLyricsState('loading', 'Loading lyrics...');

  try {
    const res = await fetch(`/api/tracks/${track.id}/lyrics`);
    if (!res.ok) throw new Error('Not found');
    const data = await res.json();

    // Track changed while we were fetching
    if (_lyricsTrackId !== track.id) return;

    if (!data.lyrics) {
      _setLyricsState('empty', 'No lyrics found', true);
      lyricsSource.textContent = '';
      return;
    }

    lyricsSource.textContent = data.source || '';
    const lines = data.synced ? _parseLRC(data.lyrics) : _parsePlain(data.lyrics);
    _renderLyrics(lines, data.synced, track);
    if (_lyricsLines) _lyricsSay(_lyricsSynced ? 'Synced lyrics loaded' : 'Lyrics loaded');
  } catch {
    if (_lyricsTrackId === track.id) {
      _setLyricsState('error', 'Could not load lyrics', true);
    }
  }
}

/** Open the panel for `track` (a reopen for the same track follows the music again). */
function _showLyricsPanel(track) {
  _firePanelOpen('lyrics');          // closes queue, playlist, similar
  lyricsPanel.hidden = false;
  lyricsBtn.classList.add('on');
  lyricsBtn.setAttribute('aria-expanded', 'true');
  lyricsPanel.classList.toggle('lyr-paused', !Player.playing);
  if (_lyricsTrackId !== track.id || track.station || lyricsPanel.dataset.lyrics === 'error') {
    _loadLyrics(track);
  } else if (_lyricsSynced && _lyricsLines) {
    _startLyricsSync();
  }
}

function _hideLyricsPanel({ focusBtn = false } = {}) {
  if (lyricsPanel.hidden) return;
  const hadFocus = lyricsPanel.contains(document.activeElement);
  lyricsPanel.hidden = true;
  lyricsBtn.classList.remove('on');
  lyricsBtn.setAttribute('aria-expanded', 'false');
  _stopLyricsSync();
  if ((focusBtn || hadFocus) && typeof lyricsBtn.focus === 'function') lyricsBtn.focus();
}

/**
 * Update the lyrics button state based on the current track's format.
 */
function _updateLyricsBtn(track) {
  if (!track) {
    lyricsBtn.classList.add('disabled');
    lyricsBtn.title = 'No track playing';
    return;
  }
  const fmt = (track.format || '').toUpperCase();
  if (_NO_LYRICS_FMTS.has(fmt)) {
    lyricsBtn.classList.add('disabled');
    lyricsBtn.title = 'No lyrics';
    // Close the panel if it was open
    _hideLyricsPanel();
  } else {
    lyricsBtn.classList.remove('disabled');
    lyricsBtn.title = 'Lyrics';
  }
}

// Button click toggle
lyricsBtn.addEventListener('click', () => {
  if (lyricsBtn.classList.contains('disabled')) return;
  const track = Player.currentTrack;
  if (!track) return;

  if (lyricsPanel.hidden) _showLyricsPanel(track);
  else _hideLyricsPanel();
});

// When track changes, update button state and reload lyrics if panel is open.
// Player.emit already isolates listener exceptions, but historically a stray
// throw here broke the trackchange chain for downstream subscribers — guard
// internally so a fetch/render glitch can't poison the event.
Player.on('trackchange', (track) => {
  try {
    _updateLyricsBtn(track);
    if (!lyricsPanel.hidden) {
      _loadLyrics(track);
    } else {
      _lyricsTrackId = null;
      _stopLyricsSync();
    }
  } catch (err) {
    console.warn('Lyrics trackchange handler failed:', err);
  }
});

// ── Folders: the music folders in the main pane ──────────────────────────────
// The desktop counterpart of the phone's Library › Folders (the sidebar tree
// shows one row on common screens).  Home: the music folders (GET
// /api/library/dirs, named by their alias or collection label), each with its
// track count; one that can't be reached is greyed with its note and opens
// nothing (no request goes to it), as in the tree — an online collection that
// is offline still opens (it lists from its index).  A folder with subfolders
// lists them (GET /api/fstree/children), its own tracks behind a first row
// "Tracks in this folder" — Play all / Shuffle there cover everything under it
// (the folder view's queue source, recursive).  A folder without subfolders
// opens its tracks in the folder track view (showFolder), with the Folders
// crumb and Back.  Each level is a view entry (``_browseNavGen``, flags cleared
// by setGroupHeader) and records its reload; Back and the system Back go up a
// level (setBrowseHeader's history entry).
// (its state is declared with the other view state, near the top: _fvRoots …)
const _FV_ROOTS_FRESH_MS = 15000;   // a level opens with its root's status at most this old

async function _fvLoadRoots() {
  const r = await fetch('/api/library/dirs');
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  const dirs = (((await r.json()) || {}).dirs || []).filter((d) => d && typeof d.path === 'string' && d.path);
  const aliases = (window.__sbConfig && window.__sbConfig.folder_aliases) || {};
  _fvRoots = dirs.map((d) => ({
    path: d.path, name: rootLabel(d, aliases), kind: rootKind(d),
    unavailable: d.status === 'unavailable', catalogue: d.catalogue || '',
    count: Number(d.track_count) || 0,
  }));
  _fvRootsAt = Date.now();
  return _fvRoots;
}

// (and still on screen: the Stations view takes the pane without a nav token)
function _folderPlayActive() { return !!(_folderPlay && _folderPlay.gen === _browseNavGen && !browseHdr.hidden); }

async function _playFolderLevel(shuffle) {
  const src = _folderPlay && _folderPlay.src;
  if (!src || _folderPlayBusy) return;
  _folderPlayBusy = true;
  const key = shuffle ? _shuffleAllBtn : _playAllBtn;
  if (key) key.setAttribute('aria-busy', 'true');
  try {
    const ok = shuffle ? await Player.playSource(src, { shuffle: true })
                       : await Player.playSource(src, { offset: 0, explicit: false });
    if (ok && shuffle) window.Toast?.ok?.(_shuffleScopeText(src));
    else if (ok === false && !Player.lastStartAllOffline) {
      window.Toast?.error?.(shuffle ? 'Couldn’t start shuffle — try again.' : 'Couldn’t start playback — try again.');
    }
  } catch (_) {
    window.Toast?.error?.('Couldn’t start playback — try again.');
  } finally {
    _folderPlayBusy = false;
    if (key) key.removeAttribute('aria-busy');
  }
}

// ``path`` null: the music folders.  ``root``: the music folder ``path`` lies in.
async function showFolders(path = null, root = null) {
  const _gen = ++_browseNavGen;
  // (a share's address with its user name / password: no address — _hasUserinfo)
  if (_hasUserinfo(path) || _hasUserinfo(root)) _noteRoute(null, {}, `folders\0${_pathKey(path)}`);
  else _noteRoute(path ? 'folders-at' : 'folders', { path, root: root && root !== path ? root : '' });
  _folderPlay = null;
  // (app.js: what a pick in the sidebar tree does first — free the connection
  // slots of waveform / VU fetches, note a share for its freshness check)
  if (path) document.dispatchEvent(new CustomEvent('sb:folder-open', { detail: { path } }));
  if (!path) hideBrowseHeader();
  setGroupHeader(path ? 'Folder' : 'Music folder');   // (clears the view flags at once)
  _hideGridToggle();
  _showSkeletonRows(12);
  if (!path) {
    const roots = await _viewData(_gen, _fvLoadRoots(), () => showFolders());
    if (!roots || _gen !== _browseNavGen) return;
    const items = roots.map((r) => {
      const blocked = r.unavailable && !r.catalogue;
      return {
        folder: r.name, path: r.path, root: r.path, count: r.count, unavailable: r.unavailable,
        countText: blocked ? 'unavailable' : r.unavailable ? `${_countText(r.count, 'Tracks')} · offline` : null,
        // (a share's address may hold a user name and password: never shown)
        rowTitle: r.unavailable ? rootBlockedText(r) : (r.kind === 'drive' ? r.path : ''),
      };
    });
    renderGroupList(items, 'folder', 'count', 'Tracks', (item) => {
      const r = (_fvRoots || []).find((x) => x.path === item.path);
      if (r && r.unavailable && !r.catalogue) { window.Toast?.error?.(rootBlockedText(r)); return; }
      showFolders(item.path, item.path);
    });
    if (!items.length) {
      _setViewEmpty('No music folders yet', (window.__sbAuth?.user?.role || 'admin') === 'admin'
        ? ['Open ', { text: 'Settings › Music folders', page: 'music-folders' }, ' to add one.']
        : 'An admin adds the music folders and chooses which ones your account sees.');
    }
    _setViewReload('folders', () => showFolders());
    return;
  }
  // The music folder's status, read again when it is older than a few seconds.
  if (!_fvRoots || Date.now() - _fvRootsAt > _FV_ROOTS_FRESH_MS) {
    try { await _fvLoadRoots(); } catch (_) { /* as it was known */ }
    if (_gen !== _browseNavGen) return;
  }
  const r = (root && (_fvRoots || []).find((x) => x.path === root)) || rootOf(path, _fvRoots || []);
  const rootPath = r ? r.path : (root || path);
  // (never a share's address — it may hold a user name and password: rootLabel)
  const trail = folderTrail(path, rootPath, r ? r.name : rootLabel({ path: rootPath }));
  const crumb = foldersCrumb(trail);
  const parent = folderParent(path, rootPath);
  const back = () => (parent ? showFolders(parent, rootPath) : showFolders());
  if (r && r.unavailable && !r.catalogue) {
    // (no request goes to a drive or share that can't be reached)
    setBrowseHeader(crumb, back, false);
    renderTracks([]);
    _setViewEmpty(`${r.name} can’t be reached`, rootBlockedText(r));
    _setViewReload(`folders\0${path}`, () => showFolders(path, rootPath));
    return;
  }
  const q = (o) => new URLSearchParams(o).toString();
  const listing = (async () => {
    const [cRes, tRes] = await Promise.all([
      fetch(`/api/fstree/children?${q({ path, root: rootPath })}`),
      // (how many tracks of its own — a failed count only leaves out its row)
      fetch(`/api/fstree/tracks-with-meta?${q({ path, recursive: 'false', offset: '0', limit: '1' })}`).catch(() => null),
    ]);
    if (cRes.status === 404) return { gone: true };
    if (!cRes.ok) throw new Error(`HTTP ${cRes.status}`);
    const c = await cRes.json();
    const t = tRes && tRes.ok ? await tRes.json().catch(() => null) : null;
    const children = Array.isArray(c && c.children)
      ? c.children.filter((x) => x && typeof x.path === 'string' && x.path) : [];
    const own = t && typeof t.total === 'number' ? t.total : (Array.isArray(t) ? t.length : 0);
    return { children, own };
  })();
  const got = await _viewData(_gen, listing, () => showFolders(path, rootPath));
  if (!got || _gen !== _browseNavGen) return;
  if (got.gone) {
    setBrowseHeader(crumb, back, false);
    renderTracks([]);
    _setViewEmpty('This folder is gone', 'It was moved, renamed or deleted since it was listed.');
    return;
  }
  if (!got.children.length) {
    // A folder of tracks: the folder track view, with this view's crumb and Back
    // (under this view's address: opened at it, it comes here again).
    _routeAs('keep', () => showFolder(path, false, { label: crumb, back }));
    return;
  }
  const items = got.children.map((ch) => ({
    folder: folderLabel(ch.name || ch.path.split('/').filter(Boolean).pop() || ch.path),
    path: ch.path, countText: '\u203a',
  }));
  if (got.own > 0) {
    items.unshift({ folder: '\u266a Tracks in this folder', path, own: true, count: got.own, countText: null });
  }
  const src = {
    ordered: { url: '/api/fstree/tracks-with-meta', params: { path, recursive: 'true' } },
    shuffle: { url: '/api/fstree/tracks-with-meta', params: { path, recursive: 'true' }, seedParam: 'shuffle_seed' },
    total: null, label: trail[trail.length - 1].name,
  };
  setBrowseHeader(crumb, back, true);
  renderGroupList(items, 'folder', 'count', 'Tracks', (item) => {
    if (item.own) showFolder(path, false, { label: `${crumb} › Tracks`, back: () => showFolders(path, rootPath) });
    else showFolders(item.path, rootPath);
  });
  // (the count says folders: the "Tracks in this folder" row is not one)
  if (got.own > 0 && groupFilterLabel) groupFilterLabel.textContent = `${got.children.length.toLocaleString()} Folders`;
  _folderPlay = { gen: _browseNavGen, src };
  _viewQueueSource = null;
  _paintShuffleAllTitle();
  _setViewReload(`folders\0${path}`, () => showFolders(path, rootPath));
}

async function showFolder(path, recursive = false, opts = {}) {
  // A real folder navigation bumps the nav token; a quiet in-place refresh only
  // CAPTURES it (no bump) so it stays a background op — but it still bails below
  // if the user navigated to another view during its fetch.  (_sameTrackList
  // compares against the NEW view's currentTracks, so it can't catch that on its
  // own — a quiet refresh landing under a genre list would wipe it otherwise.)
  const _gen = opts.quiet ? _browseNavGen : ++_browseNavGen;
  if (!opts.quiet) {
    if (_hasUserinfo(path)) _noteRoute(null, {}, `folder\0${_pathKey(path)}\0${recursive ? 1 : 0}`);
    else _noteRoute('folder', { path, recursive });
  }
  // (a folder has no panel over its list: a composer page's keys must not stay
  // live over the folder while it loads)
  if (!opts.quiet) _hideScenePanel();
  _currentBrowsePath = path;
  _viewReload = null;         // a folder refreshes its own way (refreshCurrentFolderInPlace)
  _viewIsAllTracks = false;   // a folder is never All Tracks — keep both flags consistent
                              // (showFolder doesn't call restoreFullHeader, which is where
                              // the other flat-track views clear this)
  _currentBrowseRecursive = recursive;
  // The Folders view opens a folder's tracks here with its own crumb and Back
  // (``opts.label`` / ``opts.back``); a quiet refresh keeps them.
  const fo = opts.quiet ? (_currentFolderOpts || {}) : { label: opts.label || null, back: opts.back || null };
  _currentFolderOpts = fo;
  _hideGridToggle();
  // ``opts.quiet`` = an in-place freshness refresh (not a user navigation):
  // skip the skeleton flash and don't re-schedule another background scan.
  if (!opts.quiet) {
    // Present clean, sortable track columns — a folder must not inherit a stale
    // sort arrow (folders render in /api/fstree order, not the persisted sort)
    // or a group colspan header from whatever view came before.  Rebuild here
    // rather than via restoreFullHeader so the folder path we just set is kept.
    // (Skipped on the quiet in-place refresh so it doesn't reset column widths.)
    _rebuildTrackHeader();
    _hideGroupFilter();
    _showSkeletonRows();
  }

  setBrowseHeader(fo.label || path.split('/').filter(Boolean).pop() || path, fo.back || (() => {
    hideBrowseHeader();
    // (All Tracks, as before Home became the first entry)
    document.querySelector('#nav-library li[data-view="all"]')?.click();
  }));
  // (Radio: the folder's tunes and the ones under it)
  _showHeaderRadio(`folder:${_qv(path)}`, folderLabel(path.split('/').filter(Boolean).pop() || path));

  // Drill-down freshness: kick a debounced background scan of THIS folder
  // (POST /api/fstree/refresh).  The view still renders instantly from the
  // store first; when the scan finds new/removed files it broadcasts a
  // scan_progress completion carrying ``last_dirs``, and the WS handler then
  // refreshes THIS folder in place (see app.js + refreshCurrentFolderInPlace).
  //
  // This was previously removed (VU-D19) because the per-click scans wrote to
  // the store, bumped the global ``_mutation_seq``, and flushed the metadata
  // cache for EVERY folder — queue depth + cache thrash.  That root cause is
  // GONE: the folder-browse caches now key on the directory's own mtime /
  // scan-root bucket size, not ``_mutation_seq``.  Re-enabling is also
  // necessary, not just nice: on SMB/NFS network mounts the FS watcher is
  // silently deaf (FSEvents doesn't fire for network volumes), so a folder
  // browse is the only signal that a subtree may have changed.  The helper
  // debounces 400 ms and skips a path it scanned in the last 30 s, and
  // ``start_scan`` dedups overlapping queued subtrees, so rapid nav is cheap.
  // The actual call is made BELOW, once we know the folder's size — so we skip
  // huge archive subtrees (FRESHNESS_MAX_TRACKS) and never re-fire from an
  // in-place refresh (opts.quiet).

  try {
    // Recursive request: skip the shallow round-trip and go straight to
    // the windowed-fetch path.  Used both by branch-folder auto-flatten
    // (fallthrough below) and by any caller that explicitly wants the
    // full subtree.
    if (recursive) {
      await _showFolderRecursiveWindowed(path, opts);
      return;
    }
    // Non-recursive: probe with a WINDOWED first chunk.  The backend serves
    // this store-first (no per-click SMB ``os.scandir``) and paginates it, so
    // a folder that flattens thousands of archive tracks straight into it
    // (e.g. ``modarchive_2007/E``) no longer ships its whole listing as one
    // un-windowed array — it lands the first 2 000 instantly and streams the
    // rest as the user scrolls.
    const enc = encodeURIComponent(path);
    let first;
    try {
      first = await fetch(
        `/api/fstree/tracks-with-meta?path=${enc}&recursive=false` +
        `&offset=0&limit=${CHUNK_SIZE}&fields=list`,   // no filter_duplicates → the server applies the setting
      ).then((r) => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.json(); });
    } catch (err) {
      // (A quiet refresh keeps what is on screen.)
      if (!opts.quiet && _gen === _browseNavGen) _showViewError(() => showFolder(path, recursive), err);
      return;
    }
    const windowed   = first && !Array.isArray(first) && typeof first.total === 'number';
    const total      = windowed ? Number(first.total) : (Array.isArray(first) ? first.length : 0);
    const firstChunk = _keepLive(windowed
      ? (Array.isArray(first.tracks) ? first.tracks : [])
      : (Array.isArray(first) ? first : []));
    if (_gen !== _browseNavGen) return;   // superseded by a newer view (or nav during a quiet refresh)

    // Branch-folder case: the clicked directory has no DIRECT audio
    // (e.g. ``modarchive_2007`` root holds only zip subfolders).  Auto-flatten
    // recursively — the backend's store-side recursive path returns the whole
    // subtree windowed, restoring "click and see everything".
    if (total === 0) {
      await _showFolderRecursiveWindowed(path, opts);
      return;
    }
    // Whole folder fit in the first chunk → render it directly (the common
    // album-sized case; no windowed store needed).
    if (total <= firstChunk.length) {
      // Preserve a sort the user applied to THIS folder across a quiet freshness
      // refresh.  A small folder is sortable in memory (see _onSortHeaderClick),
      // which paints an arrow for sortKey; the fresh chunk comes back in fstree
      // order.  If that arrow is currently painted, re-apply the sort so the rows
      // keep matching it — otherwise a background scan would silently snap the
      // folder back to disk order and leave the arrow lying.  (A freshly-entered,
      // unsorted folder has no arrow — _rebuildTrackHeader cleared it — so it
      // correctly renders in fstree order.)
      const folderSorted = sortKey && trackTableHead &&
        trackTableHead.querySelector(`th[data-sort="${sortKey}"].sorted`);
      const rows = folderSorted
        ? _sortRows(firstChunk, sortKey, sortAsc)
        : firstChunk;
      if (opts.quiet) {
        // An in-place refresh: nothing to repaint when the same tracks come
        // back in the same order saying the same things; otherwise (a re-tag,
        // an enrichment pass, tracks that came or went) the rows are repainted
        // keeping the user's place — scroll offset, selection and keyboard row
        // follow their tracks.  (The rows carry the page's live values: _keepLive.)
        if (_sameTrackList(rows, currentTracks) && rows.every((t, i) => _sameRow(t, currentTracks[i]))) return;
      }
      renderTracks(rows, { keepScroll: !!opts.quiet });
      if (!opts.quiet) _scheduleBackgroundRefresh(path);
      return;
    }
    // Large leaf folder — hand the prefetched first chunk + total to the
    // windowed store (non-recursive), which pulls more on scroll.
    await _showFolderRecursiveWindowed(path, opts, false, { total, tracks: firstChunk });
  } catch {
    loadingEl.hidden = true;
    emptyEl.hidden = false;
  }
}


/**
 * Fetch the first chunk of the recursive flatten + the total count,
 * then build a windowed store sized to ``total`` and install it as
 * ``currentTracks``.  Subsequent chunks pull lazily as the virtual
 * scroll moves — each chunk hits the server-side
 * ``_STORE_RECURSIVE_CACHE`` so the first chunk pays the ~1.2 s
 * (C64Music) / ~2.6 s (modarchive) helper-build cost and every later
 * chunk is sub-millisecond.
 *
 * The first fetch goes via the same ``/api/fstree/tracks-with-meta``
 * endpoint with ``offset=0`` and ``limit=CHUNK_SIZE`` so we get both
 * ``{total, tracks}`` back in one round trip — no separate count
 * probe.  We then preload chunk index 0 from that response so the
 * store never re-fetches it.
 *
 * Folder duplicate-collapsing is OWNED BY THE SERVER: we pass no
 * ``filter_duplicates`` param, so the endpoint resolves the
 * ``dedup_folders`` config toggle (Settings → "Hide duplicates when
 * browsing folders"; default on).  That holds for a single folder and for a
 * flattened parent alike — the web UI used to force dedup on for single folders,
 * which made the checkbox do nothing there.  Resolving it server-side means ``total`` and every chunk read
 * the same setting, so the windowed scroll stays consistent.  (Empty
 * folders are hidden separately via ``hide_empty_folders`` +
 * ``_has_audio`` — directory-level, not track-level dedup.)
 */
async function _showFolderRecursiveWindowed(path, opts = {}, recursive = true, prefetched = null) {
  const _gen = opts.quiet ? _browseNavGen : ++_browseNavGen;   // quiet = capture only, still bails on nav-away
  // A windowed folder renders fstree-order chunks and is never sorted (the sort
  // handler bails for windowed folders), so clear any painted sort arrow — the
  // quiet in-place refresh skips _rebuildTrackHeader, so a sorted small folder a
  // background scan grows past the chunk threshold would otherwise land here with
  // a stale arrow lying over unsorted rows.
  if (trackTableHead) trackTableHead.querySelectorAll('th[data-sort]').forEach(t => {
    t.classList.remove('sorted', 'sorted-asc', 'sorted-desc');
    if (t.dataset.sort) t.setAttribute('aria-sort', 'none');
  });
  const enc = encodeURIComponent(path);
  const urlFor = (off, lim) =>
    `/api/fstree/tracks-with-meta?path=${enc}&recursive=${recursive}` +
    `&offset=${off}&limit=${lim}&fields=list`;
  let firstRes = prefetched;
  if (!firstRes) {
    try {
      firstRes = await fetch(urlFor(0, CHUNK_SIZE))
        .then((r) => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.json(); });
    } catch (err) {
      // (A quiet refresh keeps what is on screen.)
      if (!opts.quiet && _gen === _browseNavGen) _showViewError(() => showFolder(path, recursive), err);
      return;
    }
  }
  if (_gen !== _browseNavGen) return;   // superseded by a newer view (or nav during a quiet refresh)
  const total      = Number(firstRes?.total || 0);
  const firstChunk = _keepLive(Array.isArray(firstRes?.tracks) ? firstRes.tracks : []);

  // Silent, size-gated drill-down freshness: skip in-place refreshes
  // (opts.quiet) and huge static archive subtrees (modarchive) whose recursive
  // re-walk over SMB would be expensive and pointless.
  if (!opts.quiet && total > 0 && total <= FRESHNESS_MAX_TRACKS) {
    _scheduleBackgroundRefresh(path);
  }

  if (total === 0) {
    // Truly nothing under this subtree — render standard empty state.
    renderTracks([]);
    return;
  }

  // A failed page REJECTS: the store backs off and asks again (and finally
  // shows the rows as failed with a Retry) — an empty page stored in its place
  // left those rows on the loading shimmer for good.
  const fetcher = async (offset, lim) => {
    const r = await fetch(urlFor(offset, lim));
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const j = await r.json();
    if (!Array.isArray(j?.tracks)) throw new Error('not a track page');
    return _keepLive(j.tracks);           // (the page's live values: every chunk, now or later)
  };
  const store = createWindowedStore(total, fetcher);
  // Preload chunk 0 from the first response so ``fetchChunk(0)``
  // short-circuits the moment ``_vsRender`` reaches into the store.
  store._chunks.set(0, firstChunk);
  // Guard the repaint on the store still being the active view: a late chunk
  // from a windowed store the user (or a boot view-restore) has since navigated
  // away from must NOT overwrite the new view — this is what let a slow initial
  // All-Tracks chunk repaint tracks over a just-restored Scene-groups list.
  store.setOnChunkLoad(() => { if (currentTracks === store) _vsRender(true); });
  // A silent in-place refresh of a list of the same size: read the rows on
  // screen again and compare them with what they show.  Unchanged → nothing is
  // repainted (rows off screen are read again when scrolled to, so a row that
  // changed there doesn't come back stale); changed (a re-tag, an enrichment
  // pass, a same-count add + remove) → the new list replaces the old one in
  // place: same scroll offset, selection and keyboard row.  (Every chunk read
  // carries the page's live values: _keepLive.)  A read of the rows on screen that fails keeps
  // them as they are (a selected row whose read failed off screen is no longer
  // selected after the swap).
  const old = currentTracks;
  const inPlace = !!(opts.quiet && old && old._isWindowedStore && old._total === total);
  if (inPlace) {
    const win = () => [Math.floor(_vsStart / CHUNK_SIZE), Math.floor(Math.max(_vsStart, _vsEnd - 1) / CHUNK_SIZE)];
    // (the chunks on screen, and — so the selection and the keyboard row carry
    // over — those of the selected rows, bounded as in showAll)
    let [first, last] = win();
    const held = new Set([..._selected, _focusedIdx].filter((i) => i >= 0 && i < total)
      .map((i) => Math.floor(i / CHUNK_SIZE)).filter((c) => c < first || c > last));
    [...held].slice(0, MAX_CHUNKS - 2).forEach((c) => store.ensureRange(c * CHUNK_SIZE, c * CHUNK_SIZE + 1));
    // The window is read again after each wait — the user may have scrolled
    // meanwhile: one more read for rows that came on screen, then give up.
    for (let round = 0; ; round++) {
      store.ensureRange(_vsStart, Math.min(total, Math.max(_vsEnd, _vsStart + 1)));
      await Promise.all([...store._pending.values()]);
      if (_gen !== _browseNavGen || currentTracks !== old) return;   // the user moved on
      [first, last] = win();
      let missing = false;
      for (let c = first; c <= last; c++) if (!store._chunks.has(c)) missing = true;
      if (!missing) break;
      if (round >= 1) return;
    }
    if (_sameChunks(store, old)) {
      for (const c of [...old._chunks.keys()]) if (!store._chunks.has(c)) old._chunks.delete(c);
      return;
    }
  } else {
    // Reset scroll + selection — the indexes the user was looking at no
    // longer point at the same tracks.
    _selected.clear();
    _lastClickIdx = -1;
    _focusedIdx = -1;
    const wrap = document.getElementById('track-list-wrap');
    if (wrap) wrap.scrollTop = 0;
  }
  renderTracks(store, { keepScroll: inPlace });
  // Same endpoint + params as the chunk fetcher above, so the player's queue is
  // exactly this listing (stubs, remote paths, the dedup setting) — in folder
  // order for sequential play, or as its seeded permutation for shuffle.
  const folderParams = { path, recursive: String(recursive) };
  _viewQueueSource = {
    ordered: { url: '/api/fstree/tracks-with-meta', params: folderParams },
    shuffle: { url: '/api/fstree/tracks-with-meta', params: folderParams, seedParam: 'shuffle_seed' },
    total,
    label: path.split('/').filter(Boolean).pop() || path,    // display only — the crumb shows the folder name too
  };
}

function getSelectedTracks() {
  return [..._selected].sort((a, b) => a - b).map(i => currentTracks[i]).filter(Boolean);
}

function clearSelection() {
  _selected.clear();
  _refreshSelectionClasses();
  _updateSelectionBar();
}

// ── Smart playlist views ──────────────────────────────────────────────────────

// What an empty smart view says (instead of the filter/search wording).
const _SMART_EMPTY = {
  'history':        ['No listening history yet', 'Tracks you play appear here.'],
  'history-gone':   ['No tracks to show', 'The tracks in your listening history are no longer in the library.'],
  'most-played':    ['Nothing played yet', 'Your most played tracks appear here.'],
  'recently-added': ['No recently added tracks', 'Tracks added to your library appear here.'],
  'top-rated':      ['No rated tracks yet', 'Tracks you rate appear here.'],
  'unplayed':       ['No unplayed tracks', 'Tracks you have not played yet appear here.'],
};

// An empty smart / duplicates view: its own heading and line.  Marked so the
// next view puts the default text back (_clearViewMessage).
function _setViewEmpty(heading, line, { hidesOffline = false } = {}) {
  // ("Tracks on unavailable drives: Hide" may be why the view is empty.)
  if (hidesOffline && Offline.mode === 'hide') {
    line = Array.isArray(line) ? [...line, ' Tracks on unavailable drives are not shown.']
      : `${line} Tracks on unavailable drives are not shown.`.trim();
  }
  emptyEl.innerHTML = '';
  const icon = document.createElement('span');
  icon.className = 'empty-icon'; icon.setAttribute('aria-hidden', 'true'); icon.textContent = '♫';
  const h = document.createElement('h4');
  h.dataset.viewEmpty = ''; h.textContent = heading;
  emptyEl.append(icon, h);
  // (``line``: words, or [words, { text, page, anchor }, …] with Settings links)
  if (Array.isArray(line) ? line.length : line) {
    const p = document.createElement('p');
    if (Array.isArray(line)) fillWithSettingsLinks(p, line);
    else p.textContent = line;
    emptyEl.append(p);
  }
  emptyEl.hidden = false;
}

/**
 * Fetch and display a Smart playlist from /api/smart/{view}.
 * @param {string} view  One of: history, most-played, recently-added, top-rated, unplayed
 * @param {string} label  Human-readable heading for the browse header
 */
async function showSmart(view, label) {
  const _gen = ++_browseNavGen;
  _noteRoute('smart', { key: view });
  _viewIsAllTracks = false;   // leave All Tracks synchronously so a mid-fetch scan
                              // refresh can't fire showAll() and clobber this view
  _hideGroupFilter();
  _hideGridToggle();
  restoreFullHeader();
  setBrowseHeader(label, () => showAll());
  _showSkeletonRows();

  try {
    // (Recently Added follows the View: ``scope=``)
    let scopeQ = '';
    if (view === 'recently-added') {
      const scope = await ViewScope.ready();
      if (_gen !== _browseNavGen) return;
      _noteScopedEntry(_gen, () => showSmart(view, label));
      const p = listScopeParam(scope);
      if (p) scopeQ = `&scope=${p}`;
    }
    const url = view === 'history' ? '/api/smart/history' : `/api/smart/${view}?fields=list${scopeQ}`;
    const res = await fetch(url);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (_gen !== _browseNavGen) return;   // superseded by a newer view while fetching

    if (view === 'history') {
      // History returns [{track_id, title, artist, ts}, ...]
      // We need to fetch the full track metadata for display
      const trackIds = data.map(h => h.track_id).filter(Boolean);
      if (!trackIds.length) {
        renderTracks([]);
        _smartViewToken = _browseNavGen; _smartViewKey = view; _smartViewLabel = label;
        _setViewEmpty(..._SMART_EMPTY.history);
        return;
      }
      const unique = [...new Set(trackIds)];

      // Hydrate every history track in ONE request (was N+1: a separate
      // GET /api/tracks/{id} per unique id, batched 50 at a time, rendering
      // nothing until all batches landed — hundreds of round-trips on a big
      // history).  /api/tracks/meta/batch returns full objects for all ids.
      // (A failed hydrate is a failed view — the catch below says so.)
      const r = await fetch('/api/tracks/meta/batch', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ids: unique, fields: 'list' }),
      });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const allTracks = await r.json();
      if (_gen !== _browseNavGen) return;   // superseded during the history hydrate
      const trackMap = Object.fromEntries(allTracks.map(t => [t.id, t]));
      // Maintain history order (newest first)
      // ("Tracks on unavailable drives: Hide" leaves the ones that can't play out.)
      const hide = Offline.mode === 'hide';
      const ordered = data.map(h => trackMap[h.track_id]).filter(t => t && !(hide && t.offline));
      renderTracks(ordered);
      _smartViewToken = _browseNavGen; _smartViewKey = view;   // this render is the live smart view
      _smartViewLabel = label;
      if (!ordered.length) _setViewEmpty(..._SMART_EMPTY['history-gone'], { hidesOffline: true });
    } else {
      // All other smart views return track arrays directly
      const rows = Array.isArray(data) ? data : [];
      renderTracks(rows);
      _smartViewToken = _browseNavGen; _smartViewKey = view;
      _smartViewLabel = label;
      if (!rows.length && _SMART_EMPTY[view]) _setViewEmpty(..._SMART_EMPTY[view], { hidesOffline: true });
    }
  } catch (err) {
    console.error('Smart view fetch failed:', err);
    if (_gen !== _browseNavGen) return;   // superseded — don't clobber the newer view
    _showViewError(() => showSmart(view, label), err);   // "Couldn't load this view" + Retry, not "No tracks found"
  }
}

// Re-fetch an OPEN "Listening History" / "Most Played" smart view after a play
// is recorded, so it reflects the new play without a manual reload (mark_played
// has no server push).  Keyed off the live browse-crumb so there's no stale
// active-view state to get wrong; a no-op unless one of those views is showing.
function refreshSmartOnPlay() {
  // Gate on the recorded view IDENTITY (nav token), NOT the crumb text — a folder
  // or bare-titled album named "Most Played" shares the crumb but is not the smart
  // view, and refreshing it would clobber the user's actual view.  The token goes
  // stale the moment any other view renders (each bumps _browseNavGen), so this
  // fires only while the genuine History / Most-Played smart list is on screen.
  if (browseHdr.hidden || _smartViewToken !== _browseNavGen) return;
  if (_smartViewKey === 'history')          showSmart('history', 'Listening History');
  else if (_smartViewKey === 'most-played' && !_playingFromList()) showSmart('most-played', 'Most Played');
}

// Most Played is sorted by play count, so a counted play moves the track up the
// list: re-sorted while the listener plays from it, the playing row jumps and
// the rows that play next (the queue keeps the order it started in) no longer
// follow it on screen — the play looks random.  So it keeps its order while a
// track it lists is playing, and re-sorts when it is opened again.
function _playingFromList() {
  const cur = Player.currentTrack;
  if (!cur || !cur.id || !currentTracks) return false;
  for (let i = 0; i < currentTracks.length; i++) if (currentTracks[i] && currentTracks[i].id === cur.id) return true;
  return false;
}


// ── CSV export ──────────────────────────────────────────────────────────────

function _exportCSV(tracks, filename = 'soniqboom-export.csv') {
  const csvEsc = (v) => {
    const s = String(v ?? '');
    return s.includes(',') || s.includes('"') || s.includes('\n')
      ? '"' + s.replace(/"/g, '""') + '"' : s;
  };

  const headers = ['#','Title','Album Artist','Artist','Album','Track','Year',
                   'Duration','Format','Location','Primary','Group'];
  const rows = tracks.map((t, i) => [
    i + 1,
    t.title || '',
    t.album_artist || '',
    t.artist || '',
    t.album || '',
    t.track_number ?? '',
    t.year ?? '',
    t.duration ? fmtDur(t.duration) : '',
    t.format || '',
    _displayPath(t.path || ''),
    t._dupIsPrimary ? 'Yes' : (t._dupGroupId ? 'No' : ''),
    t._dupGroupId || '',
  ]);

  const csv = [headers, ...rows].map(r => r.map(csvEsc).join(',')).join('\r\n');
  const blob = new Blob(['\ufeff' + csv], { type: 'text/csv;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}

// ── Duplicates view ──────────────────────────────────────────────────────────

/**
 * Show duplicate groups — each group is displayed as an expandable section
 * with the primary track shown and variants collapsed beneath.
 */
async function showDuplicates() {
  const _gen = ++_browseNavGen;
  _noteRoute('smart', { key: 'duplicates' });
  _viewIsAllTracks = false;   // leave All Tracks synchronously (see showSmart)
  _hideGroupFilter();
  _hideGridToggle();
  restoreFullHeader();
  setBrowseHeader('Duplicates', () => showAll());
  _dupViewActive = true;   // force Location column visible
  _showSkeletonRows();

  try {
    const res = await fetch('/api/smart/duplicates?limit=200');
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const groups = await res.json();
    if (_gen !== _browseNavGen) return;   // superseded by a newer view while fetching

    if (!groups.length) {
      renderTracks([]);
      _setViewEmpty('No duplicate tracks found.', '');
      return;
    }

    // Flatten: for each group, include primary first marked with group separator,
    // then variants. We annotate tracks with _dupGroup metadata so the renderer
    // can show group dividers and expand/collapse controls.
    const flatTracks = [];
    for (const g of groups) {
      const sorted = g.tracks.sort((a, b) => {
        if (a.is_duplicate_primary && !b.is_duplicate_primary) return -1;
        if (!a.is_duplicate_primary && b.is_duplicate_primary) return 1;
        return (b.format_score || 0) - (a.format_score || 0);
      });
      for (let i = 0; i < sorted.length; i++) {
        const t = sorted[i];
        t._dupGroupId     = g.group_id;
        t._dupGroupSize   = g.count;
        t._dupGroupFirst  = (i === 0);  // first in group = group header row
        t._dupIsPrimary   = t.is_duplicate_primary || false;
        t._dupFormatScore = t.format_score || 0;
        flatTracks.push(t);
      }
    }

    renderTracks(flatTracks);

    // Show CSV export button in the browse header
    _showExportBtn(() => _exportCSV(flatTracks, 'soniqboom-duplicates.csv'));
  } catch (err) {
    console.error('Duplicates fetch failed:', err);
    if (_gen !== _browseNavGen) return;   // superseded — don't clobber the newer view
    _showViewError(() => showDuplicates(), err);
  }
}


// ── Keyboard track navigation (J/K = down/up, Enter = play, A = queue) ──────

/**
 * Move the keyboard focus indicator by delta rows (+1 = down, -1 = up).
 * Scrolls the focused row into view.
 */
function navigateTrack(delta) {
  if (_groupListKeys()) { _moveGroupCursor(groupCursorStep(_groupCursor, delta, _groupRows.items.length)); return; }
  if (!currentTracks.length) return;
  const newIdx = Math.max(0, Math.min(currentTracks.length - 1, _focusedIdx + delta));
  if (newIdx === _focusedIdx) return;
  _focusedIdx = newIdx;

  // Bring the row into view (clear of the sticky header), then move the
  // indicator; a row that isn't rendered yet takes it when it is filled.
  _trackVL.scrollToIndex(_focusedIdx, 'nearest');
  _paintKbFocus();
}

/**
 * Add the keyboard-focused track to the player queue.
 */
function addFocusedToQueue() {
  if (_focusedIdx < 0 || _focusedIdx >= currentTracks.length) return;
  const t = currentTracks[_focusedIdx];
  if (t) { Player.addToQueue(t); _queuedToast([t], 'end'); }
}

/**
 * Play from the keyboard-focused track position.
 */
function playFocused() {
  if (_groupListKeys()) { _openGroupCursor(); return; }
  if (_focusedIdx < 0 || _focusedIdx >= currentTracks.length) return;
  playFrom(_focusedIdx);
}


// ── Sort persistence: restore on startup ──────────────────────────────────────
_restoreSortState();

// Initial sidebar badge counts, once the page settled (the view being opened
// fetches its own data first).
setTimeout(() => _refreshNavCounts(), 1500);

// Background duration probe — for AdLib/IMF rows shown in ANY view that still
// carry the 180s placeholder, ask the server (via the shared probeAdlibDurations
// util) to compute the real length so the overview shows it without the user
// playing the track.  Debounced against scroll; the util dedups across views.
let _durProbeTimer = null;

function _scheduleDurationProbe() {
  if (_durProbeTimer) return;
  _durProbeTimer = setTimeout(() => {
    _durProbeTimer = null;
    _probeVisibleAdlibDurations();
  }, 300);
}

async function _probeVisibleAdlibDurations() {
  const arr = [];
  const refs = new Map();          // id -> track object, to patch a scrolled-away row
  for (let i = _vsStart; i < _vsEnd && i < currentTracks.length; i++) {
    const t = currentTracks[i];
    if (t && t.id) { arr.push(t); refs.set(t.id, t); }
  }
  const map = await probeAdlibDurations(arr);
  for (const id in map) {
    const sec = map[id];
    if (!(sec > 0)) continue;
    patchTrackDuration(id, sec);          // updates the visible cell + currentTracks[idx]
    const t = refs.get(id);               // also catch a row scrolled away before the reply
    if (t && Math.abs((+t.duration || 0) - sec) >= 0.5) {
      t.duration = sec;                   // probe result is authoritative
      _recordLive(id, { duration: sec });
    }
  }
}

// Live-correct the AdLib/IMF "3:00" placeholder once the player learns the real
// decoded length (audio.duration).  Updates the visible row's duration cell AND
// the cached track object in place; the server persists the same value via
// backfill, so a later folder re-fetch stays consistent.  Gated on the 180s
// placeholder, so it never overwrites a real or duration-capped (SID/GME) value.
// A row's length is its DEFAULT tune's: a picked tune's length (any explicit
// ``subsong``, 0 included — tune 1 need not be the default) never lands on it, and nor does anything over 12 h (a growing render's
// provisional header, not a length).
const _MAX_PATCH_SEC = 12 * 3600;
function patchTrackDuration(id, seconds, subsong = null) {
  if (!id || !isFinite(seconds) || seconds <= 0 || seconds > _MAX_PATCH_SEC || !tbody) return;
  if (subsong !== null && subsong !== undefined) return;
  _liveWriteToRows(id, (k) => {           // (a kept All Tracks list off screen)
    if (isRenderOnlyDuration(k) && Math.abs(seconds - ((+k.duration) || 0)) >= 0.5) k.duration = seconds;
  });
  const sel = (window.CSS && CSS.escape) ? CSS.escape(id) : id;
  const row = tbody.querySelector(`tr[data-id="${sel}"]`);
  if (!row) {                             // scrolled away: its loaded copy takes it
    const list = currentTracks;
    const take = (k) => {
      if (k && k.id === id && !Number.isInteger(k.subsong) && isRenderOnlyDuration(k)
          && Math.abs(seconds - ((+k.duration) || 0)) >= 0.5) {
        _recordLive(id, { duration: seconds });
        k.duration = seconds;
      }
    };
    if (list && list._isWindowedStore) { for (const arr of list._chunks.values()) arr.forEach(take); }
    else if (Array.isArray(list)) list.forEach(take);
    return;
  }
  const idx = parseInt(row.dataset.idx, 10);
  const t = (idx >= 0 && idx < currentTracks.length) ? currentTracks[idx] : null;
  // Render-only formats (AdLib/IMF + GME chiptunes: NSF/SPC/GBS/… + UADE/HVL
  // .ahx/.hvl) carry a scanner placeholder (or 0) until rendered; the server now
  // backfills + PERSISTS the real length, and the player's audio.duration equals
  // that rendered length — so for these formats the incoming value is
  // AUTHORITATIVE.  (Other formats already have a real scan duration and aren't
  // routed here.)  No placeholder gate is needed — the GME placeholder is the
  // configurable sid_default_duration (not always 180), and AHX/HVL are 0.
  if (!t || t.id !== id || !isRenderOnlyDuration(t)) return;
  const cur = (+t.duration) || 0;
  if (Math.abs(seconds - cur) < 0.5) return;   // already the right value — no-op
  _recordLive(id, { duration: seconds });      // (a folder re-read keeps it: _keepLive)
  t.duration = seconds;
  const durTd = row.cells[9];             // col-dur
  if (durTd) {
    durTd.classList.remove('col-empty');
    durTd.textContent = fmtDur(seconds);
  }
}

// Mirror a Track Info save (PUT /tags, /meta, /year) into the view on screen.
// Every loaded copy of the track in the current list takes the new fields (an
// array, or a windowed store's loaded chunks — an evicted chunk re-fetches
// fresh when scrolled back to), and its visible row(s) are re-filled in place,
// keeping the row's state classes (playing / selected / focused).  A track list
// is not re-fetched, re-sorted or re-entered, so the scroll position, the nav
// token and the view flags stay as they are — and the edited row stays where it
// is even when it no longer fits the list (renamed out of an album drill, a
// sorted column).  (A folder's in-place refresh — refreshCurrentFolderInPlace —
// re-reads the listing; this needs no request.)  With no track rows on
// screen — a group list (Albums, Artists, …), or an empty drill / search — an
// edit to any of _GROUPING_FIELDS re-reads a view that can re-open itself, in
// place (reloadCurrentView keeps its scroll + filter).
const _GROUPING_FIELDS = ['artist', 'album_artist', 'album', 'genre', 'year'];
function patchTrack(id, fields) {
  if (!id || !fields || typeof fields !== 'object') return;
  _recordLive(id, fields);                // (a problem report / mark: a folder re-read keeps it)
  _liveWriteToRows(id, (t) => Object.assign(t, fields));   // (a kept All Tracks list off screen)
  const list = currentTracks;
  if (!list || !list.length) {
    if (_viewReload && _GROUPING_FIELDS.some((k) => k in fields)) reloadCurrentView();
    return;
  }
  const apply = (t) => { if (t && t.id === id) Object.assign(t, fields); };
  if (list._isWindowedStore) {
    for (const arr of list._chunks.values()) arr.forEach(apply);
  } else if (Array.isArray(list)) {
    list.forEach(apply);
    // an edit can fill a column left out as empty
    if (_emptyCols.size && Object.values(_EMPTY_COL_FIELDS).some((f) => f in fields)) {
      _emptyCols = _emptyColumns(list);
      _applyColVisibility();
    }
  }
  if (!tbody) return;
  // A windowed row is read from its loaded chunk directly — indexing the store
  // would re-fetch a chunk evicted since the row was painted.
  const at = list._isWindowedStore
    ? (i) => list._chunks.get(Math.floor(i / CHUNK_SIZE))?.[i % CHUNK_SIZE]
    : (i) => list[i];
  const sel = (window.CSS && CSS.escape) ? CSS.escape(id) : id;
  tbody.querySelectorAll(`tr[data-id="${sel}"]`).forEach((row) => {
    const idx = parseInt(row.dataset.idx, 10);
    const t = (idx >= 0 && idx < list.length) ? at(idx) : null;
    if (!t || t.id !== id) return;
    const cls = row.className;            // _fillTrackRow resets it; an edit changes no state class
    _fillTrackRow(row, t, idx);
    row.className = cls;
  });
}

// Which tracks can play changed (a drive / share went offline or came back, a
// track became one that can't be played or stopped being one, or Settings →
// "Tracks on unavailable drives" / "Tracks that can't be played" changed):
// re-read the open view so its rows carry the new marks.  A list whose length
// cannot change — every mode but Hide lists the same rows — is re-read IN
// PLACE: a windowed list refetches the chunks on screen (scroll kept), a
// folder / group / search / drill reloads keeping its scroll; a smart list
// re-runs.  When either Hide is (or was) on, the lists and totals change, so a
// windowed list is rebuilt — and so it is when a music folder was removed (or
// put back): its tracks leave (rejoin) every list, whatever the mode.
function refreshAvailability({ mode, prevMode, unplayable, prevUnplayable, removed } = {}) {
  const unplayHide = unplayable === 'hide' || prevUnplayable === 'hide';
  const lengthsChange = mode === 'hide' || prevMode === 'hide' || unplayHide || !!removed;
  _dropKeptAllTracks();                   // (its marks are the old ones: read anew next time)
  // (nothing is flagged or left out)
  if (mode === 'show' && prevMode === 'show' && !unplayHide && !removed) return;
  try {
    if (_currentBrowsePath != null) {
      // A folder lists every file whatever the mode (its length never changes),
      // and the folder of a drive that just went away can't be listed at all:
      // re-flag the rows it shows in place, then re-read it quietly.
      const path = _currentBrowsePath;
      _reflagShownRows().then(() => {
        if (_currentBrowsePath === path && !(currentTracks && currentTracks._isWindowedStore)) {
          refreshCurrentFolderInPlace();
        }
      });
      return;
    }
    if (currentTracks && currentTracks._isWindowedStore && !lengthsChange) {
      currentTracks.invalidate();
      _vsRender(true);
      return;
    }
    if (_viewIsAllTracks) {
      // (Hide: the list's length changes — rebuilt, near where it was scrolled.)
      refreshAllTracksInPlace();
      return;
    }
    if (_smartViewToken === _browseNavGen && _smartViewKey && !browseHdr.hidden) {
      if (_smartViewKey === 'duplicates') return;          // a file view: its marks follow the next visit
      showSmart(_smartViewKey, _smartViewLabel || '');
      return;
    }
    reloadCurrentView();
  } catch (_) { /* best-effort */ }
}

// The View changed (scope_key.js): the sidebar counts are the new scope's,
// and the view on screen — when it is one the View narrows — opens again
// through its own view entry (a new _browseNavGen: a late reply of the old
// scope is dropped), never a partial repaint.  A search, a drill into one
// name, Home and the Stations view stay as they are.
const _SCOPED_VIEW_RE = /^(artists|album-artists|genres|years|albums\0|scene\0)/;
// The scoped view entry still loading (it read the scope before its data
// came): a change meanwhile opens it again — its _viewReload / All Tracks
// mark are not set yet.
let _scopedEntry = null;
function _noteScopedEntry(gen, again) { _scopedEntry = again ? { gen, again } : null; }
// (the view on screen opened again in the new View: in its own entry)
function _reenterForScope() { _routeAs('keep', _reenterForScopeIn); }
function _reenterForScopeIn() {
  if (isInHomeView()) return;
  const st = document.getElementById('stations-view');
  if (st && !st.hidden) return;
  if (_searchCtx || _searchLoading()) return;
  const pending = _scopedEntry;
  if (pending && pending.gen === _browseNavGen) { pending.again(); return; }
  if (_viewIsAllTracks) { showAll(); return; }
  if (_smartViewToken === _browseNavGen && _smartViewKey === 'recently-added' && !browseHdr.hidden) {
    showSmart('recently-added', _smartViewLabel || 'Recently Added');
    return;
  }
  const r = _viewReload;
  // (a drill into one name, an album, a composer's tunes: the View narrows them too)
  if (r && r.scoped) { r.fn(); return; }
  if (r && _SCOPED_VIEW_RE.test(r.key) && !(r.key.startsWith('scene\0') && /^scene\0(chip|discover)$/.test(r.key))) r.fn();
}
document.addEventListener('sb:view-scope', () => {
  _refreshNavCounts();
  _reenterForScope();
});
// Another account signed in: its View, its prefs and the music it sees.
document.addEventListener('sb:user-changed', () => { ViewScope.reset(); });
// (the first start saved the account's View choice: read it again — first_run.js)
document.addEventListener('sb:view-scope-saved', () => { ViewScope.reset(); });

// Re-flag the rows the open list holds (``offline``) from the server and
// re-paint them — for a list that can't simply be re-read (a folder whose drive
// went away).  The rows are shared with the queue when it was started here.
async function _reflagShownRows() {
  const list = currentTracks;
  if (!list || !list.length) return;
  const rows = list._isWindowedStore ? [].concat(...list._chunks.values()) : list;
  try { await Offline.recheckRows?.(rows); } catch (_) { return; }
  if (currentTracks !== list) return;
  // (A forced render skips a row that still shows the same track: let every
  // row repaint — the flag lives on the row's own track object.)
  if (tbody) tbody.querySelectorAll('tr').forEach((tr) => { tr.__tid = undefined; });
  _vsRender(true);
}

export const Library = {
  patchTrackDuration, patchTrack, refreshAvailability,
  showAll, showArtists, showAlbumArtists, showAlbums, showNameAlbums, showAlbumTracks,
  showGenres, showYears, showSceneGroups, showScene, showFacet, showFacetTracks, showGalaxy, showFolder, showFolders, renderTracks,
  showComposer,
  // Home (js/home.js): the view entry, its deps from app.js, "Home is on screen"
  showHome, setHomeDeps, isInHomeView, homeTakesOffer, playAlbum,
  showSearch, leaveSearch,
  // Addresses (routes.js): open the page's route at boot, note a view the
  // library doesn't open itself (the Stations view), what app.js lends it.
  openRoute, noteRoute: (view, args) => _noteRoute(view, args),
  setRouteDeps: (d) => { _routeDeps = { ..._routeDeps, ...(d || {}) }; },
  copyTrackLink,
  // (a drill opened from somewhere the View doesn't narrow — the player bar:
  // whole, as the track it came from may not be in the View)
  drillWhole: (fn) => _drillIn('all', fn),
  // A search's artist / album row (search.js preview): opened as the results'
  // rows open it, Back to the view on screen now.
  openSearchName: (kind, row) => openSearchName(kind, row, _backHere() || _snapshotCurrentView()),
  // The search results on screen: re-read in place (a scan finished, …).
  isInSearchView: () => !!_searchCtx,
  refreshSearchInPlace: () => _refreshSearchInPlace(),
  isInFolderView, currentFolderAffectedBy, refreshCurrentFolderInPlace, reloadCurrentView,
  isInAllTracksView: () => _viewIsAllTracks,
  refreshAllTracksInPlace,
  // The sidebar counts (GET /api/library/counts), applied to the badges.
  refreshCounts: (opts) => _refreshNavCounts(opts),
  // The View switch (scope_key.js): the scope the lists use now, and a
  // search's counts line ("12 in my music · 31 online"; '' for none).
  viewScope: () => ViewScope.scope(),
  searchCounts: (q) => ViewScope.searchCounts(q),
  setBrowseHeader, hideBrowseHeader, onInfo,
  getSelectedTracks, clearSelection, refreshBadges: _refreshBadges,
  // Smart & duplicates views
  showSmart, showDuplicates, refreshSmartOnPlay,
  // Keyboard navigation
  navigateTrack, addFocusedToQueue, playFocused,
  // Location / alias configuration
  setAliasMap, setExposeLocalFiles,
};
