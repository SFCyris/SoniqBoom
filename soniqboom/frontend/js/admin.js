// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * admin.js — Admin panel: OS auth, folder management, scan, export/import.
 */

import { runRestartFlow, restartFlowBusy } from './restart.js';
import { Auth }           from './auth.js';
import { clientsLine, clientsWithStatus } from './subsonic_clients.js';
import { phoneTarget, renderPhoneCard } from './phone_card.js';
import { STRONG_RULE, passwordHint, passwordProblem,
         strongPasswordsRequired, setStrongPasswordsKnown } from './password-rule.js';
import { Player }         from './player.js';
import { Toast, trapFocus, scrollIntoScroller } from './utils.js';
import { esc, esc as _esc, esc as _escAttr } from './utils.js';
import { multiroomOn, MULTIROOM_URL } from './multiroom_entry.js';
import { setSharingOn } from './share_link.js';
import { getUiStyle, setUiStyle, onUiStyleChange } from './ui_style.js';
import { readOpenOn, writeOpenOn } from './open_on.js';
import { confirmKeyAction, confirmInitialFocus } from './confirm_keys.js';
import { rootLabel } from './mobile/folders.js';
import { createScanRate, feedScan, scanLine } from './scan_eta.js';
import { vizGroupEnabled, getVizSettings, setVizSettings } from './viz/engine.js';
// Experimental in-browser SID playback toggle (see sid-wasm-player.js).
import { sidWasmPlaybackEnabled, setSidWasmPlayback } from './sid-wasm-player.js';
import { mountScanFlow }   from './viz/scanflow.js';
import { mountCacheCascade } from './viz/cachecascade.js';
import { mountFtpLanes }   from './viz/ftplanes.js';
import { logicTracks, setLogicTracks, exportOptionsChanged, exportOptions } from './export_audio.js';
import { FormGuard, movedPoolLabel } from './settings_forms.js';
import { mountRowHelp, setHelpOpen } from './settings_rows.js';
import { filterLogLines, copyText } from './settings_log.js';
import { RENDERER_NAMES, rendererProblems, rendererMissing, rendererSummary, cacheLowering } from './settings_status.js';
import { PAGES, YOU_PAGES, pageOf, paneOf, anchorId, urlWithSettings, urlWithoutSettings,
         hashBefore, isSettingsHash, accountPasswordNote, ssoOnlyAccount, railTarget } from './settings_link.js';
import { MANIFEST, PAGE_TITLES, searchSettings, matchRanges, countText,
         slashFocusesSearch } from './settings_search.js';
import { fillWithSettingsLinks } from './settings_open.js';
import { radioSession } from './radio_session.js';

// Settings' grouped forms (their own Save button) and their unsaved changes:
// registered, filled and drawn in "Unsaved changes in grouped forms" below.
const _forms = new FormGuard({ onState: (key, dirty, spec) => _paintUnsaved(key, dirty, spec) });

// ── Admin visualizations (#1 scan flow, #2 cache cascade, #3 FTP lanes) ──
// Lazily mounted into their admin sections.  Each is gated on the "admin"
// viz group; the shared engine pauses them when off-screen / hidden tab.
let _vizScan = null, _vizCascade = null, _vizFtp = null;
function _ensureAdminViz() {
  if (!vizGroupEnabled('admin')) return;
  const scanHost = document.getElementById('viz-scan-flow');
  if (scanHost && !_vizScan) { scanHost.hidden = false; try { _vizScan = mountScanFlow(scanHost); } catch (e) { console.warn('scanflow', e); } }
  const cascadeHost = document.getElementById('viz-cache-cascade');
  if (cascadeHost && !_vizCascade) { cascadeHost.hidden = false; try { _vizCascade = mountCacheCascade(cascadeHost); } catch (e) { console.warn('cascade', e); } }
  const ftpHost = document.getElementById('viz-ftp-lanes');
  if (ftpHost && !_vizFtp) { ftpHost.hidden = false; try { _vizFtp = mountFtpLanes(ftpHost); } catch (e) { console.warn('ftplanes', e); } }
}

// ── Visualization settings UI (client-side preference, applies instantly) ──
// The viz settings live in localStorage (sb_viz_settings), read by the viz
// engine.  These controls are not server settings — each change is applied
// live via setVizSettings().
let _vizSettingsWired = false;
function _initVizSettingsUI() {
  const s = getVizSettings();
  const en   = document.getElementById('setting-viz-enabled');
  const np   = document.getElementById('setting-viz-nowplaying');
  const adm  = document.getElementById('setting-viz-admin');
  const sidw = document.getElementById('setting-sid-wasm-playback');   // experimental: in-browser SID
  if (en)  en.checked  = s.enabled    !== false;
  if (np)  np.checked  = s.nowPlaying !== false;
  if (adm) adm.checked = s.admin      !== false;
  if (sidw) sidw.checked = sidWasmPlaybackEnabled();
  if (_vizSettingsWired) return;     // bind change handlers exactly once
  _vizSettingsWired = true;
  if (sidw) sidw.addEventListener('change', () => setSidWasmPlayback(sidw.checked));
  if (en)  en.addEventListener('change',  () => setVizSettings({ enabled:    en.checked }));
  if (np)  np.addEventListener('change',  () => setVizSettings({ nowPlaying: np.checked }));
  if (adm) adm.addEventListener('change', () => { setVizSettings({ admin: adm.checked }); if (adm.checked) _ensureAdminViz(); });
}

const overlay        = document.getElementById('admin-overlay');
const aliasDialog    = document.getElementById('admin-alias-dialog');
const adminPanel     = document.getElementById('admin-panel');

// Each row's help: its first sentence under the label, "More" for the rest
// (settings_rows.js).  The rows drawn later (Sign-in, online collections) are
// split as they are drawn.
mountRowHelp(adminPanel);

let _isOpen = false;
// WCAG 2.4.3: when a modal closes, focus should return to whatever the
// user was on before it opened.  Captured by ``open()``, restored by
// ``close()`` — same pattern the password / trackinfo dialogs use.
let _adminFocusBefore = null;
let _adminTrapRelease = null;      // Tab stays inside the panel while it is open

// ── Reusable styled confirm dialog (replaces native confirm()) ───────────────

const confirmDialog = document.getElementById('confirm-dialog');
const confirmTitle  = document.getElementById('confirm-dialog-title');
const confirmMsg    = document.getElementById('confirm-dialog-message');
const confirmOk     = document.getElementById('btn-confirm-ok');
const confirmCancel = document.getElementById('btn-confirm-cancel');
const confirmAlt    = document.getElementById('btn-confirm-alt');   // a choice's third answer
let _confirmResolve = null;
let _confirmPreviousDialog = null; // which dialog was showing before confirm
let _confirmTrapRelease = null;    // focus-trap release fn while the confirm is up
let _confirmPrevFocus = null;      // element to restore focus to on close

// The part every confirm shares.  Opened from Settings, it shows ABOVE the
// panel, which stays in view but inert (no click, key or focus reaches it)
// until the answer; from the alias dialog it takes that dialog's place; from
// elsewhere (a playlist delete) it stands alone on a light scrim.  The confirm
// is in #admin-overlay either way, so the menubar's Settings window shows it.
function _showConfirmDialog(resolve, message, { title, okLabel, okClass, cancelLabel = 'Cancel', altLabel = '' }) {
  _confirmResolve = resolve;
  _confirmPrevFocus = (document.activeElement instanceof HTMLElement) ? document.activeElement : null;
  confirmTitle.textContent = title;
  confirmMsg.textContent = message;
  confirmOk.textContent = okLabel;
  confirmOk.className = okClass;
  confirmCancel.textContent = cancelLabel;
  if (confirmAlt) {
    confirmAlt.textContent = altLabel;
    confirmAlt.hidden = !altLabel;
  }
  // Track which dialog is currently visible so we can restore it
  _confirmPreviousDialog = null;
  if (!adminPanel.classList.contains('hidden')) {
    _confirmPreviousDialog = 'panel';
    adminPanel.inert = true;
    overlay.classList.add('confirm-over-panel');
  } else if (!aliasDialog.classList.contains('hidden')) {
    _confirmPreviousDialog = 'alias';
    aliasDialog.classList.add('hidden');
  }
  // When invoked from outside the admin context (e.g. a multi-row playlist
  // delete), don't paint the heavy admin backdrop over the whole page.
  // ``confirm-standalone`` is a one-off class that the CSS uses to give
  // the dialog its own translucent layer instead of co-opting the admin
  // overlay's dark fill.
  const standalone = _confirmPreviousDialog === null;
  overlay.classList.toggle('confirm-standalone', standalone);
  confirmDialog.classList.remove('hidden');
  overlay.classList.remove('hidden');
  // Trap Tab within the confirm so focus can't wander to the (inert-looking)
  // page behind a standalone confirm (bug 4.3); released on close.
  _confirmTrapRelease = trapFocus(confirmDialog);
}

/**
 * Show an in-app styled confirm dialog. Returns a promise that resolves
 * to true (OK) or false (Cancel).
 */
function styledConfirm(message, { title = 'Confirm', okLabel = 'OK', dangerColor = true, cancelFirst = dangerColor } = {}) {
  return new Promise((resolve) => {
    _showConfirmDialog(resolve, message, {
      title, okLabel, okClass: dangerColor ? 'btn-danger-action' : 'btn-primary' });
    // A destructive confirm (``dangerColor``, the default) opens on Cancel: a
    // stray Enter right after it appeared changes nothing (confirm_keys.js).
    // ``cancelFirst`` does the same for a question that is not destructive
    // (a download, a service let in from outside).
    confirmInitialFocus(cancelFirst, confirmOk, confirmCancel).focus();
  });
}

/**
 * A three-way question in the confirm's style: resolves to 'ok' (``okLabel``),
 * 'alt' (``altLabel``) or 'cancel' (``cancelLabel``: Escape, the scrim, and
 * where the focus starts).
 */
function styledChoice(message, { title, okLabel, altLabel, cancelLabel }) {
  return new Promise((resolve) => {
    _showConfirmDialog((r) => resolve(r === true ? 'ok' : r === 'alt' ? 'alt' : 'cancel'), message, {
      title, okLabel, altLabel, cancelLabel, okClass: 'btn-primary' });
    confirmCancel.focus();
  });
}

// The confirm leaves the panel: in view and usable again (``inert`` off), the
// overlay's over-the-panel layout gone.
function _confirmReleasePanel() {
  adminPanel.inert = false;
  overlay.classList.remove('confirm-over-panel');
}

function _closeConfirmDialog(result) {
  if (confirmDialog.classList.contains('hidden')) return;   // (answered already: a key and its click)
  if (_confirmTrapRelease) { _confirmTrapRelease(); _confirmTrapRelease = null; }
  confirmDialog.classList.add('hidden');
  if (confirmAlt) confirmAlt.hidden = true;
  // Restore the previous dialog, or hide overlay if confirm was standalone
  if (_confirmPreviousDialog === 'panel') _confirmReleasePanel();
  else if (_confirmPreviousDialog === 'alias') aliasDialog.classList.remove('hidden');
  else overlay.classList.add('hidden'); // no parent dialog — hide overlay entirely
  overlay.classList.remove('confirm-standalone');
  _confirmPreviousDialog = null;
  if (_confirmPrevFocus && _confirmPrevFocus.isConnected) { try { _confirmPrevFocus.focus(); } catch (_) {} }
  _confirmPrevFocus = null;
  if (_confirmResolve) { const r = _confirmResolve; _confirmResolve = null; r(result); }
}

confirmOk.addEventListener('click', (e) => { e.stopPropagation(); _closeConfirmDialog(true); });
confirmCancel.addEventListener('click', (e) => { e.stopPropagation(); _closeConfirmDialog(false); });
confirmAlt?.addEventListener('click', (e) => { e.stopPropagation(); _closeConfirmDialog('alt'); });
confirmDialog.tabIndex = -1;   // (a click on its text keeps the focus — and its keys — in it)
// Enter / Space answer for the focused button only — with the focus on neither
// they answer nothing (confirm_keys.js; Escape: the document handler below).
confirmDialog.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' || e.key === 'Esc') return;
  const act = confirmKeyAction(e.key, document.activeElement, confirmOk, confirmCancel, confirmAlt);
  if (act === null) return;
  e.preventDefault();
  e.stopPropagation();
  if (act === 'ok') _closeConfirmDialog(true);
  else if (act === 'cancel') _closeConfirmDialog(false);
  else if (act === 'alt') _closeConfirmDialog('alt');
});

// Expose styledConfirm globally so other modules (e.g. playlist.js) can
// fall back to it before admin.js's deeper-bodied init runs.  Install at
// top level — synchronous, right after the DOM refs are gathered — so
// any module that imports admin.js can rely on ``window.__sbConfirm``
// being defined immediately, not 1700 lines later in the file.
window.__sbConfirm = styledConfirm;

// Settings › Appearance › Style follows the
// style chosen anywhere else — the top bar's Retro hi-fi / Modern switch,
// another tab — so an open Settings never shows (or saves back) the old one.
onUiStyleChange((style) => {
  const el = document.getElementById('setting-ui-style');
  if (el) { el.value = style; el.dataset.loaded = style; }
});

// ── Auth ──────────────────────────────────────────────────────────────────────

function _hideAllDialogs() {
  adminPanel.classList.add('hidden');
  aliasDialog.classList.add('hidden');
  confirmDialog.classList.add('hidden');
  if (_confirmTrapRelease) { _confirmTrapRelease(); _confirmTrapRelease = null; }
  _confirmReleasePanel();
}

// ── Opening, pages and the rail ───────────────────────────────────────────────
// One Settings dialog for every role: an admin has all 13 pages, any other
// account the three of "You" (Playback, Appearance, Account) — the admin pages
// are taken out of the page at the first open (the server refuses their
// requests either way).  The rail (index.html .settings-rail: <nav> with group
// headings over lists of page buttons) is one Tab stop: Up / Down / Home / End
// move to a page and show it; below 760 px of dialog width a <select> picks
// the page instead (app.css).  A page's data loads when it shows (_PAGE_LOAD),
// 150 ms after the keys stop when the rail is walked with them.  The address
// says the page while Settings is open (``#settings/<page>[/<anchor>]``,
// replaceState only — settings_link.js) and loses it when Settings closes.

let _page = null;              // the page on screen (a slug), kept across opens
let _rolePruned = false;       // the admin pages taken out (not an admin)
let _pageLoadTimer = null;
let _firstOpen = true;
let _navByUser = false;        // a page picked since this open (the empty-library check yields)
let _anchorSeq = 0;

const _isAdminUser = () => !!Auth.isAdmin;
const _railButtons = () => [...document.querySelectorAll('#settings-rail .admin-tab')]
  .filter((b) => !b.closest('[hidden]') && b.isConnected);
const _railButton = (page) => document.getElementById(`settings-tab-${page}`);
const _paneEl = (page) => document.getElementById(paneOf(page));

/** The page a pane-or-descendant element sits on (null: none). */
function _pageOfElement(el) {
  const pane = el && el.closest ? el.closest('.admin-tab-pane') : null;
  return pane ? pageOf(pane.id) : null;
}

// Not an admin: the admin pages (their rail groups, panes and the Appearance
// row for admin diagrams) leave the page; the picker lists what is left.  An
// admin signing in later on this page (the re-auth card) gets them back, in
// their places, with their forms (_pruned keeps them, in the order taken).
const _pruned = [];            // [node, parent, next sibling] taken out for a non-admin
function _applyRole() {
  const admin = _isAdminUser();
  const take = (el) => {
    if (!el || !el.parentNode) return;
    _pruned.push([el, el.parentNode, el.nextSibling]);
    el.remove();
  };
  if (!admin && !_rolePruned) {
    _rolePruned = true;
    for (const [page] of PAGES) {
      if (YOU_PAGES.has(page)) continue;
      take(_paneEl(page));
      take(_railButton(page)?.closest('li'));
    }
    document.querySelectorAll('#settings-rail .settings-rail-group.settings-admin-only').forEach(take);
    take(document.getElementById('setting-viz-admin-row'));
    // (the admin pages' forms go with them: no fields left is not "unsaved")
    for (const [key, f] of [..._forms.forms.entries()]) {
      const p = pageOf(f.spec && f.spec.tab);
      if (!p || !YOU_PAGES.has(p)) _forms.unregister(key);
    }
  } else if (admin && _rolePruned) {
    _rolePruned = false;
    while (_pruned.length) {
      const [el, parent, next] = _pruned.pop();
      parent.insertBefore(el, next && next.parentNode === parent ? next : null);
    }
    // (their forms again; Sign-in's and the FTP cards' come with their drawing)
    for (const [k, spec] of Object.entries(_FORM_SPECS)) {
      if (!_forms.has(k)) _forms.register(k, spec, { baseline: k !== 'sso' });
    }
  }
  // (after the put-back: the admin rail groups and rows come back hidden from before)
  document.querySelectorAll('#admin-panel .settings-admin-only').forEach((el) => { el.hidden = !admin; });
  _buildPicker();
}

// The account Settings was drawn for (user name and role; null: not opened
// since the page loaded or since another account signed in).  Another account
// signing in on this page — the re-auth card after a session ended — closes
// Settings: what was typed belongs to the old account and is dropped, never
// saved; the next open draws the pages for the new one (_applyRole), from the
// default page.  The lists Account shows for the signed-in account (links,
// channels, API keys) are read again at once, open or not.
let _drawnFor = null;
const _userKey = (u) => (u ? `${u.username}\u0000${u.role}` : null);
function _resetForUser() {
  const was = _drawnFor;
  _drawnFor = null;
  if (was) {
    for (const key of _forms.dirtyKeys()) _forms.restore(key);
    _dropSystemRowEdits();
    // (typed but not kept by a form: Add user, Connect share — and the password question)
    document.getElementById('users-new-form')?.reset();
    document.querySelectorAll('#admin-add-network input:not([type="checkbox"]):not([type="radio"]), #admin-add-local input[type="text"]')
      .forEach((i) => { i.value = i.defaultValue; });
    if (!_pwDialog.classList.contains('hidden')) _closePasswordDialog(null);
    // (what polls for the old account stops: the log, downloads and repairs)
    _stopLogAutoRefresh();
    const auto = document.getElementById('log-auto-refresh');
    if (auto) auto.checked = false;
    for (const t of [_hvscPoll, _gtPoll, _dzPoll, _rmPoll]) clearTimeout(t);
    if (_isOpen) {
      _closeNow();
      // (the sign-in card held the page inert: the focus goes to the gear once it is gone)
      setTimeout(() => {
        const a = document.activeElement;
        if (!a || a === document.body || a.offsetParent === null) document.getElementById('btn-admin')?.focus();
      }, 0);
    }
    _page = null;
    _firstOpen = true;
  }
  _clearRevealedSecrets();
  _paintAccount();
  document.dispatchEvent(new CustomEvent('sb:shares-changed'));
  document.dispatchEvent(new CustomEvent('sb:channels-changed'));
  _apiKeyRefreshers.forEach((r) => r());
  for (const sync of _sspwSyncers) if (!sync()) _sspwSyncers.delete(sync);
}
document.addEventListener('sb:user-changed', () => _resetForUser());

// The page picker (narrow dialogs): the rail's visible pages, by group.
function _buildPicker() {
  const sel = document.getElementById('settings-page-picker');
  if (!sel) return;
  sel.replaceChildren();
  document.querySelectorAll('#settings-rail .settings-rail-group').forEach((g) => {
    if (g.hidden) return;
    const og = document.createElement('optgroup');
    og.label = g.querySelector('.settings-rail-label')?.textContent || '';
    g.querySelectorAll('.admin-tab').forEach((b) => {
      const o = document.createElement('option');
      o.value = b.dataset.page;
      o.textContent = _railLabel(b);
      og.appendChild(o);
    });
    sel.appendChild(og);
  });
  if (_page) sel.value = _page;
}
function _railLabel(btn) {
  const name = btn.querySelector('.settings-rail-text')?.textContent || btn.dataset.page;
  const notes = [...btn.querySelectorAll('.settings-rail-badge')].map((b) => b.dataset.text).filter(Boolean);
  return notes.length ? `${name} (${notes.join(', ')})` : name;
}

// The legend Retro prints beside a badge's lamp.
const _RAIL_LEGENDS = { restart: 'Restart', attention: 'Check', scan: 'Scan', update: 'Update', unsaved: 'Unsaved' };

/**
 * A badge on a page's rail entry: a dot, and its words for assistive tech
 * ("Services, restart pending") and in the picker.  ``text`` null removes it.
 */
function _setRailBadge(page, kind, text) {
  const btn = _railButton(page);
  const box = btn?.querySelector('.settings-rail-badges');
  if (!box) return;
  let b = box.querySelector(`.settings-rail-badge[data-kind="${kind}"]`);
  if (!text) { if (b) { b.remove(); _paintPickerLabels(); } return; }
  if (!b) {
    b = document.createElement('span');
    b.className = 'settings-rail-badge';
    b.dataset.kind = kind;
    const sr = document.createElement('span');
    sr.className = 'sr-only';
    b.appendChild(sr);
    // (Retro prints a short legend beside the lamp — settings-styles.css;
    // the words above are what assistive tech reads)
    const legend = document.createElement('span');
    legend.className = 'settings-rail-legend';
    legend.setAttribute('aria-hidden', 'true');
    legend.textContent = _RAIL_LEGENDS[kind] || kind;
    b.appendChild(legend);
    box.appendChild(b);
  }
  if (b.dataset.text === text) return;
  b.dataset.text = text;
  b.title = text[0].toUpperCase() + text.slice(1);
  b.firstChild.textContent = `, ${text}`;
  _paintPickerLabels();
}
function _paintPickerLabels() {
  const sel = document.getElementById('settings-page-picker');
  if (!sel) return;
  for (const o of sel.options) {
    const btn = _railButton(o.value);
    if (btn) o.textContent = _railLabel(btn);
  }
}

// About's badge: an update is offered (update_notice.js says so whenever it
// reads the update state — at sign-in, About, a check, a skip).
function _paintUpdateBadge(offered) {
  _setRailBadge('about', 'update', offered ? 'update available' : null);
}
document.addEventListener('sb:update-state', (e) => _paintUpdateBadge(!!(e.detail && e.detail.offered)));

// Data a page shows, read as it shows (admins' pages: their own endpoints).
const _PAGE_LOAD = {
  playback: () => { _fillLocalPrefs(); _paintLogicRow(); },
  appearance: () => _fillLocalPrefs(),
  account: () => {
    _paintAccount(); _apiKeyRefreshers.forEach((r) => r());
    // (its links and channels too: a list read for another account never stays)
    document.dispatchEvent(new CustomEvent('sb:shares-changed'));
    document.dispatchEvent(new CustomEvent('sb:channels-changed'));
  },
  'music-folders': () => {
    loadStats(); loadDirs(); loadSettings();
    loadLengthBackfill().catch(() => {});
    _syncRepairStatus?.(); _syncGameTagStatus?.(); _syncFlacCheck?.();
  },
  'library-options': () => loadSettings(),
  'online-collections': () => { loadModlandStatus(); loadOnlineCollections(); },
  metadata: () => {
    loadSettings();
    loadDiscogsStatus(); loadIgdbStatus(); loadSceneStatus(); loadSongdbStatus();
    loadGameTitlesStatus(); loadDemozooStatus(); loadMdHvscStatus();
    _syncGameTagStatus?.();
  },
  renderers: () => { loadRendererStatus(); loadSoundfonts(); loadSettings(); },
  services: () => { loadServices(); _mountSystemChannels(); loadSettings(); _loadExternalAccess(); },
  users: () => loadUsers(),
  storage: () => {
    loadDiskUsage(); loadConvCacheStats(); _startCacheStream(); loadSettings(); loadBackupStatus();
  },
  log: () => { loadSettings(); loadLogs(); },
  about: () => loadAbout(),
};

/**
 * Show ``page`` (a slug; anything pageOf reads): its rail entry selected
 * (aria-current="page", the rail's Tab stop), its pane, its data read.
 * ``keys``: walked to with the rail's keys (the data waits until they stop).
 * ``scroll``: the page starts at its top (false: a deep link scrolls it).
 */
function _showPage(page, { keys = false, scroll = true } = {}) {
  page = pageOf(page);
  if (!page) return null;
  if (!_isAdminUser() && !YOU_PAGES.has(page)) page = 'account';
  const btn = _railButton(page);
  const pane = _paneEl(page);
  if (!pane) return null;
  const changed = page !== _page;
  _page = page;
  // (a page picked while results are listed: the page shows in their place)
  if (_searchInput && _searchInput.value) _clearSearch();
  document.querySelectorAll('#settings-rail .admin-tab').forEach((t) => {
    const on = t === btn;
    t.classList.toggle('active', on);
    if (on) t.setAttribute('aria-current', 'page'); else t.removeAttribute('aria-current');
    t.tabIndex = on ? 0 : -1;
  });
  document.querySelectorAll('#admin-panel .admin-tab-pane').forEach((p) => p.classList.toggle('active', p === pane));
  const sel = document.getElementById('settings-page-picker');
  if (sel && sel.value !== page) sel.value = page;
  if (changed && scroll) {
    const body = document.getElementById('settings-body');
    if (body) body.scrollTop = 0;
  }
  // (the conversion cache's live feed runs only while Storage is shown)
  if (page !== 'storage') { try { _stopCacheStream(); } catch { /* defined later */ } }
  clearTimeout(_pageLoadTimer);
  const load = _PAGE_LOAD[page];
  if (load && _isOpen) {
    if (keys) _pageLoadTimer = setTimeout(() => { if (_isOpen && _page === page) load(); }, 150);
    else load();
  }
  if (_isOpen) _setAddress(page);
  return page;
}

// The address: #settings/<page>[/<anchor>] while Settings is open (replaceState:
// no history entry), nothing once it closes.  A URL has one hash: the address
// takes the place of the one there before (``#top``), which comes back on close.
let _hashBefore = '';
function _setAddress(page, anchor = null) {
  _hashBefore = hashBefore(location, _hashBefore);
  try { history.replaceState(history.state, '', urlWithSettings(page, anchor)); } catch { /* no history API */ }
}
function _clearAddress() {
  const restore = _hashBefore;
  _hashBefore = '';
  if (!isSettingsHash(location.hash)) return;
  try { history.replaceState(history.state, '', urlWithoutSettings(location, restore)); } catch { /* no history API */ }
}

// Focus the page navigation: the selected rail entry, or the picker when the
// rail is folded into it (a narrow dialog).
function _focusNav() {
  const btn = _page && _railButton(_page);
  if (btn && btn.offsetParent !== null) { btn.focus(); return; }
  const sel = document.getElementById('settings-page-picker');
  if (sel && sel.offsetParent !== null) { sel.focus(); return; }
  document.getElementById('btn-admin-close')?.focus();
}

// An anchor on the page shown: scrolled into the body and focused once it is
// there (the services list and Sign-in are drawn after their data arrives —
// asked again every 100 ms for up to 6 s).  A fold around it opens, and so
// does a form a button shows (Add user).  ``fallback``: an element to go to
// instead when the anchor never shows (a list another module fills, a row
// this server doesn't offer) — after 6 s for an anchor not drawn yet, after
// 1.5 s for one that is there but hidden.  ``flash``: its row is outlined
// for 2 s (a search result).
function _goAnchor(anchor, { fallback = null, flash = false } = {}) {
  const id = anchorId(anchor);
  if (!id) return;
  const seq = ++_anchorSeq;
  const t0 = Date.now();
  const land = (el) => {
    const row = el.closest('.service-row, .admin-setting, .subsonic-card-row, .ext-source, .users-field') || el;
    const focusEl = _landingFocus(el);
    _scrollToLanding(row, focusEl);
    try { focusEl.focus({ preventScroll: true }); } catch (_) {}
    // (the ring shows where a link landed, by mouse too — until the focus moves on)
    if (document.activeElement === focusEl && !focusEl.classList.contains('settings-landing')) {
      focusEl.classList.add('settings-landing');
      focusEl.addEventListener('blur', () => focusEl.classList.remove('settings-landing'), { once: true });
    }
    _keepInView(row, focusEl, seq, () => setTimeout(step, 100));
    if (flash) {
      row.classList.remove('settings-found');
      void row.offsetWidth;
      row.classList.add('settings-found');
      setTimeout(() => row.classList.remove('settings-found'), 2000);
    }
  };
  const step = () => {
    if (!_isOpen || seq !== _anchorSeq) return;
    const el = document.getElementById(id);
    const mine = el && _pageOfElement(el) === _page;
    if (mine) { _openFolds(el); _revealForm(el); }
    if (mine && el.offsetParent !== null) { land(el); return; }
    const wait = el ? 1500 : 6000;
    if (Date.now() - t0 < wait) { setTimeout(step, 100); return; }
    // (no fallback named: the anchor's page heading — a box hidden while it
    // is empty, "Your share links" with none)
    const fb = fallback ? document.getElementById(fallback)
      : (el && mine ? el.closest('.admin-tab-pane')?.querySelector('.settings-page-title') : null);
    if (fb && _pageOfElement(fb) === _page) {
      _openFolds(fb);
      // (the nearest of it that shows: a hidden section's page heading at worst)
      let v = fb;
      while (v && v.offsetParent === null && !v.classList.contains('admin-tab-pane')) v = v.parentElement;
      if (v && v.classList.contains('admin-tab-pane')) v = v.querySelector('.settings-page-title') || v;
      if (v) land(v);
      // (a section shown only in some setups says why it isn't here)
      // (only once its list was read and found nothing: data-none, set by its loader)
      const box = el && el.offsetParent === null ? el.closest('[data-hidden-why]') : null;
      if (box && box.dataset.none === '1') Toast.info?.(box.dataset.hiddenWhy);
    }
  };
  step();
}

// [settings-landing:begin] — tests/js/settings_set5.test.mjs runs this region as is
// What a landing focuses in ``el``: ``el`` when it is a control or a heading;
// a fold (<details>: Sign-in) its summary, the same whether its contents are
// drawn yet or not; in a section, its first setting (a field, a choice, a
// button — never a help text's "More", a Settings link in a help text, a
// link out of SoniqBoom or a list row's action), else its heading, else the
// section itself.  An element focused only for this gets tabindex -1.
const _FOCUSABLE = 'input:not([type="hidden"]), select, textarea, button, a[href], summary, [tabindex]:not([tabindex="-1"])';
const _HEADING = 'h1, h2, h3, h4, h5, h6, legend, [role="heading"], .settings-page-title';
function _landingFocus(el) {
  // (checkVisibility: a closed fold's contents keep their boxes in Chromium, yet take no focus)
  const shown = (c) => (typeof c.checkVisibility === 'function' ? c.checkVisibility({ visibilityProperty: true })
    : (c.offsetParent !== null || c.getClientRects().length > 0));
  const byMe = (c) => {
    if (!c.matches(_FOCUSABLE)) { c.setAttribute('tabindex', '-1'); c.classList.add('settings-landing'); }
    return c;
  };
  if (el.matches(_FOCUSABLE) || el.matches(_HEADING)) return byMe(el);
  if (el.matches('details')) {
    const sum = el.querySelector('summary');
    if (sum && shown(sum)) return sum;
  }
  // (a list's rows — channels, links, keys, SoundFonts — hold actions, not the section's setting)
  const inList = (c) => { const l = c.closest('[role="list"], ul, ol'); return !!l && (l === el || el.contains(l)); };
  const ctl = [...el.querySelectorAll('input:not([type="hidden"]), select, textarea, button')]
    .find((c) => shown(c) && !c.disabled && !c.matches('.setting-more, .settings-link') && !inList(c));
  if (ctl) return ctl;
  const head = [...el.querySelectorAll(`summary, ${_HEADING}`)].find(shown);
  return byMe(head || el);
}

// A landing in view: a row in the middle of the body, a section taller than
// the body from its start — and what is focused in it always shown (WCAG 2.4.11).
function _scrollToLanding(row, focusEl) {
  const body = document.getElementById('settings-body');
  const tall = !!body && row.getBoundingClientRect().height > body.clientHeight * 0.8;
  scrollIntoScroller(row, { block: tall ? 'start' : 'center' });
  if (focusEl && focusEl !== row) scrollIntoScroller(focusEl, { block: 'nearest' });
}
// [settings-landing:end]

// The page's data may still be arriving above a row _goAnchor landed on
// (Renderers' list, a folder list): while the focus stays on ``focusEl`` and
// nobody scrolls, the row is brought back into view as the page grows — for
// 2 s.  When the page draws the control anew (``focusEl`` gone), ``again``
// looks for it once more.
function _keepInView(row, focusEl, seq, again) {
  const body = document.getElementById('settings-body');
  let moved = false;
  const stop = () => { moved = true; };
  body?.addEventListener('wheel', stop, { once: true, passive: true });
  body?.addEventListener('pointerdown', stop, { once: true });
  adminPanel?.addEventListener('keydown', stop, { once: true });
  const done = () => {
    body?.removeEventListener('wheel', stop);
    body?.removeEventListener('pointerdown', stop);
    adminPanel?.removeEventListener('keydown', stop);
  };
  const keep = (k) => setTimeout(() => {
    if (moved || seq !== _anchorSeq || !_isOpen) { done(); return; }
    // (the page drew the control again — Sign-in after its data — : land on the new one)
    if (!focusEl.isConnected) { done(); again(); return; }
    if (document.activeElement !== focusEl) { done(); return; }
    const r = row.getBoundingClientRect();
    const b = body ? body.getBoundingClientRect() : { top: 0, bottom: innerHeight };
    const f = focusEl.getBoundingClientRect();
    // (a row taller than the body: only its focused control has to show)
    const tall = r.height > b.height * 0.8;
    if ((!tall && (r.top < b.top || r.bottom > b.bottom)) || f.top < b.top || f.bottom > b.bottom) _scrollToLanding(row, focusEl);
    if (k < 7) keep(k + 1); else done();
  }, 250);
  keep(0);
}

// A form a button shows and hides (aria-controls, aria-expanded: "Add user")
// holding ``el`` is shown with its button.
function _revealForm(el) {
  const box = el.closest('[hidden]');
  if (!box || !box.id || box.classList.contains('admin-tab-pane')) return;
  const btn = document.querySelector(`#admin-panel [aria-controls="${CSS.escape(box.id)}"][aria-expanded="false"]`);
  if (btn && btn.offsetParent !== null) btn.click();
}

// A fold (<details>: Sign-in, Advanced, all engines …) holding ``el`` opens.
function _openFolds(el) {
  for (let d = el && el.closest('details'); d; d = d.parentElement && d.parentElement.closest('details')) {
    if (!d.open) d.open = true;
  }
}

// The page a first open lands on: the last one shown; at the first open, an
// admin with an empty library gets Music folders, everyone else Playback.
function _defaultPage() {
  if (_page) return _page;
  if (_isAdminUser()) {
    const txt = document.querySelector('#nav-library li[data-view="all"] .nav-count')?.textContent || '';
    if (txt.trim() !== '' && Number(txt.replace(/\D/g, '')) === 0) return 'music-folders';
  }
  return 'playback';
}
// (the sidebar's count unknown at the first open: the server's says)
async function _emptyLibraryCheck() {
  try {
    const s = await (await api('/admin/stats')).json();
    if (_isOpen && !_navByUser && _page === 'playback' && Number(s.track_count) === 0) _showPage('music-folders');
  } catch { /* the page stays */ }
}

/**
 * Open Settings.  ``open()`` (the gear) opens it, or closes it when it is open.
 * ``open({ page, anchor })`` opens it — or, open, goes — to that page (a slug,
 * a pane id or an old tab id) and scrolls to and focuses ``anchor`` (an element
 * id, or a short name: settings_link.js ANCHORS).  Not an admin, an admin page
 * opens Account instead ("Only an admin can change this.").
 */
async function open(opts) {
  const toggle = opts === undefined;
  const { page = null, anchor = null } = opts || {};
  if (_isOpen) {
    if (toggle) { close(); return; }
    if (page || anchor) _navigate({ page, anchor });
    return;
  }
  // No signed-in user: Settings needs an account (the first admin is created
  // out-of-band with ``soniqboom-setadm`` — there is no in-app credential prompt).
  if (!Auth.user) {
    Toast.error?.('Sign in to open Settings.');
    return;
  }
  // (drawn for another account and the change not heard: drawn anew)
  if (_drawnFor && _drawnFor !== _userKey(Auth.user)) _resetForUser();
  _drawnFor = _userKey(Auth.user);
  _isOpen = true;
  _navByUser = false;
  // Capture focus before the overlay grabs it.  Restored by close()
  // when the user dismisses the panel (Esc / Cancel / X / scrim).  Safari does
  // not focus a clicked <button>, so <body> means "the gear".
  const _was = document.activeElement;
  _adminFocusBefore = (_was && _was !== document.body) ? _was : document.getElementById('btn-admin');

  // Reset all child dialogs to a clean state
  _hideAllDialogs();
  _applyRole();
  adminPanel.classList.remove('hidden');
  overlay.classList.remove('hidden');
  // A modal dialog (role=dialog aria-modal in index.html): focus moves in, to
  // the selected page, and Tab / Shift+Tab stay inside until close().
  if (_adminTrapRelease) _adminTrapRelease();
  _adminTrapRelease = trapFocus(adminPanel);
  const first = _firstOpen;
  _firstOpen = false;
  const asked = _resolveTarget(page, anchor);
  const target = pageOf(asked.page || _defaultPage());
  if (_isAdminUser()) {
    // (the rail's badges: a restart pending — Services reads its list as it
    // shows, so only once —, a scan running, an engine that needs attention,
    // an update available)
    if (target !== 'services') loadServices();
    startScanPoller();
    if (target !== 'renderers') _checkRendererBadge();
    import('./update_notice.js').then((m) => _paintUpdateBadge(m.updateOffered())).catch(() => {});
  }
  _showPage(target, { scroll: !asked.anchor });
  _focusNav();
  if (asked.denied) Toast.info?.('Only an admin can change this.');
  if (asked.anchor) { _setAddress(_page, asked.anchor); _goAnchor(asked.anchor); }
  else if (first && !asked.page && _isAdminUser() && _page === 'playback') _emptyLibraryCheck();
}

// What a request names: its page (an anchor's own page when it has one) — an
// admin page asked for by another account is Account, ``denied``.
function _resolveTarget(page, anchor) {
  let p = pageOf(page);
  const id = anchorId(anchor);
  const el = id ? document.getElementById(id) : null;
  const ap = el ? _pageOfElement(el) : null;
  if (ap) p = ap;
  if (p && !_isAdminUser() && !YOU_PAGES.has(p)) return { page: 'account', anchor: null, denied: true };
  return { page: p, anchor: id ? anchor : null, denied: false };
}

// Go to a page (and anchor) inside an open Settings.
function _navigate({ page = null, anchor = null } = {}) {
  _navByUser = true;
  const asked = _resolveTarget(page, anchor);
  if (asked.denied) Toast.info?.('Only an admin can change this.');
  if (asked.page) _showPage(asked.page, { scroll: !asked.anchor });
  if (asked.anchor) { _setAddress(_page, asked.anchor); _goAnchor(asked.anchor); }
}

function close() {
  _flushSystemRows();              // a field still being typed in is saved, not dropped
  // A grouped form with unsaved changes asks first (Keep editing / Discard /
  // Save); "Keep editing" leaves Settings open.
  if (_forms.anyDirty()) {
    _resolveUnsaved('close').then((go) => { if (go && _isOpen) _closeNow(); },
                                  (err) => console.warn('[settings] close', err));
    return;
  }
  _closeNow();
}

function _closeNow() {
  _isOpen = false;
  _anchorSeq++;
  clearTimeout(_pageLoadTimer);
  if (_adminTrapRelease) { _adminTrapRelease(); _adminTrapRelease = null; }
  _clearRevealedSecrets();         // a just-generated Subsonic password is shown once
  _hideAllDialogs();
  overlay.classList.add('hidden');
  _clearAddress();
  if (_searchInput && _searchInput.value) _clearSearch();
  stopScanPoller();
  clearTimeout(_lenbfPoll);
  clearTimeout(_mlPoll);
  clearTimeout(_ocPoll);
  // Close the conversion-cache SSE stream on EVERY dismissal path —
  // it used to be wired only to the ✕ button, so Escape / Cancel left
  // an EventSource reconnecting forever in the background (QA).
  try { _stopCacheStream(); } catch { /* defined later in this file */ }
  // Cancel any pending confirm dialog
  if (_confirmResolve) { _confirmResolve(false); _confirmResolve = null; }
  // WCAG 2.4.3: restore focus to the element that had it before open().
  if (_adminFocusBefore && typeof _adminFocusBefore.focus === 'function'
      && document.contains(_adminFocusBefore)) {
    try { _adminFocusBefore.focus(); } catch { /* ignore */ }
  }
  _adminFocusBefore = null;
}

document.getElementById('btn-admin-close').addEventListener('click', close);
// The browser's Back while Settings is open closes it, as Back closes a modal:
// through close(), so unsaved changes are asked about first.  Still open after
// that ("Keep editing"), the address names Settings again.  Back and Forward
// never open Settings (the address is read once, at boot).
window.addEventListener('popstate', () => {
  if (!_isOpen) return;
  // (after every Back handler: library.js's sees Settings open, keeps its view
  // and re-arms its browse entry)
  setTimeout(() => {
    if (!_isOpen) return;
    close();
    if (_isOpen) _setAddress(_page);
  }, 0);
});
// Escape closes the admin overlay too — EQ and Track Info already
// honoured Escape (trackinfo.js), but Admin (the biggest modal) didn't,
// breaking modal-dismissal muscle memory (UX/UI #1 #6).
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;
  // The confirm dialog is Escape-closable whether it was opened from INSIDE the
  // admin overlay or STANDALONE (playlist delete, DLNA toggle, ffmpeg download).
  // The old guard on ``_isOpen`` left the standalone confirm in an Escape
  // dead-zone (bug 4.3) — check the confirm first, regardless of admin state.
  if (!confirmDialog.classList.contains('hidden')) { _closeConfirmDialog(false); return; }
  // A dialog over Settings (Change password, a user's password) closes on its
  // own Escape; Settings stays open.
  if (!_pwDialog.classList.contains('hidden')) return;
  // (nor does Settings close behind the restart overlay — restart.js)
  if (document.getElementById('restart-overlay')?.classList.contains('visible')) return;
  if (_isOpen && !overlay.classList.contains('hidden')) {
    close();
  }
});
overlay.addEventListener('click', (e) => {
  if (e.target !== overlay) return;
  // If confirm dialog is open, treat background click as cancel
  if (!confirmDialog.classList.contains('hidden')) { _closeConfirmDialog(false); return; }
  close();
});

// The rail: a click shows the page; Up / Down / Home / End move to a page and
// show it (one Tab stop — the selected entry).
document.querySelectorAll('#settings-rail .admin-tab').forEach((btn) => {
  btn.addEventListener('click', () => { _navByUser = true; _showPage(btn.dataset.page); });
});
document.getElementById('settings-rail')?.addEventListener('keydown', (e) => {
  const cur = e.target instanceof Element ? e.target.closest('.admin-tab') : null;
  if (!cur || e.altKey || e.ctrlKey || e.metaKey) return;
  const list = _railButtons();
  const i = list.indexOf(cur);
  if (i < 0) return;
  const j = railTarget(e.key, i, list.length);
  if (j === null) return;
  e.preventDefault();
  _navByUser = true;
  _showPage(list[j].dataset.page, { keys: true });
  list[j].focus();
});
document.getElementById('settings-page-picker')?.addEventListener('change', (e) => {
  _navByUser = true;
  // (arrow keys on a closed select change it a step at a time: the data waits)
  _showPage(e.currentTarget.value, { keys: true });
});

// ── Search ────────────────────────────────────────────────────────────────────
// The field at the top of the rail (a combobox) lists what the words find in
// place of the page: a listbox, its active entry followed with
// aria-activedescendant, the count said politely.  Up / Down move, Enter (or
// a click) opens the entry's page — its data loading as it shows —, opens
// the folds around the control and focuses it.  Escape empties the field
// (a second one closes Settings).  "/" goes to the field unless the focus is
// in a field, a select or editable text.  The entries are static
// (settings_search.js MANIFEST), so a page that has not loaded is found too;
// not an admin, only the You pages' entries are listed.
const _searchInput = document.getElementById('settings-search');
const _searchPanel = document.getElementById('settings-search-panel');
const _searchList = document.getElementById('settings-search-results');
const _searchCount = document.getElementById('settings-search-count');
let _searchHits = [];
let _searchActive = -1;
let _searchCountTimer = null;

const _searchRole = () => (Auth.user && Auth.user.role) || 'readonly';

function _searchOptionId(i) { return `settings-search-opt-${i}`; }

function _paintSearch() {
  if (!_searchInput || !_searchList) return;
  const q = _searchInput.value;
  const on = q.trim() !== '';
  _searchHits = on ? searchSettings(q, { role: _searchRole() }) : [];
  _searchActive = _searchHits.length ? 0 : -1;
  _searchPanel.hidden = !on;
  document.getElementById('settings-body')?.classList.toggle('is-searching', on);
  _searchInput.setAttribute('aria-expanded', on && _searchHits.length ? 'true' : 'false');
  _searchList.replaceChildren(..._searchHits.map((e, i) => {
    const li = document.createElement('li');
    li.id = _searchOptionId(i);
    li.className = 'settings-search-hit';
    li.setAttribute('role', 'option');
    li.dataset.index = String(i);
    const label = document.createElement('span');
    label.className = 'settings-search-label';
    let at = 0;
    for (const [a, b] of matchRanges(e.label, q)) {
      if (a > at) label.append(e.label.slice(at, a));
      const m = document.createElement('mark');
      m.textContent = e.label.slice(a, b);
      label.append(m);
      at = b;
    }
    if (at < e.label.length) label.append(e.label.slice(at));
    const where = document.createElement('span');
    where.className = 'settings-search-where';
    where.textContent = `${PAGE_TITLES[e.page] || e.page} › ${e.section}`;
    li.append(label, where);
    return li;
  }));
  _paintSearchActive();
  if (_searchCount) {
    // (the live count waits for the typing to pause: one announcement, not one per key)
    clearTimeout(_searchCountTimer);
    const text = on ? countText(_searchHits.length) : '';
    if (!on) _searchCount.textContent = '';
    else _searchCountTimer = setTimeout(() => { _searchCount.textContent = text; }, 250);
  }
  if (on) {
    const body = document.getElementById('settings-body');
    if (body) body.scrollTop = 0;
  }
}

function _paintSearchActive() {
  const opts = _searchList ? [..._searchList.children] : [];
  opts.forEach((li, i) => li.setAttribute('aria-selected', i === _searchActive ? 'true' : 'false'));
  const cur = opts[_searchActive];
  if (cur) {
    _searchInput.setAttribute('aria-activedescendant', cur.id);
    scrollIntoScroller(cur, { block: 'nearest' });
  } else {
    _searchInput.removeAttribute('aria-activedescendant');
  }
}

// Clear the search: the page shows again.
function _clearSearch() {
  if (!_searchInput) return;
  _searchInput.value = '';
  _paintSearch();
}

// Go to a search result: its page, then its control.
function _openSearchHit(i) {
  const e = _searchHits[i];
  if (!e) return;
  _clearSearch();
  _navByUser = true;
  if (!_isAdminUser() && !YOU_PAGES.has(e.page)) return;
  _showPage(e.page, { scroll: false });
  _setAddress(_page, e.id);
  _goAnchor(e.id, { fallback: e.within || e.id, flash: true });
}

// (typing a search is the user's own move: the empty-library check doesn't
// take the page to Music folders under it)
_searchInput?.addEventListener('input', () => { _navByUser = true; _paintSearch(); });
_searchInput?.addEventListener('keydown', (e) => {
  if (e.isComposing) return;
  const n = _searchHits.length;
  if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
    if (!n) return;
    e.preventDefault();
    _searchActive = e.key === 'ArrowDown' ? (_searchActive + 1) % n : (_searchActive - 1 + n) % n;
    _paintSearchActive();
  } else if (e.key === 'Enter') {
    if (_searchActive < 0) return;
    e.preventDefault();
    _openSearchHit(_searchActive);
  } else if (e.key === 'Escape') {
    // (a field with words: Escape empties it and Settings stays open)
    if (_searchInput.value === '') return;
    e.preventDefault();
    e.stopPropagation();
    _clearSearch();
  }
});
// (a click on a result; mousedown keeps the focus in the field until then)
_searchList?.addEventListener('mousedown', (e) => {
  if (e.target instanceof Element && e.target.closest('.settings-search-hit')) e.preventDefault();
});
_searchList?.addEventListener('click', (e) => {
  const li = e.target instanceof Element ? e.target.closest('.settings-search-hit') : null;
  if (li) _openSearchHit(Number(li.dataset.index));
});
document.addEventListener('keydown', (e) => {
  if (!_isOpen || !_searchInput || overlay.classList.contains('hidden')) return;
  if (!confirmDialog.classList.contains('hidden') || !_pwDialog.classList.contains('hidden')) return;
  if (!slashFocusesSearch(e, document.activeElement)) return;
  if (_searchInput.offsetParent === null) return;
  e.preventDefault();
  _searchInput.focus();
  _searchInput.select();
});

// ── API helper ────────────────────────────────────────────────────────────────

async function api(path, opts = {}) {
  const isFormData = opts.body instanceof FormData;
  // Auth is the signed-in user's session cookie (admin role) — sent same-origin.
  const res = await fetch(`/api${path}`, {
    ...opts,
    credentials: 'same-origin',
    headers: {
      ...(!isFormData ? { 'Content-Type': 'application/json' } : {}),
      ...(opts.headers || {}),
    },
  });
  // Throw on non-2xx so every call site's surrounding try/catch surfaces
  // server errors instead of optimistically continuing.  QA-2 P0 flagged
  // the previous bug: a /admin/services PUT that 500'd showed the UI as
  // "saved" while the server hadn't applied the change.  Callers that
  // genuinely need to inspect 4xx/5xx bodies can pass ``allowNonOK: true``
  // in the opts to bypass — none currently do.
  if (!res.ok && !opts.allowNonOK) {
    let detail = '';
    try {
      const j = await res.clone().json();
      detail = j.detail || j.error || '';
    } catch {
      detail = await res.clone().text().catch(() => '');
    }
    const err = new Error(detail || `${path} → ${res.status}`);
    err.status = res.status;
    err.response = res;
    throw err;
  }
  return res;
}

// The text for a failed api() call: the server's reason when it answered
// (api() throws on non-2xx with the response's detail as the message), else
// "Network error." — a fetch that never reached the server has no status.
function _apiErrText(e, fallback = 'Network error.') {
  return (e && e.status) ? (e.message || fallback) : 'Network error.';
}

// ── Stats ─────────────────────────────────────────────────────────────────────

async function loadStats() {
  try {
    const res = await api('/admin/stats');
    const s = await res.json();
    document.getElementById('stat-tracks').textContent = s.track_count ?? '—';
    document.getElementById('stat-dirs').textContent   = s.dir_count ?? '—';
    const idxEl = document.getElementById('stat-index');
    idxEl.textContent = s.index_ok ? 'OK' : 'ERROR';
    idxEl.className   = 'stat-value ' + (s.index_ok ? 'stat-ok' : 'stat-warn');
    document.getElementById('stat-docs').textContent = s.index_docs ?? '—';
  } catch { /* non-fatal */ }
}

// ── Dirs ──────────────────────────────────────────────────────────────────────

// The server runs under WSL (GET /admin/dirs → ``windows_paths``): a folder
// typed the Windows way (C:\Music, "C:\Music", \\server\share) is the
// server's to read too.
let _dirWinPaths = false;
const _WIN_TYPED = /^["']?(?:[A-Za-z]:(?:[\\/]|["']?$)|\\\\)/;

async function loadDirs() {
  const list = document.getElementById('admin-dir-list');
  list.innerHTML = '<span style="color:var(--text2);font-size:12px">Loading...</span>';
  try {
    // Fetch dirs and scan status in parallel
    const [dirsRes, statusRes] = await Promise.all([
      api('/admin/dirs'),
      api('/admin/scan/status'),
    ]);
    const { dirs, removing = [], suggest = null, suggest_kind = null,
      windows_paths: winPaths = false } = await dirsRes.json();
    _dirWinPaths = !!winPaths;
    const scanStatus = await statusRes.json().catch(() => ({}));
    const scanActive = !!(scanStatus.running || scanStatus.embedding);
    list.innerHTML = '';
    _renderDirSuggestion(suggest, suggest_kind);
    if (!dirs.length && !removing.length) {
      list.innerHTML = '<span style="color:var(--text2);font-size:12px">No folders added yet.</span>';
      // Still try to refresh the FTP pool section in case a recent
      // share-remove cleared everything.
      loadFtpPools().catch(() => {});
      loadFreshness().catch(() => {});
      return;
    }
    dirs.forEach(d => renderDirRow(list, d, scanActive));
    renderRemovals(removing, { quiet: true });   // (after the folders)
    // Refresh the FTP Connection Pools section alongside the dir list
    // so the user always sees current effective caps + detected values
    // when they open Music folders.
    loadFtpPools().catch(() => {});
    // Same for the remote-freshness section — refreshes per-share
    // last_check / next_check times whenever Music folders opens.
    loadFreshness().catch(() => {});
  } catch {
    list.innerHTML = '<span style="color:#e55;font-size:12px">Failed to load.</span>';
  }
}

// In a container with nothing of one's own added yet, the server offers the
// folder the music is mounted at (GET /admin/dirs → ``suggest``: "/music"):
// one click adds it.  On a server the Windows installer manages
// (``suggest_kind`` "windows") the offer is the Windows user's Music folder.
function _renderDirSuggestion(suggest, kind) {
  const box = document.getElementById('admin-dir-suggest');
  if (!box) return;
  box.hidden = !suggest;
  if (!suggest) return;
  const span = box.querySelector('span');
  if (span && kind === 'windows' && !span.dataset.windows) {
    span.dataset.windows = '1';
    span.replaceChildren('Your Windows Music folder: ', document.createElement('code'));
  }
  box.querySelector('code').textContent = suggest;
  const btn = box.querySelector('button');
  btn.textContent = `Add ${suggest}`;
  btn.onclick = () => {
    document.getElementById('admin-add-path').value = suggest;
    _addLocalDir();
  };
}

// ── FTP Connection Pools section ──────────────────────────────────────
//
// Fetched via GET /api/admin/ftp-pool/status; renders one card per FTP
// share with scan + stream sliders, the detected server cap, and live
// pool state (in-use / idle / waiting).  Slider changes PUT to
// /api/admin/shares/{id}/ftp-pool; "Test now" runs the active probe;
// "Reset detected" clears the auto-learned cap.
//
// The section auto-hides when there are no FTP shares so non-FTP users
// don't see an empty card.

async function loadFtpPools() {
  const section = document.getElementById('admin-ftp-pool-section');
  const list    = document.getElementById('admin-ftp-pool-list');
  if (!section || !list) return;
  let data;
  try {
    const res = await api('/admin/ftp-pool/status');
    data = await res.json();
  } catch {
    // (a card with unsaved changes stays in view through a failed read)
    if (!_forms.dirtyKeys().some((k) => k.startsWith('ftp:'))) section.style.display = 'none';
    return;
  }
  // Backend now returns ``{servers: [...], detected_caps: {...}}`` —
  // one entry per host:port, not per share.  Older backends returned
  // ``{shares: [...]}`` keyed by share_id; if we ever get that shape
  // (e.g. transient roll-back) hide the section to avoid rendering
  // the wrong thing.
  const servers = (data && data.servers) || [];
  section.dataset.none = servers.length ? '' : '1';    // (read, none: a search landing says why it's hidden)
  if (!servers.length) {
    section.style.display = 'none';
    // (no FTP server left: its cards and their unsaved changes go too)
    for (const key of [..._forms.forms.keys()]) if (key.startsWith('ftp:')) _forms.unregister(key);
    list.replaceChildren();
    return;
  }
  section.style.display = '';
  _ensureAdminViz();
  // A card with unsaved slider changes stays as it is (_forms); the others
  // are drawn again from the server's numbers.
  const keep = new Map();
  for (const card of list.querySelectorAll('.admin-ftp-pool-card')) {
    const key = card.dataset.formKey;
    if (key && _forms.isDirty(key)) keep.set(key, card);
  }
  const shown = new Set();
  const cards = servers.map((srv) => {
    const key = `ftp:${srv.label}`;
    shown.add(key);
    return keep.get(key) || _renderFtpPoolCard(srv);
  });
  // A card with unsaved changes whose server is listed under another label
  // now (a share's host or port changed): its edit moves to the card of the
  // server its shares use now (settings_forms.js movedPoolLabel), as unsaved
  // changes over that server's numbers.
  const moved = [];
  const dirtyLabels = new Set([...keep.keys()].filter((k) => shown.has(k)).map((k) => k.slice(4)));
  for (const [key, card] of keep) {
    if (shown.has(key)) continue;
    let ids = [];
    try { ids = JSON.parse(card.dataset.shareIds || '[]'); } catch (_) { ids = []; }
    const to = movedPoolLabel(ids, servers, dirtyLabels);
    if (to === null) continue;
    dirtyLabels.add(to);
    moved.push([`ftp:${to}`, _forms.values(key)]);
  }
  for (const key of [..._forms.forms.keys()]) {
    if (key.startsWith('ftp:') && !shown.has(key)) _forms.unregister(key);
  }
  list.replaceChildren(...cards);
  for (const [key, vals] of moved) {
    _forms.setValues(key, vals);
    try { _forms.spec(key)?.afterRestore?.(); } catch (_) { /* the totals: drawn as they were */ }
  }
}


// ── Remote Freshness section ──────────────────────────────────────────
//
// Fetches per-share state from GET /admin/freshness/status, renders one
// row per share with "Last checked", "Next in", and a "Check now"
// button.  The user-visible cadence math is left to the backend
// (statistics.median over the change-history window) — the UI just
// surfaces what came back.

function _formatAgo(seconds) {
  if (seconds == null) return '—';
  if (seconds < 60) return `${Math.round(seconds)}s ago`;
  if (seconds < 3600) return `${Math.round(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)}h ago`;
  return `${Math.round(seconds / 86400)}d ago`;
}

function _formatIn(seconds) {
  if (seconds == null) return '—';
  if (seconds <= 0) return 'soon';
  if (seconds < 60) return `in ${Math.round(seconds)}s`;
  if (seconds < 3600) return `in ${Math.round(seconds / 60)}m`;
  if (seconds < 86400) return `in ${Math.round(seconds / 3600)}h`;
  return `in ${Math.round(seconds / 86400)}d`;
}

async function loadFreshness() {
  const section = document.getElementById('admin-freshness-section');
  const list    = document.getElementById('admin-freshness-list');
  if (!section || !list) return;
  let data;
  try {
    const res = await api('/admin/freshness/status');
    data = await res.json();
  } catch {
    section.style.display = 'none';
    return;
  }
  const shares = (data && data.shares) || [];
  section.dataset.none = shares.length ? '' : '1';     // (read, none: a search landing says why it's hidden)
  if (!shares.length) {
    section.style.display = 'none';
    return;
  }
  section.style.display = '';
  // Map alias from the ui-config so the user sees friendly names.
  const aliases = (window.__sbConfig && window.__sbConfig.folder_aliases) || {};
  list.innerHTML = '';
  shares.forEach(sh => {
    const row = document.createElement('div');
    row.className = 'admin-freshness-row';
    row.style.cssText = (
      'display:flex;align-items:center;gap:10px;padding:8px 10px;'
      + 'border-bottom:1px solid var(--border);font-size:13px;'
    );
    const alias = aliases[sh.scan_root] || sh.scan_root;
    const cadenceMin = Math.round((sh.cadence_seconds || 0) / 60);
    const armedDot = sh.armed
      ? '<span style="color:#5c5;font-size:10px" title="Auto-polling enabled">●</span>'
      : '<span style="color:#888;font-size:10px" title="Not armed">○</span>';
    const inflightTag = sh.inflight
      ? '<span style="color:#bb5;font-size:11px;margin-left:6px">⏳ checking…</span>'
      : '';
    row.innerHTML = (
      `<span style="flex:0 0 14px">${armedDot}</span>`
      + `<span style="flex:1 1 auto;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(sh.scan_root)}">${esc(alias)}${inflightTag}</span>`
      + `<span style="flex:0 0 auto;color:var(--text2);font-size:11px" title="Adaptive interval — narrows on busy shares, widens on stable ones">~${cadenceMin}m</span>`
      + `<span style="flex:0 0 auto;color:var(--text2);font-size:11px" title="${sh.last_check_ts ? new Date(sh.last_check_ts * 1000).toLocaleString() : 'never checked'}">${_formatAgo(sh.seconds_since_check)}</span>`
      + `<span style="flex:0 0 auto;color:var(--text2);font-size:11px" title="${sh.next_check_ts ? new Date(sh.next_check_ts * 1000).toLocaleString() : 'no next-check scheduled'}">${_formatIn(sh.seconds_until_next)}</span>`
      + `<button class="btn-secondary" style="flex:0 0 auto;padding:3px 8px;font-size:11px" data-scan-root="${esc(sh.scan_root)}">Check now</button>`
    );
    const btn = row.querySelector('button');
    btn.addEventListener('click', () => _checkFreshnessNow(sh.scan_root, btn));
    list.appendChild(row);
  });
}

// ── Length backfill line ──────────────────────────────────────────────
//
// GET /admin/length-backfill/status (core/partial_length.py get_status):
// one line in Music Folders while the one-time length correction of
// network-share MP3 / Ogg tracks runs, then its last result.  Re-polled every
// 3 s only while a run is going, Settings is open on Music folders and the
// page is visible; textContent only (share names come from the server).
let _lenbfPoll = null;
let _lenbfSeq = 0;
let _lenbfWasRunning = false;   // a failed poll mid-run tries again
const _LENBF_POLL_MS = 3000;

function _lenbfVisible() {
  return _isOpen && !document.hidden && _page === 'music-folders';
}

function _lenbfText(st) {
  const n = v => (v || 0).toLocaleString();
  if (st.running) {
    const cur = st.current || {};
    const where = st.label || st.root;
    if (!where) {
      return st.waiting_for_scan
        ? 'Correcting track lengths — waiting for the running scan to finish'
        : 'Correcting track lengths…';
    }
    let t = `Correcting track lengths on ${where}: ${n(cur.checked)} of ${n(cur.total)} checked`
      + ` · ${n(cur.fixed)} fixed`;
    if (cur.unreachable) t += ` · ${n(cur.unreachable)} unreachable`;
    if (st.waiting_for_scan) t += ' (paused while a scan runs)';
    return t;
  }
  const last = st.last;
  if (!last) return '';
  const where = last.label ? ` on ${last.label}` : (last.roots > 1 ? ` on ${last.roots} shares` : '');
  if (!last.checked && last.deferred_roots) {
    return `Track length check${where} waits until the share is connected`;
  }
  let t = `Track lengths checked${where}: ${n(last.checked)} checked · ${n(last.fixed)} fixed`;
  if (last.unreachable) t += ` · ${n(last.unreachable)} unreachable (tried again after the next scan)`;
  if (last.deferred_roots && last.roots > 1) {
    t += ` · ${n(last.deferred_roots)} share(s) still to check once connected or rescanned`;
  }
  return t;
}

async function loadLengthBackfill() {
  clearTimeout(_lenbfPoll);
  _lenbfPoll = null;
  const el = document.getElementById('admin-lenbf-status');
  if (!el || !_lenbfVisible()) return;
  const seq = ++_lenbfSeq;
  let st = null;
  try {
    const res = await api('/admin/length-backfill/status');
    if (res.ok) st = await res.json();
  } catch { /* retried below while a run was going */ }
  if (seq !== _lenbfSeq) return;             // a newer poll took over
  if (!st) {
    if (_lenbfWasRunning && _lenbfVisible()) {
      _lenbfPoll = setTimeout(loadLengthBackfill, _LENBF_POLL_MS * 2);
    }
    return;
  }
  _lenbfWasRunning = !!st.running;
  const text = _lenbfText(st);
  el.textContent = text;
  el.style.display = text ? '' : 'none';
  const warn = !st.running && st.last && (st.last.unreachable || st.last.deferred_roots);
  el.className = `admin-msg ${st.running ? 'info' : warn ? 'warn' : 'ok'}`;
  if (st.running && _lenbfVisible()) {
    _lenbfPoll = setTimeout(loadLengthBackfill, _LENBF_POLL_MS);
  }
}

document.addEventListener('visibilitychange', () => {
  if (!document.hidden) loadLengthBackfill().catch(() => {});
  else { clearTimeout(_lenbfPoll); _lenbfPoll = null; }
});

async function _checkFreshnessNow(scanRoot, btn) {
  const origText = btn.textContent;
  btn.disabled = true;
  btn.textContent = 'Checking…';
  try {
    const res = await api('/admin/freshness/check_now', {
      method: 'POST',
      body: JSON.stringify({ scan_root: scanRoot }),
    });
    const data = await res.json().catch(() => ({}));
    const plan = data.plan || {};
    const fresh = Number(plan.extract || 0);
    if (fresh > 0) {
      // The remote_new_tracks WS event from the backend will fire the
      // user-visible toast.  Just give immediate button feedback.
      btn.textContent = `+${fresh}`;
    } else {
      btn.textContent = 'No changes';
    }
  } catch (err) {
    btn.textContent = 'Failed';
    console.warn(`/admin/freshness/check_now(${scanRoot}) failed`, err);
  } finally {
    setTimeout(() => {
      btn.textContent = origText;
      btn.disabled = false;
      loadFreshness().catch(() => {});
    }, 2000);
  }
}

// Each card represents ONE physical pool (one host:port credential
// pair), listing every share that connects via it.  Save / Test now /
// Reset all operate against the host:port key so the canonical store
// stays in sync regardless of how many shares share the server.
function _renderFtpPoolCard(srv) {
  const card = document.createElement('div');
  card.className = 'admin-ftp-pool-card';
  card.dataset.label = srv.label;
  // (the shares it lists: where an unsaved edit goes when the label changes)
  card.dataset.shareIds = JSON.stringify((srv.shares || []).map((s) => s.share_id));

  const detected = srv.detected_cap;
  const isClamped = detected != null && srv.configured_total > srv.effective_max;
  const detectedTxt = detected == null
    ? 'Unknown (will auto-learn)'
    : `${detected}${isClamped ? ` — clamping to ${srv.effective_max}` : ''}`;

  const live = srv.live || {};
  const liveTxt = srv.live
    ? `live: in_use=${live.in_use} idle=${live.idle} waiting_stream=${live.waiting_stream} waiting_scan=${live.waiting_scan}`
    : 'live: pool not yet created (no traffic this session)';

  // Render the list of shares using this server so the user knows what
  // they're tuning.  Aliases (when set) take priority over the auto-
  // generated share_id — they're the human label the user picked.
  const sharesHtml = (srv.shares || [])
    .map(s => `<span class="pool-share-chip" title="${esc(s.share_id)}">${esc(s.alias || s.name)}</span>`)
    .join(' ');

  const idScan   = `pool-scan-${srv.label.replace(/[^a-z0-9]/gi, '_')}`;
  const idStream = `pool-stream-${srv.label.replace(/[^a-z0-9]/gi, '_')}`;

  card.innerHTML = `
    <div class="pool-head">
      <div>
        <span class="pool-name">${esc(srv.label)}</span>
      </div>
      <div class="pool-detected ${isClamped ? 'warn' : ''}">
        Server cap: <b>${esc(detectedTxt)}</b>
      </div>
    </div>
    <div class="pool-shares" style="margin: -4px 0 8px; font-size:12px; color:var(--text2)">
      Shares: ${sharesHtml || '<i>(none)</i>'}
    </div>
    <div class="pool-slider-row">
      <label for="${idScan}">Scan workers</label>
      <input id="${idScan}" class="pool-scan"
             type="range" min="1" max="16" value="${srv.scan_budget}">
      <span class="pool-val" data-for="scan">${srv.scan_budget}</span>
    </div>
    <div class="pool-slider-row">
      <label for="${idStream}">Stream workers</label>
      <input id="${idStream}" class="pool-stream"
             type="range" min="1" max="8" value="${srv.stream_budget}">
      <span class="pool-val" data-for="stream">${srv.stream_budget}</span>
    </div>
    <div class="pool-effective">
      Effective total: <b class="pool-total">${srv.effective_max}</b>
      <span class="pool-total-hint"></span>
    </div>
    <div class="pool-grow-row" style="margin:6px 0 8px;font-size:12px;color:var(--text2)">
      <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer">
        <input type="checkbox" class="pool-auto-grow" ${srv.auto_grow ? 'checked' : ''}>
        Auto-grow scan workers up to server cap
      </label>
      <div style="margin-left:22px;font-size:11px">
        Background probe tries +1 worker every 60 s while saturated; stops at the server cap.
        Saved scan slider creeps up so the gain survives restart.
      </div>
    </div>
    <div class="pool-actions">
      <button class="btn-pool-save">Save</button>
      <button class="btn-pool-probe btn-secondary"
              title="Open connections one-by-one until the server rejects, to detect the limit">Test now</button>
      <button class="btn-pool-reset btn-secondary"
              title="Forget the auto-learned cap and use your configured total directly">Reset detected</button>
    </div>
    <div class="pool-live">${esc(liveTxt)}</div>
  `;

  const scanInput   = card.querySelector('.pool-scan');
  const streamInput = card.querySelector('.pool-stream');
  const totalEl     = card.querySelector('.pool-total');
  const hintEl      = card.querySelector('.pool-total-hint');

  const updateTotals = () => {
    const sc = parseInt(scanInput.value, 10);
    const st = parseInt(streamInput.value, 10);
    card.querySelector('[data-for="scan"]').textContent   = sc;
    card.querySelector('[data-for="stream"]').textContent = st;
    const sum = sc + st;
    let effective = sum;
    let hint = '';
    if (detected != null && sum > detected - 1) {
      effective = Math.max(1, detected - 1);
      hint = ` (clamped to detected − 1 = ${effective})`;
    }
    totalEl.textContent = effective;
    hintEl.textContent  = hint;
  };
  scanInput.addEventListener('input', updateTotals);
  streamInput.addEventListener('input', updateTotals);

  // Save → PUT /admin/ftp-pool with {host, port, scan, stream}.
  // The new canonical endpoint stores under conf.ftp_pools[host:port].
  // The card is a form with unsaved changes of its own (_forms, key ftp:<label>).
  const formKey = `ftp:${srv.label}`;
  card.dataset.formKey = formKey;
  const saveBtn = card.querySelector('.btn-pool-save');
  const savePool = async () => {
    const btn = saveBtn;
    btn.disabled = true;
    try {
      const sc = parseInt(scanInput.value, 10);
      const st = parseInt(streamInput.value, 10);
      const ag = !!card.querySelector('.pool-auto-grow')?.checked;
      const res = await api('/admin/ftp-pool', {
        method: 'PUT',
        body: JSON.stringify({
          host: srv.host, port: srv.port,
          scan: sc, stream: st,
          auto_grow: ag,
        }),
      });
      if (res.ok) {
        showMsg('admin-ftp-pool-msg',
                `Saved: ${srv.label} scan=${sc}, stream=${st} (live pool resized).`, 'ok');
        _forms.markClean(formKey);     // (saved: drawn again from the server below)
        loadFtpPools();
        return true;
      }
      const d = await res.json().catch(() => ({}));
      showMsg('admin-ftp-pool-msg', d.detail || 'Save failed.', 'err');
      return false;
    } catch {
      showMsg('admin-ftp-pool-msg', 'Network error.', 'err');
      return false;
    } finally {
      btn.disabled = false;
    }
  };
  _forms.register(formKey, {
    label: `FTP pool ${srv.label}`, tab: 'tab-music-folders',
    fields: () => [scanInput, streamInput, card.querySelector('.pool-auto-grow')].filter(Boolean),
    save: savePool,
    barAfter: () => card.querySelector('.pool-actions'),
    afterRestore: () => updateTotals(),
  });
  saveBtn.addEventListener('click', () => _saveForm(formKey));

  // Probe / Reset still accept either share_id OR (host, port).  We
  // pass host+port since the card no longer has a single share_id.
  card.querySelector('.btn-pool-probe').addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    btn.textContent = 'Probing…';
    try {
      // probe-cap accepts host+port directly now; the backend resolves a
      // matching configured FTP share on this endpoint to borrow creds.
      const res = await api('/admin/ftp-pool/probe-cap', {
        method: 'POST',
        body: JSON.stringify({ host: srv.host, port: srv.port }),
      });
      const d = await res.json();
      if (res.ok) {
        const msg = d.detected != null
          ? `${srv.label}: detected server cap = ${d.detected}.`
          : `${srv.label}: probe completed without hitting a limit.`;
        showMsg('admin-ftp-pool-msg', msg, 'ok');
        loadFtpPools();
      } else {
        showMsg('admin-ftp-pool-msg', d.detail || 'Probe failed.', 'err');
      }
    } catch {
      showMsg('admin-ftp-pool-msg', 'Network error.', 'err');
    } finally {
      btn.disabled = false;
      btn.textContent = 'Test now';
    }
  });

  card.querySelector('.btn-pool-reset').addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      const res = await api('/admin/ftp-pool/reset-cap', {
        method: 'POST',
        body: JSON.stringify({ host: srv.host, port: srv.port }),
      });
      if (res.ok) {
        showMsg('admin-ftp-pool-msg', `${srv.label}: forgot detected cap.`, 'ok');
        loadFtpPools();
      } else {
        const d = await res.json().catch(() => ({}));
        showMsg('admin-ftp-pool-msg', d.detail || 'Reset failed.', 'err');
      }
    } catch {
      showMsg('admin-ftp-pool-msg', 'Network error.', 'err');
    } finally {
      btn.disabled = false;
    }
  });

  return card;
}

function renderDirRow(list, d, scanActive = false) {
  if (d.catalogue) {
    // A catalogue root (Modland, an online collection): listed from its index,
    // never scanned — switched on / off in the Online collections tab.
    const row = document.createElement('div');
    const off = d.status === 'unavailable';
    row.className = 'admin-dir-row admin-dir-catalogue' + (off ? ' dir-unavailable' : '');
    row.dataset.path = d.path;
    row.innerHTML = `
      <span class="dir-status-dot ${off ? 'dot-red' : 'dot-green'}" title="${off ? 'Unreachable — only tunes played before can play' : 'Available'}"></span>
      <span class="admin-dir-path" title="${esc(d.path)}">${esc(d.label || 'Catalogue')} catalogue</span>
      <span class="admin-dir-note">Managed under Collections</span>
      <span class="admin-dir-count">${(d.track_count ?? 0).toLocaleString()} tunes</span>`;
    list.appendChild(row);
    return;
  }
  const alreadyIndexed = (d.track_count ?? 0) > 0;
  const isNetwork = !!d.network_share_id;
  // Unavailable = an offline share OR a local drive that is not mounted.  Either
  // way the row is marked, not hidden, and its library data is kept.
  const isUnavailable = d.status === 'unavailable';
  const row = document.createElement('div');
  row.className = 'admin-dir-row' + (isUnavailable ? ' dir-unavailable' : '');
  row.dataset.path = d.path;

  const btnLabel = alreadyIndexed ? 'Re-Index' : 'Index';
  const btnClass = alreadyIndexed ? 'btn-reindex-small' : 'btn-index-small';

  const aliases = (window.__sbConfig && window.__sbConfig.folder_aliases) || {};
  const alias = aliases[d.path] || '';
  const aliasStr = alias ? ` [${alias}]` : '';

  const statusDot = (isNetwork || isUnavailable)
    ? `<span class="dir-status-dot ${isUnavailable ? 'dot-red' : 'dot-green'}" title="${isUnavailable ? (isNetwork ? 'Unavailable' : 'Drive not connected') : 'Connected'}"></span>`
    : '';
  // Why a folder isn't (fully) watched, as a line of its own under the row — a
  // tooltip alone can't be read on a touch screen or from the keyboard.
  let whyLine = '';
  // Reconnect needs a network share; a local drive just has to be plugged in.
  const localNote = (isUnavailable && !isNetwork)
    ? '<span class="admin-dir-note" title="Drive not connected \u2014 library data kept">Drive not connected \u2014 library data kept</span>'
    : (isNetwork && d.auth_refused)
      ? (() => {
          const mins = Math.max(1, Math.round((d.auth_retry_in_s || 0) / 60));
          const txt = `Sign-in refused \u2014 next try in ${mins} min (Reconnect tries now)`;
          return `<span class="admin-dir-note" title="${esc(txt)}">${esc(txt)}</span>`;
        })()
      : (!isNetwork && d.watch && (d.watch.state === 'retrying' || d.watch.state === 'partial'))
        ? (() => {
            // The folder watcher can't watch this folder (or all of it): say
            // why and how it is kept up to date meanwhile.
            const every = Math.max(1, Math.round((d.watch.poll_interval_s || 0) / 60));
            const head = d.watch.state === 'partial' ? 'Partly watched' : 'Not watched';
            const txt = `${head} — rescanned every ${every} min`;
            const why = d.watch.reason ? `: ${d.watch.reason}` : '';
            const tip = `${head} for changes${why}. Rescanned every ${every} min; watching is retried automatically.`;
            whyLine = `<span class="admin-dir-why">${esc(d.watch.reason
              ? `${String(d.watch.reason).replace(/[.\s]+$/, '')}. Watching is retried automatically.`
              : 'Watching is retried automatically.')}</span>`;
            return `<span class="admin-dir-note" title="${esc(tip)}">${esc(txt)}</span>`;
          })()
        : (!isNetwork && d.watch && d.watch.state === 'polled')
          ? (() => {
              // WSL: a folder on a Windows drive is checked on a timer (Windows
              // reports no changes to it), never watched — nothing is retried.
              const every = Math.max(1, Math.round((d.watch.poll_interval_s || 0) / 60));
              const txt = `Windows drive \u2014 checked every ${every} min`;
              const tip = `On a Windows drive: changes are found by a check every ${every} min.`;
              return `<span class="admin-dir-note" title="${esc(tip)}">${esc(txt)}</span>`;
            })()
          : '';

  row.innerHTML = `
    ${statusDot}
    <span class="admin-dir-path" title="${esc(d.path)}">${esc(d.path)}${esc(aliasStr)}</span>
    ${localNote}
    <span class="admin-dir-count">${d.track_count ?? 0} tracks</span>
    <button class="btn-alias-edit" data-path="${esc(d.path)}">Alias</button>
    ${(isUnavailable && isNetwork) ? `<button class="btn-reconnect" data-share="${esc(d.network_share_id)}">Reconnect</button>` : ''}
    <button class="btn-index ${btnClass}"
            data-path="${esc(d.path)}"${isUnavailable ? ` disabled title="${isNetwork ? 'Reconnect the share to re-index' : 'Connect the drive to re-index'}"` : ''}>
      ${btnLabel}
    </button>
    <button class="btn-danger" data-path="${esc(d.path)}">${isNetwork ? 'Disconnect' : 'Remove'}</button>
    ${whyLine}`;
  if (whyLine) row.classList.add('has-why');

  row.querySelector('.btn-alias-edit').addEventListener('click', (e) => {
    e.stopPropagation();
    const current = aliases[d.path] || '';
    openAliasDialog(d.path, current);
  });
  const reconnectBtn = row.querySelector('.btn-reconnect');
  if (reconnectBtn) {
    reconnectBtn.addEventListener('click', () => reconnectShare(d.network_share_id, reconnectBtn));
  }
  row.querySelector('.btn-index').addEventListener('click', () => scanDir(d.path, row));
  const dangerBtn = row.querySelector('.btn-danger');
  dangerBtn.addEventListener('click', async (ev) => {
    // (read before disabling it: a disabled button loses the focus in Chromium)
    const byKey = ev.detail === 0 || document.activeElement === dangerBtn;
    dangerBtn.disabled = true;
    try {
      if (isNetwork) await removeShare(d.network_share_id, d.path, row, byKey);
      else await removeDir(d.path, row, byKey);
    } finally {
      dangerBtn.disabled = false;
    }
  });
  list.appendChild(row);
}

async function scanDir(path, row) {
  const btn = row.querySelector('.btn-index');
  btn.textContent = 'Scanning\u2026';
  btn.disabled = true;
  showMsg('admin-dir-msg', `Scanning ${path}\u2026`, 'info');

  try {
    const res = await api('/admin/scan', {
      method: 'POST',
      body: JSON.stringify({ dirs: [path] }),
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      showMsg('admin-dir-msg', data.detail || 'Scan failed.', 'err');
      btn.textContent = 'Re-Index';
      btn.disabled = false;
      return;
    }
    // Surface skipped shares — without this the user thinks the
    // re-index "jumped to Done" because no scan task actually started
    // (e.g. the remote share's source isn't registered and reconnect
    // failed).  The backend now returns ``{started, scanned, skipped}``;
    // a fully-skipped request means nothing's happening, so abort the
    // poll and let the user know why.
    const data = await res.json().catch(() => ({}));
    if (data && data.skipped && data.skipped.length && (!data.scanned || !data.scanned.length)) {
      const reasons = data.skipped.map(s => `${s.path} — ${s.reason}`).join('; ');
      showMsg('admin-dir-msg',
        `Couldn't scan: ${reasons}.  Try reconnecting the share first.`, 'err');
      btn.textContent = 'Re-Index';
      btn.disabled = false;
      return;
    }
    // Poll in the background — don't block the UI
    pollScanDone((finalStatus) => {
      btn.textContent = 'Re-Index';
      btn.disabled = false;
      btn.classList.remove('btn-index-small');
      btn.classList.add('btn-reindex-small');
      document.dispatchEvent(new CustomEvent('soniqboom:dirs-changed'));
      loadDirs();
      loadStats();
      showMsg('admin-dir-msg',
              _formatScanCompleteMsg(path, finalStatus), 'ok');
    });
  } catch {
    showMsg('admin-dir-msg', 'Network error.', 'err');
    btn.textContent = 'Re-Index';
    btn.disabled = false;
  }
}

/**
 * Build a "Scan complete" toast message that reflects what the scan
 * actually did.  Without ``last_plan`` we'd show bare "Scan complete"
 * even when the optimisation skipped every file — making a working
 * re-index look like a no-op (which is exactly what confused the user
 * who clicked Re-Index 3-4 times because nothing seemed to happen).
 *
 * Format examples:
 *   "Scan complete: 16027 unchanged, 1928 cleaned up"
 *   "Scan complete: 12 added, 14 unchanged"
 *   "Scan complete for ftp://…" (no plan available)
 */
function _formatScanCompleteMsg(path, status) {
  if (status && status.stopped) return `Scan of ${path} stopped \u2014 what was read so far is kept.`;
  const plan = (status && status.last_plan) || {};
  // Only include the plan summary when it actually pertains to THIS
  // path — backend overwrites last_plan per scan, so for a
  // single-share Re-Index this is reliable.  For multi-share
  // operations the last finishing scan wins.
  const parts = [];
  if (plan.extract)       parts.push(`${plan.extract} extracted`);
  if (plan.mtime_refresh) parts.push(`${plan.mtime_refresh} refreshed`);
  if (plan.skip)          parts.push(`${plan.skip} unchanged`);
  if (plan.ghosts)        parts.push(`${plan.ghosts} cleaned up`);
  if (parts.length === 0) return `Scan complete for ${path}.`;
  return `Scan complete: ${parts.join(', ')}.`;
}

// ── Scan Progress Poller ──────────────────────────────────────────────────────

let _pollTimer = null;
const _scanDoneCallbacks = [];
// The scan's rate and time left (scan_eta.js), fed by this poll.
const _scanRate = createScanRate();
let _scanStopAsked = false;        // this page pressed Stop (its end says so)

function pollScanDone(onDone) {
  if (onDone) _scanDoneCallbacks.push(onDone);
  startScanPoller();
}

function startScanPoller() {
  if (_pollTimer) return; // already polling
  _pollTimer = setInterval(pollScanStatus, 2500);
  pollScanStatus(); // immediate first check
}

function stopScanPoller() {
  if (_pollTimer) { clearInterval(_pollTimer); _pollTimer = null; }
}

async function pollScanStatus() {
  const section = document.getElementById('admin-scan-section');
  try {
    const res = await api('/admin/scan/status');
    const s = await res.json();

    const hasQueue = (s.current_dirs || []).length > 0 || (s.queue_depth || 0) > 0;
    const active = s.running || s.embedding || hasQueue;
    _setRailBadge('music-folders', 'scan', active ? 'scan running' : null);
    const now = Date.now();
    feedScan(_scanRate, active ? s : null, now);

    if (active) {
      // Show progress section
      if (section) section.style.display = '';

      // Drive the scan-flow viz from the live progress numbers.
      _ensureAdminViz();
      if (_vizScan) _vizScan.onProgress(s);

      // While a Rebuild Index is in progress, also push live numbers
      // into the Index section's status line so the user gets feedback
      // even if the Scan Progress section is scrolled out of view.
      // Without this, "Schema rebuilt. Scanning N folder(s)…" stays
      // static for the entire scan and looks frozen.
      if (_reindexActive && s.running) {
        const pct = s.pct || 0;
        const dirs = (s.current_dirs || []).length;
        showMsg('admin-index-msg',
                scanLine(s, _scanRate, now)
                + (dirs > 1 ? ` (${dirs} shares in parallel)` : ''),
                'ok');
        // Reflect progress on the button label too — at a glance the
        // user sees "Rebuilding 23%" instead of static "Rebuilding...".
        const btn = document.getElementById('btn-admin-reindex');
        if (btn && btn.disabled) {
          btn.textContent = `Rebuilding ${pct}%…`;
        }
      }

      // Update the Pause/Resume button label + visibility to match
      // the current paused state.  Hidden when no scan is running so
      // the button doesn't linger on a stale section.
      const pauseBtn = document.getElementById('btn-scan-pause');
      if (pauseBtn) {
        // (hidden while focused: focus goes to the rail, not <body>)
        if (!s.running && document.activeElement === pauseBtn) {
          document.querySelector('#settings-rail .admin-tab[aria-current="page"]')?.focus({ preventScroll: true });
        }
        pauseBtn.style.display = s.running ? '' : 'none';
        pauseBtn.textContent = s.paused ? 'Resume' : 'Pause';
        pauseBtn.classList.toggle('is-paused', !!s.paused);
        pauseBtn.dataset.paused = s.paused ? '1' : '0';
      }
      // Stop: while anything scans or waits in the queue (also while files
      // are still being listed); "Stopping…" until the scans have ended.
      const stopBtn = document.getElementById('btn-scan-stop');
      if (stopBtn) {
        stopBtn.style.display = '';
        _softDisable(stopBtn, !!s.stopping);
        stopBtn.textContent = s.stopping ? 'Stopping\u2026' : 'Stop';
      }

      // Progress bar
      const fill = document.getElementById('scan-progress-fill');
      if (fill) fill.style.width = (s.running ? s.pct : 0) + '%';

      // Text \u2014 when paused, swap the prefix so the user sees
      // "Paused at N% (M/Total)" rather than "Scanning\u2026".
      // "Scanning 42% — 113,400 / 270,000 · 38 files/s · about 1 h 10 min
      // left" (rate + time left once stable — scan_eta.js); "Paused at …",
      // "Stopping… …".
      const txt = document.getElementById('scan-progress-text');
      if (s.running) {
        txt.textContent = scanLine(s, _scanRate, now);
      } else {
        txt.textContent = s.stopping ? 'Stopping\u2026' : 'Discovering files\u2026';
      }

      // Current file
      const fileEl = document.getElementById('scan-progress-file');
      if (fileEl) fileEl.textContent = s.current_file || '';

      // Post-extract phase detection: when the backend sets
      // current_file to one of these phase markers, extract is
      // already done and the per-share queue list is stale (the
      // scan loop completed for each root but `_scan_count` won't
      // decrement until duplicate detection + aggregation refresh
      // finish, which can take minutes on a 270K-track library).
      // Hide the queue list during these phases so the user doesn't
      // see scan paths that aren't actually being scanned anymore.
      const phaseLabel = s.current_file || '';
      const inPostExtract = phaseLabel.startsWith('Detecting duplicates')
                         || phaseLabel.startsWith('Refreshing aggregations');

      // Queue list
      const qList = document.getElementById('scan-queue-list');
      if (qList) {
        let html = '';
        if (!inPostExtract) {
          // Currently scanning dirs
          (s.current_dirs || []).forEach(d => {
            html += `<div class="scan-queue-item"><span class="sq-icon active">\u25B6</span><span class="sq-path">${esc(d)}</span></div>`;
          });
          // Queued dirs
          (s.queued || []).forEach(dirs => {
            dirs.forEach(d => {
              html += `<div class="scan-queue-item"><span class="sq-icon queued">\u23F3</span><span class="sq-path">${esc(d)}</span></div>`;
            });
          });
        }
        qList.innerHTML = html;
      }
    } else {
      // Scan finished
      if (section) {
        // Focus inside it (Stop, Pause) would drop to <body> as it hides:
        // hand it to the selected rail entry first.
        if (section.contains(document.activeElement) && section.style.display !== 'none') {
          document.querySelector('#settings-rail .admin-tab[aria-current="page"]')?.focus({ preventScroll: true });
        }
        section.style.display = 'none';
      }
      stopScanPoller();
      if (_scanStopAsked) {
        _scanStopAsked = false;
        if (s.stopped) showMsg('admin-dir-msg', 'Scan stopped \u2014 what was read so far is kept.', 'ok');
      }
      // A finished share scan may have started the length backfill.
      setTimeout(() => loadLengthBackfill().catch(() => {}), 1500);
      // Fire all done callbacks.  Pass the final status object
      // (including ``last_plan``) so callbacks can show a meaningful
      // toast like "Skipped 16027, deleted 1928 ghosts" instead of
      // bare "Scan complete".
      while (_scanDoneCallbacks.length) {
        const cb = _scanDoneCallbacks.shift();
        try { cb(s); } catch { /* ignore */ }
      }
    }
  } catch { /* ignore network errors during polling */ }
}

// ── Removing a folder / share ────────────────────────────────────────────────
// Gone for every listener the moment it is removed (core/removals): its row
// turns into a "removing" row at once — Undo while the server still waits
// (``undo_s``), then how many of its tracks are left — and goes when the purge
// is done.  Rows come from GET /api/admin/dirs ``removing``, followed every
// 1.5 s while there are any.
let _rmPoll = null;

function _rmLabel(r) {
  return r.alias ? `${r.path} [${r.alias}]` : r.path;
}

function _rmRowHtml(r) {
  const waiting = r.state === 'waiting';
  const total = r.total || 0;
  const done = Math.max(0, total - (r.left || 0));
  const what = r.share ? 'Disconnected' : 'Removed';
  const note = r.state === 'failed'
    ? `Removal stopped (${r.error || 'error'}) — tried again when SoniqBoom restarts`
    : waiting
      ? `${what} — its tracks are no longer listed`
      : `Removing — ${(r.left || 0).toLocaleString()} of ${total.toLocaleString()} tracks left`;
  return `
    <span class="admin-dir-path" title="${esc(r.path)}">${esc(_rmLabel(r))}</span>
    <span class="admin-dir-note">${esc(note)}</span>
    ${waiting && r.undo_s > 0 ? '<button class="btn-secondary btn-rm-undo">Undo</button>' : ''}
    <progress class="ext-progress" max="${Math.max(1, total)}" value="${waiting ? 0 : done}"
              aria-label="${esc(`Removing ${_rmLabel(r)}`)}"></progress>`;
}

function _rmRow(path) {
  return [...document.querySelectorAll('#admin-dir-list .admin-dir-removing')]
    .find(el => el.dataset.path === path) || null;
}

function renderRemovals(rows, { quiet = false } = {}) {
  const list = document.getElementById('admin-dir-list');
  if (!list) return;
  const now = new Set(rows.map(r => r.path));
  for (const el of list.querySelectorAll('.admin-dir-removing')) {
    if (now.has(el.dataset.path) || el.dataset.pending) continue;
    const name = el.dataset.label || el.dataset.path;
    el.remove();                                  // finished (or undone elsewhere)
    if (!quiet) {
      showMsg('admin-dir-msg', `${el.dataset.share ? 'Disconnected' : 'Removed'}: ${name}.`, 'ok');
      document.dispatchEvent(new CustomEvent('soniqboom:dirs-changed'));
      loadStats().catch(() => {});
    }
  }
  for (const r of rows) {
    let el = _rmRow(r.path);
    if (!el) {
      el = document.createElement('div');
      el.className = 'admin-dir-row admin-dir-removing';
      el.dataset.path = r.path;
      list.appendChild(el);
    }
    delete el.dataset.pending;
    el.dataset.label = _rmLabel(r);
    if (r.share) el.dataset.share = '1';
    // Built once per state; a poll only updates the text and the bar, so a
    // press on Undo is never lost to a redraw under the pointer.
    const key = `${r.state}|${r.undo_s > 0}|${r.total}`;
    if (el.dataset.key !== key) {
      const hadFocus = el.contains(document.activeElement) || !!el.dataset.focus;
      delete el.dataset.focus;
      el.dataset.key = key;
      el.innerHTML = _rmRowHtml(r);
      const undo = el.querySelector('.btn-rm-undo');
      if (undo) {
        undo.addEventListener('click', () => undoRemoval(r.path, undo));
        if (hadFocus) undo.focus();               // (the Remove key was used: Undo is next)
      }
    } else {
      const fresh = document.createElement('div');
      fresh.innerHTML = _rmRowHtml(r);
      el.querySelector('.admin-dir-note').textContent =
        fresh.querySelector('.admin-dir-note').textContent;
      el.querySelector('progress').value = fresh.querySelector('progress').value;
    }
  }
  clearTimeout(_rmPoll);
  _rmPoll = rows.some(r => r.state !== 'failed') ? setTimeout(pollRemovals, 1500) : null;
}

async function pollRemovals() {
  _rmPoll = null;
  const list = document.getElementById('admin-dir-list');
  if (!list || !list.isConnected || !list.querySelector('.admin-dir-removing')) return;
  try {
    const res = await api('/admin/dirs');
    renderRemovals((await res.json()).removing || []);
    return;
  } catch { /* the next round tries again */ }
  clearTimeout(_rmPoll);
  _rmPoll = setTimeout(pollRemovals, 1500);
}

async function undoRemoval(path, btn) {
  btn.disabled = true;
  try {
    await api('/admin/dirs/undo', { method: 'POST', body: JSON.stringify({ path }) });
  } catch (e) {
    // The server's reason ("Too late to undo: it is being removed."), or
    // "Network error." when it wasn't reached.
    showMsg('admin-dir-msg', _apiErrText(e), 'err');
    btn.disabled = false;
    if (e && e.status) pollRemovals();            // (the row follows the server)
    return;
  }
  showMsg('admin-dir-msg', `Restored: ${path}.`, 'ok');
  document.dispatchEvent(new CustomEvent('soniqboom:dirs-changed'));
  await loadDirs();
  await loadStats();
}

/** Turn ``row`` into a removing row at once; the request runs behind it.  On
 *  failure the row comes back with the error. */
async function _removeNow(row, path, share, request, byKey = false) {
  const parent = row.parentNode;
  const next = row.nextSibling;
  const stand = document.createElement('div');
  stand.className = 'admin-dir-row admin-dir-removing';
  stand.dataset.path = path;
  stand.dataset.pending = '1';                    // (not dropped by a poll meanwhile)
  if (byKey || row.contains(document.activeElement)) stand.dataset.focus = '1';
  showMsg('admin-dir-msg', `${share ? 'Disconnecting' : 'Removing'} ${path} — Undo is available for a few seconds.`, 'ok');
  stand.innerHTML = _rmRowHtml({ path, share, state: 'waiting', undo_s: 0, total: 0, left: 0 });
  row.replaceWith(stand);
  try {
    const res = await request();
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || 'Error');
    if (Array.isArray(data.removing)) {
      // (a share's server-side key may be spelled differently: the server's rows win)
      if (!data.removing.some(r => r.path === path)) stand.remove();
      renderRemovals(data.removing, { quiet: true });
    } else { stand.remove(); await loadDirs(); }   // (an orphan cleanup: nothing to follow)
    document.dispatchEvent(new CustomEvent('soniqboom:dirs-changed'));
    await loadStats();
  } catch (e) {
    if (stand.isConnected) {
      if (next && next.parentNode === parent) parent.insertBefore(row, next);
      else parent.appendChild(row);
      stand.remove();
    }
    showMsg('admin-dir-msg', e && e.message && e.message !== 'Failed to fetch' ? e.message : 'Network error.', 'err');
  }
}

async function removeDir(path, row, byKey = false) {
  await _removeNow(row, path, false, () => api('/admin/dirs', {
    method: 'DELETE',
    body: JSON.stringify({ path, purge_tracks: true }),
  }), byKey);
}


// ── External sources: the Modland catalogue ──────────────────────────────────
// One switch per public archive listed in the library from its index (backend:
// core/modland_catalog.py, /api/admin/catalog/modland).  A build / removal runs
// in the background; the status line follows it every 1.5 s.
let _mlPoll = null;
let _mlWasBusy = false;
let _mlLastBusy = false;
let _mlFailedPolls = 0;
let _mlSaving = false;
let _mlBound = false;

const _mlBusy = s => !!s && (s.state === 'building' || s.state === 'removing');

function _mlAgo(ts) {
  if (!ts) return '';
  const s = Math.max(0, Date.now() / 1000 - Number(ts));
  if (s < 90) return 'just now';
  if (s < 5400) return `${Math.round(s / 60)} min ago`;
  if (s < 48 * 3600) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} days ago`;
}

function _mlIn(ts) {
  const s = Number(ts) - Date.now() / 1000;
  if (!(s > 0)) return 'soon';
  if (s < 5400) return `in ${Math.max(1, Math.round(s / 60))} min`;
  if (s < 48 * 3600) return `in ${Math.round(s / 3600)} h`;
  return `in ${Math.round(s / 86400)} days`;
}

function _renderModlandStatus(s) {
  const tog = document.getElementById('setting-modland-catalog');
  const scopeSel = document.getElementById('setting-modland-scope');
  const sub = document.getElementById('setting-modland-subsonic');
  const refresh = document.getElementById('btn-modland-refresh');
  const line = document.getElementById('modland-status');
  const bar = document.getElementById('modland-progress');
  const opts = document.getElementById('modland-options');
  if (!line || !tog || !s || typeof s !== 'object') return;
  const busy = _mlBusy(s);
  if (!_mlSaving) tog.checked = !!s.enabled;
  tog.disabled = _mlSaving;
  if (scopeSel) {
    const counts = s.scope_counts || {};
    for (const o of scopeSel.options) {
      if (!o.dataset.label) o.dataset.label = o.textContent;
      const n = Number(counts[o.value] || 0);
      o.textContent = n ? `${o.dataset.label} (${_fmtCount(n)})` : o.dataset.label;
    }
    if (document.activeElement !== scopeSel) scopeSel.value = s.scope || 'standard';
    scopeSel.dataset.saved = s.scope || 'standard';
    scopeSel.disabled = busy || _mlSaving;
  }
  if (sub) { sub.checked = !!s.subsonic; sub.disabled = _mlSaving; }
  if (refresh) refresh.disabled = busy || !s.enabled || _mlSaving;
  const tdSel = document.getElementById('setting-modland-tune-details');
  if (tdSel) {
    if (document.activeElement !== tdSel) tdSel.value = s.tune_details || 'intent';
    tdSel.dataset.saved = s.tune_details || 'intent';
    tdSel.disabled = false;
  }
  const ivSel = document.getElementById('setting-modland-interval');
  if (ivSel) {
    if (document.activeElement !== ivSel) ivSel.value = s.interval || 'daily';
    ivSel.dataset.saved = s.interval || 'daily';
    // Never disabled while a change saves: that would throw keyboard focus out
    // of the menu mid-choice (each choice is simply sent; the last one wins).
    ivSel.disabled = false;
  }
  if (opts) opts.classList.toggle('ext-off', !s.enabled);
  const about = document.getElementById('modland-about-count');
  const scopeN = Number((s.scope_counts || {})[s.scope || 'standard'] || 0);
  if (about && scopeN) about.textContent = `about ${_fmtCount(Math.round(scopeN / 10000) * 10000)}`;

  const parts = [];
  if (busy) {
    const what = s.state === 'removing' ? 'Removing the catalogue' : 'Building the catalogue';
    const phase = s.phase ? ` — ${s.phase}` : '';
    const prog = Number(s.total) > 0 ? ` ${_fmtCount(s.done)} of ${_fmtCount(s.total)}` : '';
    parts.push(`${what}${phase}${prog}…`);
  } else if (!s.enabled) {
    parts.push('Off.');
  } else if (s.state === 'error' && !Number(s.tunes)) {
    const err = s.error || 'unknown error';
    parts.push(/Refresh now/.test(err) ? `Not available: ${err}.`
                                       : `Not available: ${err} — press Refresh now to try again.`);
  } else {
    let t = `${_fmtCount(s.tunes)} tunes in the Modland folder`;
    if (s.index_date) t += ` · index of ${s.index_date}`;
    // (Up to which day the changelogs brought it — the index's own date is the
    // last full download's.)
    if (s.changes_to && String(s.changes_to) > String(s.index_date || '').slice(0, 10)) {
      t += ` with Modland’s changes to ${s.changes_to}`;
    }
    if (s.last_refresh) t += ` · refreshed ${_mlAgo(s.last_refresh)}`;
    // What the last update downloaded: only the changes (changelogs), or the
    // full index.
    const lu = s.last_update || {};
    if (lu.kind === 'delta') {
      t += Number(lu.changelogs) > 0
        ? ` — updated from ${_fmtCount(lu.changelogs)} changelog${Number(lu.changelogs) === 1 ? '' : 's'} (${_fmtBytes(Number(lu.bytes || 0))})`
        : ' — no new changes';
    } else if (lu.kind === 'full' && Number(lu.bytes) > 0) {
      t += ` — full index (${_fmtBytes(Number(lu.bytes))}${lu.reason ? `: ${lu.reason}` : ''})`;
    }
    if (s.next_refresh) t += ` · next refresh ${_mlIn(s.next_refresh)}`;
    if (Number(s.index_bytes) > 0) t += ` · ${_fmtBytes(Number(s.index_bytes))} downloaded for index updates in all`;
    parts.push(t);
    if (s.error) parts.push(`the last refresh failed (${s.error}) — the catalogue is kept`);
  }
  if (s.enabled && s.offline) parts.push('Modland is unreachable right now: only tunes played before can play');
  const f = s.fetches || {};
  if (s.enabled && Number(f.reads) > 0) {
    parts.push(`${_fmtCount(f.reads)} file${Number(f.reads) === 1 ? '' : 's'} fetched from Modland since the server started (${_fmtBytes(Number(f.bytes || 0))})`);
  }
  line.textContent = parts.join(' · ');
  line.setAttribute('aria-busy', busy ? 'true' : 'false');
  if (bar) {
    const showBar = busy && Number(s.total) > 0;
    bar.hidden = !showBar;
    if (showBar) { bar.max = Number(s.total); bar.value = Number(s.done || 0); }
  }
  // A job that just ended: say how it went, and let the open views refresh.
  if (_mlWasBusy && !busy) {
    if (s.error) {
      showMsg('modland-msg', `Modland catalogue: ${s.error}`, 'err');
    } else if (s.enabled) {
      showMsg('modland-msg', `The Modland catalogue is ready — ${_fmtCount(s.tunes)} tunes in the "Modland" folder.`, 'ok');
    } else {
      showMsg('modland-msg', 'The Modland catalogue was removed. Ratings, play counts and playlist entries of its tunes are kept for when you switch it on again.', 'ok');
    }
    document.dispatchEvent(new CustomEvent('soniqboom:dirs-changed'));
    document.dispatchEvent(new CustomEvent('soniqboom:library-changed'));
    loadDirs();
  }
  _mlWasBusy = busy;
  _mlLastBusy = busy;
  _mlFailedPolls = 0;
  clearTimeout(_mlPoll);
  if (busy) _mlPoll = setTimeout(loadModlandStatus, 1500);
}

async function loadModlandStatus() {
  _bindModland();
  try {
    const res = await api('/admin/catalog/modland');
    _renderModlandStatus(await res.json());
  } catch (_) {
    if (_mlLastBusy) {
      _mlFailedPolls += 1;
      const line = document.getElementById('modland-status');
      if (line && _mlFailedPolls === 1) line.textContent = 'Waiting for the server…';
      clearTimeout(_mlPoll);
      _mlPoll = setTimeout(loadModlandStatus, Math.min(15000, 1500 * 2 ** _mlFailedPolls));
    }
  }
}

async function _mlPost(path, body) {
  const res = await api(path, { method: 'POST', body: JSON.stringify(body || {}) });
  const s = await res.json();
  if (_mlBusy(s)) _mlWasBusy = true;
  return s;
}

function _bindModland() {
  if (_mlBound) return;
  const tog = document.getElementById('setting-modland-catalog');
  const scopeSel = document.getElementById('setting-modland-scope');
  const sub = document.getElementById('setting-modland-subsonic');
  const refresh = document.getElementById('btn-modland-refresh');
  if (!tog) return;
  _mlBound = true;
  tog.addEventListener('change', async () => {
    const want = tog.checked;
    if (!want) {
      const ok = await styledConfirm(
        'Remove the Modland catalogue from the library?\n\nIts tunes and the Modland folder go; '
        + 'ratings, play counts and playlist entries are kept for when you switch it on again.',
        { title: 'Modland catalogue', okLabel: 'Remove' });
      if (!ok) { tog.checked = true; return; }
    }
    _mlSaving = true;
    tog.setAttribute('aria-busy', 'true');
    showMsg('modland-msg', '');
    try {
      const s = await _mlPost('/admin/catalog/modland', { enabled: want });
      _mlSaving = false;
      _renderModlandStatus(s);
      if (want) showMsg('modland-msg', 'Getting Modland’s index and building the catalogue in the background…', 'info');
    } catch (e) {
      tog.checked = !want;
      showMsg('modland-msg', e.message || 'Could not change the setting.', 'err');
    } finally {
      _mlSaving = false;
      tog.removeAttribute('aria-busy');
      loadModlandStatus();
    }
  });
  scopeSel?.addEventListener('change', async () => {
    _mlSaving = true;
    showMsg('modland-msg', '');
    try {
      const s = await _mlPost('/admin/catalog/modland', { scope: scopeSel.value });
      _mlSaving = false;
      _renderModlandStatus(s);
    } catch (e) {
      scopeSel.value = scopeSel.dataset.saved || 'standard';   // the server kept it
      showMsg('modland-msg', e.message || 'Could not change the setting.', 'err');
    } finally {
      _mlSaving = false;
      loadModlandStatus();
    }
  });
  sub?.addEventListener('change', async () => {
    _mlSaving = true;
    try {
      const s = await _mlPost('/admin/catalog/modland', { subsonic: sub.checked });
      _mlSaving = false;
      _renderModlandStatus(s);
      showMsg('modland-msg', sub.checked
        ? 'Subsonic and DLNA apps now see the catalogue (their next sync picks it up).'
        : 'Subsonic and DLNA apps no longer see the catalogue.', 'ok');
    } catch (e) {
      sub.checked = !sub.checked;
      showMsg('modland-msg', e.message || 'Could not change the setting.', 'err');
    } finally {
      _mlSaving = false;
      loadModlandStatus();
    }
  });
  const tdSel = document.getElementById('setting-modland-tune-details');
  tdSel?.addEventListener('change', async () => {
    showMsg('modland-msg', '');
    tdSel.setAttribute('aria-busy', 'true');
    try {
      const s = await _mlPost('/admin/catalog/modland', { tune_details: tdSel.value });
      _renderModlandStatus(s);
      // The library list reads the choice from the page config.
      window.__sbConfig = { ...(window.__sbConfig || {}),
                            catalogue_list_reads: tdSel.value === 'lists' };
      showMsg('modland-msg', tdSel.value === 'lists'
        ? 'Tunes shown in lists are read for their details as you browse.'
        : 'A tune is read for its details when you open its Track Info.', 'ok');
    } catch (e) {
      tdSel.value = tdSel.dataset.saved || 'intent';
      showMsg('modland-msg', e.message || 'Could not change the setting.', 'err');
    } finally {
      tdSel.removeAttribute('aria-busy');
    }
  });
  const ivSel = document.getElementById('setting-modland-interval');
  ivSel?.addEventListener('change', async () => {
    showMsg('modland-msg', '');
    ivSel.setAttribute('aria-busy', 'true');
    try {
      const s = await _mlPost('/admin/catalog/modland', { interval: ivSel.value });
      _renderModlandStatus(s);
      const label = ivSel.selectedOptions[0]?.textContent || ivSel.value;
      showMsg('modland-msg', `The index is updated ${label.toLowerCase()}`
        + (s.enabled && s.next_refresh ? ` — next refresh ${_mlIn(s.next_refresh)}.` : '.'), 'ok');
    } catch (e) {
      ivSel.value = ivSel.dataset.saved || 'daily';             // the server kept it
      showMsg('modland-msg', e.message || 'Could not change the setting.', 'err');
    } finally {
      ivSel.removeAttribute('aria-busy');
    }
  });
  refresh?.addEventListener('click', async () => {
    refresh.disabled = true;
    showMsg('modland-msg', '');
    try {
      _renderModlandStatus(await _mlPost('/admin/catalog/modland/refresh', {}));
      showMsg('modland-msg', 'Updating Modland’s index…', 'info');
    } catch (e) {
      showMsg('modland-msg', e.message || 'Could not refresh.', 'err');
      refresh.disabled = false;
    }
  });
}

// ── Online collections (HVSC on 6581.nl …) ───────────────────────────────────
// One card per collection (backend: core/online_catalog.py, /api/admin/catalog/
// online).  Same flow as Modland's: a switch, options, Subsonic visibility,
// Refresh now + how often; the status line follows a running job every 1.5 s.
let _ocPoll = null;
const _ocWasBusy = {};
const _ocSaving = {};

function _ocCard(s) {
  const k = s.key;
  const id = `online-${k}`;
  let el = document.getElementById(`ext-source-${id}`);
  if (el) return el;
  el = document.createElement('div');
  el.className = 'admin-section ext-source';
  el.id = `ext-source-${id}`;
  const opts = Object.entries(s.option_labels || {}).map(([name, label]) => `
      <div class="admin-setting">
        <label for="setting-${id}-opt-${name}">${_esc(label)}</label>
        <input id="setting-${id}-opt-${name}" type="checkbox" data-opt="${_esc(name)}">
      </div>`).join('');
  const ivs = Object.entries(s.intervals || {}).map(([v, l]) =>
    `<option value="${_esc(v)}">${_esc(l)}</option>`).join('');
  const site = s.site ? ` &mdash; from <a href="${_esc(s.site)}" target="_blank" rel="noopener noreferrer">${_esc(new URL(s.site).host)}</a>` : '';
  el.innerHTML = `
    <h3>${_esc(s.label)}</h3>
    <div class="admin-setting ext-source-head">
      <label for="setting-${id}">Show ${_esc(s.label)} in the library</label>
      <input id="setting-${id}" type="checkbox" aria-describedby="${id}-about ${id}-status">
    </div>
    <p class="admin-hint" id="${id}-about">${_esc(s.description)}${site}, in the folder &ldquo;${_esc(s.label)}&rdquo;. ${_esc(s.how || '')} Thanks to the collection and its maintainers.</p>
    <div class="ext-source-options" id="${id}-options">${opts}
      <div class="admin-setting">
        <label for="setting-${id}-subsonic">Show its tunes to Subsonic apps<span class="sr-only"> (${_esc(s.label)})</span></label>
        <p class="setting-desc">On, Subsonic and DLNA apps list this collection too: an app that syncs or caches a whole library for offline use would download all of it. Off, they don't see it.</p>
        <input id="setting-${id}-subsonic" type="checkbox">
      </div>
    </div>
    <div id="${id}-status" class="admin-hint ext-status" role="status" aria-live="polite">Off.</div>
    <progress id="${id}-progress" class="ext-progress" max="1" value="0" hidden aria-label="Listing ${_esc(s.label)}"></progress>
    <div class="admin-io-row ext-refresh-row">
      <button id="btn-${id}-refresh" class="btn-secondary" aria-label="Refresh now (${_esc(s.label)})">Refresh now</button>
      <select id="setting-${id}-interval" class="ext-interval" aria-label="How often to update the index (${_esc(s.label)})" title="How often the index is updated">${ivs}</select>
    </div>
    <div id="${id}-msg" class="admin-msg" style="display:none"></div>`;
  document.getElementById('online-collections-list')?.appendChild(el);
  mountRowHelp(el);
  const post = async (body) => {
    _ocSaving[k] = true;
    try {
      const res = await api(`/admin/catalog/online/${encodeURIComponent(k)}`,
                            { method: 'POST', body: JSON.stringify(body) });
      const st = await res.json();
      if (!res.ok) showMsg(`${id}-msg`, st.detail || 'Not saved.', 'err');
      else { if (_mlBusy(st)) _ocWasBusy[k] = true; _ocRender(st); }
    } catch (e) {
      showMsg(`${id}-msg`, (e && e.message) || 'Network error.', 'err');
    } finally {
      _ocSaving[k] = false;
      loadOnlineCollections();
    }
  };
  el.querySelector(`#setting-${id}`).addEventListener('change', async (e) => {
    const cb = e.target;
    const want = cb.checked;          // (a status poll may reset the box while asking)
    if (!want) {
      _ocSaving[k] = true;            // no poll touches the toggle while the dialog is open
      let ok = false;
      try {
        ok = await styledConfirm(
          `Remove ${s.label} from the library?\n\nIts tunes and the “${s.label}” folder go; `
          + 'ratings, play counts and playlist entries are kept for when you switch it on again.',
          { title: s.label, okLabel: 'Remove' });
      } finally {
        _ocSaving[k] = false;
      }
      if (!ok) { cb.checked = true; return; }
      cb.checked = false;
    }
    post({ enabled: want });
  });
  el.querySelector(`#setting-${id}-subsonic`).addEventListener('change', e => post({ subsonic: e.target.checked }));
  el.querySelector(`#setting-${id}-interval`).addEventListener('change', e => post({ interval: e.target.value }));
  el.querySelectorAll('input[data-opt]').forEach(cb => cb.addEventListener('change', () =>
    post({ options: { [cb.dataset.opt]: cb.checked } })));
  el.querySelector(`#btn-${id}-refresh`).addEventListener('click', async () => {
    try {
      const res = await api(`/admin/catalog/online/${encodeURIComponent(k)}/refresh`, { method: 'POST' });
      const st = await res.json();
      if (!res.ok) { showMsg(`${id}-msg`, st.detail || 'Not started.', 'err'); return; }
      _ocWasBusy[k] = true;
      _ocRender(st);
    } catch (e) { showMsg(`${id}-msg`, (e && e.message) || 'Network error.', 'err'); }
    loadOnlineCollections();
  });
  return el;
}

function _ocRender(s) {
  if (!s || !s.key) return false;
  const k = s.key;
  const id = `online-${k}`;
  _ocCard(s);
  const busy = _mlBusy(s);
  const tog = document.getElementById(`setting-${id}`);
  if (tog && !_ocSaving[k]) tog.checked = !!s.enabled;
  if (tog) tog.disabled = !!_ocSaving[k];
  const sub = document.getElementById(`setting-${id}-subsonic`);
  if (sub) sub.checked = !!s.subsonic;
  for (const [name, val] of Object.entries(s.options || {})) {
    const cb = document.getElementById(`setting-${id}-opt-${name}`);
    if (cb) cb.checked = !!val;
  }
  const iv = document.getElementById(`setting-${id}-interval`);
  if (iv && document.activeElement !== iv) iv.value = s.interval || 'weekly';
  const refresh = document.getElementById(`btn-${id}-refresh`);
  if (refresh) refresh.disabled = busy || !s.enabled;
  document.getElementById(`${id}-options`)?.classList.toggle('ext-off', !s.enabled);
  const parts = [];
  if (busy) {
    const what = s.state === 'removing' ? `Removing ${s.label}` : `Listing ${s.label}`;
    const prog = Number(s.total) > 0 ? ` ${_fmtCount(s.done)} of ${_fmtCount(s.total)}` : '';
    parts.push(`${what}${s.phase ? ` — ${s.phase}` : ''}${prog}…`);
  } else if (!s.enabled) {
    parts.push('Off.');
  } else if (s.state === 'error' && !Number(s.tunes)) {
    const err = s.error || 'unknown error';
    parts.push(/Refresh now/.test(err) ? `Not available: ${err}.`
                                       : `Not available: ${err} — press Refresh now to try again.`);
  } else {
    let t = `${_fmtCount(s.tunes)} ${s.packaged ? 'entries' : 'tunes'} in the “${s.label}” folder`;
    if (s.index_date) t += ` · index of ${s.index_date}`;
    if (s.last_refresh) t += ` · refreshed ${_mlAgo(s.last_refresh)}`;
    if (s.next_refresh) t += ` · next refresh ${_mlIn(s.next_refresh)}`;
    parts.push(t);
    if (s.error) parts.push(`the last refresh failed (${s.error}) — the tunes are kept`);
  }
  if (s.enabled && s.offline) parts.push(`${s.label} is unreachable right now: only tunes played before can play`);
  const line = document.getElementById(`${id}-status`);
  if (line) {
    line.textContent = parts.join(' · ');
    line.setAttribute('aria-busy', busy ? 'true' : 'false');
  }
  const bar = document.getElementById(`${id}-progress`);
  if (bar) {
    const show = busy && Number(s.total) > 0;
    bar.hidden = !show;
    if (show) { bar.max = Number(s.total); bar.value = Number(s.done || 0); }
  }
  if (_ocWasBusy[k] && !busy) {
    if (s.error) showMsg(`${id}-msg`, `${s.label}: ${s.error}`, 'err');
    else if (s.enabled) showMsg(`${id}-msg`, `${s.label} is ready — ${_fmtCount(s.tunes)} tunes in the “${s.label}” folder.`, 'ok');
    else showMsg(`${id}-msg`, `${s.label} was removed. Ratings, play counts and playlist entries of its tunes are kept for when you switch it on again.`, 'ok');
    document.dispatchEvent(new CustomEvent('soniqboom:dirs-changed'));
    document.dispatchEvent(new CustomEvent('soniqboom:library-changed'));
    loadDirs();
  }
  _ocWasBusy[k] = busy;
  return busy;
}

async function loadOnlineCollections() {
  clearTimeout(_ocPoll);
  try {
    const res = await api('/admin/catalog/online');
    const data = await res.json();
    let anyBusy = false;
    for (const s of (data.collections || [])) anyBusy = _ocRender(s) || anyBusy;
    if (anyBusy && _isOpen) _ocPoll = setTimeout(loadOnlineCollections, 1500);
  } catch (_) {
    if (_isOpen) _ocPoll = setTimeout(loadOnlineCollections, 5000);
  }
}


async function removeShare(shareId, path, row, byKey = false) {
  // Pass scan_root so the backend can clean up an orphaned scan_dir even if
  // its share record is missing from conf.
  await _removeNow(row, path, true, () => api('/admin/shares', {
    method: 'DELETE',
    body: JSON.stringify({ id: shareId, scan_root: path, purge_tracks: true }),
  }), byKey);
}

async function _addLocalDir() {
  const addBtn = document.getElementById('btn-admin-add-dir');
  const path = document.getElementById('admin-add-path').value.trim();
  if (!path || addBtn.disabled) return;
  // Guard against double-clicks (and Enter pressed again)
  addBtn.disabled = true;
  showMsg('admin-dir-msg', '');
  try {
    const scanZips = document.getElementById('admin-scan-zips')?.checked ?? true;
    const alias = document.getElementById('admin-add-alias')?.value?.trim() || '';
    await api('/admin/dirs', {
      method: 'POST',
      body: JSON.stringify({ path, scan_zips: scanZips, alias }),
    });
  } catch (e) {
    // The server's reason ("Directory not found: …"), or "Network error."
    // when it wasn't reached.
    showMsg('admin-dir-msg', _apiErrText(e), 'err');
    addBtn.disabled = false;
    return;
  }
  document.getElementById('admin-add-path').value = '';
  if (document.getElementById('admin-add-alias')) document.getElementById('admin-add-alias').value = '';
  _closeDirBrowser();
  showMsg('admin-dir-msg', `Folder added: ${path}`, 'ok');
  document.dispatchEvent(new CustomEvent('soniqboom:dirs-changed'));
  try {
    await loadDirs();
    await loadStats();
  } finally {
    addBtn.disabled = false;
  }
  // Start progress poller — it will refresh when done
  pollScanDone(() => {
    document.dispatchEvent(new CustomEvent('soniqboom:dirs-changed'));
    loadDirs();
    loadStats();
  });
}

document.getElementById('btn-admin-add-dir').addEventListener('click', () => _addLocalDir());
// Enter in the path or alias field adds the folder.
for (const id of ['admin-add-path', 'admin-add-alias']) {
  document.getElementById(id)?.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' || e.isComposing) return;
    e.preventDefault();
    _addLocalDir();
  });
}

// ── Browse… (the server's folders, GET /admin/dirs/browse) ─────────────────
// One folder at a time: its sub-folders (hidden ones left out), Up, and
// "Use this folder", which puts the path in the field.  Admin-only on the
// server too — never open before the first administrator exists.
let _browseGen = 0;

function _closeDirBrowser() {
  const box = document.getElementById('admin-dir-browse');
  if (!box || box.hidden) return;
  box.hidden = true;
  _browseGen++;
  document.getElementById('btn-admin-browse-dir')?.setAttribute('aria-expanded', 'false');
}

async function _browseDir(path, focusFirst = false, notice = '') {
  const box = document.getElementById('admin-dir-browse');
  if (!box) return;
  const gen = ++_browseGen;
  const listEl = box.querySelector('.admin-browse-list');
  const cur = box.querySelector('.admin-browse-path');
  const up = box.querySelector('.admin-browse-up');
  const use = box.querySelector('.admin-browse-use');
  const note = box.querySelector('.admin-browse-note');
  box.hidden = false;
  document.getElementById('btn-admin-browse-dir')?.setAttribute('aria-expanded', 'true');
  listEl.setAttribute('aria-busy', 'true');
  let data;
  try {
    const res = await api(`/admin/dirs/browse?path=${encodeURIComponent(path || '')}`);
    data = await res.json();
  } catch (e) {
    if (gen !== _browseGen) return;
    listEl.removeAttribute('aria-busy');
    if (path && e && e.status && e.status !== 403 && !notice) {
      // (a typed path that isn't a folder: start from the server's default,
      // saying why)
      _browseDir('', focusFirst, _apiErrText(e));
      return;
    }
    note.hidden = false;
    note.textContent = _apiErrText(e);
    if (!box.dataset.path) {                        // (nothing shown yet: nothing to use)
      use.disabled = true;
      up.disabled = true;
    }
    return;
  }
  if (gen !== _browseGen) return;
  listEl.removeAttribute('aria-busy');
  box.dataset.path = data.path;
  cur.textContent = data.path;
  up.disabled = !data.parent;
  up.onclick = () => data.parent && _browseDir(data.parent, true);
  use.disabled = false;
  use.onclick = () => {
    const input = document.getElementById('admin-add-path');
    input.value = data.path;
    _closeDirBrowser();
    input.focus();
  };
  const odd = data.unreadable || 0;
  const lines = [notice,
    data.truncated ? `Showing the first ${data.dirs.length} folders.`
      : (data.dirs.length || odd ? '' : 'No folders in here.'),
    odd ? (odd === 1 ? '1 folder is left out: its name isn\u2019t valid UTF-8.'
      : `${odd} folders are left out: their names aren\u2019t valid UTF-8.`) : '',
  ].filter(Boolean);
  note.hidden = !lines.length;
  note.textContent = lines.join(' ');
  listEl.innerHTML = '';
  for (const d of data.dirs) {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'admin-browse-item';
    b.textContent = `${d.link ? '↪ ' : '📁 '}${d.name}`;
    b.title = d.path;
    b.addEventListener('click', () => _browseDir(d.path, true));
    listEl.appendChild(b);
  }
  if (focusFirst) (listEl.querySelector('button') || use).focus();
}

document.getElementById('btn-admin-browse-dir')?.addEventListener('click', () => {
  const box = document.getElementById('admin-dir-browse');
  if (box && !box.hidden) { _closeDirBrowser(); return; }
  const typed = document.getElementById('admin-add-path').value.trim();
  _browseDir(typed.startsWith('/') || typed.startsWith('~')
    || (_dirWinPaths && _WIN_TYPED.test(typed)) ? typed : '', true);
});
document.querySelector('#admin-dir-browse .admin-browse-close')
  ?.addEventListener('click', () => {
    _closeDirBrowser();
    document.getElementById('btn-admin-browse-dir')?.focus();
  });

// Busy, but still focused: ``disabled`` on the focused button would drop
// keyboard focus to <body>.  aria-disabled (app.css: no pointer events) plus
// the early return in the click handlers keep it where it is.
function _softDisable(btn, on) {
  if (on) btn.setAttribute('aria-disabled', 'true'); else btn.removeAttribute('aria-disabled');
}
const _isSoftDisabled = (btn) => btn.getAttribute('aria-disabled') === 'true';

// ── Scan pause / resume ──────────────────────────────────────────────────────
//
// Single button toggles between Pause and Resume.  Reads the current
// paused state from its ``data-paused`` attribute (set by pollScanStatus
// when the scan_progress event comes in).  POST to the matching endpoint;
// the next poll updates the label so we don't need to optimistically
// flip here (and avoid a flicker if the API call fails).
document.getElementById('btn-scan-pause')?.addEventListener('click', async (e) => {
  const btn = e.currentTarget;
  if (_isSoftDisabled(btn)) return;
  const paused = btn.dataset.paused === '1';
  _softDisable(btn, true);
  const wasLabel = btn.textContent;
  btn.textContent = paused ? 'Resuming…' : 'Pausing…';
  try {
    const path = paused ? '/admin/scan/resume' : '/admin/scan/pause';
    const res = await api(path, { method: 'POST' });
    if (!res.ok) {
      const d = await res.json().catch(() => ({}));
      showMsg('admin-dir-msg', d.detail || 'Pause/resume failed.', 'err');
      btn.textContent = wasLabel;
    }
    // On success the next pollScanStatus() will update label + state
    // from the broadcasted scan_progress event.
  } catch {
    showMsg('admin-dir-msg', 'Network error.', 'err');
    btn.textContent = wasLabel;
  } finally {
    _softDisable(btn, false);
  }
});

// ── Scan stop ────────────────────────────────────────────────────────────────
// POST /admin/scan/stop: the running scans end early — what they read is kept,
// nothing is removed — and the queued ones are dropped.  The button reads
// "Stopping…" until the poll sees them end (its end message: "Scan stopped").
document.getElementById('btn-scan-stop')?.addEventListener('click', async (e) => {
  const btn = e.currentTarget;
  if (_isSoftDisabled(btn)) return;
  _softDisable(btn, true);
  btn.textContent = 'Stopping\u2026';
  _scanStopAsked = true;
  try {
    // (allowNonOK: a 409 — the scan ended just before the click — is no error)
    const res = await api('/admin/scan/stop', { method: 'POST', allowNonOK: true });
    if (!res.ok && res.status !== 409) {
      const d = await res.json().catch(() => ({}));
      showMsg('admin-dir-msg', d.detail || 'Stop failed.', 'err');
      _scanStopAsked = false;
    }
  } catch {
    showMsg('admin-dir-msg', 'Network error.', 'err');
    _scanStopAsked = false;
  }
  pollScanStatus();           // (the label follows the scans' state)
});


// ── Rebuild Index (full rescan of all dirs) ────────────────────────────────────

// While Rebuild Index is running, ``_reindexActive`` tells pollScanStatus
// to also push live progress into the admin-index-msg + button label \u2014
// without it, the user sees only the initial "Rebuilding schema and
// scanning all folders\u2026" forever (the Scan Progress section may be
// out of viewport when they clicked, so they have no other feedback
// that the multi-share scan is actually running).
let _reindexActive = false;

document.getElementById('btn-admin-reindex').addEventListener('click', async () => {
  const btn = document.getElementById('btn-admin-reindex');
  // Asks first (styledConfirm: its keys are confirm_keys.js; not destructive,
  // so it opens on OK).
  let n = 0;
  try {
    const r = await api('/admin/dirs');
    // (a collection's catalogue root is never re-read: not counted)
    if (r.ok) n = ((await r.json()).dirs || []).filter(d => !d.catalogue).length;
  } catch { /* the count is only for the question */ }
  const what = n ? `all ${n.toLocaleString()} folder${n === 1 ? '' : 's'}` : 'all folders';
  const ok = await styledConfirm(
    `Re-read ${what}? This can take a long time on network shares. `
    + 'The library stays usable while it runs.',
    { title: 'Rebuild index', okLabel: 'Rebuild', dangerColor: false });
  if (!ok) return;
  btn.textContent = 'Rebuilding...';
  btn.disabled = true;
  showMsg('admin-index-msg', 'Rebuilding schema and scanning all folders\u2026', 'info');
  try {
    const res = await api('/admin/reindex', { method: 'POST' });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      showMsg('admin-index-msg', data.detail || 'Reindex failed.', 'err');
      btn.textContent = 'Rebuild Index';
      btn.disabled = false;
      return;
    }
    const data = await res.json();
    if (data.scanning) {
      showMsg('admin-index-msg', `Schema rebuilt. Scanning ${data.dirs.length} folder(s)\u2026`, 'info');
      _reindexActive = true;
      // Scroll the Scan Progress section into view so the user can
      // actually see the file count / current-file feedback while the
      // multi-share scan runs in parallel.
      scrollIntoScroller(document.getElementById('admin-scan-section'), { smooth: true });
      pollScanDone((finalStatus) => {
        _reindexActive = false;
        btn.textContent = '\u21B5 Rebuild Index';
        btn.disabled = false;
        document.dispatchEvent(new CustomEvent('soniqboom:dirs-changed'));
        loadStats();
        loadDirs();
        showMsg('admin-index-msg',
                _formatRebuildCompleteMsg(finalStatus), 'ok');
      });
    } else {
      showMsg('admin-index-msg', 'Schema rebuilt. No folders registered to scan.', 'ok');
      btn.textContent = 'Rebuild Index';
      btn.disabled = false;
      await loadStats();
    }
  } catch {
    showMsg('admin-index-msg', 'Network error.', 'err');
    btn.textContent = 'Rebuild Index';
    btn.disabled = false;
  }
});

function _formatRebuildCompleteMsg(status) {
  if (status && status.stopped) return 'Rebuild stopped \u2014 what was read so far is kept.';
  const plan = (status && status.last_plan) || {};
  // last_plan reflects the LAST scan to finish (one share); for a
  // multi-share rebuild we can't easily aggregate without backend
  // changes.  Show what we have, plus the totals from the final
  // progress snapshot.
  const total = status && status.total ? status.total : 0;
  const processed = status && status.processed ? status.processed : 0;
  if (total > 0) {
    return `Rebuild complete \u2014 ${processed.toLocaleString()} file(s) processed across all shares.`;
  }
  if (plan.skip || plan.mtime_refresh || plan.ghosts) {
    const parts = [];
    if (plan.extract)       parts.push(`${plan.extract} extracted`);
    if (plan.mtime_refresh) parts.push(`${plan.mtime_refresh} refreshed`);
    if (plan.skip)          parts.push(`${plan.skip} unchanged`);
    if (plan.ghosts)        parts.push(`${plan.ghosts} cleaned up`);
    return `Rebuild complete \u2014 ${parts.join(', ')} (last share).`;
  }
  return 'Rebuild complete.';
}

// ── Metadata repair (re-extract garbled / placeholder titles) ─────────────────
//
// Three buttons:
//   Scan — counts candidates (cheap, in-memory; populates the preview).
//   Repair — kicks off the background task.
//   Cancel — visible only while a repair is running.
//
// Progress comes in via the ``soniqboom:repair-progress`` custom event
// (dispatched by app.js when the WS repair_progress message arrives).
// We also fall back to a 3 s poll in case the WS is down.

let _syncRepairStatus = null;   // set by setupRepairControls; open() calls it for admins
let _syncFlacCheck = null;      // set by setupFlacCheck; open() calls it for admins

// ── Find damaged FLAC files (POST /admin/flac-check/start) ──────────────────
// Reads every FLAC once on the server; progress by polling the status while
// it runs (and once when Settings opens), the damaged files found listed.
(function setupFlacCheck() {
  const btnStart  = document.getElementById('btn-flaccheck-start');
  const btnCancel = document.getElementById('btn-flaccheck-cancel');
  const statusEl  = document.getElementById('admin-flaccheck-status');
  const progWrap  = document.getElementById('admin-flaccheck-progress');
  const progFill  = document.getElementById('flaccheck-progress-fill');
  const progText  = document.getElementById('flaccheck-progress-text');
  const progFile  = document.getElementById('flaccheck-progress-file');
  const listEl    = document.getElementById('admin-flaccheck-found');
  if (!btnStart || !btnCancel) return;
  let poll = null;
  let stopping = false;               // (Stop pressed: its message stays until the end)

  function say(text, type) {
    statusEl.textContent = text;
    statusEl.className = `admin-msg ${type}`;
    statusEl.style.display = text ? '' : 'none';
  }

  function render(p) {
    if (!p) return;
    const running = !!p.running;
    btnStart.disabled = running;
    if (!running) stopping = false;
    btnCancel.style.display = running ? '' : 'none';
    btnCancel.disabled = stopping;
    progWrap.style.display = running ? '' : 'none';
    if (running) {
      progFill.style.width = `${p.pct || 0}%`;
      progText.textContent = `${(p.checked || 0).toLocaleString()} of ${(p.total || 0).toLocaleString()} checked`
        + (p.damaged ? ` · ${p.damaged} damaged` : '');
      progFile.textContent = p.current || '';
    }
    if (!running && p.finished_at) {
      const parts = [`${(p.checked || 0).toLocaleString()} of ${(p.total || 0).toLocaleString()} FLAC files checked`];
      parts.push(p.damaged ? `${p.damaged} damaged` : 'none damaged');
      if (p.cleared) parts.push(`${p.cleared} no longer damaged`);
      if (p.unreachable) parts.push(`${p.unreachable} couldn’t be read`);
      say(`${p.cancelled ? 'Stopped' : 'Done'}: ${parts.join(', ')}.`, p.damaged ? 'warn' : 'ok');
    } else if (running && !stopping) {
      say('', 'info');
    }
    const found = Array.isArray(p.found) ? p.found : [];
    listEl.style.display = found.length ? '' : 'none';
    listEl.innerHTML = found.map((f) => `<li><b>${esc(f.title || '')}</b>`
      + `${f.artist ? ` — ${esc(f.artist)}` : ''}${f.album ? ` · ${esc(f.album)}` : ''}`
      + `<br><span>${esc(f.detail || '')}</span></li>`).join('');
    if (running && !poll) poll = setInterval(sync, 2000);
    if (!running && poll) { clearInterval(poll); poll = null; }
  }

  async function sync() {
    try { render(await (await api('/admin/flac-check/status')).json()); } catch (_) { /* next tick */ }
  }

  btnStart.addEventListener('click', async () => {
    if (!(await styledConfirm(
      'Read every FLAC file in the library and mark the damaged ones?\n\n'
      + 'Files on a network share are read in full, so this can take hours for a large library. '
      + 'Reading from a share gives way to playback, and you can stop the check at any time.',
      { title: 'Find damaged FLAC files', okLabel: 'Check', dangerColor: false, cancelFirst: true },
    ))) return;
    btnStart.disabled = true;
    try {
      render(await (await api('/admin/flac-check/start', { method: 'POST' })).json());
    } catch (e) {
      say(`Could not start the check: ${e.message || e}`, 'err');
      btnStart.disabled = false;
      sync();                         // (already running — another page started it: follow it)
    }
  });

  btnCancel.addEventListener('click', async () => {
    btnCancel.disabled = true;
    try {
      await api('/admin/flac-check/cancel', { method: 'POST' });
      stopping = true;
      say('Stopping after the files being read…', 'warn');
    } catch (e) {
      say(`Could not stop the check: ${e.message || e}`, 'err');
      btnCancel.disabled = false;
    }
  });

  _syncFlacCheck = sync;
})();

(function setupRepairControls() {
  const btnScan   = document.getElementById('btn-repair-scan');
  const btnStart  = document.getElementById('btn-repair-start');
  const btnCancel = document.getElementById('btn-repair-cancel');
  const chkTrackerOnly = document.getElementById('repair-tracker-only');
  const statusEl  = document.getElementById('admin-repair-status');
  const progWrap  = document.getElementById('admin-repair-progress');
  const progFill  = document.getElementById('repair-progress-fill');
  const progText  = document.getElementById('repair-progress-text');
  const progFile  = document.getElementById('repair-progress-file');

  if (!btnScan || !btnStart) return;  // section not in the DOM (older shell)

  let lastScanCount = 0;
  let pollHandle = null;
  let gameNamesRunning = false;     // a game-name run holds the shared task

  function showStatus(text, type = 'ok') {
    statusEl.dataset.gameNames = '';
    statusEl.textContent = text;
    statusEl.className   = `admin-msg ${type}`;
    statusEl.style.display = '';
  }

  // What a Scan found, by reason (repair-scan ``kinds``).
  const _KIND_LABELS = {
    garbled:     n => `${n} with the replacement character \uFFFD`,
    placeholder: n => `${n} with a placeholder title such as “<unnamed>”`,
    'bad-title': n => `${n} with a misread module title`,
    cp437:       n => `${n} SID name${n === 1 ? '' : 's'} with misread accents`,
  };
  function _scanKinds(kinds) {
    const parts = Object.entries(kinds || {}).sort((a, b) => b[1] - a[1])
      .map(([k, n]) => (_KIND_LABELS[k] || (c => `${c} other`))(n));
    return parts.join(', ') || 'metadata to re-read';
  }

  function setRunningUI(running) {
    btnScan.disabled   = running;
    btnStart.disabled  = running || lastScanCount === 0;
    btnCancel.disabled = !running;
    btnCancel.style.display = running ? '' : 'none';
    progWrap.style.display  = running ? '' : 'none';
  }

  function _renderErrorBreakdown(p) {
    // Build a short readable summary of error categories from the
    // backend's ``error_reasons`` map + the first few sample paths.
    // The repair task tags each failure with a short reason key
    // (e.g. ``zip-missing``, ``local-missing``, ``remote-no-source``)
    // so the operator can tell at a glance whether the failures are
    // "files moved on disk" vs "FTP share unreachable" vs "zip member
    // missing from the archive".
    const reasons = p.error_reasons || {};
    const samples = p.error_samples || [];
    if (!Object.keys(reasons).length && !samples.length) return '';

    const parts = [];
    // Sort reasons by count desc so the dominant cause leads.
    const entries = Object.entries(reasons).sort((a, b) => b[1] - a[1]);
    // Escaped: reasons and file names come from the library (a file may be
    // NAMED like markup) and this is set as innerHTML.
    for (const [reason, count] of entries) {
      parts.push(`${count}× ${_escAttr(reason)}`);
    }
    let html = ` — ${parts.join(', ')}`;
    if (samples.length) {
      const shown = samples.slice(0, 3).map(s => {
        const base = (s.path || '').split('/').pop() || s.path;
        return `<code>${_escAttr(base)}</code>`;
      }).join(', ');
      const more = samples.length > 3 ? ` (+${samples.length - 3})` : '';
      html += `. Examples: ${shown}${more}`;
    }
    return html;
  }

  function renderProgress(p) {
    if (!p) return;
    // A game-name run (Metadata) shares the task: it only holds this
    // section's Repair back while it runs — its progress is shown there.
    if (p.kind === 'game-names') {
      gameNamesRunning = !!p.running;
      progWrap.style.display = 'none';
      btnCancel.style.display = 'none';
      btnStart.disabled = gameNamesRunning || lastScanCount === 0;
      // The waiting note never covers a Scan result shown meanwhile.
      const ours = statusEl.dataset.gameNames === '1';
      if (p.running && (ours || statusEl.style.display === 'none')) {
        showStatus('Game names are being read (Settings › Metadata) \u2014 Repair can start when that has finished.', 'info');
        statusEl.dataset.gameNames = '1';
      } else if (!p.running && ours) {
        statusEl.style.display = 'none';
        statusEl.dataset.gameNames = '';
      }
      if (!p.running && pollHandle) { clearInterval(pollHandle); pollHandle = null; }
      return;
    }
    gameNamesRunning = false;
    statusEl.dataset.gameNames = '';
    if (p.running) {
      progWrap.style.display = '';
      progFill.style.width = `${p.pct || 0}%`;
      progText.textContent = `Repairing ${p.pct}% — ${p.processed}/${p.total}`
                           + ` (${p.repaired} fixed, ${p.errors} errors)`;
      progFile.textContent = p.current_file || '';
      setRunningUI(true);
    } else {
      // Finished or never started.  If we just transitioned from
      // running → not-running, show a one-shot summary with an
      // error breakdown when applicable.
      if (p.total > 0 && p.finished_at) {
        const tag = p.cancelled ? 'Cancelled' : 'Done';
        // Read without an error but left as they were (nothing to change).
        const same = Math.max(0, (p.processed | 0) - (p.repaired | 0) - (p.errors | 0));
        const base = `${tag} — repaired ${p.repaired} of ${p.processed} track(s)`
                   + (same ? `, ${same} with nothing to change` : '')
                   + ` (${p.errors} error${p.errors === 1 ? '' : 's'})`;
        const breakdown = p.errors > 0 ? _renderErrorBreakdown(p) : '';
        statusEl.innerHTML = base + breakdown + '.';
        statusEl.className = `admin-msg ${p.errors > 0 ? 'warn' : 'ok'}`;
        statusEl.style.display = '';
      }
      setRunningUI(false);
      if (pollHandle) { clearInterval(pollHandle); pollHandle = null; }
    }
  }

  async function fetchStatus() {
    try {
      const res = await api('/admin/metadata/repair-status');
      const p = await res.json();
      renderProgress(p);
    } catch (e) {
      // Network blip — keep polling, the next tick will retry.
    }
  }

  btnScan.addEventListener('click', async () => {
    btnScan.disabled = true;
    showStatus('Scanning index for garbled titles…', 'info');
    try {
      const res = await api('/admin/metadata/repair-scan', {
        method: 'POST',
        body: JSON.stringify({ tracker_only: chkTrackerOnly.checked }),
      });
      const data = await res.json();
      lastScanCount = data.count | 0;
      if (lastScanCount === 0) {
        showStatus('No garbled titles found in the index.', 'ok');
        btnStart.disabled = true;
      } else {
        const sample = (data.sample || []).slice(0, 5)
          .map(p => (p || '').split('/').pop()).join(', ');
        const more = lastScanCount > 5 ? `, +${lastScanCount - 5} more` : '';
        showStatus(
          `Found ${lastScanCount} track(s) to repair: ${_scanKinds(data.kinds)}`
          + ` (e.g. ${sample}${more}). Click “Repair Now” to re-extract.`,
          'ok',
        );
        btnStart.disabled = gameNamesRunning;
      }
    } catch (e) {
      showStatus(`Scan failed: ${e.message || e}`, 'err');
    } finally {
      btnScan.disabled = false;
    }
  });

  btnStart.addEventListener('click', async () => {
    if (!(await styledConfirm(
      `Re-extract metadata for ${lastScanCount} track(s)?\n\n`
      + 'Local files extract instantly. Remote (FTP/SMB) files re-download '
      + 'on the scan lane — this can take a while if many are on a slow share.',
      { title: 'Repair garbled metadata', okLabel: 'Re-extract', dangerColor: false, cancelFirst: true },
    ))) return;
    btnStart.disabled = true;
    showStatus('Starting…', 'info');
    try {
      const res = await api('/admin/metadata/repair-start', {
        method: 'POST',
        body: JSON.stringify({ tracker_only: chkTrackerOnly.checked }),
      });
      const data = await res.json();
      showStatus(`Repair started — processing ${data.total} track(s).`, 'ok');
      setRunningUI(true);
      // WS will drive progress; polling is just a safety net.
      if (pollHandle) clearInterval(pollHandle);
      pollHandle = setInterval(fetchStatus, 3000);
    } catch (e) {
      showStatus(`Could not start repair: ${e.message || e}`, 'err');
      setRunningUI(false);
    }
  });

  btnCancel.addEventListener('click', async () => {
    btnCancel.disabled = true;
    try {
      await api('/admin/metadata/repair-cancel', { method: 'POST' });
      showStatus('Cancel requested — finishing current file…', 'warn');
    } catch (e) {
      showStatus(`Cancel failed: ${e.message || e}`, 'err');
    }
  });

  // Live progress from WS broadcasts (preferred path).
  window.addEventListener('soniqboom:repair-progress', (ev) => {
    renderProgress(ev.detail);
  });

  // Synced each time an admin opens the panel (open()) — picks up a repair
  // started in another tab / by another admin, so the controls correctly
  // disable themselves and show progress.  Cheap (one GET; the endpoint is
  // in-memory).  Admins only: the endpoint is admin-only, and a listener's
  // 401 would put the sign-in screen over their Settings.
  _syncRepairStatus = fetchStatus;
})();


// ── Backup status: the last known-good snapshot (library.json.prev) ───────────
async function loadBackupStatus() {
  const el = document.getElementById('backup-snapshot-status');
  if (!el) return;
  try {
    const res = await api('/admin/backup/status');
    const s = await res.json();
    const kg = s.known_good || {};
    if (!kg.exists) {
      el.textContent = 'Not captured yet — it appears after the next clean startup.';
      return;
    }
    const mb = kg.size / (1024 * 1024);
    const size = mb >= 1024 ? `${(mb / 1024).toFixed(2)} GB` : `${Math.round(mb)} MB`;
    const when = kg.mtime ? new Date(kg.mtime * 1000).toLocaleString() : 'unknown time';
    el.innerHTML = `<code>library.json.prev</code> &middot; <strong>${size}</strong> &middot; captured ${when}`;
  } catch {
    el.textContent = 'Could not load backup status.';
  }
}

// ── Export / Import ───────────────────────────────────────────────────────────

document.getElementById('btn-admin-export').addEventListener('click', async () => {
  showMsg('admin-io-msg', 'Exporting...', 'info');
  try {
    const res = await fetch('/api/admin/export', {
      credentials: 'same-origin',
    });
    if (!res.ok) {
      const d = await res.json().catch(() => ({}));
      showMsg('admin-io-msg', d.detail || 'Export failed.', 'err');
      return;
    }
    const blob = await res.blob();
    const url  = URL.createObjectURL(blob);
    const a    = document.createElement('a');
    a.href     = url;
    a.download = `soniqboom-${new Date().toISOString().slice(0, 10)}.sbz`;
    a.click();
    URL.revokeObjectURL(url);
    showMsg('admin-io-msg', 'Export downloaded.', 'ok');
  } catch { showMsg('admin-io-msg', 'Network error.', 'err'); }
});

document.getElementById('btn-admin-import-trigger').addEventListener('click', () => {
  document.getElementById('admin-import-file').click();
});

document.getElementById('admin-import-file').addEventListener('change', async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  const ok = await styledConfirm(
    `Import "${file.name}"? This will overwrite existing data.`,
    { title: 'Import backup', okLabel: 'Import' }
  );
  if (!ok) return;

  showMsg('admin-io-msg', 'Importing...', 'info');
  const formData = new FormData();
  formData.append('file', file);

  try {
    const res = await fetch('/api/admin/import', {
      method: 'POST',
      credentials: 'same-origin',
      body: formData,
    });
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
      if (data.saved === false) {
        showMsg('admin-io-msg', `Imported ${data.imported ?? '?'} tracks for now, but the library couldn't be `
          + 'saved — SoniqBoom loads the previous one when it restarts. See the server log.', 'err');
      } else {
        showMsg('admin-io-msg', `Import complete: ${data.imported ?? '?'} tracks restored.`, 'ok');
      }
      await loadStats();
      await loadDirs();
    } else {
      showMsg('admin-io-msg', data.detail || 'Import failed.', 'err');
    }
  } catch { showMsg('admin-io-msg', 'Network error.', 'err'); }
  e.target.value = '';
});

// ── "Skip short tunes" coverage ─────────────────────────────────────────────
// Under the setting: how many retro tunes have a known length (only those can
// be passed by) — with none, where SID lengths come from (the HVSC section).
let _skipCov = null;                     // the last /admin/skip-short-coverage reply
async function _paintSkipShortCoverage(refetch = true) {
  const el = document.getElementById('setting-skip-short-coverage');
  const sel = document.getElementById('setting-skip-short-tunes');
  if (!el || !sel) return;
  if (refetch || !_skipCov) {
    try {
      const r = await api('/admin/skip-short-coverage');
      if (r.ok) _skipCov = await r.json();
    } catch (_) { /* leave the line as it was */ }
  }
  const c = _skipCov;
  el.textContent = '';
  if (!c || !c.tunes) return;
  const nf = (n) => Number(n || 0).toLocaleString();
  if (!c.known) {
    el.append('No tune lengths known yet, so no tune is skipped — for SIDs, ');
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'link-btn';
    b.textContent = 'set the HVSC folder under Renderers';
    b.addEventListener('click', () => _navigate({ page: 'renderers', anchor: 'setting-hvsc-path' }));
    el.append(b, '.');
    return;
  }
  const secs = Number(sel.value) || 0;
  const n = secs ? Number((c.short || {})[String(secs)] || 0) : 0;
  el.textContent = `Lengths known for ${nf(c.known)} of ${nf(c.tunes)} tunes`
    + (secs ? ` · ${nf(n)} under ${secs} s.` : '.');
}
document.getElementById('setting-skip-short-tunes')?.addEventListener('change', () => _paintSkipShortCoverage(false));

// ── Renderer Status ──────────────────────────────────────────────────────────

async function loadRendererStatus() {
  // (the Modland index line shares the renderer list's probe)
  try { loadSceneStatus(); } catch (_) { /* defined later */ }
  const names = ['ffmpeg', 'sidplayfp', 'fluidsynth', 'openmpt123',
                 'uade123', 'hvl2wav', 'gme', 'adplay',
                 'psgplay', 'ym2wav', 'sc68', 'zxtune123', 'kssrender', 'dsfrender',
                 'milkyrender', 'mlrender', 'mdxrender',
                 'gt2reloc', 'sunvoxrender', 'furnace', 'xmprender', 'sawteethrender',
                 'soundmonrender', 'midirender'];
  // Set all to loading state \u2014 ``renderer-loading`` adds a subtle pulse
  // animation so the user sees the row is actively probing rather than
  // frozen at "\u2026".
  names.forEach(n => {
    const el = document.getElementById(`renderer-icon-${n}`);
    if (!el) return;
    el.textContent = '\u2026';
    el.className = 'renderer-icon renderer-loading';
  });
  // The version each renderer states, at the row's end (full version line
  // in its tooltip); blank when it states none or isn't there.
  const setVersion = (n, info) => {
    const el = document.getElementById(`renderer-version-${n}`);
    if (!el) return;
    const v = (info && info.installed && info.runs !== false && info.version) || '';
    el.textContent = v;
    el.title = v ? (info.version_detail || v) : '';
  };

  try {
    const res = await api('/admin/renderers');
    const data = await res.json();
    names.forEach(n => {
      const info = data[n];
      const iconEl = document.getElementById(`renderer-icon-${n}`);
      if (!iconEl) return;
      setVersion(n, info);
      if (info && info.installed) {
        // File exists but the binary won't actually RUN \u2014 a system library it
        // links was upgraded out from under it (e.g. Homebrew bumped boost under
        // a prebuilt zxtune123 \u2192 dyld symbol-not-found abort).  Distinct from
        // "missing": the path is present, so the fix is reinstall/replace, not
        // install.  This is the case the old file-exists check false-greened.
        if (info.runs === false) {
          iconEl.textContent = '!';
          iconEl.className = 'renderer-icon renderer-warn';
          iconEl.title =
            `Found at ${info.path || '(configured path)'} but it fails to run \u2014 a `
            + 'system library it depends on was likely upgraded. Reinstall or '
            + 'replace this renderer (see the server log for the exact error).';
        // ffmpeg has a deeper feature audit \u2014 even when installed it can
        // be missing libmp3lame / libvorbis / DSD demuxers (Homebrew's
        // default bottle is a classic culprit).  Surface "warning" tier
        // so the user knows playback will fail for some formats even
        // though the binary itself exists.
        } else if (n === 'ffmpeg' && info.fully_capable === false) {
          iconEl.textContent = '!';
          iconEl.className = 'renderer-icon renderer-warn';
          iconEl.title =
            'ffmpeg is installed but missing: ' +
            (info.missing || []).join(', ') +
            '. Use the button in the notice below to download a complete bundled copy.';
        } else {
          iconEl.textContent = '\u2713';
          iconEl.className = 'renderer-icon renderer-ok';
          iconEl.title = info.path || '';
        }
      } else {
        iconEl.textContent = '\u2717';
        iconEl.className = 'renderer-icon renderer-missing';
        // Bundled engines (ym2wav/hvl2wav) report a diagnostic sentence
        // in "path" even when not built yet (e.g. "builds on first use —
        // NO C++ compiler found") — surface it instead of discarding it.
        iconEl.title = (info && info.path) || 'Not found';
      }
    });
    _paintRendererSummary(data, names);
    // ffmpeg-specific banner: show a refetch CTA when the running binary
    // is incomplete (missing encoders / demuxers).  This addresses the
    // user-reported "Amperfy DSF \u2192 silence" pattern: Homebrew ffmpeg
    // can demux DSF but cannot encode to MP3 because libmp3lame isn't
    // in the default bottle, and Amperfy's transcode request fails
    // silently from the user's perspective.
    _renderFfmpegBanner(data.ffmpeg || {});
  } catch (err) {
    // Replace the loading "..." with a real error state so the user isn't
    // left staring at a frozen ellipsis when the renderer probe fails.
    names.forEach(n => {
      setVersion(n, null);
      const iconEl = document.getElementById(`renderer-icon-${n}`);
      if (iconEl) {
        iconEl.textContent = '!';
        iconEl.className = 'renderer-icon renderer-missing';
        iconEl.title = "Couldn't reach /admin/renderers \u2014 click the refresh button to retry.";
      }
    });
    console.warn('loadRendererStatus failed:', err);
    const sum = document.getElementById('renderer-summary');
    if (sum) sum.textContent = 'Couldn’t check the engines. Check again.';
  }
}

// Renderers' status line ("24 engines: 21 ready, 1 needs attention, 2 not
// installed"), the list of those that need attention, and the rail's "needs
// attention" badge — lit only for what the admin should act on (an optional
// engine that is not installed is not one: settings_status.js).
function _paintRendererSummary(data, names = RENDERER_NAMES) {
  _rendererBadgeAt = Date.now();
  const problems = rendererProblems(data, names);
  const missing = rendererMissing(data, names);
  _setRailBadge('renderers', 'attention', problems.length ? 'needs attention' : null);
  const sum = document.getElementById('renderer-summary');
  if (sum) {
    sum.textContent = rendererSummary(names.length, problems.length, missing.length);
    sum.classList.toggle('is-warn', problems.length > 0);
  }
  const list = document.getElementById('renderer-problems');
  if (list) {
    list.replaceChildren(...problems.map(([n, why]) => {
      const li = document.createElement('li');
      const name = document.createElement('strong');
      name.textContent = document.querySelector(`#renderer-${n} .renderer-name`)?.textContent || n;
      li.append(name, ` \u2014 ${why}`);
      return li;
    }));
    list.hidden = problems.length === 0;
  }
}

// The badge without visiting Renderers: read at an admin's open of Settings
// (each check runs every engine's --version), at most once in 5 minutes; the
// page's own check repaints it and counts as one.
let _rendererBadgeAt = 0;
async function _checkRendererBadge() {
  if (!_isAdminUser() || Date.now() - _rendererBadgeAt < 300000) return;
  _rendererBadgeAt = Date.now();
  try {
    const data = await (await api('/admin/renderers')).json();
    if (_page !== 'renderers') _paintRendererSummary(data);
  } catch { /* the page's own check says why */ }
}

// Wire the refresh button so the `!` tooltip's "click refresh" advice is
// actually actionable.  Defensive guard \u2014 the element only exists once
// the Settings template renders.
document.getElementById('btn-renderer-refresh')?.addEventListener(
  'click', () => loadRendererStatus(),
);

// \u2500\u2500 ffmpeg fix-it banner \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
// Shown when the running ffmpeg is incomplete (missing libmp3lame /
// libvorbis / DSD demuxers).  Offers a one-click download of the
// SoniqBoom-vetted static build that has every encoder + demuxer we use.
function _renderFfmpegBanner(ff) {
  // Banner lives directly under the renderer grid; the static markup in
  // index.html provides ``#ffmpeg-banner`` so we don't need to inject
  // anything if it's missing.
  const banner = document.getElementById('ffmpeg-banner');
  if (!banner) return;
  const missing = Array.isArray(ff.missing) ? ff.missing : [];
  const incomplete = !ff.installed || ff.fully_capable === false;
  if (!incomplete) {
    banner.classList.add('hidden');
    banner.innerHTML = '';
    return;
  }
  // Choose copy based on what's wrong + whether a bundled copy already
  // exists locally (then we just need to switch to it) versus whether we
  // need to download from upstream.
  const usingBundled = ff.using_bundled === true;
  const bundledPresent = ff.bundled_present === true;
  let msg;
  let cta;
  if (!ff.installed) {
    msg = 'ffmpeg is not installed. Without it, no transcoded playback works.';
    cta = 'Download bundled ffmpeg';
  } else if (usingBundled) {
    // We're already using the bundled copy and it's incomplete \u2014 that
    // means the bundled binary is stale / from a previous SoniqBoom
    // release that didn't ship the new encoder requirements.
    msg = `The bundled ffmpeg is missing: ${missing.join(', ')}. ` +
          'Re-download to refresh.';
    cta = 'Re-download ffmpeg';
  } else if (bundledPresent) {
    // Bundled exists but we're using system; system is incomplete.
    msg = `The system ffmpeg is missing: ${missing.join(', ')}. ` +
          'A complete bundled copy is already installed \u2014 restart to ' +
          'use it, or re-download to refresh.';
    cta = 'Re-download + switch';
  } else {
    msg = `The system ffmpeg is missing: ${missing.join(', ')}. ` +
          'Download a complete bundled copy with full DSD + lossy ' +
          'encoder support.';
    cta = 'Download bundled ffmpeg';
  }
  banner.classList.remove('hidden');
  banner.innerHTML = '';
  const text = document.createElement('div');
  text.className = 'ffmpeg-banner-text';
  text.textContent = msg;
  banner.appendChild(text);
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'ffmpeg-banner-btn';
  btn.textContent = cta;
  btn.addEventListener('click', () => _fetchFfmpeg(btn, banner));
  banner.appendChild(btn);
}

async function _fetchFfmpeg(btn, banner) {
  // One-click download + activation.  The server installs into the data
  // dir's ``bin/`` and updates ``settings.ffmpeg_path`` in-memory so
  // subsequent transcodes pick up the new binary without restart.
  // Confirm because a refetch is a ~60 MB download and overwrites the
  // currently-installed binary.
  const ok = await styledConfirm(
    'Download the bundled ffmpeg (~60 MB)?\n\n' +
    'This installs a static build with full DSD demuxer support ' +
    '(dsf / dff / wsd) plus libmp3lame, libvorbis, and libopus encoders ' +
    'into the SoniqBoom data directory.\n\n' +
    'Existing transcoded plays will continue; new requests will use the ' +
    'new binary immediately.',
    { title: 'Download ffmpeg', okLabel: 'Download', dangerColor: false, cancelFirst: true },
  );
  if (!ok) return;
  btn.disabled = true;
  btn.textContent = 'Downloading\u2026';
  try {
    const r = await api('/admin/ffmpeg/fetch', { method: 'POST' });
    const j = await r.json();
    btn.textContent = 'Downloaded \u2713';
    if (window.Toast) {
      window.Toast.info(
        `ffmpeg installed at ${j.active_path || j.path || j.dest}. ` +
        `Transcodes now use the bundled binary.`,
      );
    }
    // Re-probe so the icon flips green + banner hides.
    setTimeout(loadRendererStatus, 250);
  } catch (err) {
    btn.disabled = false;
    btn.textContent = 'Download bundled ffmpeg';
    if (window.Toast) {
      window.Toast.error(
        `ffmpeg download failed: ${err.message || err}`,
      );
    } else {
      banner.appendChild(Object.assign(document.createElement('div'), {
        className: 'ffmpeg-banner-error',
        role: 'alert',
        textContent: `Download failed: ${err.message || err}`,
      }));
    }
  }
}

// \u2500\u2500 Conversion cache panel \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
function _fmtBytes(n) {
  if (n == null || isNaN(n)) return '\u2014';
  if (n < 1024)            return `${n} B`;
  if (n < 1024 ** 2)       return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 ** 3)       return `${(n / (1024 ** 2)).toFixed(1)} MB`;
  return `${(n / (1024 ** 3)).toFixed(2)} GB`;
}

async function loadConvCacheStats() {
  // Mount the cache-cascade viz once the Renderers cache section is in play.
  _ensureAdminViz();
  try {
    const r = await api('/admin/cache/conversion');
    if (!r.ok) return;
    const s = await r.json();
    const total = s.total_bytes || 0;
    const max   = s.max_bytes   || 0;
    const pct   = max ? Math.min(100, (total / max) * 100) : 0;
    const bar   = document.getElementById('cache-fill-bar-inner');
    const lbl   = document.getElementById('cache-fill-label');
    const pinned = s.pinned_count || 0;
    // Build the screen-reader-friendly description once so the visible
    // label and aria-valuetext stay in lock-step.
    const pinSuffix = pinned ? `, ${pinned} pinned` : '';
    const valueText =
      `${_fmtBytes(total)} of ${_fmtBytes(max)} used, ` +
      `${Math.round(pct)} percent (${s.entry_count} entries${pinSuffix})`;
    if (bar) {
      bar.style.width = `${pct}%`;
      // Colour band: low / mid / high.  Threshold colour alone is NOT
      // sufficient to communicate state (WCAG 1.4.1) \u2014 see the label
      // below which carries the same info as plain text.
      bar.dataset.fill = pct > 90 ? 'high' : (pct > 70 ? 'mid' : 'low');
      const wrap = document.getElementById('cache-fill-bar');
      if (wrap) {
        wrap.setAttribute('aria-valuenow', String(Math.round(pct)));
        wrap.setAttribute('aria-valuetext', valueText);
      }
    }
    if (lbl) {
      lbl.textContent =
        `${_fmtBytes(total)} used of ${_fmtBytes(max)} (${Math.round(pct)} %) \u00b7 ` +
        `${s.entry_count} entries${pinSuffix}`;
    }
    const by = s.by_type_bytes || {};
    for (const t of CONV_CACHE_TYPES) {
      const el = document.getElementById(`cache-bytes-${t}`);
      if (el) el.textContent = _fmtBytes(by[t] || 0);
    }
  } catch (_) { /* non-critical */ }
}

// Per-type rows in the cache breakdown — one entry per backend
// FORMAT_TYPES key (conversion_cache.py); ids are cache-bytes-<key>.
// Shared by loadConvCacheStats and the SSE _applyCacheStats path so the
// two can never drift apart again.
const CONV_CACHE_TYPES = ['sid', 'midi', 'tracker', 'uade', 'hvl', 'gme',
                          'adlib', 'imf', 'sndh', 'ym', 'sc68', 'psf',
                          'transcoded', 'stem'];

document.getElementById('btn-cache-refresh')?.addEventListener(
  'click', loadConvCacheStats,
);

// Links between Settings' pages: [data-page-target="<page>"] (or an old
// [data-tab-target="tab-…"], mapped by settings_link.js OLD_TABS) shows that
// page; with [data-scroll-target="<id>"] it also scrolls that element into
// view in the page and focuses it — the element's own page wins.  Only the
// body scrolls: the header and its close button stay put.
document.addEventListener('click', (e) => {
  const el = (e.target instanceof HTMLElement) && e.target.closest('[data-page-target], [data-tab-target]');
  if (!el || !_isOpen) return;
  e.preventDefault();
  _navigate({
    page: el.getAttribute('data-page-target') || el.getAttribute('data-tab-target'),
    anchor: el.getAttribute('data-scroll-target') || null,
  });
});

// Lowering a cache's size deletes its oldest files at once: asked first,
// naming how much goes (``usedBytes`` null: not known).  Raising never asks.
const _MiB = 1024 * 1024;
async function _confirmCacheLower(name, curBytes, newMb, usedBytes, again) {
  const newBytes = newMb * _MiB;
  const low = cacheLowering(curBytes, newBytes, usedBytes);
  if (!low) return true;
  const freed = low.freed;
  const what = freed == null
    ? 'Files over the new size are deleted at once.'
    : freed > 0
      ? `It holds ${_fmtBytes(usedBytes)} now, so about ${_fmtBytes(freed)} of its oldest files are deleted at once. ${again}`
      : `It holds ${_fmtBytes(usedBytes)} now, so nothing is deleted yet.`;
  return styledConfirm(`Lower the ${name} from ${_fmtBytes(curBytes)} to ${_fmtBytes(newBytes)}?\n\n${what}`, {
    title: `Lower the ${name}`,
    okLabel: freed > 0 ? `Lower and free ${_fmtBytes(freed)}` : 'Lower',
    dangerColor: freed !== 0,
  });
}

async function _applyConvCacheSize() {
    const input = document.getElementById('setting-conv-cache-mb');
    if (!input) return false;
    const raw = parseInt(input.value, 10);
    if (!Number.isFinite(raw) || raw < 256 || raw > 102400) {
      Toast.error('Cache size must be between 256 MB and 100 GB.');
      return false;
    }
    let used = null, cur = null;
    try {
      const st = await (await api('/admin/cache/conversion')).json();
      if (typeof st.total_bytes === 'number') used = st.total_bytes;
      if (typeof st.max_bytes === 'number') cur = st.max_bytes;
    } catch { /* not known: asked without the amount */ }
    if (cur == null) cur = (Number(_forms.baseline('convcache')?.[0]) || 0) * _MiB;
    if (!(await _confirmCacheLower('conversion cache', cur, raw, used,
      'They are rendered again when they next play.'))) return false;
    try {
      const res = await api('/admin/settings', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ conversion_cache_max_mb: raw }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      Toast.info(`Conversion cache size set to ${raw} MB.`);
      // Re-fetch stats so the fill bar reflects the new max and any
      // post-shrink byte count.
      loadConvCacheStats();
      return true;
    } catch (e) {
      Toast.error(`Couldn't update cache size: ${e.message || e}`);
      return false;
    }
}

// Storage & backup › Remote cache: Apply, as the conversion cache's.
async function _applyRemoteCacheSize() {
  const input = document.getElementById('setting-remote-cache-mb');
  if (!input) return false;
  const raw = parseInt(input.value, 10);
  if (!Number.isFinite(raw) || raw < 100 || raw > 50000) {
    Toast.error('Remote cache size must be between 100 MB and 50000 MB.');
    return false;
  }
  let used = null, cur = null;
  try {
    const d = await (await api('/admin/disk-usage')).json();
    if (typeof d.remote_cache === 'number' && d.remote_cache >= 0) used = d.remote_cache;
    if (typeof d.remote_cache_max_mb === 'number') cur = d.remote_cache_max_mb * _MiB;
  } catch { /* not known: asked without the amount */ }
  if (cur == null) cur = (Number(_forms.baseline('remotecache')?.[0]) || 0) * _MiB;
  if (!(await _confirmCacheLower('remote cache', cur, raw, used,
    'They are downloaded again when they next play.'))) return false;
  try {
    await _putSettings({ remote_cache_max_mb: raw });
    Toast.info(`Remote cache size set to ${raw} MB.`);
    loadDiskUsage();
    return true;
  } catch (e) {
    Toast.error(`Couldn't update the remote cache size: ${e.message || e}`);
    return false;
  }
}
document.getElementById('btn-remote-cache-apply')?.addEventListener('click', () => _saveForm('remotecache'));
document.getElementById('btn-watchtower-save')?.addEventListener('click', () => _saveForm('watchtower'));
import('./update_notice.js').then((m) => m.setWatchtowerFill((fn) => _forms.fill('watchtower', fn))).catch(() => {});
document.getElementById('btn-conv-cache-apply')?.addEventListener('click', () => _saveForm('convcache'));

document.getElementById('btn-cache-clear-transcoded')?.addEventListener(
  'click', async () => {
    const ok = await styledConfirm(
      'Clear all cached DSD / ALAC / AIFF transcodes? SID, MIDI, and tracker renders will be kept.',
      { title: 'Clear transcoded cache', okLabel: 'Clear', dangerColor: false },
    );
    if (!ok) return;
    try {
      const r = await api('/admin/cache/clear-conversion?types=transcoded', { method: 'POST' });
      const j = await r.json();
      Toast.info(`Cleared ${j.deleted_files || 0} transcoded entries.`);
      loadConvCacheStats();
    } catch { Toast.error('Failed to clear transcoded cache.'); }
  },
);

document.getElementById('btn-cache-clear-all')?.addEventListener(
  'click', async () => {
    const ok = await styledConfirm(
      'Clear the entire conversion cache? SID, MIDI, tracker, and transcoded renders will all be regenerated on next play.',
      { title: 'Clear all conversion cache', okLabel: 'Clear all' },
    );
    if (!ok) return;
    try {
      const r = await api('/admin/cache/clear-conversion?types=all', { method: 'POST' });
      const j = await r.json();
      Toast.info(`Cleared ${j.deleted_files || 0} entries.`);
      loadConvCacheStats();
    } catch { Toast.error('Failed to clear conversion cache.'); }
  },
);

// ── Live SSE feed for the cache fill panel ──────────────────────────────
// Keep a single EventSource alive while Storage & backup is shown and
// the admin overlay is open.  Watching the bar fill in real time as a
// playlist warms the cache is the kind of "I see the system working"
// feedback that turns a passive status display into a live system.
let _cacheStream = null;

function _applyCacheStats(s) {
  // SSE error payloads ({"error": ...}) or malformed frames must not
  // zero the fill bar and render "undefined entries" — ignore anything
  // without real numbers and keep showing the last good stats.
  if (!s || typeof s.total_bytes !== 'number'
        || typeof s.entry_count !== 'number') return;
  const total = s.total_bytes || 0;
  const max   = s.max_bytes   || 0;
  const pct   = max ? Math.min(100, (total / max) * 100) : 0;
  const bar   = document.getElementById('cache-fill-bar-inner');
  const lbl   = document.getElementById('cache-fill-label');
  const pinned = s.pinned_count || 0;
  const pinSuffix = pinned ? `, ${pinned} pinned` : '';
  const valueText =
    `${_fmtBytes(total)} of ${_fmtBytes(max)} used, ` +
    `${Math.round(pct)} percent (${s.entry_count} entries${pinSuffix})`;
  if (bar) {
    bar.style.width = `${pct}%`;
    bar.dataset.fill = pct > 90 ? 'high' : (pct > 70 ? 'mid' : 'low');
    const wrap = document.getElementById('cache-fill-bar');
    if (wrap) {
      wrap.setAttribute('aria-valuenow', String(Math.round(pct)));
      wrap.setAttribute('aria-valuetext', valueText);
    }
  }
  if (lbl) {
    lbl.textContent =
      `${_fmtBytes(total)} used of ${_fmtBytes(max)} (${Math.round(pct)} %) · ` +
      `${s.entry_count} entries${pinSuffix}`;
  }
  const by = s.by_type_bytes || {};
  for (const t of CONV_CACHE_TYPES) {
    const el = document.getElementById(`cache-bytes-${t}`);
    if (el) el.textContent = _fmtBytes(by[t] || 0);
  }
}

function _startCacheStream() {
  if (_cacheStream) return;
  try {
    _cacheStream = new EventSource('/api/admin/cache/conversion/stream', {
      withCredentials: true,
    });
    _cacheStream.onmessage = (ev) => {
      try { _applyCacheStats(JSON.parse(ev.data)); } catch (_) {}
    };
    _cacheStream.onerror = () => {
      // EventSource auto-reconnects on error — close it ourselves only
      // when the panel goes away (handled by _stopCacheStream).  But if
      // it keeps erroring (e.g. server gone), bail out so we don't pin
      // a reconnect loop forever.
      if (_cacheStream && _cacheStream.readyState === EventSource.CLOSED) {
        _cacheStream = null;
      }
    };
  } catch (_) { /* EventSource unsupported — fall back to polling */ }
}

function _stopCacheStream() {
  if (_cacheStream) {
    _cacheStream.close();
    _cacheStream = null;
  }
}

// Expose loadConvCacheStats so the renderer-status loader (and any future
// "panel just opened" caller) can chain it without overwriting function
// declarations.  Window-scoped so a freestanding script tag in index.html
// (or a regression test) can poke it.
window.loadConvCacheStats = loadConvCacheStats;

// The live SSE feed of the conversion cache runs while Settings › Storage &
// backup is shown: _PAGE_LOAD.storage opens it, _showPage (another page) and
// _closeNow (every way out of Settings) close it.

// ── Soundfont Management ─────────────────────────────────────────────────────

// Curated soundfont marketplace (E-16).  Categorised so the UI can
// group by use-case.  Each entry is a one-click install via
// POST /admin/soundfonts/download.  Sizes are approximate (the actual
// download is reported after fetch).
const KNOWN_SOUNDFONTS = [
  // ── General MIDI ──────────────────────────────────────────────────────
  {
    name: "GeneralUser_GS.sf2",
    label: "GeneralUser GS",
    category: "General MIDI",
    description: "Best size/quality ratio. Excellent all-around GM soundfont.",
    size: "30 MB",
    url: "https://www.dropbox.com/s/4x27l49kxcwamp5/GeneralUser_GS_v1.471.sf2?dl=1",
    license: "Free (attribution)",
  },
  {
    name: "FluidR3_GM.sf2",
    label: "FluidR3 GM",
    category: "General MIDI",
    description: "Ships with FluidSynth. Solid general MIDI soundfont.",
    size: "148 MB",
    url: "https://sourceforge.net/projects/pianobooster/files/pianobooster/1.0.0/FluidR3_GM.sf2/download",
    license: "MIT",
  },
  {
    name: "MuseScore_General.sf2",
    label: "MuseScore General",
    category: "General MIDI",
    description: "Highest quality. Rich, natural instrument samples from MuseScore.",
    size: "216 MB",
    url: "https://ftp.osuosl.org/pub/musescore/soundfont/MuseScore_General/MuseScore_General.sf2",
    license: "MIT",
  },
  {
    name: "Timbres_of_Heaven.sf2",
    label: "Timbres of Heaven",
    category: "General MIDI",
    description: "Lush orchestral sounds with excellent pianos and strings.",
    size: "a 299 MB .7z",
    // (the one direct .sf2 copy, archive.org's, is Vorbis-packed "sfpk" — FluidSynth
    // can't read it; its author publishes .7z archives)
    page: "https://midkar.com/SoundFonts/TOH.html",
    how: "Download it from its author's page, unpack the .7z, then Upload the .sf2 here.",
    license: "Free",
  },
  // ── Retro / Game ──────────────────────────────────────────────────────
  {
    name: "TimGM6mb.sf2",
    label: "TimGM6mb",
    category: "Retro & game",
    description: "Tiny GM soundfont (~6 MB). Authentic 'old MIDI' character.",
    size: "6 MB",
    // (MuseScore 1.3's, as the pretty-midi project ships it: musical-artifacts.com
    // refuses downloads by a server)
    url: "https://raw.githubusercontent.com/craffel/pretty-midi/main/pretty_midi/TimGM6mb.sf2",
    license: "GPL",
  },
  {
    name: "SC-55.sf2",
    label: "Roland SC-55 (Patch95)",
    category: "Retro & game",
    description: "Roland Sound Canvas SC-55 emulation — the '90s MIDI sound.",
    size: "32 MB",
    page: "https://musical-artifacts.com/artifacts/2986",
    how: "Its site lets only a browser download it: download it there, then Upload it here.",
    license: "Free (non-commercial)",
  },
  // ── Piano ─────────────────────────────────────────────────────────────
  {
    name: "Salamander_Grand_Piano.sf2",
    label: "Salamander Grand Piano",
    category: "Piano",
    description: "High-quality Yamaha C5 grand piano samples by Alexander Holm.",
    size: "120 MB",
    page: "https://musical-artifacts.com/artifacts/1281",
    how: "Its site lets only a browser download it: download it there, then Upload it here (FreePats has a 1.3 GB version).",
    license: "CC-BY",
  },
];

async function loadSoundfonts() {
  const list = document.getElementById('admin-sf-list');
  list.innerHTML = '<span style="color:var(--text2);font-size:12px">Loading...</span>';

  try {
    const res = await api('/admin/soundfonts');
    const { soundfonts, active, missing } = await res.json();
    list.innerHTML = '';
    if (missing) {
      const note = document.createElement('div');
      note.className = 'admin-hint sf-missing-note';
      note.setAttribute('role', 'status');
      note.textContent = `The chosen SoundFont can't be found at ${missing}. MIDI tunes won't play `
        + 'until its drive is back, or you choose another SoundFont below.';
      list.appendChild(note);
    }

    if (!soundfonts.length) {
      list.insertAdjacentHTML('beforeend', '<span style="color:var(--text2);font-size:12px">No soundfonts installed.</span>');
    } else {
      soundfonts.forEach(sf => {
        const row = document.createElement('div');
        row.className = 'admin-sf-row' + (sf.active ? ' sf-active' : '');

        row.innerHTML = `
          <button class="sf-select-btn${sf.active ? ' sf-selected' : ''}"
                  title="${sf.active ? 'Active' : 'Click to activate'}">${sf.active ? '\u25C9' : '\u25CB'}</button>
          <span class="sf-name">${esc(sf.name)}</span>
          <span class="sf-size">${formatSize(sf.size)}</span>
          <button class="btn-danger sf-delete" title="Delete">\u00d7</button>`;

        row.querySelector('.sf-select-btn').addEventListener('click', () => setActiveSoundfont(sf.name));
        row.querySelector('.sf-delete').addEventListener('click', () => deleteSoundfont(sf.name, sf.active));
        list.appendChild(row);
      });
    }

    // Update known soundfonts list (mark already-installed ones)
    renderKnownSoundfonts(soundfonts.map(s => s.name));
  } catch {
    list.innerHTML = '<span style="color:#e55;font-size:12px">Failed to load soundfonts.</span>';
  }
}

function renderKnownSoundfonts(installedNames) {
  const container = document.getElementById('admin-sf-known-list');
  container.innerHTML = '';
  // Group by category so users can scan the marketplace by use-case
  // (General MIDI / Retro / Piano).  Entries without a category land
  // under "Other" to keep older catalog rows compatible.
  const groups = new Map();
  for (const sf of KNOWN_SOUNDFONTS) {
    const cat = sf.category || 'Other';
    if (!groups.has(cat)) groups.set(cat, []);
    groups.get(cat).push(sf);
  }
  for (const [cat, items] of groups) {
    const hdr = document.createElement('div');
    hdr.className = 'sf-known-cat-hdr';
    hdr.textContent = cat;
    container.appendChild(hdr);
    items.forEach(sf => {
      const installed = installedNames.includes(sf.name);
      const row = document.createElement('div');
      row.className = 'sf-known-row';
      // (a SoundFont whose site lets only a browser download it: a link to that
      // page and how to add it — Upload — in place of the Download button)
      const manual = !sf.url && !!sf.page;
      row.innerHTML = `
        <div class="sf-known-info">
          <span class="sf-known-label">${esc(sf.label)}</span>
          <span class="sf-known-desc">${esc(sf.description)}${manual && sf.how ? ' ' + esc(sf.how) : ''}</span>
          <span class="sf-known-meta">${esc(sf.size)} &middot; ${esc(sf.license)}</span>
        </div>
        ${manual && !installed
          ? `<a class="sf-known-btn" href="${esc(sf.page)}" target="_blank" rel="noopener noreferrer">\u2197 Get it</a>`
          : `<button class="sf-known-btn${installed ? ' sf-known-installed' : ''}"
                ${installed ? 'disabled' : ''}
                data-name="${esc(sf.name)}"
                data-url="${esc(sf.url)}">${installed ? '\u2713 Installed' : '\u2193 Download'}</button>`}`;
      if (!installed && !manual) {
        row.querySelector('.sf-known-btn').addEventListener('click', () => {
          downloadKnownSoundfont(sf.name, sf.url, row.querySelector('.sf-known-btn'));
        });
      }
      container.appendChild(row);
    });
  }
}

async function setActiveSoundfont(name) {
  showMsg('admin-sf-msg', '');
  try {
    const res = await api('/admin/soundfonts/active', {
      method: 'POST',
      body: JSON.stringify({ name }),
    });
    if (!res.ok) {
      const d = await res.json().catch(() => ({}));
      showMsg('admin-sf-msg', d.detail || 'Failed to set active soundfont.', 'err');
      return;
    }
    showMsg('admin-sf-msg', `Active soundfont set to ${name}.`, 'ok');
    await loadSoundfonts();
  } catch {
    showMsg('admin-sf-msg', 'Network error.', 'err');
  }
}

async function deleteSoundfont(name, isActive = false) {
  // Deleting the active soundfont silently broke MIDI playback for the user
  // until they noticed and re-picked one — make the consequence explicit.
  const prompt = isActive
    ? `Delete the active soundfont "${name}"?\n\nMIDI playback will be unavailable until another soundfont is selected.`
    : `Delete soundfont "${name}"?`;
  const ok = await styledConfirm(prompt, { title: 'Delete soundfont', okLabel: 'Delete' });
  if (!ok) return;
  showMsg('admin-sf-msg', '');
  try {
    const res = await api(`/admin/soundfonts/${encodeURIComponent(name)}`, {
      method: 'DELETE',
    });
    if (!res.ok) {
      const d = await res.json().catch(() => ({}));
      showMsg('admin-sf-msg', d.detail || 'Delete failed.', 'err');
      return;
    }
    showMsg('admin-sf-msg', `Deleted ${name}.`, 'ok');
    await loadSoundfonts();
  } catch {
    showMsg('admin-sf-msg', 'Network error.', 'err');
  }
}

async function uploadSoundfont(file) {
  // Check whether an upload would silently overwrite an existing soundfont
  // and ask first — otherwise users lose customised fonts to a same-name
  // upload with no warning.
  try {
    const listRes = await api('/admin/soundfonts');
    if (listRes.ok) {
      const { soundfonts = [] } = await listRes.json();
      // Case-insensitive: APFS and exFAT are case-insensitive by default on
      // macOS, so "MyFont.sf2" silently replaces "myfont.sf2".
      const uploadName = file.name.toLowerCase();
      if (soundfonts.some(s => (s.name || '').toLowerCase() === uploadName)) {
        const ok = await styledConfirm(
          `A soundfont named "${file.name}" already exists.  Replace it?`,
          { title: 'Replace soundfont', okLabel: 'Replace' },
        );
        if (!ok) return;
      }
    }
  } catch {
    // List check is best-effort — proceed with the upload either way.
  }
  showMsg('admin-sf-msg', `Uploading ${file.name}...`, 'info');
  const formData = new FormData();
  formData.append('file', file);
  try {
    const res = await api('/admin/soundfonts/upload', {
      method: 'POST',
      body: formData,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      showMsg('admin-sf-msg', data.detail || 'Upload failed.', 'err');
      return;
    }
    showMsg('admin-sf-msg', `Uploaded ${data.name} (${formatSize(data.size)}).`, 'ok');
    await loadSoundfonts();
  } catch {
    showMsg('admin-sf-msg', 'Network error.', 'err');
  }
}

async function downloadKnownSoundfont(name, url, btn) {
  const orig = btn.textContent;
  btn.textContent = 'Downloading\u2026';
  btn.disabled = true;
  showMsg('admin-sf-msg', `Downloading ${name}... This may take a while.`, 'info');

  try {
    const res = await api('/admin/soundfonts/download', {
      method: 'POST',
      body: JSON.stringify({ name, url }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      showMsg('admin-sf-msg', data.detail || 'Download failed.', 'err');
      btn.textContent = orig;
      btn.disabled = false;
      return;
    }
    showMsg('admin-sf-msg', `Downloaded ${data.name} (${formatSize(data.size)}).`, 'ok');
    btn.textContent = '\u2713 Installed';
    btn.classList.add('sf-known-installed');
    await loadSoundfonts();
  } catch {
    showMsg('admin-sf-msg', 'Network error.', 'err');
    btn.textContent = orig;
    btn.disabled = false;
  }
}

// Wire up upload button
document.getElementById('btn-sf-upload').addEventListener('click', () => {
  document.getElementById('sf-upload-file').click();
});
document.getElementById('sf-upload-file').addEventListener('change', (e) => {
  const file = e.target.files[0];
  if (file) uploadSoundfont(file);
  e.target.value = '';
});

function formatSize(bytes) {
  if (typeof bytes !== 'number' || bytes === 0) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB'];
  let i = 0;
  let size = bytes;
  while (size >= 1024 && i < units.length - 1) { size /= 1024; i++; }
  return size.toFixed(i > 0 ? 1 : 0) + ' ' + units[i];
}

// ── Alias Dialog ─────────────────────────────────────────────────────────────

const aliasInput  = document.getElementById('alias-dialog-input');
let _aliasPath = '';

function openAliasDialog(path, current) {
  _aliasPath = path;
  // Hide all other dialogs, show alias dialog
  _hideAllDialogs();
  aliasDialog.classList.remove('hidden');
  overlay.classList.remove('hidden');
  document.getElementById('alias-dialog-path').textContent = path;
  aliasInput.value = current;
  setTimeout(() => aliasInput.focus(), 50);
}

function closeAliasDialog() {
  aliasDialog.classList.add('hidden');
  adminPanel.classList.remove('hidden');
}

document.getElementById('btn-alias-cancel').addEventListener('click', (e) => {
  e.stopPropagation();
  closeAliasDialog();
});
document.getElementById('btn-alias-save').addEventListener('click', (e) => {
  e.stopPropagation();
  saveAlias();
});
aliasInput.addEventListener('keydown', (e) => {
  if (e.key === 'Enter') saveAlias();
  // (stopped here: the document's Escape would close Settings as well)
  if (e.key === 'Escape') { e.stopPropagation(); closeAliasDialog(); }
});

async function saveAlias() {
  const newAlias = aliasInput.value.trim();
  closeAliasDialog();
  await api('/admin/dirs/alias', {
    method: 'PATCH',
    body: JSON.stringify({ path: _aliasPath, alias: newAlias }),
  });
  document.dispatchEvent(new CustomEvent('soniqboom:dirs-changed'));
  loadDirs();
}

// ── Utils ─────────────────────────────────────────────────────────────────────


function showMsg(id, text, type = 'ok') {
  const el = document.getElementById(id);
  if (!el) return;
  if (!text) { el.style.display = 'none'; return; }
  el.className = `admin-msg ${type}`;
  el.textContent = text;
  el.style.display = 'block';
  // Make every status surface announcable to screen readers.  ``role="alert"``
  // for errors triggers immediate announcement; ``polite`` for success
  // waits for the user to be idle so it doesn't interrupt mid-task (WCAG 4.1.3).
  el.setAttribute('role', type === 'err' ? 'alert' : 'status');
  el.setAttribute('aria-live', type === 'err' ? 'assertive' : 'polite');
}

// ── Disk Usage ──────────────────────────────────────────────────────────────

async function loadDiskUsage() {
  // Show loading state
  document.getElementById('disk-data').textContent = '...';
  document.getElementById('disk-art').textContent = '...';
  document.getElementById('disk-sf').textContent = '...';
  document.getElementById('disk-remote').textContent = '...';
  try {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 15000);
    const res = await api('/admin/disk-usage', { signal: controller.signal });
    clearTimeout(timer);
    const d = await res.json();
    const fmt = (v) => (v == null || v < 0) ? 'N/A' : formatSize(v);
    document.getElementById('disk-data').textContent = fmt(d.data_dir);
    document.getElementById('disk-art').textContent = fmt(d.art_cache);
    document.getElementById('disk-sf').textContent = fmt(d.soundfonts);
    // Remote cache: show usage vs limit
    const rcEl = document.getElementById('disk-remote');
    if (d.remote_cache != null && d.remote_cache >= 0) {
      const used = formatSize(d.remote_cache);
      const limit = formatSize((d.remote_cache_max_mb || 2048) * 1024 * 1024);
      rcEl.textContent = `${used} / ${limit}`;
    } else {
      rcEl.textContent = '—';
    }
  } catch {
    document.getElementById('disk-data').textContent = '—';
    document.getElementById('disk-art').textContent = '—';
    document.getElementById('disk-sf').textContent = '—';
    document.getElementById('disk-remote').textContent = '—';
  }
}

// ── Cache Management ────────────────────────────────────────────────────────

document.getElementById('btn-clear-art-cache')?.addEventListener('click', async () => {
  const ok = await styledConfirm(
    'Clear all cached artwork? Thumbnails will be regenerated on demand.',
    { title: 'Clear art cache', okLabel: 'Clear' }
  );
  if (!ok) return;
  showMsg('admin-cache-msg', 'Clearing art cache...', 'info');
  try {
    const res = await api('/admin/cache/clear-art', { method: 'POST' });
    const d = await res.json();
    // Backend now keeps going past per-file failures and reports the count.
    // Surface partial-failure cases instead of pretending everything cleared.
    const failed = d.failed || 0;
    if (failed) {
      const sample = (d.failed_samples || []).slice(0, 3).join('; ');
      showMsg(
        'admin-cache-msg',
        `Cleared ${d.cleared} files. ${failed} could not be removed${sample ? ` (e.g. ${sample})` : ''}.`,
        'warn',
      );
    } else {
      showMsg('admin-cache-msg', `Cleared ${d.cleared} files.`, 'ok');
    }
    loadDiskUsage();
  } catch { showMsg('admin-cache-msg', 'Error clearing cache.', 'err'); }
});

document.getElementById('btn-clear-waveforms')?.addEventListener('click', async () => {
  const ok = await styledConfirm(
    'Clear all waveform data? Waveforms will be regenerated on next scan.',
    { title: 'Clear waveforms', okLabel: 'Clear' }
  );
  if (!ok) return;
  showMsg('admin-cache-msg', 'Clearing waveforms...', 'info');
  try {
    const res = await api('/admin/cache/clear-waveforms', { method: 'POST' });
    const d = await res.json();
    showMsg('admin-cache-msg', `Cleared ${d.cleared} waveforms.`, 'ok');
    loadDiskUsage();
  } catch { showMsg('admin-cache-msg', 'Error clearing waveforms.', 'err'); }
});

document.getElementById('btn-clear-agg-cache')?.addEventListener('click', async () => {
  try {
    await api('/admin/cache/clear-aggregations', { method: 'POST' });
    showMsg('admin-cache-msg', 'Aggregation cache cleared.', 'ok');
  } catch { showMsg('admin-cache-msg', 'Error.', 'err'); }
});

document.getElementById('btn-clear-remote-cache')?.addEventListener('click', async () => {
  const ok = await styledConfirm(
    'Clear all cached remote audio files? Playback of remote tracks will require re-downloading.',
    { title: 'Clear remote cache', okLabel: 'Clear' }
  );
  if (!ok) return;
  showMsg('admin-cache-msg', 'Clearing remote cache...', 'info');
  try {
    const res = await api('/admin/cache/clear-remote', { method: 'POST' });
    const d = await res.json();
    showMsg('admin-cache-msg', `Cleared ${d.cleared} cached files.`, 'ok');
    loadDiskUsage();
  } catch { showMsg('admin-cache-msg', 'Error clearing remote cache.', 'err'); }
});

document.getElementById('btn-clear-zip-extract')?.addEventListener('click', async () => {
  const ok = await styledConfirm(
    'Clear extracted-from-ZIP audio files? Tracks inside archives will be re-extracted on next play. Files currently streaming are kept until playback ends.',
    { title: 'Clear ZIP Extract Cache', okLabel: 'Clear' }
  );
  if (!ok) return;
  showMsg('admin-cache-msg', 'Clearing ZIP extract cache...', 'info');
  try {
    const res = await api('/admin/cache/clear-zip-extract', { method: 'POST' });
    const d = await res.json();
    const deferred = d.deferred ? `, ${d.deferred} deferred (in use)` : '';
    const failed = d.failed ? `, ${d.failed} failed` : '';
    showMsg('admin-cache-msg', `Cleared ${d.cleared} extracted files${deferred}${failed}.`, 'ok');
    loadDiskUsage();
  } catch { showMsg('admin-cache-msg', 'Error clearing ZIP extract cache.', 'err'); }
});

document.getElementById('btn-clear-lyrics-cache')?.addEventListener('click', async () => {
  showMsg('admin-cache-msg', 'Clearing lyrics cache...', 'info');
  try {
    const res = await api('/admin/cache/clear-lyrics', { method: 'POST' });
    const d = await res.json();
    showMsg('admin-cache-msg', `Cleared ${d.cleared} cached lyrics.`, 'ok');
    const countEl = document.getElementById('lyrics-cache-count');
    if (countEl) countEl.textContent = '';
  } catch { showMsg('admin-cache-msg', 'Error clearing lyrics cache.', 'err'); }
});

// "Save fetched lyrics to files" lives on the Metadata page and saves on toggle
// (no separate Save button there), so persist immediately on change.
document.getElementById('setting-lyrics-writeback')?.addEventListener('change', async (e) => {
  try {
    await api('/admin/settings', {
      method: 'PUT',
      body: JSON.stringify({ lyrics_writeback: !!e.target.checked }),
    });
    showMsg('md-lyrics-msg', e.target.checked
      ? 'On — lyrics found online will be saved into local files that have none.'
      : 'Off — files are not modified.', 'ok');
  } catch {
    showMsg('md-lyrics-msg', 'Could not save the setting.', 'err');
  }
});

// ── Discogs token (Metadata) ─────────────────────────────────────────────
// The server never sends the token back: the status line says whether one is
// saved (and its last four characters).  Test checks the typed token, else
// the saved one, with Discogs.

let _discogsBusy = false;

function _discogsButtons(state) {
  const env = !!(state && state.from_env);
  for (const id of ['setting-discogs-token', 'btn-discogs-save', 'btn-discogs-remove']) {
    const el = document.getElementById(id);
    if (el) el.disabled = env || (id === 'btn-discogs-remove' && !(state && state.set));
  }
}

// One Discogs request at a time; the clicked button keeps keyboard focus.
async function _discogsRun(btn, fn) {
  if (_discogsBusy) return;
  _discogsBusy = true;
  btn?.setAttribute('aria-busy', 'true');
  try { await fn(); } finally {
    _discogsBusy = false;
    btn?.removeAttribute('aria-busy');
  }
}

let _discogsState = null;

function _showDiscogsState(state) {
  _discogsState = state;
  const el = document.getElementById('md-discogs-status');
  if (!el) return;
  if (!state) { el.textContent = 'Status: —'; return; }
  let text;
  if (state.from_env) {
    text = state.set
      ? `Status: SONIQBOOM_DISCOGS_TOKEN sets the token${state.ends_with ? ` (ending in ${state.ends_with})` : ''} — change it there.`
      : 'Status: SONIQBOOM_DISCOGS_TOKEN is set but empty — change it there.';
  } else {
    text = state.set
      ? `Status: a token is saved${state.ends_with ? ` (ending in ${state.ends_with})` : ''}.`
      : 'Status: no token — covers are looked up on MusicBrainz only.';
  }
  if (state.offline) text += ' Offline mode is on: no cover is looked up online.';
  else if (state.lookup_off) text += ' Radio cover lookups are off ("radio_art_lookup": false in SoniqBoom.conf).';
  el.textContent = text;
  _discogsButtons(state);
}

async function loadDiscogsStatus() {
  try {
    const res = await api('/admin/discogs');
    _showDiscogsState(await res.json());
  } catch {
    _showDiscogsState(null);
  }
}

// Save the typed Discogs token: true when the server took it (the field
// empties; the status line shows its last four characters).
async function _saveDiscogs() {
  let ok = false;
  await _discogsRun(document.getElementById('btn-discogs-save'), async () => {
    const input = document.getElementById('setting-discogs-token');
    const token = (input?.value || '').trim();
    if (!token) { showMsg('md-discogs-msg', 'Paste a token first.', 'err'); return; }
    try {
      const res = await api('/admin/discogs', { method: 'PUT', body: JSON.stringify({ token }) });
      _showDiscogsState(await res.json());
      if (input) input.value = '';
      showMsg('md-discogs-msg', 'Saved — Discogs is asked first for the covers of songs not found yet.', 'ok');
      ok = true;
    } catch (e) {
      showMsg('md-discogs-msg', _apiErrText(e, 'Could not save the token.'), 'err');
    }
  });
  return ok;
}
document.getElementById('btn-discogs-save')?.addEventListener('click', () => _saveForm('discogs'));

document.getElementById('btn-discogs-remove')?.addEventListener('click', (ev) => _discogsRun(ev.currentTarget, async () => {
  try {
    const res = await api('/admin/discogs', { method: 'PUT', body: JSON.stringify({ token: '' }) });
    _showDiscogsState(await res.json());
    showMsg('md-discogs-msg', 'Removed — Discogs is no longer asked.', 'ok');
    document.getElementById('setting-discogs-token')?.focus();
  } catch (e) {
    showMsg('md-discogs-msg', _apiErrText(e, 'Could not remove the token.'), 'err');
  }
}));

document.getElementById('btn-discogs-test')?.addEventListener('click', (ev) => _discogsRun(ev.currentTarget, async () => {
  const token = (document.getElementById('setting-discogs-token')?.value || '').trim();
  if (!token && !(_discogsState && _discogsState.set)) {
    showMsg('md-discogs-msg', 'Paste a token to test it.', 'err');
    return;
  }
  showMsg('md-discogs-msg', 'Checking with Discogs…', 'ok');
  try {
    const res = await api('/admin/discogs/test', { method: 'POST', body: JSON.stringify({ token }) });
    const r = await res.json();
    const which = token ? 'The token you typed' : 'The saved token';
    showMsg('md-discogs-msg', r.ok
      ? `${which} works — Discogs account ${r.username}.`
      : `${which} doesn't work: ${r.error || 'unknown error'}`, r.ok ? 'ok' : 'err');
  } catch (e) {
    showMsg('md-discogs-msg', _apiErrText(e, 'Could not test the token.'), 'err');
  }
}));

// ── IGDB credentials (Metadata) ──────────────────────────────────────────
// A Twitch application's client id and secret; the server sends the id back,
// never the secret.  Test asks Twitch for a token with the typed pair, else
// the saved one.

let _igdbState = null;

function _showIgdbState(state) {
  _igdbState = state;
  const el = document.getElementById('md-igdb-status');
  if (!el) return;
  if (!state) { el.textContent = 'Status: —'; return; }
  let text;
  if (state.from_env) text = 'Status: SONIQBOOM_IGDB_CLIENT_ID / _SECRET set the credentials — change them there.';
  else if (state.set) text = `Status: saved (client id ${state.client_id}). Game covers are looked up when a track plays or its Track Info opens.`;
  else text = 'Status: not set — retro tracks show a drawn cover when they have none.';
  if (state.offline) text += ' Offline mode is on: nothing is looked up.';
  el.textContent = text;
  for (const id of ['setting-igdb-client-id', 'setting-igdb-client-secret', 'btn-igdb-save', 'btn-igdb-remove']) {
    const b = document.getElementById(id);
    if (b) b.disabled = !!state.from_env || (id === 'btn-igdb-remove' && !state.set);
  }
}

async function loadIgdbStatus() {
  try {
    const res = await api('/admin/igdb');
    _showIgdbState(await res.json());
  } catch {
    _showIgdbState(null);
  }
}

function _igdbTyped() {
  return {
    client_id: (document.getElementById('setting-igdb-client-id')?.value || '').trim(),
    client_secret: (document.getElementById('setting-igdb-client-secret')?.value || '').trim(),
  };
}

// Save the typed IGDB client id and secret: true when the server took them.
async function _saveIgdb() {
  let ok = false;
  await _discogsRun(document.getElementById('btn-igdb-save'), async () => {
    const typed = _igdbTyped();
    if (!typed.client_id || !typed.client_secret) { showMsg('md-igdb-msg', 'Paste the client id and a client secret first.', 'err'); return; }
    try {
      const res = await api('/admin/igdb', { method: 'PUT', body: JSON.stringify(typed) });
      _showIgdbState(await res.json());
      const sec = document.getElementById('setting-igdb-client-secret');
      if (sec) sec.value = '';
      showMsg('md-igdb-msg', 'Saved — game covers are looked up from the next play or Track Info.', 'ok');
      ok = true;
    } catch (e) {
      showMsg('md-igdb-msg', _apiErrText(e, 'Could not save the credentials.'), 'err');
    }
  });
  return ok;
}
document.getElementById('btn-igdb-save')?.addEventListener('click', () => _saveForm('igdb'));

document.getElementById('btn-igdb-remove')?.addEventListener('click', (ev) => _discogsRun(ev.currentTarget, async () => {
  try {
    const res = await api('/admin/igdb', { method: 'PUT', body: JSON.stringify({ client_id: '', client_secret: '' }) });
    _showIgdbState(await res.json());
    showMsg('md-igdb-msg', 'Removed — IGDB is no longer asked.', 'ok');
    document.getElementById('setting-igdb-client-id')?.focus();
  } catch (e) {
    showMsg('md-igdb-msg', _apiErrText(e, 'Could not remove the credentials.'), 'err');
  }
}));

document.getElementById('btn-igdb-test')?.addEventListener('click', (ev) => _discogsRun(ev.currentTarget, async () => {
  const typed = _igdbTyped();
  if (!(typed.client_id && typed.client_secret) && !(_igdbState && _igdbState.set)) {
    showMsg('md-igdb-msg', 'Paste a client id and secret to test them.', 'err');
    return;
  }
  showMsg('md-igdb-msg', 'Checking with Twitch…', 'ok');
  try {
    const res = await api('/admin/igdb/test', { method: 'POST', body: JSON.stringify(typed) });
    const r = await res.json();
    const which = typed.client_id && typed.client_secret ? 'The credentials you typed' : 'The saved credentials';
    showMsg('md-igdb-msg', r.ok ? `${which} work.` : `${which} don't work: ${r.error || 'unknown error'}`, r.ok ? 'ok' : 'err');
  } catch (e) {
    showMsg('md-igdb-msg', _apiErrText(e, 'Could not test the credentials.'), 'err');
  }
}));

// Server toggles that save as soon as they change (they sit away from the
// Settings grid's Save button).  Each checkbox ships ``disabled`` and is enabled
// by loadSettings only once the server has told us its real value, so a failed
// load can never post the HTML default.  ``pending``: message while the request
// runs (default "Saving…"); ``describe(on, r)``: the success message, from the
// PUT's JSON result; ``done()``: called after the request, whatever its outcome
// (e.g. to re-read a status line).  While one request is in flight further clicks are undone
// (``aria-disabled`` dims the box but keeps focus on it).  If the request fails,
// the stored value is read back rather than assumed: the server may have saved
// the choice and only lost contact during a long album pass.
function _bindServerToggle(id, key, msgId, { describe, pending, done } = {}) {
  const cb = document.getElementById(id);
  if (!cb) return;
  let inFlight = false;
  cb.addEventListener('change', async () => {
    const on = cb.checked;
    if (inFlight) { cb.checked = !on; return; }   // one request at a time; keeps focus
    inFlight = true;
    cb.setAttribute('aria-busy', 'true');
    cb.setAttribute('aria-disabled', 'true');
    showMsg(msgId, pending ? pending(on) : 'Saving\u2026', 'info');
    try {
      const res = await _putSettings({ [key]: on });   // (one PUT at a time, as the System rows')
      const r = await res.json().catch(() => ({}));
      if (r.album_pass_error) {
        // The choice itself was saved; only the pass failed.
        showMsg(msgId, `${on ? 'On' : 'Off'} \u2014 saved, but applying it failed: ${r.album_pass_error}`, 'err');
      } else if (r.started === true) {
        // The server runs the album pass in the background.
        showMsg(msgId, `${on ? 'On' : 'Off'} \u2014 saved; updating albums in the background\u2026`, 'info');
      } else {
        showMsg(msgId, describe ? describe(on, r) : `${on ? 'On' : 'Off'} \u2014 saved.`, 'ok');
      }
      // Albums changed on the server: the open library view refreshes (app.js).
      // Every track written — albums and game names alike.
      const changed = (Number(r.folder_tracks_updated) || 0) + (Number(r.modland_tracks_updated) || 0)
        + (Number(r.archive_tracks_updated) || 0) + (Number(r.genre_tracks_updated) || 0);
      if (changed > 0) document.dispatchEvent(new CustomEvent('soniqboom:library-changed'));
    } catch (err) {
      // Show what the server actually stored, not what we hoped.
      let stored = null;
      try {
        const st = await (await api('/admin/settings')).json();
        if (typeof st[key] === 'boolean') stored = st[key];
      } catch { /* still unreachable */ }
      cb.checked = stored === null ? !on : stored;
      if (stored === on) {
        showMsg(msgId, `${on ? 'On' : 'Off'} \u2014 saved, but the page lost contact while the server was applying it. Reopen Settings later to see the result.`, 'err');
      } else {
        showMsg(msgId, `Could not save the setting: ${err.message}`, 'err');
      }
    } finally {
      inFlight = false;
      cb.removeAttribute('aria-busy');
      cb.removeAttribute('aria-disabled');
      if (done) done();
    }
  });
}
const _fmtCount = v => Number(v || 0).toLocaleString();
// Metadata — the retro-album options.  The server acts on a change at once:
// ON fills empty albums now, OFF removes only the albums that option added
// (never a tag or a hand edit).
_bindServerToggle('setting-retro-album-folder', 'retro_album_from_folder', 'md-retro-album-msg', {
  pending: on => on ? 'Saving \u2014 filling albums\u2026' : 'Saving \u2014 removing the albums it added\u2026',
  describe: (on, r) => {
    if (on && 'folder_albums_filled' in r) return `On \u2014 ${_fmtCount(r.folder_albums_filled)} retro track(s) got an album from their folder name.`;
    if (!on && 'folder_albums_reverted' in r) return `Off \u2014 removed ${_fmtCount(r.folder_albums_reverted)} folder-name album(s).`;
    return on ? 'On.' : 'Off.';                      // value was already set
  },
});
_bindServerToggle('setting-modland-filename-game', 'modland_filename_game', 'admin-scene-msg', {
  pending: on => on ? 'Saving \u2014 filling albums\u2026' : 'Saving \u2014 removing the albums it added\u2026',
  describe: (on, r) => {
    if (!on) return 'modland_albums_reverted' in r
      ? `Off \u2014 removed ${_fmtCount(r.modland_albums_reverted)} album(s) guessed from Modland file names.`
      : 'Off.';
    if ('modland_albums_filled' in r) return `On \u2014 Modland index applied: ${_fmtCount(r.modland_albums_filled)} album(s) filled or updated.`;
    return 'On \u2014 used the next time you apply the Modland index.';
  },
});
_bindServerToggle('setting-game-from-archive', 'game_from_archive_name', 'md-game-titles-msg', {
  pending: on => on ? 'Saving \u2014 naming games from archive names\u2026' : 'Saving \u2014 removing the names it added\u2026',
  describe: (on, r) => {
    if ('archive_tracks_updated' in r) {
      return on
        ? `On \u2014 ${_gtNamedText(r.archive_games_primary, r.archive_games_named)}.`
        : `Off \u2014 removed ${_fmtCount(r.archive_tracks_updated)} game name(s) taken from archive names.`;
    }
    return on ? 'On.' : 'Off.';                      // value was already set
  },
  done: () => loadGameTitlesStatus(),
});
_bindServerToggle('setting-genre-names', 'genre_names_in_genres', 'md-genre-names-msg', {
  pending: on => on ? 'Saving \u2014 adding game and group names to the genres\u2026'
                    : 'Saving \u2014 removing game and group names from the genres\u2026',
  describe: (on, r) => ('genre_tracks_updated' in r)
    ? `${on ? 'On' : 'Off'} \u2014 genres of ${_fmtCount(r.genre_tracks_updated)} retro track(s) updated.`
    : (on ? 'On.' : 'Off.'),
});
// Renderers — Playback preparation.
_bindServerToggle('setting-render-prewarm', 'render_prewarm', 'admin-playprep-msg', {
  describe: on => on
    ? 'On \u2014 the next retro or Amiga track is prepared while the current one plays.'
    : 'Off \u2014 retro and Amiga tracks are rendered when they start; Amiga, HVL, SC68 and PSF tracks show their length once they have played.',
});
_bindServerToggle('setting-uade-vu-meters', 'uade_vu_meters', 'admin-playprep-msg', {
  describe: on => on
    ? 'On \u2014 new Amiga tracks get per-voice meters shortly after they start.'
    : 'Off \u2014 new Amiga tracks show the spectrum meter.',
});
// Services — Subsonic options.
_bindServerToggle('setting-subsonic-folder-albums', 'subsonic_folder_albums', 'subsonic-folder-albums-msg', {
  describe: on => on
    ? 'On \u2014 Subsonic apps list album-less tracks as albums named after their folder.'
    : 'Off \u2014 album-less tracks are reached by browsing folders in Subsonic apps.',
});

// Metadata — re-read the game name from SPC / NSF / GBS / VGM headers into
// the album, and the GAME tag of other music files into the game
// (POST /admin/metadata/backfill-game-albums).  It runs on the shared repair
// task (progress ``kind: "game-names"``): progress arrives as
// ``soniqboom:repair-progress`` (app.js, from the WebSocket), with a slow
// repair-status poll in case the socket is down; a game-name run already going
// (started automatically, in another tab, or before a reload) is picked up
// when the panel opens (_syncGameTagStatus) or its progress arrives.  Cancel
// stops it after the current file (POST /admin/metadata/repair-cancel).
let _syncGameTagStatus = null;
(function _wireGameTagBackfill() {
  const btn = document.getElementById('btn-md-game-tags');
  if (!btn) return;
  const btnCancel = document.getElementById('btn-md-game-tags-cancel');
  const chkRemote = document.getElementById('md-game-tags-remote');
  const MSG = 'md-game-tags-msg';
  let watching = false, poll = null, deferred = 0, refused = false;
  const skipped = () => deferred
    ? ` ${_fmtCount(deferred)} file(s) in a music folder that is offline were skipped.` : '';
  const setRunning = (on) => {
    btn.disabled = on;
    if (btnCancel) { btnCancel.style.display = on ? '' : 'none'; btnCancel.disabled = !on; }
  };
  const finish = (p) => {
    watching = false;
    clearInterval(poll); poll = null;
    setRunning(false);
    if (p && p.finished_at) {
      if (Number(p.repaired) > 0) document.dispatchEvent(new CustomEvent('soniqboom:library-changed'));
      const errs = p.errors ? `; ${_fmtCount(p.errors)} could not be read` : '';
      showMsg(MSG, `${p.cancelled ? 'Cancelled' : 'Done'} \u2014 updated ${_fmtCount(p.repaired)} of ${_fmtCount(p.processed)} file(s)${errs}.${skipped()}`,
              p.errors || deferred ? 'warn' : 'ok');
    } else {
      showMsg(MSG, '');
    }
  };
  const onProgress = (p) => {
    if (!watching || !p) return;
    // Another kind of run on the shared task: the one followed has ended
    // (its last event was missed) — stop, never show or cancel that one.
    if (p.kind && p.kind !== 'game-names') { finish(null); return; }
    if (p.running) showMsg(MSG, `Reading ${_fmtCount(p.processed)} / ${_fmtCount(p.total)} file(s)\u2026`, 'info');
    else finish(p);
  };
  // Follow the running game-name task (idempotent; admins only — the status
  // endpoint is admin-only).  A refused poll (signed out, role changed) ends
  // the watch instead of polling until a reload.
  const adopt = () => {
    if (watching || refused || !Auth.isAdmin) return;
    watching = true;
    setRunning(true);
    poll = setInterval(async () => {
      try { onProgress(await (await api('/admin/metadata/repair-status')).json()); }
      catch (err) {
        if (err.status === 401 || err.status === 403) { refused = true; finish(null); }
      }
    }, 3000);
  };
  window.addEventListener('soniqboom:repair-progress', (ev) => {
    const p = ev.detail;
    if (p && p.running && p.kind === 'game-names' && !watching) { deferred = 0; adopt(); }
    onProgress(p);
  });
  _syncGameTagStatus = async () => {
    if (!Auth.isAdmin) return;
    refused = false;                                // opening the panel re-checks
    try {
      const p = await (await api('/admin/metadata/repair-status')).json();
      if (p && p.running && p.kind === 'game-names') {
        if (!watching) { deferred = 0; adopt(); }
        onProgress(p);
      }
    } catch { /* the panel still works; the next progress event adopts the run */ }
  };
  btn.addEventListener('click', async () => {
    refused = false;                                // the admin is here, clicking
    setRunning(true);
    if (btnCancel) btnCancel.disabled = true;      // enabled once the run started
    try {
      const r = await (await api('/admin/metadata/backfill-game-albums', {
        method: 'POST',
        body: JSON.stringify({ include_remote: chkRemote ? chkRemote.checked : true }),
      })).json();
      deferred = Number(r.deferred) || 0;
      if (!r.total) {
        setRunning(false);
        showMsg(MSG, `Nothing to read.${skipped()}`, deferred ? 'warn' : 'ok');
        return;
      }
      adopt();
      if (btnCancel) btnCancel.disabled = false;
      showMsg(MSG, `Reading ${_fmtCount(r.total)} file(s)\u2026`, 'info');
    } catch (err) {
      if (!watching) setRunning(false);          // (a run it already follows stays shown)
      // A 409 names its cause (a run going, or the last one still finishing).
      showMsg(MSG, err.status === 409
        ? (err.message || 'Another repair or backfill is running \u2014 try again when it has finished.')
        : `Could not start: ${err.message}`, 'err');
    }
  });
  if (btnCancel) btnCancel.addEventListener('click', async () => {
    btnCancel.disabled = true;
    try {
      await api('/admin/metadata/repair-cancel', { method: 'POST' });
      showMsg(MSG, 'Cancelling \u2014 finishing the current file\u2026', 'warn');
    } catch (err) {
      btnCancel.disabled = false;
      showMsg(MSG, `Could not cancel: ${err.message}`, 'err');
    }
  });
})();

// ── Services panel ──────────────────────────────────────────────────────────
// PhD-UX rationale: a service toggle is a high-stakes UX (turning subsonic
// off means every Subsonic client on the LAN stops working), so we surface
// the state explicitly with a per-row hint of what each service does + a
// restart-required banner the moment the user flips anything.
//
// Backend contract: GET /api/admin/services lists current state;
// PUT /api/admin/services/{name} {"enabled": bool} flips one.

// Service-row hint text.  Each hint LEADS WITH the consequence of turning
// the service OFF (Nielsen H10: help & documentation framed for the user's
// task) so the user can predict what breaks.  UX-2 P1: feature-marketing
// copy ("required for X") was less informative than consequence-framed copy.
const _SERVICE_HINTS = {
  subsonic:    `Lets Subsonic-compatible clients (${clientsLine()}) connect over /rest/*. Turning off blocks every such client.`,
  multiroom:   'Plays the same music in step on several browsers and devices connected to this server. Turning off leaves only single-device playback.',
  cast:        'Beta — outgoing Cast / DLNA / AirPlay sender; picks a TV, speaker, or receiver from the player toolbar. Turning off hides the toolbar cast button.',
  // UX-2 P0: dlna_server was missing from the hint dict.  Also flag the
  // privacy implication of turning it ON so the user can make an informed
  // decision (Nielsen H5: error prevention).
  dlna_server: 'Beta — incoming DLNA Media Server; exposes your library to every DLNA/UPnP client on this network. Off by default; turning on lets phones, TVs, and speakers browse and play tracks anonymously.',
  channels:    'Lets admin and edit accounts turn a playlist or smart playlist into an MP3 / AAC internet-radio stream with its own URL, for VLC and devices that play internet-radio URLs. Off by default; turning off stops every channel within seconds — no restart needed.',
  sharing:     'Lets admin and edit accounts make public links (and Subsonic shares) that play chosen tracks in any browser without an account. Off by default; turning off stops every link at once — no restart needed.',
};


// The confirm before a service that lets people without an account in is
// turned on.
const _SERVICE_EXPOSURE = {
  sharing: {
    title: 'Turn on public share links?',
    text: 'Public share links play the tracks they name to anyone who has the '
      + 'link — no account needed — until the link expires or is revoked.',
  },
  channels: {
    title: 'Turn on channels?',
    text: 'A channel plays its playlist to anyone who has its URL — no account '
      + 'needed — until the URL is revoked. Each playing channel runs an '
      + 'encoder on this server.',
  },
  dlna_server: {
    title: 'Turn on the DLNA Media Server?',
    text: 'The DLNA Media Server exposes your entire library to anyone on this '
      + 'Wi-Fi / LAN — there is no per-device authentication in the DLNA protocol.',
  },
};

// Restart pending: a restart-bound service whose saved switch differs from
// how it runs now (GET /admin/services ``running`` — its state when the server
// started).  Kept per service from the last list and every switch since, so
// the banner shows exactly while something is pending, again after Settings
// is reopened, and goes when a switch is set back.
let _svcState = new Map();      // name → { label, enabled, running, live }

async function loadServices() {
  const root = document.getElementById('services-list');
  if (!root) return;  // not on this page
  root.innerHTML = '<div class="services-empty">Loading services…</div>';
  try {
    const r = await api('/admin/services');
    const data = await r.json();
    const services = (data && data.services) || [];
    _renderServices(root, services);
    _loadCastLinkCap();
  } catch (err) {
    root.innerHTML = (
      '<div class="services-empty">' +
      'Could not load services. ' +
      'Check the server log for /api/admin/services.' +
      '</div>'
    );
    /* eslint-disable-next-line no-console */
    console.error('[services] load failed:', err);
  }
}

// ── Cast (Beta): the longest a sender link lives ───────────────────────────
// conf ``cast_link_max_hours`` (1–168 h, applied live) through the System rows'
// PUT /admin/settings queue (_putSettings); saves on change like such a row.
const _CAST_CAP_ID = 'setting-cast-link-max-hours';
async function _loadCastLinkCap() {
  const el = document.getElementById(_CAST_CAP_ID);
  if (!el) return;
  try {
    await _sysPut;
    const s = await (await api('/admin/settings')).json();
    const h = Number(s.cast_link_max_hours);
    if (Number.isInteger(h) && document.activeElement !== el) {
      el.value = String(h);
      el.dataset.saved = el.value;
    }
  } catch { /* the field keeps its value; a change is still sent */ }
}
document.getElementById(_CAST_CAP_ID)?.addEventListener('change', async (e) => {
  const el = e.currentTarget;
  const notes = [];
  const prev = el.dataset.saved;
  const v = String(_sysNum(el, 1, 168, Number(prev) || 24, notes, true));
  if (prev !== undefined && v === prev) {
    if (notes.length) _sysStatus(el, notes.join(' '), 'ok');
    return;
  }
  el.dataset.saved = v;
  _sysStatus(el, 'Saving\u2026', 'info');
  try {
    await _putSettings({ cast_link_max_hours: Number(v) });
    _sysStatus(el, ['Saved for all users. Links made from now on.', ...notes].join(' '), 'ok');
  } catch (err) {
    if (prev === undefined) delete el.dataset.saved;
    else { el.value = prev; el.dataset.saved = prev; }
    _sysStatus(el, `Not saved: ${String(err.message || 'no connection').replace(/\.$/, '')}.`, 'err');
  }
});

// A row's "restart pending" badge, and the banner over the list: both say
// what the saved switches would change at a restart, and nothing else.
function _svcPending(s) {
  return !!s && !s.live && typeof s.running === 'boolean' && s.enabled !== s.running;
}
function _paintServicePending(row, s) {
  const status = row.querySelector('.service-status');
  let pending = row.querySelector('.service-pending');
  // (Retro: the state lamp is green only for a service that runs as switched)
  row.classList.toggle('is-pending', _svcPending(s));
  if (_svcPending(s) && !pending) {
    pending = document.createElement('span');
    pending.className = 'service-pending';
    pending.textContent = 'restart pending';
    status?.insertAdjacentElement('afterend', pending);
  } else if (!_svcPending(s) && pending) {
    pending.remove();
  }
}

function _renderServices(root, services) {
  root.innerHTML = '';
  _svcState = new Map();
  for (const s of services) {
    // (a server without ``running`` — older — shows nothing pending until a
    // switch here changes: the state listed counts as the running one)
    if (typeof s.running !== 'boolean') s.running = s.enabled;
    _svcState.set(s.name, s);
    const row = document.createElement('div');
    row.className = 'service-row' + (s.enabled ? '' : ' is-disabled');

    // Stable per-row id so the <input> has an explicit <label for=...>
    // association — UX-2 P0 a11y fix.  ``role="switch"`` + aria-checked
    // is the canonical ARIA pattern for an on/off control, and the
    // visible name is associated to the input via the label-for binding
    // so screen readers announce "<service name> switch, on/off" instead
    // of duplicating the name from a stale aria-label.
    const inputId = 'svc-toggle-' + s.name;
    const safeName = _escAttr(s.label || s.name);
    row.innerHTML = `
      <div class="service-info">
        <label class="service-name" for="${_escAttr(inputId)}"></label>
        <div class="service-hint"></div>
        <div class="service-status ${s.enabled ? 'is-on' : 'is-off'}"
             aria-live="polite">${s.enabled ? 'On' : 'Off'}</div>
      </div>
      <span class="service-toggle"
            title="${_escAttr(s.enabled ? 'Disable' : 'Enable')} ${safeName}">
        <input id="${_escAttr(inputId)}" type="checkbox"
               role="switch"
               ${s.enabled ? 'checked aria-checked="true"' : 'aria-checked="false"'}>
        <span class="slider" aria-hidden="true"></span>
      </span>
    `;
    // textContent for user-visible strings — defence-in-depth even though
    // the strings come from our own backend.  Same XSS-class concern QA-2
    // P0 flagged on the prior attribute-interpolation form.
    row.querySelector('.service-name').textContent = s.label || s.name;
    row.querySelector('.service-hint').textContent =
      _SERVICE_HINTS[s.name] || '';
    // Multi-room's page, while this run serves it (ui-config; a switch
    // flipped here counts from the restart, as the page does).
    if (s.name === 'multiroom' && multiroomOn(window.__sbConfig)) {
      const a = document.createElement('a');
      a.className = 'service-link';
      a.href = MULTIROOM_URL;
      a.target = '_blank';
      a.rel = 'noopener';
      a.textContent = 'Open multi-room \u2197';
      a.setAttribute('aria-label', 'Open multi-room (opens a new tab)');
      row.querySelector('.service-info').appendChild(a);
    }

    const cb = row.querySelector('input[type="checkbox"]');
    // Inline error slot used when the PUT fails — UX-2 P1 (errors should
    // attach to the row that bounced, not a generic toast).
    let errSlot = null;

    cb.addEventListener('change', async () => {
      cb.disabled = true;
      // Clear any previous inline error before retrying.
      if (errSlot) { errSlot.remove(); errSlot = null; }

      const wantOn = cb.checked;
      // UX-2 P1: confirm before enabling dlna_server because flipping it
      // ON exposes the library to anyone on the LAN.  Match Synology /
      // QNAP DLNA toggles.  Skip the confirm if the user already opted
      // in via the cli on a previous session.
      // Turning on a service that lets people without an account in (share
      // links, channels, the DLNA Media Server) asks first.
      const ask = wantOn && !s.enabled && _SERVICE_EXPOSURE[s.name];
      if (ask) {
        const yes = await styledConfirm(ask.text, { title: ask.title, okLabel: 'Turn on', dangerColor: false, cancelFirst: true });
        // (the switch was disabled while the confirm was up: the focus goes back to it)
        cb.disabled = false;
        cb.focus({ preventScroll: true });
        if (!yes) { cb.checked = false; return; }
        cb.disabled = true;
      }
      try {
        await api('/admin/services/' + encodeURIComponent(s.name), {
          method: 'PUT',
          body: JSON.stringify({ enabled: wantOn }),
        });
        // Reflect new state without re-fetching — UX feels instant.
        s.enabled = wantOn;
        cb.setAttribute('aria-checked', wantOn ? 'true' : 'false');
        row.classList.toggle('is-disabled', !wantOn);
        const status = row.querySelector('.service-status');
        status.classList.toggle('is-on',  wantOn);
        status.classList.toggle('is-off', !wantOn);
        if (s.name === 'sharing') setSharingOn(wantOn);
        if (s.name === 'channels') {
          if (window.__sbConfig) window.__sbConfig = { ...window.__sbConfig, channels: wantOn };
          document.dispatchEvent(new CustomEvent('sb:channels-changed'));
        }
        status.textContent = wantOn ? 'On' : 'Off';
        // UX-2 P0: the status pill shows the switch ONLY; "restart pending"
        // sits next to it while the switch differs from how the service runs
        // (a service that applies at once — sharing — has nothing pending).
        if (s.live) s.running = wantOn;
        _paintServicePending(row, s);
        _paintRestartBanner();
        // Update title for the new state.
        const tog = row.querySelector('.service-toggle');
        if (tog) tog.title = (wantOn ? 'Disable ' : 'Enable ') + (s.label || s.name);
      } catch (err) {
        // Revert checkbox + ARIA to actual state — server didn't accept.
        cb.checked = s.enabled;
        cb.setAttribute('aria-checked', s.enabled ? 'true' : 'false');
        // Inline error so the user maps the message back to THIS row.
        errSlot = document.createElement('div');
        errSlot.className = 'service-error';
        errSlot.setAttribute('role', 'alert');
        errSlot.textContent =
          `Couldn't update — ${err.message || err}`;
        row.querySelector('.service-info').appendChild(errSlot);
        // Toast as secondary (matches the global notification convention
        // for actions that started elsewhere).
        if (window.Toast) window.Toast.error(
          `Couldn't update ${s.label || s.name}: ${err.message || err}`
        );
      } finally {
        cb.disabled = false;
      }
    });

    _paintServicePending(row, s);
    root.appendChild(row);
  }
  _paintRestartBanner();
}

// The banner over the services list: there only while a restart is pending,
// naming what it would change, with "Restart now".
function _paintRestartBanner() {
  const banner = document.querySelector('#services-section .services-restart-banner');
  if (!banner) return;
  const pending = [..._svcState.values()].filter(_svcPending);
  _setRailBadge('services', 'restart', pending.length ? 'restart pending' : null);
  banner.hidden = !pending.length;
  banner.classList.toggle('is-active', pending.length > 0);
  const msg = banner.querySelector('.services-restart-msg');
  if (msg) {
    msg.textContent = pending.length
      ? `Restart SoniqBoom to apply: ${pending.map((s) => `${s.label || s.name} (${s.enabled ? 'on' : 'off'})`).join(', ')}.`
      : '';
  }
  if (!pending.length || banner.querySelector('.services-restart-btn')) return;
  // "Restart now" — POSTs /admin/restart (the graceful restart endpoint);
  // unsaved Settings forms are asked about first.
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'services-restart-btn';
  btn.textContent = 'Restart now';
  btn.addEventListener('click', async () => {
    if (!(await _resolveUnsaved('restart'))) return;
    if (restartFlowBusy()) return;                 // (a restart is under way)
    btn.disabled = true;
    btn.textContent = 'Restarting…';
    const reset = () => { btn.disabled = false; btn.textContent = 'Restart now'; };
    // The reply carries the run's ``started`` and its start time: the
    // overlay (restart.js) waits for the NEW run — the old one keeps
    // answering while it stops — then the page reloads with the services'
    // new state.  No reply (the connection dropped): the overlay goes by
    // the server being seen down.
    let reply = null;
    try {
      const res = await api('/admin/restart', { method: 'POST', allowNonOK: true });
      if (!res.ok) {
        reset();
        Toast.error(`The restart was refused (HTTP ${res.status}).`);
        return;
      }
      reply = await res.json().catch(() => null);
    } catch { /* the connection dropped — the restart may be under way */ }
    btn.textContent = 'Reconnecting…';
    const back = await runRestartFlow({ since: reply?.started ?? null,
                                        expectMs: reply?.last_start_ms ?? null, resume: false });
    if (back) window.location.reload();
    else reset();
  });
  banner.appendChild(btn);
}


// ── Settings ────────────────────────────────────────────────────────────────

// The player's own defaults — what applies when nothing was ever saved.  The forms
// must show THESE (they used to show 5 s / 300 ms, so one press of Save added a
// 5-second pre-roll to every track start).
const _PREF_DEFAULTS = { sb_crossfade: 0, sb_preload_buffer: 0, sb_convert_delay: 6000 };
function _prefValue(key) {
  const v = parseFloat(localStorage.getItem(key));
  return Number.isFinite(v) ? v : _PREF_DEFAULTS[key];
}
// This browser's Logic Pro layout changed elsewhere (the Voices tab):
// Settings › Playback shows it too.
globalThis.addEventListener?.('sb:logic-tracks', () => {
  const v = logicTracks();
  const grid = document.getElementById('setting-logic-tracks');
  if (grid && grid.value !== v) { grid.value = v; grid.dataset.saved = v; }
});
// Settings › Playback's "Logic Pro export: audio tracks": shown while the
// server offers Logic Pro exports (Library options › Offer Logic Pro and MIDI
// exports).
function _paintLogicRow() {
  const row = document.getElementById('setting-logic-tracks-row');
  if (!row) return;
  exportOptions().then((o) => { row.hidden = !(o && o.logic === true); }).catch(() => {});
}

// Server toggles that save on change (see _bindServerToggle): filled — and only
// then enabled — from the server's settings.
const _SAVE_ON_CHANGE_TOGGLES = [
  ['setting-render-prewarm',         'render_prewarm'],
  ['setting-uade-vu-meters',         'uade_vu_meters'],
  ['setting-subsonic-folder-albums', 'subsonic_folder_albums'],
  ['setting-modland-filename-game',  'modland_filename_game'],
  ['setting-game-from-archive',      'game_from_archive_name'],
  ['setting-genre-names',            'genre_names_in_genres'],
  ['setting-retro-album-folder',     'retro_album_from_folder'],
];

// The player learns whether the server keeps a play queue a few seconds after
// load; Settings may already be open by then.
Player.on('queuesync', ({ supported }) => {
  const el = document.getElementById('setting-queue-sync-row');
  if (el) el.hidden = supported === false;
});

// Settings › Playback and Appearance: this browser's preferences (no request).
function _fillLocalPrefs() {
  const xfadeEl   = document.getElementById('setting-crossfade');
  const preloadEl = document.getElementById('setting-preload-buffer');
  const delayEl   = document.getElementById('setting-convert-delay');
  const themeEl   = document.getElementById('setting-theme');
  const openOnEl  = document.getElementById('setting-open-on');
  if (openOnEl)  openOnEl.value  = readOpenOn();
  if (xfadeEl)   xfadeEl.value   = _prefValue('sb_crossfade');
  const qualityEl = document.getElementById('setting-stream-quality');
  if (qualityEl) qualityEl.value = Player.streamQuality;
  if (preloadEl) preloadEl.value = _prefValue('sb_preload_buffer');
  if (delayEl)   delayEl.value   = _prefValue('sb_convert_delay');
  const shufReplayEl = document.getElementById('setting-shuffle-replay');
  if (shufReplayEl) shufReplayEl.checked = localStorage.getItem('sb_shuffle_replay') === '1';
  _fillWidthSelect(document.getElementById('setting-stereo-width-own'), Player.stereoWidthOwn);
  const logicTracksEl = document.getElementById('setting-logic-tracks');
  if (logicTracksEl) logicTracksEl.value = logicTracks();
  const endlessEl = document.getElementById('setting-endless');
  if (endlessEl) endlessEl.checked = Player.endlessPref;
  const levelTagsEl = document.getElementById('setting-level-tags');
  if (levelTagsEl) levelTagsEl.checked = Player.levelTags;
  _fillAutoplay();
  const qsyncEl = document.getElementById('setting-queue-sync');
  if (qsyncEl) qsyncEl.checked = Player.queueSync;
  const qsyncRow = document.getElementById('setting-queue-sync-row');
  if (qsyncRow) qsyncRow.hidden = Player.queueSyncSupported === false;   // the server has no queue to sync with
  if (themeEl)   themeEl.value   = localStorage.getItem('sb_theme') || 'dark';
  const styleEl = document.getElementById('setting-ui-style');
  if (styleEl) styleEl.value = styleEl.dataset.loaded = getUiStyle();
  // Visualization preference controls (client-side, applies live).
  _initVizSettingsUI();
  _markSystemRowsSaved(false);
}

// Every row's value (this browser's, then the server's: admins).
async function loadSettings() {
  _fillLocalPrefs();
  if (!_isAdminUser()) return;
  try {
    await _sysPut;                 // (a row's save still on its way lands first — _putSettings)
    const res = await api('/admin/settings');
    const s = await res.json();
    const zipEl = document.getElementById('setting-scan-zips');
    if (zipEl) zipEl.checked = s.scan_zips !== false;
    const remoteZipEl = document.getElementById('setting-scan-remote-zips');
    if (remoteZipEl) remoteZipEl.checked = s.scan_remote_zips !== false;
    const reconcileEl = document.getElementById('setting-startup-reconcile-scan');
    if (reconcileEl) reconcileEl.checked = s.startup_reconcile_scan !== false;
    const logoEl = document.getElementById('setting-display-startup-logo');
    if (logoEl) logoEl.checked = s.display_startup_logo !== false;
    // Keep the add-dir form checkbox in sync with the global setting
    const addZipEl = document.getElementById('admin-scan-zips');
    if (addZipEl) addZipEl.checked = s.scan_zips !== false;
    const sidEl = document.getElementById('setting-sid-duration');
    if (sidEl) sidEl.value = s.renderers?.sid_default_duration || 180;
    const dupEl = document.getElementById('setting-filter-duplicates');
    if (dupEl) dupEl.checked = !!s.filter_duplicates;
    const dedupFoldersEl = document.getElementById('setting-dedup-folders');
    if (dedupFoldersEl) dedupFoldersEl.checked = !!s.dedup_folders;
    const offlineEl = document.getElementById('setting-offline-tracks');
    if (offlineEl && ['mark', 'hide', 'show'].includes(s.offline_tracks)) offlineEl.value = s.offline_tracks;
    const unplayEl = document.getElementById('setting-unplayable-tracks');
    if (unplayEl && ['mark', 'hide'].includes(s.unplayable_tracks)) unplayEl.value = s.unplayable_tracks;
    const shortEl = document.getElementById('setting-skip-short-tunes');
    if (shortEl && [0, 5, 10, 20, 30].includes(Number(s.skip_short_tunes))) {
      shortEl.value = String(Number(s.skip_short_tunes));
    }
    _paintSkipShortCoverage();
    for (const [id, key] of _SAVE_ON_CHANGE_TOGGLES) {
      const el = document.getElementById(id);
      if (!el || typeof s[key] !== 'boolean' || el.getAttribute('aria-busy')) continue;
      el.checked = s[key];
      el.disabled = false;
    }
    const folderArtEl = document.getElementById('setting-use-folder-art');
    if (folderArtEl) folderArtEl.checked = s.use_folder_art !== false;
    const onlineCoverEl = document.getElementById('setting-online-cover-lookup');
    if (onlineCoverEl) onlineCoverEl.checked = s.online_cover_lookup !== false;
    const genCoverEl = document.getElementById('setting-generated-covers');
    if (genCoverEl) genCoverEl.checked = s.generated_covers !== false;
    const csdbEl = document.getElementById('setting-csdb-lookup');
    if (csdbEl) csdbEl.checked = s.csdb_lookup !== false;
    const dawEl = document.getElementById('setting-daw-exports');
    if (dawEl) dawEl.checked = s.daw_exports !== false;
    const lyricsWbEl = document.getElementById('setting-lyrics-writeback');
    if (lyricsWbEl) lyricsWbEl.checked = !!s.lyrics_writeback;
    const lyricsCountEl = document.getElementById('lyrics-cache-count');
    if (lyricsCountEl) lyricsCountEl.textContent = s.lyrics_cache_size ? `(${s.lyrics_cache_size})` : '';
    const folderArtNamesEl = document.getElementById('setting-folder-art-names');
    // We render the user's last value verbatim (empty = "fall back to the
    // built-in default") rather than back-filling the default into the
    // textbox.  Showing the default would make a fresh install look like
    // it was already overridden, and the placeholder communicates the
    // default's contents without committing them to the config.
    if (folderArtNamesEl) folderArtNamesEl.value = s.folder_art_names || '';
    // Logging verbosity dials (server-side, applied live)
    const logLevelEl = document.getElementById('setting-log-level');
    if (logLevelEl) logLevelEl.value = s.log_level || 'normal';
    const accessLogEl = document.getElementById('setting-access-log');
    if (accessLogEl) accessLogEl.value = s.access_log || 'problems';
    _forms.fill('remotecache', () => {
      const rcMbEl = document.getElementById('setting-remote-cache-mb');
      if (rcMbEl) rcMbEl.value = s.remote_cache_max_mb || 2048;
    });
    // The grouped forms (their own Save button) are filled only while they
    // hold no unsaved changes (_forms: a tab switch re-runs this).
    _forms.fill('convcache', () => {
      const ccMbEl = document.getElementById('setting-conv-cache-mb');
      if (ccMbEl) ccMbEl.value = s.conversion_cache_max_mb || 4096;
    });
    // SID fidelity controls (Renderers)
    const r = s.renderers || {};
    _forms.fill('sid', () => {
      const sidModelEl = document.getElementById('setting-sid-model');
      if (sidModelEl) sidModelEl.value = r.sid_model || 'auto';
      const sidForceEl = document.getElementById('setting-sid-model-force');
      if (sidForceEl) sidForceEl.checked = !!r.sid_model_force;
      const sidFilterEl = document.getElementById('setting-sid-filter');
      if (sidFilterEl) sidFilterEl.checked = r.sid_filter !== false;
      const sidCurveEl = document.getElementById('setting-sid-fcurve');
      // -1 is the backend's "engine default" sentinel — shown as empty.
      if (sidCurveEl) {
        const c = r.sid_filter_curve;
        sidCurveEl.value = (typeof c === 'number' && c >= 0) ? String(c) : '';
      }
      const sidBoostEl = document.getElementById('setting-sid-digiboost');
      if (sidBoostEl) sidBoostEl.checked = !!r.sid_digiboost;
    });
    // Amiga resampler, stereo width, loops / endings (Renderers)
    _forms.fill('render', () => _fillRenderOptions(r));
    // MIDI synths (Renderers)
    _forms.fill('midi', () => {
      const midiSynthEl = document.getElementById('setting-midi-synth');
      if (midiSynthEl) midiSynthEl.value = r.midi_synth || 'soundfont';
      const gameSynthEl = document.getElementById('setting-game-midi-synth');
      if (gameSynthEl) gameSynthEl.value = r.game_midi_synth || 'opl3';
      const mt32DirEl = document.getElementById('setting-mt32-rom-dir');
      if (mt32DirEl) {
        mt32DirEl.value = r.mt32_rom_dir || '';
        loadMt32State();
      }
    });
    // Renderer binary paths (Renderers)
    _forms.fill('paths', () => {
      for (const name of _RENDERER_PATH_NAMES) {
        const el = document.getElementById(`setting-path-${name}`);
        if (el) el.value = r[`${name}_path`] || '';
      }
    });
    _markSystemRowsSaved(true);
  } catch { /* non-fatal */ }
  // Refresh the HVSC hint on the SID-duration field (Renderers) so it says
  // whether HVSC is in charge of per-tune lengths.
  loadHvscStatus();
}

/**
 * Populate the About panel. Version comes from /api/health which is the
 * single source of truth (mirrors soniqboom.__version__).
 */
async function loadAbout() {
  const verEl = document.getElementById('about-version');
  if (!verEl) return;
  try {
    const res = await fetch('/api/health');
    const j   = await res.json();
    verEl.textContent = j.version || 'unknown';
    // The library database's format (``persistence.DB_VERSION``).
    const dbRow = document.getElementById('about-db-row');
    const dbEl = document.getElementById('about-db-version');
    if (dbRow && dbEl && j.db_version) {
      dbEl.textContent = `V${j.db_version}`;
      dbRow.hidden = false;
    }
    // AGPL-3.0 §13: link the source of the version that is running.
    const src = document.getElementById('about-source');
    if (src && j.version) {
      src.href = `https://github.com/SFCyris/SoniqBoom/releases/tag/v${encodeURIComponent(j.version)}`;
      src.hidden = false;
    }
  } catch {
    verEl.textContent = 'unknown';
  }
  // The update notice and upgrade (admins only; update_notice.js).
  import('./update_notice.js').then((m) => m.loadUpdatePanel()).catch(() => {});
}

// ── Settings' rows (Playback, Appearance, Library options, …): every row saves as it changes ────────────────────────
// No Save button (it used to be the only place these rows were stored, and
// closing the panel dropped what it hadn't stored).  A row of this browser's
// preferences applies and stores at once; a server row sends only its own key —
// PUT /admin/settings merges a partial body, as the Renderers / Metadata
// toggles' does.  Server PUTs go one at a time: each request loads, edits and
// writes SoniqBoom.conf, so two in flight could undo each other.  The row says
// "Saved" (in this browser / for all users) under it, or why not.  A number or
// text field saves on ``change`` (Enter, or leaving it), and close() saves one
// still being typed in (_flushSystemRows).  ``dataset.saved`` holds the value
// the row was loaded with or last saved — a server row gets one only once the
// server's settings loaded, so a failed load never sends the HTML defaults.
let _sysPut = Promise.resolve();
function _putSettings(body) {
  const run = _sysPut.then(() => api('/admin/settings', { method: 'PUT', body: JSON.stringify(body) }));
  _sysPut = run.catch(() => {});
  return run;
}
// A number field: blank / unreadable keeps ``fallback`` (never a silent 0);
// out of range is clamped and the field shows the value used.
function _sysNum(el, lo, hi, fallback, notes, round = false) {
  let v = parseFloat(el.value);
  if (!Number.isFinite(v)) { notes.push('Left unchanged.'); v = fallback; }
  else {
    if (round) v = Math.round(v);
    const c = Math.max(lo, Math.min(hi, v));
    if (c !== v) notes.push(`Set to ${c} (${lo}–${hi} allowed).`);
    v = c;
  }
  el.value = String(v);
  return v;
}
const _localNum = (key, lo, hi, round) => (el, notes) =>
  localStorage.setItem(key, String(_sysNum(el, lo, hi, _prefValue(key), notes, round)));
const _refreshTree = async () => {
  try { (await import('./foldertree.js')).FolderTree?.refresh?.(); } catch { /* next load */ }
};
const _refreshOffline = async () => {
  // Re-read the state now (the WebSocket event follows too) so the open view,
  // the counts and the queue follow at once.
  try { (await import('./offline.js')).Offline?.refresh?.(); } catch { /* non-fatal */ }
  _refreshTree();
};
// id → { local(el, notes) } for this browser, or { body(el, notes), after?(),
// note? } for the server.  (Visualization rows: their own handlers apply them —
// _initVizSettingsUI; the row only reports it.)
const _SYSTEM_ROWS = {
  'setting-crossfade':       { local: _localNum('sb_crossfade', 0, 12) },
  'setting-stereo-width-own': { local: el => Player.setStereoWidth(el.value === '' ? null : Number(el.value)) },
  // (the Voices tab's note says which: repainted)
  'setting-logic-tracks':    { local: el => setLogicTracks(el.value), note: 'From the next Logic Pro export.' },
  // (the keys and menu rows of every view follow: the options read again)
  'setting-daw-exports':     { body: el => ({ daw_exports: el.checked }), after: exportOptionsChanged },
  'setting-endless':         { local: el => Player.setEndlessPref(el.checked), note: 'From the next track.' },
  'setting-level-tags':      { local: el => Player.setLevelTags(el.checked) },
  'setting-stream-quality':  { local: el => Player.setStreamQuality(el.value), note: 'From the next track.' },
  'setting-preload-buffer':  { local: _localNum('sb_preload_buffer', 0, 30), note: 'From the next track.' },
  'setting-convert-delay':   { local: _localNum('sb_convert_delay', 0, 30000, true) },
  'setting-shuffle-replay':  { local: el => localStorage.setItem('sb_shuffle_replay', el.checked ? '1' : '0'),
                               note: 'From the next time shuffle is turned on.' },
  'setting-queue-sync':      { local: el => Player.setQueueSync(el.checked) },
  'setting-theme':           { local: (el) => {
    const theme = el.value === 'light' ? 'light' : 'dark';
    localStorage.setItem('sb_theme', theme);
    if (theme === 'light') document.documentElement.setAttribute('data-theme', 'light');
    else                   document.documentElement.removeAttribute('data-theme');
  } },
  // (open_on.js: read at the next page load — app.js boot)
  'setting-open-on':         { local: (el) => writeOpenOn(el.value), note: 'From the next time SoniqBoom opens.' },
  'setting-ui-style':        { local: (el) => {
    // (only a change: the equalizer or another tab may have switched it since)
    if (el.value !== el.dataset.loaded) { setUiStyle(el.value); el.dataset.loaded = el.value; }
  } },
  'setting-viz-enabled':     { local: () => {} },
  'setting-viz-nowplaying':  { local: () => {} },
  'setting-viz-admin':       { local: () => {} },
  'setting-sid-wasm-playback': { local: () => {} },
  'setting-scan-zips':       { body: (el) => {
    const addZipEl = document.getElementById('admin-scan-zips');   // the add-folder form follows
    if (addZipEl) addZipEl.checked = el.checked;
    return { scan_zips: el.checked };
  }, note: 'From the next scan.' },
  'setting-scan-remote-zips': { body: el => ({ scan_remote_zips: el.checked }), note: 'From the next scan.' },
  'setting-startup-reconcile-scan': { body: el => ({ startup_reconcile_scan: el.checked }), note: 'From the next start.' },
  'setting-display-startup-logo': { body: el => ({ display_startup_logo: el.checked }), note: 'From the next time a page opens.' },
  'setting-filter-duplicates': { body: el => ({ filter_duplicates: el.checked }), after: _refreshTree },
  'setting-dedup-folders':   { body: el => ({ dedup_folders: el.checked }), after: async () => {
    // A folder open behind this panel lists by it — redrawn in place.
    try { (await import('./library.js')).Library?.refreshCurrentFolderInPlace?.(); } catch { /* non-fatal */ }
    _refreshTree();
  } },
  'setting-offline-tracks':  { body: el => ({ offline_tracks: el.value }), after: _refreshOffline },
  'setting-unplayable-tracks': { body: el => ({ unplayable_tracks: el.value }), after: _refreshOffline },
  'setting-skip-short-tunes': { body: el => ({ skip_short_tunes: Number(el.value) || 0 }) },
  'setting-use-folder-art':  { body: el => ({ use_folder_art: el.checked }) },
  // A CSV the server trims, lower-cases and dedupes (api/art.py
  // _parse_folder_art_names); empty = the built-in default.
  'setting-folder-art-names': { body: (el) => { el.value = el.value.trim(); return { folder_art_names: el.value }; } },
  'setting-online-cover-lookup': { body: el => ({ online_cover_lookup: el.checked }) },
  'setting-generated-covers': { body: el => ({ generated_covers: el.checked }) },
  'setting-csdb-lookup':     { body: el => ({ csdb_lookup: el.checked }) },
  'setting-sid-duration':    { body: (el, notes) => ({ renderers: {
    sid_default_duration: _sysNum(el, 30, 600, Number(el.dataset.saved) || 180, notes, true) } }) },
  'setting-log-level':       { body: el => ({ log_level: el.value }) },
  'setting-access-log':      { body: el => ({ access_log: el.value }) },
};
const _sysVal = el => (el.type === 'checkbox' ? String(el.checked) : el.value);
// Record what each row shows as saved (loadSettings: ``server`` false for this
// browser's rows, true once the server's settings arrived).
function _markSystemRowsSaved(server) {
  for (const [id, row] of Object.entries(_SYSTEM_ROWS)) {
    const el = document.getElementById(id);
    if (el && !row.local === server) el.dataset.saved = _sysVal(el);
  }
}
function _sysStatus(el, text, kind) {
  const row = el.closest('.admin-setting');
  if (!row) return;
  let st = row.querySelector('.admin-setting-saved');
  if (!st) {
    st = document.createElement('span');
    st.className = 'admin-setting-sub admin-setting-saved';
    st.setAttribute('role', 'status');
    row.classList.add('admin-setting--sub');       // (the line spans the row)
    row.appendChild(st);
  }
  clearTimeout(st._t);
  st.classList.toggle('is-err', kind === 'err');
  st.textContent = text;
  if (kind === 'ok') st._t = setTimeout(() => { st.textContent = ''; }, 4000);
}
async function _saveSystemRow(el) {
  const row = _SYSTEM_ROWS[el.id];
  if (!row) return;
  const notes = [];
  if (row.local) {
    if (el.dataset.saved !== undefined && _sysVal(el) === el.dataset.saved) return;   // (saved by close() already)
    row.local(el, notes);
    el.dataset.saved = _sysVal(el);
    _sysStatus(el, ['Saved in this browser.', row.note, ...notes].filter(Boolean).join(' '), 'ok');
    return;
  }
  const body = row.body(el, notes);
  const prev = el.dataset.saved;
  const val = _sysVal(el);
  if (prev !== undefined && val === prev) {      // (clamped back to what is stored)
    if (notes.length) _sysStatus(el, notes.join(' '), 'ok');
    return;
  }
  el.dataset.saved = val;                        // (a second change event is a no-op)
  _sysStatus(el, 'Saving…', 'info');
  try {
    await _putSettings(body);
    _sysStatus(el, ['Saved for all users.', row.note, ...notes].filter(Boolean).join(' '), 'ok');
    if (row.after) row.after();
  } catch (err) {
    // Not stored: the row goes back to the value the server has.
    if (prev !== undefined && el.dataset.saved === val) {
      if (el.type === 'checkbox') el.checked = prev === 'true'; else el.value = prev;
      el.dataset.saved = prev;
    } else if (prev === undefined) delete el.dataset.saved;
    const why = `Not saved: ${String(err.message || 'no connection').replace(/\.$/, '')}.`;
    _sysStatus(el, why, 'err');
    // (saved by close(): the panel is gone, so the page says it)
    if (!_isOpen) Toast.error?.(`${el.closest('.admin-setting')?.querySelector('label')?.firstChild?.textContent.trim() || 'Setting'} \u2014 ${why}`);
  }
}
for (const id of Object.keys(_SYSTEM_ROWS)) {
  document.getElementById(id)?.addEventListener('change', (e) => _saveSystemRow(e.currentTarget));
}
// Autoplay (per account: the ``autoplay`` pref through radio_session.js, so
// the phone and every browser of the account agree).  Shown as known, then
// as the server has it.
function _fillAutoplay() {
  const el = document.getElementById('setting-autoplay');
  const rs = radioSession();
  if (!el || !rs) return;
  el.checked = rs.autoplay;
  rs.loadPrefs().then((on) => { if (!el.matches(':focus')) el.checked = on; });
}
document.getElementById('setting-autoplay')?.addEventListener('change', async (e) => {
  const el = e.currentTarget;
  const rs = radioSession();
  if (!rs) return;
  const want = el.checked;
  _sysStatus(el, 'Saving…', 'info');
  const ok = await rs.setAutoplay(want);
  if (ok) _sysStatus(el, want ? 'Saved for your account. From the next time a queue runs out.'
                              : 'Saved for your account.', 'ok');
  else _sysStatus(el, 'Not saved: no connection. Autoplay follows it on this page only.', 'err');
});
// The autoplay notice's Turn off (app.js): the box follows.
document.addEventListener('sb:autoplay-changed', (e) => {
  const el = document.getElementById('setting-autoplay');
  if (el) el.checked = !!(e && e.detail && e.detail.on);
});

// Another account signed in: a field still being edited goes back to the value
// the server has (never saved for the new account).
function _dropSystemRowEdits() {
  for (const id of Object.keys(_SYSTEM_ROWS)) {
    const el = document.getElementById(id);
    if (!el || el.dataset.saved === undefined || _sysVal(el) === el.dataset.saved) continue;
    if (el.type === 'checkbox') el.checked = el.dataset.saved === 'true'; else el.value = el.dataset.saved;
  }
}
// close(): a number / text field still being edited (no ``change`` yet) is saved.
function _flushSystemRows() {
  for (const id of Object.keys(_SYSTEM_ROWS)) {
    const el = document.getElementById(id);
    if (el && el.dataset.saved !== undefined && _sysVal(el) !== el.dataset.saved) _saveSystemRow(el);
  }
}

// ── Source toggle (Local / Network) ──────────────────────────────────────────

document.querySelectorAll('.source-tab').forEach(tab => {
  tab.addEventListener('click', () => {
    document.querySelectorAll('.source-tab').forEach(t => t.classList.remove('active'));
    tab.classList.add('active');
    const isNetwork = tab.dataset.source === 'network';
    document.getElementById('admin-add-local').style.display = isNetwork ? 'none' : '';
    document.getElementById('admin-add-network').style.display = isNetwork ? '' : 'none';
    if (isNetwork) {
      document.getElementById('net-anonymous')._userToggled = false;
      _updateNetFormForProtocol();
    }
  });
});

function _updateNetFormForProtocol() {
  const proto = document.getElementById('net-protocol').value;
  const shareInput = document.getElementById('net-share');
  const hostInput  = document.getElementById('net-host');
  const pathInput  = document.getElementById('net-path');
  const anonText = document.getElementById('net-anon-text');
  const anonBox = document.getElementById('net-anonymous');
  const webdavRow = document.getElementById('net-webdav-row');
  // WebDAV and a web folder listing use a single Base-URL field instead of
  // host/share/path.
  const isWebDav = proto === 'webdav' || proto === 'webdavs' || proto === 'httpindex';
  if (webdavRow) webdavRow.style.display = isWebDav ? '' : 'none';
  // (a field goes with its label)
  const field = (el) => el.closest('.net-field') || el;
  field(hostInput).style.display  = isWebDav ? 'none' : '';
  field(shareInput).style.display = isWebDav ? 'none' : (proto === 'ftp' ? 'none' : '');
  field(pathInput).style.display  = isWebDav ? 'none' : '';
  if (proto === 'ftp') {
    pathInput.placeholder = '/music';
    anonText.textContent = 'Anonymous';
    if (!anonBox._userToggled) anonBox.checked = true;
  } else if (isWebDav) {
    anonText.textContent = 'Public (no auth)';
    if (!anonBox._userToggled) anonBox.checked = false;
  } else {
    pathInput.placeholder = '/';
    anonText.textContent = 'Guest access';
    if (!anonBox._userToggled) anonBox.checked = false;
  }
  _toggleAnonFields();
}

function _toggleAnonFields() {
  const anon = document.getElementById('net-anonymous').checked;
  const userEl = document.getElementById('net-user');
  const passEl = document.getElementById('net-pass');
  userEl.disabled = anon;
  passEl.disabled = anon;
  if (anon) {
    userEl.value = '';
    passEl.value = '';
    userEl.placeholder = 'Not required';
    passEl.placeholder = 'Not required';
  } else {
    userEl.placeholder = 'Username';
    passEl.placeholder = 'Password';
  }
}

document.getElementById('net-protocol')?.addEventListener('change', _updateNetFormForProtocol);

document.getElementById('net-anonymous')?.addEventListener('change', (e) => {
  e.target._userToggled = true;
  _toggleAnonFields();
});

document.getElementById('btn-net-test')?.addEventListener('click', async () => {
  const btn = document.getElementById('btn-net-test');
  const msg = document.getElementById('net-status-msg');
  btn.disabled = true;
  msg.textContent = 'Testing...';
  msg.className = 'net-status-msg';
  try {
    const body = _getNetFormData();
    const res = await api('/admin/shares/test', {
      method: 'POST', body: JSON.stringify(body),
    });
    const d = await res.json();
    if (res.ok) {
      msg.textContent = d.message || 'Connected!';
      msg.className = 'net-status-msg net-ok';
    } else {
      msg.textContent = d.detail || 'Connection failed.';
      msg.className = 'net-status-msg net-err';
    }
  } catch (e) {
    msg.textContent = _apiErrText(e);
    msg.className = 'net-status-msg net-err';
  }
  btn.disabled = false;
});

document.getElementById('btn-net-connect')?.addEventListener('click', async () => {
  const btn = document.getElementById('btn-net-connect');
  const msg = document.getElementById('net-status-msg');
  btn.disabled = true;
  msg.textContent = 'Connecting...';
  msg.className = 'net-status-msg';
  try {
    const body = _getNetFormData();
    const res = await api('/admin/shares', {
      method: 'POST', body: JSON.stringify(body),
    });
    const d = await res.json();
    if (res.ok) {
      msg.textContent = 'Connected! Scanning...';
      msg.className = 'net-status-msg net-ok';
      document.getElementById('net-host').value = '';
      document.getElementById('net-share').value = '';
      const davUrl = document.getElementById('net-webdav-url');
      if (davUrl) davUrl.value = '';
      document.getElementById('net-user').value = '';
      document.getElementById('net-pass').value = '';
      document.getElementById('net-alias').value = '';
      document.dispatchEvent(new CustomEvent('soniqboom:dirs-changed'));
      loadDirs();
      loadStats();
      pollScanDone(() => {
        document.dispatchEvent(new CustomEvent('soniqboom:dirs-changed'));
        loadDirs();
        loadStats();
      });
    } else {
      msg.textContent = d.detail || 'Failed to connect.';
      msg.className = 'net-status-msg net-err';
    }
  } catch (e) {
    msg.textContent = _apiErrText(e);
    msg.className = 'net-status-msg net-err';
  }
  btn.disabled = false;
});

function _getNetFormData() {
  const proto = document.getElementById('net-protocol').value;
  const base = {
    protocol: proto,
    username: document.getElementById('net-user').value.trim(),
    password: document.getElementById('net-pass').value,
    alias:    document.getElementById('net-alias').value.trim(),
  };
  if (proto === 'webdav' || proto === 'webdavs' || proto === 'httpindex') {
    // For WebDAV (and a web folder), the user gives us one URL — but the backend (/admin/shares)
    // expects host/share/path-style fields.  Derive them from the URL so the
    // existing share record format stays uniform.
    const raw = (document.getElementById('net-webdav-url').value || '').trim();
    try {
      const u = new URL(raw);
      base.host        = u.host;
      base.share       = '';   // WebDAV doesn't have shares per se
      base.remote_path = u.pathname || '/';
      base.base_url    = raw;
    } catch {
      base.host = '';
      base.share = '';
      base.remote_path = '/';
      base.base_url = raw;     // backend will reject the bad URL
    }
    return base;
  }
  return {
    ...base,
    host:        document.getElementById('net-host').value.trim(),
    share:       document.getElementById('net-share').value.trim(),
    remote_path: document.getElementById('net-path').value.trim() || '/',
  };
}

async function reconnectShare(shareId, btn) {
  btn.disabled = true;
  btn.textContent = 'Reconnecting...';
  try {
    const res = await api('/admin/shares/reconnect', {
      method: 'POST', body: JSON.stringify({ id: shareId }),
    });
    if (res.ok) {
      showMsg('admin-dir-msg', 'Reconnected.', 'ok');
      loadDirs();
    } else {
      const d = await res.json();
      showMsg('admin-dir-msg', d.detail || 'Reconnect failed.', 'err');
      btn.textContent = 'Reconnect';
      btn.disabled = false;
    }
  } catch (e) {
    showMsg('admin-dir-msg', _apiErrText(e), 'err');
    btn.textContent = 'Reconnect';
    btn.disabled = false;
  }
}

// ── Log viewer ──────────────────────────────────────────────────────────────
let _logAutoTimer = null;

async function loadLogs() {
  const viewer = document.getElementById('admin-log-viewer');
  if (!viewer) return;
  const lines = document.getElementById('log-lines-select')?.value || '200';
  // Immediate "Loading…" feedback so the user knows the click registered.
  // Without this, a slow / failing fetch left the static placeholder text
  // showing, which looked identical to "the button does nothing".
  const wasAtBottom = viewer.scrollHeight - viewer.scrollTop - viewer.clientHeight < 40;
  // (a refresh keeps the lines shown — and the filter's view — until the new ones come)
  if (!_logLines) viewer.textContent = 'Loading…';
  try {
    const res = await api(`/admin/logs?lines=${lines}`);
    if (!res.ok) {
      _logLines = null;
      viewer.textContent =
        `Couldn't load logs — HTTP ${res.status} ${res.statusText || ''}\n\n` +
        `Tip: this can happen if your browser cached an older admin.js — ` +
        `hard-reload (Cmd+Shift+R) and try again.`;
      return;
    }
    const d = await res.json();
    _logLines = Array.isArray(d.lines) ? d.lines : [];
    _paintLog(wasAtBottom);
  } catch (e) {
    _logLines = null;
    viewer.textContent =
      `Couldn't load logs — ${e && e.message ? e.message : 'network error'}\n\n` +
      `Tip: hard-reload (Cmd+Shift+R) if you recently updated SoniqBoom.`;
  }
}

// The lines last read, and what Show / Filter leave of them.
let _logLines = null;
let _logShown = [];
function _paintLog(stickBottom = false) {
  const viewer = document.getElementById('admin-log-viewer');
  if (!viewer || !_logLines) return;
  const show = document.getElementById('log-show')?.value || 'all';
  const text = document.getElementById('log-filter')?.value || '';
  _logShown = filterLogLines(_logLines, { show, text });
  const narrowed = show !== 'all' || text.trim() !== '';
  viewer.textContent = _logShown.join('\n')
    || (_logLines.length ? 'No line matches.' : 'No log lines yet.');
  if (stickBottom) viewer.scrollTop = viewer.scrollHeight;
  const count = document.getElementById('log-count');
  const said = narrowed ? `${_logShown.length} of ${_logLines.length} lines` : `${_logLines.length} lines`;
  if (count && count.textContent !== said) count.textContent = said;   // (aria-live: only a change)
}
document.getElementById('log-show')?.addEventListener('change', () => _paintLog(true));
document.getElementById('log-filter')?.addEventListener('input', () => _paintLog(true));
// Copy: the lines shown (Show and Filter applied).  Called straight from the
// click so the plain-http fallback still counts as a user gesture.
document.getElementById('btn-copy-logs')?.addEventListener('click', () => {
  const lines = _logLines ? _logShown : [];
  if (!lines.length) { Toast.info?.('No lines to copy.'); return; }
  copyText(lines.join('\n')).then((ok) => {
    if (ok) Toast.info?.(`Copied ${lines.length} line${lines.length === 1 ? '' : 's'}.`);
    else Toast.error?.('Couldn’t copy. Select the lines and copy them instead.');
  });
});

function _startLogAutoRefresh() {
  _stopLogAutoRefresh();
  _logAutoTimer = setInterval(loadLogs, 5000);
}
function _stopLogAutoRefresh() {
  if (_logAutoTimer) { clearInterval(_logAutoTimer); _logAutoTimer = null; }
}

document.getElementById('btn-refresh-logs')?.addEventListener('click', loadLogs);

document.getElementById('log-auto-refresh')?.addEventListener('change', (e) => {
  if (e.target.checked) _startLogAutoRefresh();
  else _stopLogAutoRefresh();
});

// ── Restart ────────────────────────────────────────────────────────────────

document.getElementById('btn-restart-app')?.addEventListener('click', async () => {
  const ok = await styledConfirm(
    'Restart SoniqBoom? Playback will continue from the buffer if possible, '
    + 'otherwise it fades out and resumes automatically once the server is back.',
    { title: 'Restart server', okLabel: 'Restart' }
  );
  if (!ok) return;
  // (unsaved forms are asked about once the restart is wanted)
  if (!(await _resolveUnsaved('restart'))) return;
  if (restartFlowBusy()) {
    showMsg('admin-restart-msg', 'A restart is already under way.', 'info');
    return;
  }
  showMsg('admin-restart-msg', 'Sending restart request…', 'info');
  try {
    const res = await api('/admin/restart', { method: 'POST' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json().catch(() => ({}));
    showMsg(
      'admin-restart-msg',
      `Restart initiated (${data.mode || 'server'}). Reconnecting…`,
      'ok'
    );
    // Kick off the overlay + reconnect flow.  Don't await — the request's
    // reply arrives before the server actually exits, so the overlay owns
    // the user-facing loop from here.  ``since``: an answer from the old
    // run (it keeps answering while it stops) never counts as "back".
    runRestartFlow({ since: data.started ?? null, expectMs: data.last_start_ms ?? null })
      .then((back) => {
        if (back) showMsg('admin-restart-msg', 'Server is back online.', 'ok');
        else showMsg('admin-restart-msg', "The server didn't restart.", 'err');
      });
  } catch (err) {
    showMsg('admin-restart-msg', `Error: ${err.message || err}`, 'err');
  }
});

// ``window.__sbConfirm`` is installed at the top of this file alongside
// the confirm-dialog DOM refs — moved there so it's available
// synchronously to other modules that import admin.js, instead of only
// after the deeper init code below has finished.

// ── Styled password dialog (replaces prompt() in admin.js) ──────────────────

const _pwDialog       = document.getElementById('password-dialog');
const _pwForm         = document.getElementById('password-dialog-form');
const _pwTitle        = document.getElementById('password-dialog-title');
const _pwMessage      = document.getElementById('password-dialog-message');
const _pwCurrentWrap  = document.getElementById('password-dialog-current-wrap');
const _pwCurrent      = document.getElementById('password-dialog-current');
const _pwNew          = document.getElementById('password-dialog-new');
const _pwConfirm      = document.getElementById('password-dialog-confirm');
const _pwError        = document.getElementById('password-dialog-error');
const _pwCancel       = document.getElementById('password-dialog-cancel');

let _pwResolve = null;

/**
 * Show a password-collection dialog.  Resolves to:
 *   { password: '...' }                   (set-password mode)
 *   { current: '...', password: '...' }   (change-password mode)
 *   null                                  (user cancelled)
 */
let _pwFocusBefore = null;

let _pwStrong = false;
function _applyPwRule(strong) {
  _pwStrong = !!strong;
  document.getElementById('password-dialog-rule').textContent =
    _pwStrong ? `(${STRONG_RULE.replace(/\.$/, '').toLowerCase()})` : '';
}

function styledPasswordDialog({
  title = 'Set password',
  message = '',
  requireCurrent = false,
  strong,          // "Require strong passwords"; asked from the server when omitted
} = {}) {
  if (typeof strong === 'boolean') _applyPwRule(strong);
  else strongPasswordsRequired({ refresh: true }).then(_applyPwRule);
  return new Promise((resolve) => {
    _pwResolve = resolve;
    _pwFocusBefore = document.activeElement;
    _pwTitle.textContent   = title;
    _pwMessage.textContent = message;
    _pwCurrentWrap.hidden  = !requireCurrent;
    _pwCurrent.required    = !!requireCurrent;
    _pwCurrent.value = '';
    _pwNew.value     = '';
    _pwConfirm.value = '';
    _pwError.hidden  = true;
    _pwError.textContent = '';
    _pwDialog.classList.remove('hidden');
    setTimeout(() => (requireCurrent ? _pwCurrent : _pwNew).focus(), 30);
  });
}

// Focus trap for the password dialog — Tab/Shift+Tab cycle inside.
_pwDialog.addEventListener('keydown', (e) => {
  if (e.key !== 'Tab') return;
  const focusables = _pwDialog.querySelectorAll(
    'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), '
    + 'select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
  );
  // Filter to visible (current-pw row may be hidden)
  const visible = Array.from(focusables).filter(
    el => !el.closest('[hidden]') && el.offsetParent !== null,
  );
  if (!visible.length) return;
  const first = visible[0];
  const last  = visible[visible.length - 1];
  if (e.shiftKey && document.activeElement === first) {
    e.preventDefault();
    last.focus();
  } else if (!e.shiftKey && document.activeElement === last) {
    e.preventDefault();
    first.focus();
  }
});

function _closePasswordDialog(result) {
  _pwDialog.classList.add('hidden');
  const r = _pwResolve;
  _pwResolve = null;
  // Wipe values so they don't sit in memory between opens.
  _pwCurrent.value = '';
  _pwNew.value     = '';
  _pwConfirm.value = '';
  // Restore focus to whatever the user was on before we opened (WCAG 2.4.3).
  if (_pwFocusBefore && typeof _pwFocusBefore.focus === 'function'
      && document.contains(_pwFocusBefore)) {
    try { _pwFocusBefore.focus(); } catch { /* ignore */ }
  }
  _pwFocusBefore = null;
  r?.(result);
}

_pwForm.addEventListener('submit', (e) => {
  e.preventDefault();
  const requireCurrent = !_pwCurrentWrap.hidden;
  const cur = _pwCurrent.value;
  const nw  = _pwNew.value;
  const cf  = _pwConfirm.value;
  if (requireCurrent && !cur) {
    _pwError.textContent = 'Enter your current password.';
    _pwError.hidden = false;
    return;
  }
  const problem = passwordProblem(nw, _pwStrong);
  if (problem) {
    _pwError.textContent = problem;
    _pwError.hidden = false;
    return;
  }
  if (nw !== cf) {
    _pwError.textContent = 'The two new passwords don’t match.';
    _pwError.hidden = false;
    return;
  }
  _closePasswordDialog(requireCurrent ? { current: cur, password: nw }
                                       : { password: nw });
});
_pwCancel.addEventListener('click', () => _closePasswordDialog(null));
_pwDialog.addEventListener('click', (e) => {
  if (e.target === _pwDialog) _closePasswordDialog(null);
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && !_pwDialog.classList.contains('hidden')) {
    _closePasswordDialog(null);
  }
});
window.__sbPasswordDialog = styledPasswordDialog;

// ── Subsonic connection card (Account) ──────────────────────────────

// Settings › Account › Subsonic apps: the Server URL apps (and a phone) use —
// the Public address first (ui-config ``public_url``), else this page's own
// address; its QR code beside the card (phone_card.js, compact) unless that
// address is a loopback one; and the clients from subsonic_clients.js.
let _subsonicUrl = `${location.protocol}//${location.host}`;
function _paintSubsonicCard(cfg) {
  const urlEl = document.getElementById('subsonic-server-url');
  if (!urlEl) return;
  const target = phoneTarget({ publicUrl: cfg?.public_url, origin: location.origin,
                               isAdmin: Auth.isAdmin });
  // (loopback without a Public address: the page's own address in text, no QR)
  _subsonicUrl = target.url || `${location.protocol}//${location.host}`;
  urlEl.textContent = _subsonicUrl;
  const qr = document.getElementById('subsonic-phone-qr');
  if (qr) renderPhoneCard(qr, { target, compact: true });
}
function _paintSubsonicClients() {
  const fill = (id, status) => {
    const box = document.getElementById(id);
    if (!box) return;
    box.textContent = '';
    for (const c of clientsWithStatus(status)) {
      const chip = document.createElement('span');
      chip.className = 'subsonic-client-chip' + (status === 'tested' ? ' is-tested' : '');
      chip.textContent = c.name;
      if (status === 'tested') {
        const tag = document.createElement('span');
        tag.className = 'subsonic-client-tag';
        tag.textContent = c.tested_on ? `tested ${c.tested_on}` : 'tested';
        chip.appendChild(tag);
      }
      box.appendChild(chip);
    }
  };
  fill('subsonic-clients-tested', 'tested');
  fill('subsonic-clients-reported', 'reported');
}
function _refreshSubsonicCard() {
  Promise.resolve(window.__sbConfigP).then((c) => _paintSubsonicCard(c || null))
    .catch(() => _paintSubsonicCard(null));
}
(function _wireSubsonicCard() {
  const urlEl = document.getElementById('subsonic-server-url');
  const usrEl = document.getElementById('subsonic-username');
  const cpy   = document.getElementById('btn-copy-subsonic-url');
  if (!urlEl) return;
  urlEl.textContent = _subsonicUrl;
  _paintSubsonicClients();
  _refreshSubsonicCard();
  if (Auth.user) usrEl.textContent = Auth.user.username;
  cpy?.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(_subsonicUrl);
      const orig = cpy.textContent;
      cpy.textContent = 'Copied!';
      setTimeout(() => { cpy.textContent = orig; }, 1300);
    } catch {
      // Fallback for browsers without clipboard permission — select the URL.
      const range = document.createRange();
      range.selectNodeContents(urlEl);
      const sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
    }
  });
})();

// ── HVSC integration (Renderers) ─────────────────────────────────────

// The card's source choice: "online" (downloaded, core/hvsc_download) or
// "local" (the DOCUMENTS folder field).
function _hvscSourceChoice() {
  return document.getElementById('hvsc-source-online')?.checked ? 'online' : 'local';
}

// The saved choice and whether the online collection keeps the documents
// (then the card checks nothing itself) — Check now only for a saved
// "Download from the internet" the card runs.
let _hvscSaved = { src: 'local', byCollection: false };

function _hvscShowSource(src) {
  const row = document.getElementById('hvsc-path-row');
  const now = document.getElementById('btn-hvsc-download-now');
  const info = document.getElementById('hvsc-download-info');
  const own = src === 'online' && _hvscSaved.src === 'online' && !_hvscSaved.byCollection;
  if (row) row.style.display = src === 'online' ? 'none' : '';
  if (now) now.style.display = own ? '' : 'none';
  if (info) info.style.display = (src === 'online' && _hvscSaved.src === 'online'
                                  && info.textContent) ? '' : 'none';
}

function _hvscDate(sec) {
  return sec ? new Date(sec * 1000).toLocaleDateString(undefined,
    { year: 'numeric', month: 'short', day: 'numeric' }) : '';
}

// The download's line under the buttons: which HVSC release, when checked,
// or why the last check failed and when the next one is.  (A failure the
// job box below explains in its own words is not repeated here.)
function _hvscDownloadLine(s) {
  const d = s.download || {};
  if (s.source_setting !== 'online') return '';
  if (d.by_collection) return ['Kept up to date by the HVSC online collection (',
    { text: 'Settings › Online collections', page: 'online-collections', anchor: 'setting-online-hvsc' }, ').'];
  const p = d.progress || {};
  if (d.running || _HVSC_ACTIVE.has(p.phase)) return '';
  if (d.offline && !d.checked_at) return p.phase === 'offline' ? '' : 'Offline mode is on — nothing is downloaded.';
  const parts = [];
  if (d.index_date) parts.push(`song lengths dated ${_hvscDay(d.index_date)}`);
  if (d.checked_at) parts.push(`checked ${_hvscWhen(d.checked_at)}`);
  if (d.error && p.phase !== 'error') parts.push(`last check failed: ${d.error}`);
  if (d.next_at && (d.error || d.checked_at)) parts.push(`next check ${_hvscDate(d.next_at)}`);
  const r = d.last_result;
  if (r && r.scanned && (!p.phase || p.phase === 'idle')) {
    // (after a restart: the job box is empty, the last apply is not)
    parts.push(`applied to ${_hvscN(r.scanned)} SID tracks ${_hvscWhen(r.at)}`);
  }
  return parts.length ? `From ${d.mirror || '6581.nl'} · ${parts.join(' · ')}.` : 'Not downloaded yet.';
}

// ── The check / apply job box ────────────────────────────────────────────
// GET /admin/hvsc/status → download.progress (core/hvsc_download.progress):
// phase starting → connecting → downloading (bytes of the Content-Length,
// file 1 of 2: the song lengths, 2 of 2: the STIL) → checking → installing →
// loading → applying (SID tracks matched of all, then saving), and how it
// ended: done / offline / error.  Server-side, so a reload or reopening
// Settings mid-download shows the same job.  Re-polled every second while one
// runs, the card is on screen and the page visible.
const _HVSC_ACTIVE = new Set(['starting', 'connecting', 'downloading', 'checking',
  'installing', 'loading', 'applying']);
// (checking the song lengths falls between the two files: still Download)
const _HVSC_STEP = { starting: 'download', connecting: 'download', downloading: 'download',
  checking: 'download', installing: 'install', loading: 'apply', applying: 'apply' };
const _HVSC_STEP_SAY = { done: 'Done: ', now: 'Now: ', todo: 'To do: ' };
const _HVSC_STEPS = ['download', 'install', 'apply'];
// No byte for this long while downloading: the box says it is waiting (the
// server gives up after its own 60 s).
const _HVSC_QUIET_S = 12;
let _hvscLastSaid = '';
let _hvscWasActive = false;     // the last status seen had a job running
let _hvscLost = 0;              // status polls failed in a row while one ran

function _hvscDay(iso) {
  return new Date(iso + 'T00:00:00').toLocaleDateString(undefined,
    { year: 'numeric', month: 'short', day: 'numeric' });
}

// A moment as the card says it: the time today, else the date and time.
function _hvscWhen(sec) {
  if (!sec) return '';
  const d = new Date(sec * 1000);
  const time = d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
  return d.toDateString() === new Date().toDateString() ? `today ${time}`
    : `${d.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' })} ${time}`;
}

function _hvscMB(n) {
  const mb = (n || 0) / 1e6;
  return mb >= 10 ? mb.toFixed(0) : mb.toFixed(1);
}

const _hvscN = v => Number(v || 0).toLocaleString();

// What the job box shows for a running phase: { title, pct (null =
// indeterminate), detail }.
function _hvscActiveView(p, mirror) {
  const step = p.steps ? ` (file ${p.step} of ${p.steps})` : '';
  const quiet = Math.max(0, (p.now || 0) - (p.updated_at || p.now || 0));
  const waiting = quiet >= _HVSC_QUIET_S
    ? ` · no data from ${mirror} for ${Math.round(quiet)} s — still waiting` : '';
  switch (p.phase) {
    case 'starting':
      return { title: 'Starting the download…', pct: null, detail: `From ${mirror}` };
    case 'connecting':
      return { title: `Connecting to ${mirror}…`, pct: null,
               detail: `Asking for the ${p.doc || 'song lengths'}${step}${waiting}` };
    case 'downloading': {
      const done = p.done || 0;
      if (p.total) {
        const pct = Math.min(100, Math.floor(done * 100 / p.total));
        return { title: `Downloading the ${p.doc}`, pct,
                 detail: `${_hvscMB(done)} of ${_hvscMB(p.total)} MB${step}${waiting}` };
      }
      return { title: `Downloading the ${p.doc}…`, pct: null,
               detail: `${_hvscMB(done)} MB so far${step}${waiting}` };
    }
    case 'checking':
      return { title: 'Checking the song lengths…', pct: null, detail: '' };
    case 'installing':
      return { title: 'Installing the files…', pct: null,
               detail: p.tunes ? `${_hvscN(p.tunes)} tunes with song lengths` : '' };
    case 'loading':
      return { title: 'Reading the song lengths and STIL…', pct: null,
               detail: p.tunes ? `${_hvscN(p.tunes)} tunes with song lengths` : '' };
    case 'applying': {
      if (p.stage === 'saving') {
        return { title: `Saving ${_hvscN(p.total)} updated SID track${p.total === 1 ? '' : 's'}…`,
                 pct: null, detail: '' };
      }
      const total = p.total || 0;
      const pct = total ? Math.min(100, Math.floor((p.done || 0) * 100 / total)) : 100;
      return { title: 'Applying to your SID tracks', pct,
               detail: `${_hvscN(p.done)} of ${_hvscN(total)} SID tracks`
                 + (p.songlengths ? ` · ${_hvscN(p.songlengths)} song lengths, ${_hvscN(p.stil)} STIL entries` : '') };
    }
    default:
      return { title: '', pct: null, detail: '' };
  }
}

// How a job ended: { type: ok|warn|err, text, action: null|'retry'|'apply' }.
function _hvscOutcome(p, d, inUse) {
  // (a failed check leaves the documents already downloaded in use)
  const kept = inUse ? ' The HVSC database downloaded before stays in use.' : '';
  const when = p.finished_at ? _hvscWhen(p.finished_at) : '';
  if (p.phase === 'offline') {
    return { type: 'warn', action: null,
             text: 'Offline mode is on — nothing is downloaded. The HVSC database downloads once offline '
               + `mode is off (SONIQBOOM_OFFLINE, or "offline" in SoniqBoom.conf).${kept}` };
  }
  if (p.phase === 'error') {
    if (p.error === 'apply') {
      return { type: 'err', action: 'apply', text: `${p.message}${when ? ` Tried ${when}.` : ''}` };
    }
    const wait = p.retry_at && p.retry_at > (p.now || 0);
    const next = wait ? ` ${d.mirror || 'The mirror'} asked to wait — the next try is possible ${_hvscWhen(p.retry_at)}.`
      : (d.next_at ? ` The next automatic try: ${_hvscWhen(d.next_at)}.` : '');
    return { type: 'err', action: wait || p.error === 'superseded' ? null : 'retry',
             text: `${p.message || 'The download failed.'}${when ? ` Tried ${when}.` : ''}${kept}${next}` };
  }
  if (p.phase !== 'done') return null;
  const r = p.result || {};
  const docs = r.songlengths
    ? `${_hvscN(r.songlengths)} song lengths${r.stil ? ` and ${_hvscN(r.stil)} STIL entries` : ''} in use`
    : 'The HVSC database is in use';
  let applied = '';
  if (r.scanned !== undefined) {
    applied = r.scanned
      ? `, applied to ${_hvscN(r.scanned)} SID track${r.scanned === 1 ? '' : 's'} (${_hvscN(r.updated)} updated)`
      : '. There are no SID tracks in your library yet — SID files get their lengths as they are scanned';
  }
  if ((r.kind === 'apply' || r.kind === 'reextract') && !r.songlengths && !r.stil
      && r.scanned !== undefined) {
    // (a local folder without the documents in it)
    return { type: 'warn', action: null,
             text: `No song lengths or STIL were found ${when} — check that the folder is HVSC's `
               + 'DOCUMENTS folder (it holds Songlengths.md5 and STIL.txt).' };
  }
  const extra = [];
  if (r.skipped_catalogue) {
    extra.push(`${_hvscN(r.skipped_catalogue)} SID${r.skipped_catalogue === 1 ? '' : 's'} from online `
      + 'collections get theirs when first played');
  }
  const unread = (r.skipped_missing || 0) + (r.skipped_unreadable || 0);
  if (unread) extra.push(`${_hvscN(unread)} SID file${unread === 1 ? '' : 's'} could not be read`);
  const tail = extra.length ? ` · ${extra.join(' · ')}` : '';
  if (p.stil_missing) {
    return { type: 'warn', action: 'retry',
             text: `Song lengths downloaded ${when}; the STIL commentary did not come and is asked for again `
               + `at the next check. ${_hvscN(r.songlengths)} song lengths in use${applied}${tail}.` };
  }
  if (r.kind === 'reextract') {
    return { type: unread ? 'warn' : 'ok', action: null,
             text: `Done ${when} — ${docs.charAt(0).toLowerCase() + docs.slice(1)}${applied}${tail}.` };
  }
  if (p.unchanged) {
    const dated = d.index_date ? ` (song lengths dated ${_hvscDay(d.index_date)})` : '';
    return { type: 'ok', action: null,
             text: `Already up to date${dated} — checked ${when}${applied}${tail}.` };
  }
  return { type: unread ? 'warn' : 'ok', action: null, text: `Done ${when} — ${docs}${applied}${tail}.` };
}

// The step list: done ✓ / now ● / to do ○ (shape and text, not colour only).
function _hvscPaintSteps(box, phase, ended) {
  const cur = ended ? null : _HVSC_STEP[phase];
  const curIdx = cur ? _HVSC_STEPS.indexOf(cur) : _HVSC_STEPS.length;
  box.querySelectorAll('.hvsc-steps li').forEach((li, i) => {
    const st = i < curIdx ? 'done' : i === curIdx ? 'now' : 'todo';
    li.dataset.state = st;
    let say = li.querySelector('.sr-only');
    if (!say) {
      say = document.createElement('span');
      say.className = 'sr-only';
      li.prepend(say);
    }
    say.textContent = _HVSC_STEP_SAY[st];
    if (st === 'now') li.setAttribute('aria-current', 'step');
    else li.removeAttribute('aria-current');
  });
}

function _hvscRenderJob(s) {
  const box = document.getElementById('hvsc-job');
  const out = document.getElementById('hvsc-outcome');
  const live = document.getElementById('hvsc-job-live');
  if (!box || !out) return false;
  const d = s.download || {};
  const p = d.progress || {};
  const active = _HVSC_ACTIVE.has(p.phase);
  const mirror = d.mirror || '6581.nl';
  // A job of the online download is the card's while it is chosen; an apply
  // job (Re-extract, a local folder's Save) shows under either source.
  const mine = s.source_setting === 'online' && !d.by_collection;
  const show = active && (mine || p.kind === 'reextract' || p.kind === 'apply');
  box.hidden = !show;
  let said = '';
  if (show) {
    const v = _hvscActiveView(p, mirror);
    document.getElementById('hvsc-job-title').textContent = v.title;
    document.getElementById('hvsc-job-pct').textContent = v.pct === null ? '' : `${v.pct} %`;
    document.getElementById('hvsc-job-detail').textContent = v.detail;
    const bar = document.getElementById('hvsc-job-bar');
    const fill = bar.querySelector('.hvsc-job-fill');
    bar.classList.toggle('indeterminate', v.pct === null);
    // (the next file starts at 0: the bar jumps back, it doesn't slide)
    const back = v.pct !== null && v.pct < Number(bar.dataset.pct || 0);
    if (back) fill.style.transition = 'none';
    fill.style.width = v.pct === null ? '' : `${v.pct}%`;
    if (back) { void fill.offsetWidth; fill.style.transition = ''; }
    bar.dataset.pct = v.pct === null ? '0' : String(v.pct);
    if (v.pct === null) {
      bar.removeAttribute('aria-valuenow');
      bar.setAttribute('aria-valuetext', v.detail || v.title);
    } else {
      bar.setAttribute('aria-valuenow', String(v.pct));
      bar.setAttribute('aria-valuetext', `${v.pct} % — ${v.detail}`);
    }
    // The download / install / apply steps only for a download.
    box.querySelector('.hvsc-steps').hidden = p.kind !== 'download';
    _hvscPaintSteps(box, p.phase, false);
    said = v.title;                              // phases, not every percent
  }
  // How the last job ended — shown until the next one starts; an apply's
  // ending under a local folder too.
  const o = !active && (mine || (p.kind && p.kind !== 'download'))
    ? _hvscOutcome(p, d, !!(s.enabled && s.source === 'online')) : null;
  out.hidden = !o;
  const btn = document.getElementById('btn-hvsc-retry');
  if (o) {
    out.className = `admin-msg hvsc-outcome ${o.type}`;
    document.getElementById('hvsc-outcome-text').textContent = o.text;
    btn.hidden = !o.action;
    btn.dataset.action = o.action || '';
    btn.textContent = o.action === 'apply' ? 'Apply to SID tracks' : 'Retry';
    said = o.text;
  }
  // (announced: phases and an ending seen happen — not the last ending
  // found on opening the card)
  if (live && said && said !== _hvscLastSaid) {
    if (active || _hvscWasActive) live.textContent = said;
    _hvscLastSaid = said;
  }
  if (!active && _hvscWasActive) {
    // The job box says how it ended: a Save / Check now line goes.
    const msg = document.getElementById('admin-hvsc-msg');
    if (msg && msg.classList.contains('info')) showMsg('admin-hvsc-msg', '');
  }
  _hvscWasActive = active;
  // No double start: Check now and Re-extract wait while a job runs.
  for (const id of ['btn-hvsc-download-now', 'btn-rescan-sids', 'btn-hvsc-retry']) {
    const b = document.getElementById(id);
    if (!b) continue;
    b.disabled = active;
    b.title = active ? 'Wait for the HVSC check under way to finish'
      : (b.dataset.idleTitle ?? b.title);
  }
  return active;
}
document.querySelectorAll('#btn-hvsc-download-now, #btn-rescan-sids, #btn-hvsc-retry').forEach(b => {
  b.dataset.idleTitle = b.title;
});

let _hvscPoll = null;
let _hvscPolls = 0;
let _hvscSeq = 0;
const _HVSC_POLL_MS = 1000;

function _hvscCardShown() {
  return _isOpen && !document.hidden && !!document.getElementById('hvsc-section')?.offsetParent;
}

async function loadHvscStatus() {
  const pathEl   = document.getElementById('setting-hvsc-path');
  const statusEl = document.getElementById('hvsc-status');
  const sidHint  = document.getElementById('setting-sid-duration-hint');
  if (!pathEl || !statusEl) return;
  const seq = ++_hvscSeq;
  let s;
  try {
    const res = await api('/admin/hvsc/status');
    s = await res.json();
  } catch {
    // A job was running: keep asking (the server restarting, a proxy's
    // 502) — the box says so instead of freezing on the last percentage.
    if (seq === _hvscSeq && _hvscWasActive && _hvscCardShown()) {
      _hvscLost++;
      const det = document.getElementById('hvsc-job-detail');
      if (det) det.textContent = 'Lost contact with the server — trying again…';
      clearTimeout(_hvscPoll);
      _hvscPoll = setTimeout(loadHvscStatus, Math.min(10000, 1000 * 2 ** Math.min(_hvscLost, 4)));
    }
    return;
  }
  _hvscLost = 0;
  try {
    if (seq !== _hvscSeq) return;              // a newer poll took over
    const src = s.source_setting === 'online' ? 'online' : 'local';
    _hvscSaved = { src, byCollection: !!(s.download || {}).by_collection };
    // The folder and source are a form with its own Save: what was typed or
    // clicked and not saved yet stays while a job is polled (_forms).
    _forms.fill('hvsc', () => {
      if (document.activeElement !== pathEl) pathEl.value = s.local_path ?? s.docs_path ?? '';
      const radio = document.getElementById(`hvsc-source-${src}`);
      if (radio) radio.checked = true;
      _hvscRadioDirty = false;
    });
    const info = document.getElementById('hvsc-download-info');
    if (info) {
      const line = _hvscDownloadLine(s);
      // (words, or words with a Settings link: settings_open.js)
      if (Array.isArray(line)) fillWithSettingsLinks(info, line, { isAdmin: true });
      else info.textContent = line;
      info.style.display = line ? '' : 'none';
    }
    _hvscShowSource(_hvscRadioDirty ? _hvscSourceChoice() : src);
    const active = _hvscRenderJob(s);
    // While a job runs: look again every second — only while the card is
    // on screen (Renderers opening, or the page coming back, looks
    // again).  A minute's grace after Save for the first download to begin.
    clearTimeout(_hvscPoll);
    _hvscPoll = null;
    const d = s.download || {};
    const pending = src === 'online' && !d.by_collection && !d.offline && !s.enabled
      && !d.error && _hvscPolls < 60;
    if ((active || pending) && _hvscCardShown()) {
      _hvscPolls = active ? 0 : _hvscPolls + 1;
      _hvscPoll = setTimeout(loadHvscStatus, _HVSC_POLL_MS);
    } else {
      _hvscPolls = 0;
    }
    if (s.enabled && (s.songlengths || s.stil)) {
      statusEl.classList.remove('off', 'busy');
      statusEl.classList.add('on');
      const from = s.source !== 'online' ? 'loaded'
        : (s.source_setting === 'online' ? 'downloaded' : 'from the online HVSC collection');
      statusEl.textContent = `${from} · ${s.songlengths.toLocaleString()} song lengths · ${s.stil.toLocaleString()} STIL entries`;
      // Surface the "fallback only" semantics on the SID-duration field
      // under Renderers so users understand HVSC is in charge.
      if (sidHint) {
        sidHint.textContent =
          `Fallback only — ${s.songlengths.toLocaleString()} tunes use their exact HVSC length instead.`;
        sidHint.style.color = 'var(--accent)';
      }
    } else if (s.enabled) {
      statusEl.classList.remove('off', 'busy');
      statusEl.classList.add('on');
      statusEl.textContent = 'configured (waiting for first lookup)';
      if (sidHint) {
        sidHint.textContent = 'Fallback only — HVSC is configured and overrides this per tune.';
        sidHint.style.color = 'var(--accent)';
      }
    } else if (pending || (active && (d.progress || {}).kind === 'download')) {
      // The first download under way: no data yet, but not "disabled" either
      statusEl.classList.remove('on', 'off');
      statusEl.classList.add('busy');
      statusEl.textContent = 'downloading…';
    } else {
      statusEl.classList.remove('on', 'busy');
      statusEl.classList.add('off');
      statusEl.textContent = 'disabled';
      if (sidHint) {
        sidHint.textContent = 'Used for every SID tune. Configure HVSC under Renderers to get exact per-tune durations.';
        sidHint.style.color = 'var(--text2)';
      }
    }
    return s;
  } catch { /* ignore */ }
}

document.addEventListener('visibilitychange', () => {
  if (!document.hidden) {
    if (_hvscCardShown()) loadHvscStatus().catch(() => {});
  } else {
    clearTimeout(_hvscPoll);
    _hvscPoll = null;
  }
});

let _hvscRadioDirty = false;      // a source clicked, not saved yet
document.querySelectorAll('input[name="hvsc-source"]').forEach(r =>
  r.addEventListener('change', () => {
    _hvscRadioDirty = _hvscSourceChoice() !== _hvscSaved.src;
    _hvscShowSource(_hvscSourceChoice());
  }));

// Keyboard focus stays on the card when the clicked button is disabled or
// hidden by the job it started: the job box (or how it ended) takes it.
function _hvscKeepFocus() {
  const f = document.activeElement;
  if (f && f !== document.body && !f.disabled && f.offsetParent) return;
  const box = document.getElementById('hvsc-job');
  const out = document.getElementById('hvsc-outcome');
  const to = box && !box.hidden ? box : (out && !out.hidden ? out : null);
  to?.focus({ preventScroll: true });
}

// Check now / Retry: the check starts on the server and the job box
// follows it.
async function _hvscCheckNow() {
  showMsg('admin-hvsc-msg', '');
  try {
    const res = await api('/admin/hvsc/download-now', { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    if (data.error) {
      showMsg('admin-hvsc-msg', `Can't check now: ${data.error}.`, 'err');
    }
  } catch (err) {
    showMsg('admin-hvsc-msg', `Network error: ${err.message}`, 'err');
  }
  await loadHvscStatus();
  _hvscKeepFocus();
}

document.getElementById('btn-hvsc-download-now')?.addEventListener('click', async (e) => {
  e.currentTarget.disabled = true;
  await _hvscCheckNow();
});

document.getElementById('btn-hvsc-retry')?.addEventListener('click', async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true;
  if (btn.dataset.action === 'apply') await _hvscReextract();
  else await _hvscCheckNow();
});

async function _saveHvscSource() {
  const path = (document.getElementById('setting-hvsc-path')?.value || '').trim();
  const source = _hvscSourceChoice();
  try {
    const res = await api('/admin/settings', {
      method: 'PUT',
      body:   JSON.stringify({ renderers: { hvsc_source: source, hvsc_docs_path: path } }),
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      showMsg('admin-hvsc-msg', `Failed: ${data.detail || res.status}`, 'err');
      return false;
    }
    _hvscRadioDirty = false;
    _forms.markClean('hvsc');          // (saved: the status read below fills it again)
    showMsg('admin-hvsc-msg', '');
    const s = (await loadHvscStatus()) || {};
    const d = s.download || {};
    const p = d.progress || {};
    if (source !== 'online') {
      showMsg('admin-hvsc-msg', path ? 'Saved. Reading the HVSC folder…' : 'Saved — no HVSC database in use.',
              path ? 'info' : 'ok');
    } else if (d.by_collection) {
      showMsg('admin-hvsc-msg', 'Saved. The HVSC online collection keeps the database up to date.', 'ok');
    } else if (!_HVSC_ACTIVE.has(p.phase) && s.enabled && s.source === 'online') {
      // Nothing due: the downloaded database stays in use as it is.
      showMsg('admin-hvsc-msg', 'Saved. The downloaded HVSC database stays in use'
        + (d.checked_at ? ` (checked ${_hvscWhen(d.checked_at)})` : '')
        + (d.next_at ? ` — next check ${_hvscWhen(d.next_at)}.` : '.'), 'ok');
    } else if (!_HVSC_ACTIVE.has(p.phase) && !d.offline && !d.error && d.next_at) {
      // (a scheduled check ran within the hour: the next one waits)
      showMsg('admin-hvsc-msg', `Saved. The HVSC database downloads at the next check, `
        + `${_hvscWhen(d.next_at)} — or click Check now.`, 'info');
    }
    // (else the job box below says what happens now)
    return true;
  } catch (err) {
    showMsg('admin-hvsc-msg', `Network error: ${err.message}`, 'err');
    return false;
  }
}
document.getElementById('btn-save-hvsc')?.addEventListener('click', () => _saveForm('hvsc'));

// Re-extract SID metadata: the pass runs while the request is open; the job
// box shows its progress meanwhile and its result after.
async function _hvscReextract() {
  showMsg('admin-hvsc-msg', '');
  const req = api('/admin/hvsc/rescan-sids', { method: 'POST' });
  setTimeout(() => { loadHvscStatus().then(_hvscKeepFocus).catch(() => {}); }, 300);
  try {
    const res = await req;
    const data = await res.json().catch(() => ({}));
    if (data.busy) showMsg('admin-hvsc-msg', data.message, 'info');
    else if (data.message && data.scanned === undefined) {
      showMsg('admin-hvsc-msg', data.message, 'warn');          // HVSC not set up
    }
  } catch (err) {
    showMsg('admin-hvsc-msg', `Failed: ${err.message}`, 'err');
  }
  await loadHvscStatus();
  _hvscKeepFocus();
}

document.getElementById('btn-rescan-sids')?.addEventListener('click', async (e) => {
  e.currentTarget.disabled = true;
  await _hvscReextract();
});

// Clean up scan-dir rows that an older release auto-imported from the
// HVSC tree.  Removes only entries that live under the HVSC root and
// contain exclusively SID tracks — anything mixed gets left alone.
document.getElementById('btn-hvsc-cleanup')?.addEventListener('click', async () => {
  const ok = await styledConfirm(
    'Remove scan-dir entries under the HVSC tree that contain only SID tracks?  '
    + 'Your tracks stay in the library; only the redundant folder rows are removed.',
    { title: 'Clean up HVSC folders', okLabel: 'Remove', dangerColor: true },
  );
  if (!ok) return;
  try {
    const res = await api('/admin/hvsc/cleanup-orphans', { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      showMsg('admin-hvsc-msg', `Failed: ${data.detail || res.status}`, 'err');
      return;
    }
    showMsg('admin-hvsc-msg', data.message || 'Cleaned up.', 'ok');
    // Refresh the library-folders panel so the user sees the rows disappear.
    if (typeof loadDirs === 'function') loadDirs();
    document.dispatchEvent(new CustomEvent('soniqboom:dirs-changed'));
  } catch (err) {
    showMsg('admin-hvsc-msg', `Network error: ${err.message}`, 'err');
  }
});

// ── Amiga resampler, stereo width, loops / endings (Renderers) ──────────
// core/render_options.py — the server validates every value; a width saved
// outside the presets (SoniqBoom.conf) is shown as its own option.
function _fillWidthSelect(el, value) {
  if (!el) return;
  const v = value === null || value === undefined ? '' : String(value);
  if (v !== '' && ![...el.options].some((o) => o.value === v)) {
    const o = document.createElement('option');
    o.value = v;
    o.textContent = `${v} %`;
    el.appendChild(o);
  }
  el.value = v;
}
function _fillSelect(id, value) {
  const el = document.getElementById(id);
  if (!el || value === undefined || value === null) return;
  const v = String(value);
  if (![...el.options].some((o) => o.value === v)) {
    const o = document.createElement('option');
    o.value = v;
    o.textContent = id.endsWith('-loops') ? `${v} times` : `${v} s`;
    el.appendChild(o);
  }
  el.value = v;
}
function _fillRenderOptions(r) {
  if (!r) return;
  _fillSelect('setting-amiga-resampler', r.amiga_resampler || 'auto');
  _fillWidthSelect(document.getElementById('setting-stereo-width'),
                   Number.isFinite(Number(r.stereo_width)) ? Number(r.stereo_width) : 100);
  _fillSelect('setting-tracker-loops', Number(r.tracker_loops) || 0);
  _fillSelect('setting-tracker-fade', Number(r.tracker_fade) >= 0 ? Number(r.tracker_fade) : -1);
  _fillSelect('setting-chip-loops', Number(r.chip_loops) || 0);
  _fillSelect('setting-chip-fade', Number(r.chip_fade) >= 0 ? Number(r.chip_fade) : -1);
  _fillSelect('setting-sid-fade', Number(r.sid_fade) || 0);
}

async function _saveRenderOptions() {
  const val = (id) => document.getElementById(id)?.value;
  const renderers = {
    amiga_resampler: val('setting-amiga-resampler') || 'auto',
    stereo_width: Number(val('setting-stereo-width') ?? 100),
    tracker_loops: Number(val('setting-tracker-loops') || 0),
    tracker_fade: Number(val('setting-tracker-fade') ?? -1),
    chip_loops: Number(val('setting-chip-loops') || 0),
    chip_fade: Number(val('setting-chip-fade') ?? -1),
    sid_fade: Number(val('setting-sid-fade') || 0),
  };
  try {
    await api('/admin/settings', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ renderers }),
    });
    // The web player's default width is the server's: this page follows it now.
    window.__sbConfig = { ...(window.__sbConfig || {}), stereo_width: renderers.stereo_width };
    Player.setStereoWidth(Player.stereoWidthOwn);
    showMsg('admin-render-options-msg',
            'Saved. Tunes are rendered with these options from their next play; '
            + 'the stereo width applies at once.', 'ok');
    return true;
  } catch (err) {
    showMsg('admin-render-options-msg', `Save failed: ${err.message}`, 'err');
    return false;
  }
}
document.getElementById('btn-save-render-options')?.addEventListener('click', () => _saveForm('render'));

// ── SID fidelity (Renderers) ─────────────────────────────────────────────

async function _saveSidOptions() {
  const modelEl = document.getElementById('setting-sid-model');
  const forceEl = document.getElementById('setting-sid-model-force');
  const filterEl = document.getElementById('setting-sid-filter');
  const curveEl = document.getElementById('setting-sid-fcurve');
  const boostEl = document.getElementById('setting-sid-digiboost');
  // Empty curve field = "engine default" = the backend's -1 sentinel.
  // Anything non-empty must be a real 0..1 number — the backend silently
  // coerces out-of-range values to the default, which would show "Saved"
  // while quietly discarding the user's input.
  const rawCurve = (curveEl?.value || '').trim();
  const curve = rawCurve === '' ? -1 : parseFloat(rawCurve);
  if (rawCurve !== '' && (!Number.isFinite(curve) || curve < 0 || curve > 1)) {
    showMsg('admin-sidfid-msg',
            'Filter curve must be between 0.0 and 1.0 (or empty for the '
            + 'engine default) — nothing was saved.', 'err');
    return false;
  }
  try {
    // api() throws on non-2xx with the backend detail in err.message.
    await api('/admin/settings', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ renderers: {
        sid_model: modelEl?.value || 'auto',
        sid_model_force: !!forceEl?.checked,
        sid_filter: filterEl ? !!filterEl.checked : true,
        sid_filter_curve: curve,
        sid_digiboost: !!boostEl?.checked,
      } }),
    });
    showMsg('admin-sidfid-msg',
            'Saved. New renders use these options; cached tunes keep their '
            + 'old sound until the SID cache is cleared.', 'ok');
    return true;
  } catch (err) {
    showMsg('admin-sidfid-msg', `Save failed: ${err.message}`, 'err');
    return false;
  }
}
document.getElementById('btn-save-sidfid')?.addEventListener('click', () => _saveForm('sid'));

// ── MIDI synths (Renderers) ──────────────────────────────────────────────

// The MT-32 ROM folder's state line: "not set", what libmt32emu found in it,
// or why it can't be used (``GET /admin/mt32``; ``path``: a typed folder,
// not saved yet).
function _renderMt32State(st) {
  const el = document.getElementById('mt32-rom-state');
  if (!el) return;
  el.classList.remove('mt32-ok', 'mt32-bad');
  if (!st || st.state === 'not_set') {
    el.textContent = 'MT-32 ROMs not set.';
  } else if (st.state === 'ok') {
    const machine = String(st.machine || '').toUpperCase().replace(/_/g, ' ');
    el.textContent = `ROMs found: ${st.control || 'control ROM'} and ${st.pcm || 'PCM ROM'}`
      + (machine ? ` (${machine})` : '') + '.';
    el.classList.add('mt32-ok');
  } else {
    el.textContent = `MT-32 ROMs not usable: ${st.error || 'no ROMs found.'}`;
    el.classList.add('mt32-bad');
  }
}

async function loadMt32State(path) {
  try {
    const q = path === undefined ? '' : `?path=${encodeURIComponent(path)}`;
    const res = await api(`/admin/mt32${q}`);
    _renderMt32State(await res.json());
  } catch {
    _renderMt32State({ state: 'invalid', error: 'the server didn\u2019t answer.' });
  }
}

document.getElementById('btn-check-mt32')?.addEventListener('click', () => {
  const el = document.getElementById('setting-mt32-rom-dir');
  loadMt32State((el?.value || '').trim());
});

async function _saveMidiSynths() {
  const midi = document.getElementById('setting-midi-synth')?.value || 'soundfont';
  const game = document.getElementById('setting-game-midi-synth')?.value || 'opl3';
  const dir = (document.getElementById('setting-mt32-rom-dir')?.value || '').trim();
  try {
    await api('/admin/settings', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ renderers: {
        midi_synth: midi, game_midi_synth: game, mt32_rom_dir: dir,
      } }),
    });
    const mt32 = midi === 'mt32' || game === 'mt32';
    showMsg('admin-midisynth-msg',
            mt32 && !dir ? 'Saved. MT-32 ROMs not set — MT-32 songs won\u2019t play until '
                           + 'you choose the ROM folder.'
                         : 'Saved. Songs play on the new synth from their next play.', 'ok');
    loadMt32State();
    return true;
  } catch (err) {
    showMsg('admin-midisynth-msg', `Save failed: ${err.message}`, 'err');
    return false;
  }
}
document.getElementById('btn-save-midi-synths')?.addEventListener('click', () => _saveForm('midi'));

// ── Renderer binary paths (Renderers) ────────────────────────────────────

async function _saveRendererPaths() {
  const renderers = {};
  for (const name of _RENDERER_PATH_NAMES) {
    const el = document.getElementById(`setting-path-${name}`);
    if (el) renderers[`${name}_path`] = el.value.trim();
  }
  try {
    // api() throws on non-2xx with the backend detail in err.message.
    await api('/admin/settings', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ renderers }),
    });
    showMsg('admin-rpaths-msg', 'Saved — re-checking renderer status…', 'info');
    loadRendererStatus();   // reflect the new paths in the chips above
    return true;
  } catch (err) {
    showMsg('admin-rpaths-msg', `Save failed: ${err.message}`, 'err');
    return false;
  }
}
document.getElementById('btn-save-renderer-paths')?.addEventListener('click', () => _saveForm('paths'));

// ── Scene metadata (Modland) ─────────────────────────────────────────────────

function _renderSceneStatus(s) {
  const line = document.getElementById('scene-status-line');
  if (!line) return;
  if (!s || typeof s !== 'object') { line.textContent = 'Index: —'; return; }
  let txt;
  if (s.refreshing) {
    txt = 'Index: downloading…';
  } else if (!s.index_rows) {
    txt = 'Index: not downloaded yet';
  } else {
    const built = s.index_built_at
      ? new Date(s.index_built_at * 1000).toLocaleDateString() : 'unknown date';
    txt = `Index: ${s.index_rows.toLocaleString()} entries (built ${built})`;
  }
  if (s.applying) txt += ' · applying…';
  else if (s.last_apply) {
    txt += ` · last apply: ${s.last_apply.matched.toLocaleString()} matched, `
         + `${s.last_apply.updated.toLocaleString()} updated`;
  }
  if (s.error) txt += ` · ${s.error}`;
  line.textContent = txt;
}

async function loadSceneStatus() {
  try {
    const res = await api('/admin/scene/status');
    if (res.ok) _renderSceneStatus(await res.json());
  } catch (_) { /* non-critical */ }
}

document.getElementById('btn-scene-refresh')?.addEventListener('click', async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true;
  const line = document.getElementById('scene-status-line');
  if (line) line.textContent = 'Index: downloading (~21 MB — can take a minute)…';
  try {
    const res = await api('/admin/scene/refresh-index', { method: 'POST' });
    const s = await res.json().catch(() => null);
    _renderSceneStatus(s);
    if (s && !s.error) showMsg('admin-scene-msg', 'Index refreshed.', 'ok');
    else showMsg('admin-scene-msg', (s && s.error) || `Failed: ${res.status}`, 'err');
  } catch (err) {
    // api() throws on non-2xx too — err.message carries the backend detail.
    showMsg('admin-scene-msg', `Refresh failed: ${err.message}`, 'err');
    loadSceneStatus();
  } finally {
    btn.disabled = false;
  }
});

document.getElementById('btn-scene-apply')?.addEventListener('click', async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true;
  try {
    const res = await api('/admin/scene/apply', { method: 'POST' });
    const s = await res.json().catch(() => null);
    _renderSceneStatus(s);
    if (s && !s.error) {
      const la = s.last_apply || {};
      const albums = typeof la.albums === 'number'
        ? ` (${la.albums.toLocaleString()} album change${la.albums === 1 ? '' : 's'})` : '';
      showMsg('admin-scene-msg',
              `Applied: ${(la.matched ?? 0).toLocaleString()} matched, `
              + `${(la.updated ?? 0).toLocaleString()} tracks updated${albums}.`, 'ok');
      // Artists, albums and scene paths changed: the open library view refreshes (app.js).
      if ((Number(la.updated) || 0) > 0) document.dispatchEvent(new CustomEvent('soniqboom:library-changed'));
    } else {
      showMsg('admin-scene-msg', (s && s.error) || `Failed: ${res.status}`, 'err');
    }
  } catch (err) {
    // api() throws on non-2xx too — err.message carries the backend detail.
    showMsg('admin-scene-msg', `Apply failed: ${err.message}`, 'err');
  } finally {
    btn.disabled = false;
  }
});

// ── Metadata: game names from archive names (game-title lists) ───────────

const _GT_NAMES = { tosec: 'TOSEC', redump: 'Redump' };
const _GT_FILES = { tosec: 'pack', redump: 'lists' };   // what its kept files are called
let _gtPoll = null;
let _gtLastBusy = false;
let _gtFailedPolls = 0;
const _gtWasBusy = {};

function _gtBusy(job) {
  return !!job && !['done', 'error', 'interrupted', undefined].includes(job.state);
}

// "N retro tracks take their game from their archive's name" (+ how many more
// carry it only as another name, below a higher-ranked source).
function _gtNamedText(primary, named) {
  const p = Number(primary) || 0, n = Number(named) || 0;
  let txt = `${_fmtCount(p)} retro track(s) take their game from their archive's name`;
  if (n > p) txt += ` (${_fmtCount(n - p)} more list it as another name)`;
  return txt;
}

function _renderGameTitlesStatus(s) {
  const line = document.getElementById('md-game-titles-status');
  if (!line || !s || typeof s !== 'object') return;
  const parts = [];
  if (Number(s.titles) > 0) parts.push(`${_fmtCount(s.titles)} distinct titles`);
  let busy = !!s.pass_busy;
  for (const [src, d] of Object.entries(s.downloads || {})) {
    const name = _GT_NAMES[src] || src;
    const kind = _GT_FILES[src] || 'files';
    const dl = document.getElementById(`md-gt-dl-${src}`);
    const rm = document.getElementById(`md-gt-rm-${src}`);
    const del = document.getElementById(`md-gt-del-${src}`);
    const stop = document.getElementById(`md-gt-stop-${src}`);
    const files = d.files && typeof d.files === 'object' ? d.files : null;
    const resumable = !!(files && files.resumable);
    const size = files ? _fmtBytes(Number(files.bytes)) : '';
    const running = _gtBusy(d);
    busy = busy || running;
    if (running) {
      let txt = `${name}: ${d.message || 'working'}`;
      if (d.state === 'downloading' && Number(d.total) > 1e6) {
        txt += ` (${(Number(d.bytes || 0) / 1e6).toFixed(0)} of ${(Number(d.total) / 1e6).toFixed(0)} MB)`;
      }
      parts.push(txt + '…');
    } else if (d.state === 'error' || d.state === 'interrupted') {
      parts.push(`${name}: ${d.message}${d.present ? ' (the earlier list is kept)' : ''}`);
    } else if (d.present) {
      let txt = `${name} downloaded ${d.downloaded || ''}`.trim();
      const missing = Array.isArray(d.systems_failed) ? d.systems_failed.length : 0;
      if (resumable) txt += ' (a stopped update can be continued)';
      else if (missing) txt += ` (${missing} system${missing === 1 ? '' : 's'} could not be fetched — Update to retry)`;
      if (files) txt += `, the downloaded ${kind} kept (${size})`;
      parts.push(txt);
    } else if (resumable) {
      parts.push(`${name}: ${files.done} of ${files.of} systems downloaded — continue the download for the rest`);
    } else if (files) {
      parts.push(`${name} not in use — the downloaded ${kind}${files.release ? ` of ${files.release}` : ''} kept (${size})`);
    }
    if (dl) {
      if (!dl.dataset.label) dl.dataset.label = dl.textContent;      // "Download X (~N MB)"
      dl.disabled = running;
      let label = dl.dataset.label;
      let local = false;
      if (resumable) label = `Continue the ${name} download`;
      else if (d.present) label = `Update ${name}`;
      else if (files) { label = `Add ${name} from the downloaded ${kind}`; local = true; }
      dl.textContent = label;
      dl.dataset.gtLocal = local ? '1' : '';
    }
    if (rm) rm.hidden = !d.present || running;
    if (del) {
      del.hidden = !files || running;
      del.textContent = `Delete the downloaded ${kind}`;
      del.setAttribute('aria-label', `Delete the downloaded ${name} ${kind}${files ? ` (${size})` : ''}`);
    }
    if (stop) stop.hidden = !running;
    // A download that just finished: the game names update in the background.
    if (_gtWasBusy[src] && !running) {
      if (d.state === 'done') {
        const changed = d.changed !== false;
        const partial = Array.isArray(d.systems_failed) && d.systems_failed.length;
        const said = d.message && d.message !== 'Downloaded';
        let msg = said ? `${name}: ${d.message}` : `${name} titles downloaded`;
        if (changed) msg += said ? '. Game names are being updated.' : '; game names are being updated.';
        else msg += '.';
        showMsg('md-game-titles-msg', msg, partial ? 'info' : 'ok');
        if (changed) setTimeout(() => document.dispatchEvent(new CustomEvent('soniqboom:library-changed')), 4000);
      } else if (d.state === 'error') {
        showMsg('md-game-titles-msg', `${name}: ${d.message}`, 'err');
      } else if (d.state === 'interrupted') {
        showMsg('md-game-titles-msg', `${name}: ${d.message}`, 'info');
      }
    }
    _gtWasBusy[src] = running;
  }
  const lp = s.last_pass;
  if (s.pass_waiting_for_scan) parts.push('game names update when the scan finishes');
  else if (s.pass_busy) parts.push('updating game names…');
  else if (lp && typeof lp.named === 'number') parts.push(_gtNamedText(lp.primary, lp.named));
  if (s.enabled === false) parts.push('off');
  line.textContent = `Game title lists: ${parts.join(' · ') || '—'}`;
  // A live region: while it changes every poll, screen readers wait (aria-busy)
  // and announce the settled line.
  line.setAttribute('aria-busy', busy ? 'true' : 'false');
  _gtLastBusy = busy;
  _gtFailedPolls = 0;
  clearTimeout(_gtPoll);
  if (busy) _gtPoll = setTimeout(loadGameTitlesStatus, 1500);
}

async function loadGameTitlesStatus() {
  try {
    const res = await api('/admin/game-titles/status');
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    _renderGameTitlesStatus(await res.json());
  } catch (_) {
    // The server may be restarting mid-download: keep asking while something
    // was running (backing off), so the line doesn't freeze on old progress.
    if (_gtLastBusy) {
      _gtFailedPolls += 1;
      const line = document.getElementById('md-game-titles-status');
      if (line && _gtFailedPolls === 1) line.textContent = 'Game title lists: waiting for the server…';
      clearTimeout(_gtPoll);
      _gtPoll = setTimeout(loadGameTitlesStatus, Math.min(15000, 1500 * 2 ** _gtFailedPolls));
    }
  }
}

function _gtFocusMain(src) {
  const dl = document.getElementById(`md-gt-dl-${src}`);
  if (dl && !dl.hidden) dl.focus();
}

document.querySelectorAll('[data-gt-source]').forEach(btn => btn.addEventListener('click', async () => {
  const src = btn.dataset.gtSource;
  const local = btn.dataset.gtLocal === '1';
  const name = _GT_NAMES[src] || src;
  btn.disabled = true;
  showMsg('md-game-titles-msg', local
    ? `Adding the ${name} title list from the downloaded ${_GT_FILES[src] || 'files'}…`
    : `Downloading the ${name} title list…`, 'info');
  try {
    const res = await api(`/admin/game-titles/download/${src}${local ? '?local=true' : ''}`, { method: 'POST' });
    if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || `HTTP ${res.status}`);
    await loadGameTitlesStatus();
  } catch (err) {
    btn.disabled = false;
    showMsg('md-game-titles-msg', `Could not start the download: ${err.message}`, 'err');
  }
}));

document.querySelectorAll('[data-gt-stop]').forEach(btn => btn.addEventListener('click', async () => {
  const src = btn.dataset.gtStop;
  btn.disabled = true;
  try {
    const res = await api(`/admin/game-titles/download/${src}/stop`, { method: 'POST' });
    if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || `HTTP ${res.status}`);
    _renderGameTitlesStatus(await res.json());
    _gtFocusMain(src);
  } catch (err) {
    showMsg('md-game-titles-msg', `Could not stop the download: ${err.message}`, 'err');
  } finally {
    btn.disabled = false;
  }
}));

document.querySelectorAll('[data-gt-remove]').forEach(btn => btn.addEventListener('click', async () => {
  const src = btn.dataset.gtRemove;
  const name = _GT_NAMES[src] || src;
  btn.disabled = true;
  try {
    const res = await api(`/admin/game-titles/download/${src}`, { method: 'DELETE' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const st = await res.json();
    _renderGameTitlesStatus(st);
    const kept = st && st.downloads && st.downloads[src] && st.downloads[src].files;
    showMsg('md-game-titles-msg', `Removed the ${name} title list; game names are being updated.`
      + (kept ? ` The downloaded ${_GT_FILES[src] || 'files'} ${src === 'tosec' ? 'is' : 'are'} kept — Add ${name} puts the list back without downloading.` : ''), 'ok');
    document.dispatchEvent(new CustomEvent('soniqboom:library-changed'));
    _gtFocusMain(src);
  } catch (err) {
    showMsg('md-game-titles-msg', `Could not remove the list: ${err.message}`, 'err');
  } finally {
    btn.disabled = false;
  }
}));

document.querySelectorAll('[data-gt-delete]').forEach(btn => btn.addEventListener('click', async () => {
  const src = btn.dataset.gtDelete;
  const name = _GT_NAMES[src] || src;
  const kind = _GT_FILES[src] || 'files';
  const ok = await styledConfirm(
    `The downloaded ${name} ${kind} ${src === 'tosec' ? 'is' : 'are'} deleted from SoniqBoom's data folder; `
    + 'your title list stays and your music files are not touched. The next download fetches '
    + `${src === 'tosec' ? 'it' : 'them'} again.`,
    { title: `Delete the downloaded ${name} ${kind}?`, okLabel: 'Delete' });
  if (!ok) return;
  btn.disabled = true;
  try {
    const res = await api(`/admin/game-titles/files/${src}`, { method: 'DELETE' });
    if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || `HTTP ${res.status}`);
    _renderGameTitlesStatus(await res.json());
    showMsg('md-game-titles-msg', `Deleted the downloaded ${name} ${kind}.`, 'ok');
    _gtFocusMain(src);
  } catch (err) {
    showMsg('md-game-titles-msg', `Could not delete the files: ${err.message}`, 'err');
  } finally {
    btn.disabled = false;
  }
}));

// ── Metadata: UADE song database (audacious-uade-tools) ──────────────────

function _renderSongdbStatus(s) {
  const line = document.getElementById('md-songdb-status');
  if (!line) return;
  if (!s || typeof s !== 'object') { line.textContent = 'Index: —'; return; }
  let txt;
  if (s.refreshing)                     txt = 'Index: downloading…';
  else if (!s.exists || !s.meta_rows)   txt = 'Index: not downloaded yet';
  else {
    const built = s.built_at ? new Date(s.built_at * 1000).toLocaleDateString() : 'unknown date';
    txt = `Index: ${Number(s.meta_rows).toLocaleString()} songs with metadata, `
        + `${Number(s.length_rows || 0).toLocaleString()} with lengths (built ${built})`;
    // Which upstream set is installed: the reviewed commit, or — only when that
    // commit was gone upstream — the latest files, which nobody has checked.
    if (s.source_set === 'validated') txt += ` \u00b7 validated set (${String(s.validated_commit || '').slice(0, 7)})`;
    else if (s.source_set === 'latest') txt += ' \u00b7 latest files from GitHub (not validated)';
    else if (s.source_set === 'unknown') txt += ' \u00b7 refresh to install the validated set';
    if (s.newer_upstream && s.newer_upstream.date) {
      txt += ` \u00b7 newer data upstream since ${new Date(s.newer_upstream.date).toLocaleDateString()} (not validated)`;
    }
  }
  if (s.applying) txt += ' · applying…';
  else if (s.last_apply) {
    txt += ` · last apply: ${Number(s.last_apply.matched || 0).toLocaleString()} matched, `
         + `${Number(s.last_apply.updated || 0).toLocaleString()} updated`;
  }
  if (s.error) txt += ` · ${s.error}`;
  line.textContent = txt;
  const cb = document.getElementById('md-songdb-autoapply');
  if (cb && typeof s.auto_apply === 'boolean') cb.checked = s.auto_apply;
}

async function loadSongdbStatus() {
  try {
    const res = await api('/admin/songdb/status');
    if (res.ok) _renderSongdbStatus(await res.json());
  } catch (_) { /* non-critical */ }
}

document.getElementById('md-songdb-autoapply')?.addEventListener('change', async (e) => {
  const cb = e.currentTarget; const enabled = cb.checked; cb.disabled = true;
  try {
    const res = await api('/admin/songdb/auto-apply',
                          { method: 'POST', body: JSON.stringify({ enabled }) });
    const s = await res.json().catch(() => null);
    if (s && !s.error) _renderSongdbStatus(s);
    else { cb.checked = !enabled; showMsg('md-songdb-msg', (s && s.error) || `Failed: ${res.status}`, 'err'); }
  } catch (err) {
    cb.checked = !enabled; showMsg('md-songdb-msg', `Failed: ${err.message}`, 'err');
  } finally { cb.disabled = false; }
});

document.getElementById('md-songdb-refresh')?.addEventListener('click', async (e) => {
  const btn = e.currentTarget; btn.disabled = true;
  const line = document.getElementById('md-songdb-status');
  if (line) line.textContent = 'Index: downloading (~27 MB — can take a minute)…';
  try {
    const res = await api('/admin/songdb/refresh-index', { method: 'POST' });
    const s = await res.json().catch(() => null);
    _renderSongdbStatus(s);
    if (s && !s.error) {
      showMsg('md-songdb-msg', s.auto_apply
        ? 'Index refreshed — applying it to the library in the background.'
        : 'Index refreshed.', 'ok');
    } else {
      showMsg('md-songdb-msg', (s && s.error) || `Failed: ${res.status}`, 'err');
    }
  } catch (err) {
    showMsg('md-songdb-msg', `Refresh failed: ${err.message}`, 'err');
    loadSongdbStatus();
  } finally { btn.disabled = false; }
});

document.getElementById('md-songdb-apply')?.addEventListener('click', async (e) => {
  const btn = e.currentTarget; btn.disabled = true;
  try {
    const res = await api('/admin/songdb/apply', { method: 'POST' });
    const s = await res.json().catch(() => null);
    _renderSongdbStatus(s);
    if (s && !s.error) {
      const la = s.last_apply || {};
      const albums = typeof la.albums === 'number'
        ? ` (${la.albums.toLocaleString()} album change${la.albums === 1 ? '' : 's'})` : '';
      showMsg('md-songdb-msg',
              `Applied: ${Number(la.matched || 0).toLocaleString()} matched, `
              + `${Number(la.updated || 0).toLocaleString()} tracks updated${albums}.`, 'ok');
      if ((Number(la.updated) || 0) > 0) document.dispatchEvent(new CustomEvent('soniqboom:library-changed'));
    } else {
      showMsg('md-songdb-msg', (s && s.error) || `Failed: ${res.status}`, 'err');
    }
  } catch (err) {
    showMsg('md-songdb-msg', `Apply failed: ${err.message}`, 'err');
  } finally { btn.disabled = false; }
});

document.getElementById('md-songdb-reset')?.addEventListener('click', async (e) => {
  const btn = e.currentTarget;   // (read before the await: it is null after)
  if (!(await styledConfirm(
        'Remove the song database enrichment from your library?\n\n'
        + '• Artists, labels, albums and years it filled are cleared\n'
        + '• Song lengths stay (a track is re-measured when it is played)\n\n'
        + 'Your own edits are kept. This also turns OFF auto-apply after '
        + 'scans, so it stays reset until you click Apply (or re-enable the toggle).',
        { title: 'Reset song database enrichment', okLabel: 'Reset' }))) return;
  btn.disabled = true;
  try {
    const res = await api('/admin/songdb/reset', { method: 'POST' });
    const s = await res.json().catch(() => null);
    _renderSongdbStatus(s);
    if (s && !s.error) {
      showMsg('md-songdb-msg',
              `Reset: ${Number(s.cleared || 0).toLocaleString()} tracks restored. `
              + `Auto-apply after scans turned off.`, 'ok');
      if ((Number(s.cleared) || 0) > 0) document.dispatchEvent(new CustomEvent('soniqboom:library-changed'));
    } else {
      showMsg('md-songdb-msg', (s && s.error) || `Failed: ${res.status}`, 'err');
    }
  } catch (err) {
    showMsg('md-songdb-msg', `Reset failed: ${err.message}`, 'err');
  } finally { btn.disabled = false; }
});

// ── Metadata: Demozoo scene groups + HVSC status/rescan ───────────────────

// (a build under way — this page's or the automatic one after an update — is
// followed every 3 s until it ends)
let _dzPoll = null;

function _renderDemozooStatus(s) {
  const line = document.getElementById('md-demozoo-status');
  if (!line) return;
  clearTimeout(_dzPoll);
  _dzPoll = (s && s.refreshing && line.isConnected) ? setTimeout(loadDemozooStatus, 3000) : null;
  if (!s || typeof s !== 'object') { line.textContent = 'Index: —'; return; }
  let txt;
  if (s.refreshing)                txt = 'Index: downloading…';
  else if (!s.exists || !s.names)  txt = 'Index: not downloaded yet';
  else {
    const built = s.built_at ? new Date(s.built_at * 1000).toLocaleDateString() : 'unknown date';
    txt = `Index: ${Number(s.names).toLocaleString()} name→group entries (built ${built})`;
    if (s.games === null) txt += ' \u00b7 refresh the index to add game names';
    else if (Number(s.games) > 0) txt += ` \u00b7 ${Number(s.games).toLocaleString()} game soundtracks`;
    if (s.uses === null && s.games !== null) txt += ' \u00b7 refresh the index to add demo, cracktro and party genres';
    else if (Number(s.uses) > 0) txt += ` \u00b7 ${Number(s.uses).toLocaleString()} tunes with a known use`;
    if (s.compos === null && s.uses !== null) txt += ' \u00b7 refresh the index to add party competitions and places';
    else if (Number(s.compos) > 0) txt += ` \u00b7 ${Number(s.compos).toLocaleString()} competition entries`;
    if (s.productions === null || s.needs_rebuild) txt += ' \u00b7 refresh the index to add the Scene tab\u2019s discographies, release details and links';
    else if (Number(s.productions) > 0) txt += ` \u00b7 ${Number(s.productions).toLocaleString()} music productions`;
  }
  if (s.applying) txt += ' · applying…';
  else if (s.last_apply) {
    txt += ` · last apply: ${Number(s.last_apply.matched || 0).toLocaleString()} matched, `
         + `${Number(s.last_apply.updated || 0).toLocaleString()} tagged`;
  }
  if (s.error) txt += ` · ${s.error}`;
  line.textContent = txt;
  const cb = document.getElementById('md-demozoo-autoapply');
  if (cb && typeof s.auto_apply === 'boolean') cb.checked = s.auto_apply;
}

document.getElementById('md-demozoo-autoapply')?.addEventListener('change', async (e) => {
  const cb = e.currentTarget; const enabled = cb.checked; cb.disabled = true;
  try {
    const res = await api('/admin/demozoo/auto-apply',
                          { method: 'POST', body: JSON.stringify({ enabled }) });
    const s = await res.json().catch(() => null);
    if (s && !s.error) _renderDemozooStatus(s);
    else { cb.checked = !enabled; showMsg('md-demozoo-msg', (s && s.error) || `Failed: ${res.status}`, 'err'); }
  } catch (err) {
    cb.checked = !enabled; showMsg('md-demozoo-msg', `Failed: ${err.message}`, 'err');
  } finally { cb.disabled = false; }
});

async function loadDemozooStatus() {
  try {
    const res = await api('/admin/demozoo/status');
    if (res.ok) _renderDemozooStatus(await res.json());
  } catch (_) { /* non-critical */ }
}

document.getElementById('md-demozoo-refresh')?.addEventListener('click', async (e) => {
  const btn = e.currentTarget; btn.disabled = true;
  const line = document.getElementById('md-demozoo-status');
  if (line) line.textContent = 'Index: downloading (~200 MB — this takes a few minutes)…';
  try {
    const res = await api('/admin/demozoo/refresh-index', { method: 'POST' });
    const s = await res.json().catch(() => null);
    _renderDemozooStatus(s);
    if (s && s.refreshing) showMsg('md-demozoo-msg', 'The index is already being built \u2014 the line above follows it.', 'ok');
    else if (s && !s.error) showMsg('md-demozoo-msg', 'Index refreshed.', 'ok');
    else showMsg('md-demozoo-msg', (s && s.error) || `Failed: ${res.status}`, 'err');
  } catch (err) {
    showMsg('md-demozoo-msg', `Refresh failed: ${err.message}`, 'err');
    loadDemozooStatus();
  } finally { btn.disabled = false; }
});

document.getElementById('md-demozoo-apply')?.addEventListener('click', async (e) => {
  const btn = e.currentTarget; btn.disabled = true;
  try {
    const res = await api('/admin/demozoo/apply', { method: 'POST' });
    const s = await res.json().catch(() => null);
    _renderDemozooStatus(s);
    if (s && !s.error) {
      showMsg('md-demozoo-msg',
              `Applied: ${Number(s.matched || 0).toLocaleString()} matched, `
              + `${Number(s.updated || 0).toLocaleString()} tracks tagged with scene groups.`, 'ok');
      if ((Number(s.updated) || 0) > 0) document.dispatchEvent(new CustomEvent('soniqboom:library-changed'));
    } else {
      showMsg('md-demozoo-msg', (s && s.error) || `Failed: ${res.status}`, 'err');
    }
  } catch (err) {
    showMsg('md-demozoo-msg', `Apply failed: ${err.message}`, 'err');
  } finally { btn.disabled = false; }
});

document.getElementById('md-demozoo-reset')?.addEventListener('click', async (e) => {
  const btn = e.currentTarget;   // (read before the await: it is null after)
  if (!(await styledConfirm(
        'Remove ALL Demozoo enrichment from your library?\n\n'
        + '• Release years filled from Demozoo (reverted to the file’s own)\n'
        + '• Scene groups\n'
        + '• Auto-filled composers on scene modules\n\n'
        + 'Your own tag edits are kept. This also turns OFF auto-apply after '
        + 'scans, so it stays reset until you click Apply (or re-enable the toggle).',
        { title: 'Reset Demozoo enrichment', okLabel: 'Reset' }))) return;
  btn.disabled = true;
  try {
    const res = await api('/admin/demozoo/reset', { method: 'POST' });
    const s = await res.json().catch(() => null);
    _renderDemozooStatus(s);
    if (s && !s.error) {
      showMsg('md-demozoo-msg',
              `Reset: ${Number(s.cleared || 0).toLocaleString()} tracks restored to file metadata. `
              + `Auto-apply after scans turned off.`, 'ok');
      if ((Number(s.cleared) || 0) > 0) document.dispatchEvent(new CustomEvent('soniqboom:library-changed'));
    } else {
      showMsg('md-demozoo-msg', (s && s.error) || `Failed: ${res.status}`, 'err');
    }
  } catch (err) {
    showMsg('md-demozoo-msg', `Reset failed: ${err.message}`, 'err');
  } finally { btn.disabled = false; }
});

// HVSC status/rescan mirrored into Metadata (path setting stays in Renderers).
async function loadMdHvscStatus() {
  const line = document.getElementById('md-hvsc-status');
  if (!line) return;
  try {
    const res = await api('/admin/hvsc/status');
    line.textContent = res.ok
      ? 'SID song-length database: ready'
      : 'Not loaded — set the HVSC documents path under Renderers.';
  } catch (_) { line.textContent = 'Status: —'; }
}

document.getElementById('md-hvsc-rescan')?.addEventListener('click', async (e) => {
  const btn = e.currentTarget; btn.disabled = true;
  try {
    const res = await api('/admin/hvsc/rescan-sids', { method: 'POST' });
    const s = await res.json().catch(() => null);
    if (s && s.busy) showMsg('md-hvsc-msg', s.message, 'info');     // (one pass at a time)
    else if (s && !s.error) showMsg('md-hvsc-msg', 'SID length rescan complete.', 'ok');
    else showMsg('md-hvsc-msg', (s && s.error) || `Failed: ${res.status}`, 'err');
    loadMdHvscStatus();
  } catch (err) {
    showMsg('md-hvsc-msg', `Rescan failed: ${err.message}`, 'err');
  } finally { btn.disabled = false; }
});

// ── Account (every signed-in user) ───────────────────────────────────────

// ── Account: scrobble tokens ─────────────────────────────────────────────
// The server never sends a token back, only whether one is saved
// (``listenbrainz_token`` / ``lastfm_session_key`` booleans): each field's
// placeholder and the line under it say so, read again after every save.
const _TOKENS = [
  { key: 'listenbrainz_token', input: 'setting-lb-token', state: 'setting-lb-token-state',
    remove: 'btn-remove-lb-token', name: 'ListenBrainz token', service: 'ListenBrainz',
    empty: 'Paste token to enable scrobbling' },
  { key: 'lastfm_session_key', input: 'setting-lastfm-sk', state: 'setting-lastfm-sk-state',
    remove: 'btn-remove-lastfm-sk', name: 'last.fm session key', service: 'last.fm',
    empty: 'Paste session key to enable scrobbling' },
];
function _paintTokenState(u) {
  for (const t of _TOKENS) {
    const set = !!(u && u[t.key]);
    const input = document.getElementById(t.input);
    if (input) input.placeholder = set ? '(currently set — type to change)' : t.empty;
    const box = document.getElementById(t.state);
    const line = box?.querySelector('.token-state');
    if (line) line.textContent = set ? 'Saved.' : 'Not set.';
    const rm = document.getElementById(t.remove);
    if (rm) {
      rm.hidden = !set;
      rm.setAttribute('aria-label', `Remove ${t.name}`);
    }
  }
}
// PUT /me/tokens with exactly ``body``'s fields; the reply's account (what is
// saved now) repaints the fields and goes into Auth.user.
async function _putTokens(body) {
  const res = await api('/me/tokens', { method: 'PUT', body: JSON.stringify(body) });
  const data = await res.json().catch(() => ({}));
  const u = data && data.user;
  if (u) {
    if (Auth.user) {
      Auth.user.listenbrainz_token = !!u.listenbrainz_token;
      Auth.user.lastfm_session_key = !!u.lastfm_session_key;
    }
    _paintTokenState(u);
  }
  return u;
}
async function _saveTokens() {
  const body = {};
  for (const t of _TOKENS) {
    const v = (document.getElementById(t.input)?.value || '').trim();
    if (v) body[t.key] = v;
  }
  if (!Object.keys(body).length) {
    const blanks = _TOKENS.map((t) => document.getElementById(t.input)).filter((el) => el && el.value);
    if (blanks.length) {          // (only spaces typed: nothing to save, the fields are cleared)
      blanks.forEach((el) => { el.value = ''; });
      return true;
    }
    showMsg('admin-account-msg', 'Paste a token first.', 'err');
    return false;
  }
  try {
    await _putTokens(body);
    for (const t of _TOKENS) { const el = document.getElementById(t.input); if (el) el.value = ''; }
    const names = _TOKENS.filter((t) => t.key in body).map((t) => t.name);
    showMsg('admin-account-msg', `Saved: ${names.join(' and ')}.`, 'ok');
    return true;
  } catch (err) {
    showMsg('admin-account-msg', `Failed: ${err.message}`, 'err');
    return false;
  }
}

(function _wireAccount() {
  const info  = document.getElementById('my-account-info');
  const lbEl  = document.getElementById('setting-lb-token');
  const fmEl  = document.getElementById('setting-lastfm-sk');
  const save  = document.getElementById('btn-save-account');
  const cpw   = document.getElementById('btn-change-password');
  if (!info || !lbEl || !fmEl) return;

  if (Auth.user) {
    const u = Auth.user;
    // HTML-escape display_name and username — they're user-controlled and
    // displayed via innerHTML in this card.  Without the escape, a display
    // name containing markup would render (stored-XSS).
    const safeName = _esc(u.display_name || u.username);
    const safeRole = _esc(u.role);
    info.innerHTML = `Signed in as <strong>${safeName}</strong> · role <code>${safeRole}</code>.`;
    _paintTokenState(u);
  }

  // Save sends only the tokens typed: a blank field leaves its saved token as
  // it is (PUT /me/tokens changes only the fields it is sent).  Remove is its
  // own button.
  save?.addEventListener('click', () => _saveForm('tokens'));
  for (const t of _TOKENS) {
    document.getElementById(t.remove)?.addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      const ok = await styledConfirm(
        `Remove your ${t.name}? Your plays stop going to ${t.service} until you paste a new one.`,
        { title: `Remove ${t.name}`, okLabel: 'Remove' });
      if (!ok) return;
      btn.disabled = true;
      try {
        await _putTokens({ [t.key]: '' });
        showMsg('admin-account-msg', `Removed the ${t.name}.`, 'ok');
        // (Remove is hidden now: the focus goes to the token's field)
        if (btn.hidden) document.getElementById(t.input)?.focus({ preventScroll: true });
      } catch (err) {
        showMsg('admin-account-msg', `Not removed: ${err.message}`, 'err');
      } finally {
        btn.disabled = false;
      }
    });
  }

  cpw?.addEventListener('click', async () => {
    const r = await styledPasswordDialog({
      title:   'Change password',
      message: 'You stay signed in on this device.  Other sessions sign out, and your '
               + 'Subsonic API keys and generated Subsonic app password are revoked.',
      requireCurrent: true,
    });
    if (!r) return;
    try {
      await Auth.changePassword(r.current, r.password);
      showMsg('account-password-msg', 'Password updated.', 'ok');
      _afterOwnPasswordChange();
    } catch (err) {
      showMsg('account-password-msg', `Failed: ${err.message}`, 'err');
    }
  });
})();

// Settings › Account: who is signed in, whether a password can be changed
// here, the scrobble tokens' state, and whether the Subsonic service is on
// (/api/ui-config ``subsonic`` — the boot's answer, app.js __sbConfigP).
function _paintAccount() {
  const u = Auth.user;
  if (!u) return;
  // (who is signed in: drawn again each time — another account may have signed in on this page)
  const info = document.getElementById('my-account-info');
  if (info) info.innerHTML = `Signed in as <strong>${_esc(u.display_name || u.username)}</strong> · role <code>${_esc(u.role)}</code>.`;
  const usr = document.getElementById('subsonic-username');
  if (usr) usr.textContent = u.username;
  const note = accountPasswordNote(u, { passwordHidden: Auth.passwordHidden });
  const row = document.getElementById('account-password-row');
  const noteEl = document.getElementById('account-password-note');
  if (row) row.hidden = !!note;
  if (noteEl) { noteEl.hidden = !note; noteEl.textContent = note || ''; }
  // (the Subsonic card: no SoniqBoom password here → an app password or a key)
  const kind = document.getElementById('subsonic-password-kind');
  if (kind) kind.textContent = note ? 'an app password or an API key (below)' : 'your SoniqBoom password';
  const hint = document.getElementById('subsonic-password-hint');
  if (hint) hint.hidden = !!note;
  _paintTokenState(u);
  const off = document.getElementById('account-subsonic-off');
  Promise.resolve(window.__sbConfigP)
    .then((c) => { if (off) off.hidden = !(c && c.subsonic === false); })
    .catch(() => {});
  _refreshSubsonicCard();                // (the Server URL and its QR: the account may differ)
}

// ── External access (Settings › Services) ────────────────────────────────────
// GET/PUT /api/admin/external-access: the switch and the external address (conf
// ``external_access`` / ``share_base_url``) the phone card's QR code, share
// links and channel URLs use while it is on.  Off keeps the saved address.
// Turned on with none saved, nothing is stored until an address is.
let _extAccess = null;                  // the server's answer: { enabled, address, oidc, phone_card }
const _extEl = (id) => document.getElementById(id);

function _paintExternalAccess() {
  const d = _extAccess;
  const cb = _extEl('ext-access-toggle');
  if (!d || !cb) return;
  cb.disabled = false;
  cb.checked = d.enabled;
  cb.setAttribute('aria-checked', d.enabled ? 'true' : 'false');
  _extEl('ext-access-fields').hidden = !d.enabled;
  _extEl('services-public-address-value').textContent = d.enabled ? d.address : 'the address SoniqBoom is opened at';
  const oidc = _extEl('ext-access-oidc');
  oidc.hidden = !(d.oidc && d.address);
  oidc.textContent = d.enabled
    ? `OpenID Connect sign-in returns to this address: before you change it, register the new one at the provider (…/api/auth/oidc/callback).`
    : `OpenID Connect sign-in goes on returning to ${d.address}.`;
}

function _paintPhoneCardSwitch() {
  const cb = _extEl('phone-card-toggle');
  if (!_extAccess || !cb) return;
  cb.disabled = false;
  cb.checked = _extAccess.phone_card !== false;
  cb.setAttribute('aria-checked', cb.checked ? 'true' : 'false');
}

async function _loadExternalAccess() {
  const cb = _extEl('ext-access-toggle');
  if (!cb || _forms.isDirty('external')) return;      // (an address being typed stays)
  try {
    _extAccess = await (await api('/admin/external-access')).json();
    _forms.fill('external', () => { _extEl('setting-external-address').value = _extAccess.address; });
    _paintExternalAccess();
    _paintPhoneCardSwitch();
    showMsg('ext-access-msg', '');
    showMsg('phone-card-msg', '');
  } catch (err) {
    showMsg('ext-access-msg', `Couldn\u2019t read it: ${err.message}`, 'err');
  }
}

// What this page draws from the address: the phone cards (ui-config
// ``public_url``), the share links and the channel URLs.
async function _applyExternalAccess() {
  const url = _extAccess.enabled ? _extAccess.address : '';
  const boot = await Promise.resolve(window.__sbConfigP).catch(() => null);
  const now = { public_url: url, phone_card: _extAccess.phone_card !== false };
  if (boot) Object.assign(boot, now);                 // (Home and Account hold this object)
  if (window.__sbConfig) window.__sbConfig = { ...window.__sbConfig, ...now };
  _refreshSubsonicCard();
  for (const ev of ['sb:external-changed', 'sb:shares-changed', 'sb:channels-changed']) {
    document.dispatchEvent(new CustomEvent(ev));
  }
}

async function _putExternalAccess(body) {
  _extAccess = await (await api('/admin/external-access', { method: 'PUT', body: JSON.stringify(body) })).json();
  _extEl('setting-external-address').value = _extAccess.address;
  _paintExternalAccess();
  await _applyExternalAccess();
}

async function _saveExternalAddress() {
  const input = _extEl('setting-external-address');
  const btn = _extEl('btn-save-external-address');
  const had = document.activeElement === btn;
  btn.disabled = true;
  try {
    await _putExternalAccess({ enabled: true, address: input.value });
    showMsg('ext-access-msg', 'Saved. The phone QR code, share links and channels use it from now on.', 'ok');
    return true;
  } catch (err) {
    showMsg('ext-access-msg', `Not saved: ${err.message}`, 'err');
    return false;
  } finally {
    btn.disabled = false;
    if (had) btn.focus({ preventScroll: true });      // (a disabled button drops the focus)
  }
}

_extEl('ext-access-toggle')?.addEventListener('change', async (e) => {
  const cb = e.currentTarget;
  const on = cb.checked;
  const input = _extEl('setting-external-address');
  cb.setAttribute('aria-checked', on ? 'true' : 'false');
  if (on && !_extAccess?.address) {
    _extEl('ext-access-fields').hidden = false;
    showMsg('ext-access-msg', 'Enter the address people open SoniqBoom at from outside, then Save.', 'info');
    input.focus();
    return;
  }
  if (!on) {                                          // (an unsaved address goes with it)
    input.value = _extAccess?.address || '';
    _forms.check('external');
  }
  if (!on && !_extAccess?.enabled) {                  // (it was never saved as on)
    _paintExternalAccess();
    showMsg('ext-access-msg', '');
    return;
  }
  cb.disabled = true;
  try {
    await _putExternalAccess({ enabled: on });
    showMsg('ext-access-msg', on ? 'On. The phone QR code, share links and channels use the external address.'
      : 'Off. The phone QR code, share links and channels use the address SoniqBoom is opened at.', 'ok');
  } catch (err) {
    _paintExternalAccess();
    if (on) _extEl('ext-access-fields').hidden = false;   // (a saved address it refuses: to be put right here)
    showMsg('ext-access-msg', `Not saved: ${err.message}`, 'err');
  } finally {
    cb.disabled = false;
    cb.focus({ preventScroll: true });
  }
});
// "Show “SoniqBoom on your phone” on Home", for every account.  Turned on, the
// administrator's own Hide goes too (they asked for the card).
_extEl('phone-card-toggle')?.addEventListener('change', async (e) => {
  const cb = e.currentTarget;
  const on = cb.checked;
  cb.disabled = true;
  try {
    _extAccess = await (await api('/admin/external-access', { method: 'PUT', body: JSON.stringify({ phone_card: on }) })).json();
    if (on) {
      await fetch('/api/me/prefs', { method: 'PUT', headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin', body: JSON.stringify({ phone_card_hidden: false }) }).catch(() => {});
      document.dispatchEvent(new CustomEvent('sb:phone-card-on'));
    }
    await _applyExternalAccess();
    showMsg('phone-card-msg', on ? 'On. Home shows it, except to an account that pressed Hide on it.'
      : 'Off. Home shows it to nobody.', 'ok');
  } catch (err) {
    showMsg('phone-card-msg', `Not saved: ${err.message}`, 'err');
  } finally {
    _paintPhoneCardSwitch();
    cb.focus({ preventScroll: true });
  }
});
_extEl('btn-save-external-address')?.addEventListener('click', () => _saveForm('external'));
_extEl('setting-external-address')?.addEventListener('keydown', (e) => {
  if (e.key === 'Enter') { e.preventDefault(); _saveForm('external'); }
});

// ── Subsonic app password (Settings › Account) ───────────────────────────────
// Subsonic apps that sign in with a token (``t = md5(password + salt)``) cannot
// use the scrypt-hashed login password, so each user may set a separate Subsonic
// app password (PUT /api/me/subsonic-password; the server only ever reports
// WHETHER one is set).  We generate a random one here and show it once, with
// Copy; the revealed value is wiped when Settings closes.  Replacing or
// removing one takes a second click within a few seconds (no modal).
const _subsonicPwReveals = new Set();
const _pwGates = new Set();              // the "your password" rows (_pwGate)
function _clearRevealedSecrets() {
  for (const el of _subsonicPwReveals) {
    el.textContent = '';
    el.closest('.subsonic-pw-reveal')?.setAttribute('hidden', '');
    if (!el.isConnected) _subsonicPwReveals.delete(el);     // a closed dialog's copy
  }
  for (const g of _pwGates) {
    g.close(false);                      // (wipes a closed dialog's row too)
    if (!g.isConnected()) _pwGates.delete(g);
  }
}
// A change of one's own password revokes the Subsonic API keys and a generated
// app password (server side): show that in every block that is mounted.
const _sspwSyncers = new Set();
async function _afterOwnPasswordChange() {
  try {
    const res = await fetch('/api/auth/me', { credentials: 'same-origin' });
    const u = res.ok ? ((await res.json()) || {}).user : null;
    if (u && Auth.user) {
      Auth.user.subsonic_password = u.subsonic_password;
      Auth.user.subsonic_password_custom = u.subsonic_password_custom;
    }
  } catch { /* the blocks repaint from what they know */ }
  _clearRevealedSecrets();               // (a key or app password shown is revoked now)
  for (const sync of _sspwSyncers) if (!sync()) _sspwSyncers.delete(sync);
  _apiKeyRefreshers.forEach(r => r());
}
function _randomSubsonicPassword(len = 24) {
  // Unambiguous alphabet (no 0/O, 1/l/I); rejection sampling keeps it unbiased.
  const abc = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789';
  const limit = 256 - (256 % abc.length);
  let out = '';
  while (out.length < len) {
    const bytes = crypto.getRandomValues(new Uint8Array(len * 2));
    for (const b of bytes) {
      if (b < limit && out.length < len) out += abc[b % abc.length];
    }
  }
  return out;
}
// Making an app password or an API key asks for the SoniqBoom password again
// (the server refuses without it, so a browser left signed in can't make a
// credential that outlives the session).  An inline row after ``after`` — no
// modal.  open() shows it;
// OK / Enter runs ``submit(password)``, which answers true (done: the row
// closes) or an error text (shown in the block's message line; the row stays).
// Cancel / Escape closes it, and the typed value is wiped whenever it closes.
function _pwGate(after, msgId, okLabel, cancelLabel, submit) {
  const row = document.createElement('div');
  row.className = 'admin-io-row';
  row.style.cssText = 'display:none;flex-wrap:wrap;margin-top:8px';
  row.innerHTML = `
    <input type="password" class="pl-modal-input" autocomplete="current-password" spellcheck="false"
           placeholder="Your SoniqBoom password" aria-label="Your SoniqBoom password"
           style="flex:1 1 160px;min-width:0;width:auto;margin:0">
    <button type="button"></button>
    <button type="button" class="btn-secondary">Cancel</button>`;
  const [input, ok, cancel] = row.children;
  ok.textContent = okLabel;
  cancel.setAttribute('aria-label', cancelLabel);
  after.after(row);
  let opener = null, busy = false;
  const close = (refocus = true) => {
    const inside = row.contains(document.activeElement);
    row.style.display = 'none';
    input.value = '';
    if (refocus && inside && opener?.isConnected) opener.focus();
  };
  const go = async () => {
    if (busy) return;
    if (!input.value) { input.focus(); return; }
    busy = true;
    input.disabled = ok.disabled = cancel.disabled = true;
    let res;
    try { res = await submit(input.value); } catch (err) { res = err?.message || String(err); }
    busy = false;
    input.disabled = ok.disabled = cancel.disabled = false;
    if (res === true) { close(false); return; }
    showMsg(msgId, res, 'err');
    input.focus();
    input.select();
  };
  const dismiss = () => { close(); showMsg(msgId, ''); };
  // (stopped here: Enter would save, and Escape close, a dialog around it)
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); e.stopPropagation(); go(); }
  });
  row.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); if (!busy) dismiss(); }
  });
  ok.addEventListener('click', go);
  cancel.addEventListener('click', dismiss);
  const gate = {
    open(from) {
      opener = from || null;
      // An account single sign-on created has no password anyone knows
      // (until an administrator sets one): the server takes a recent sign-in
      // at the provider instead (api/users.py _verify_own_password).
      if (ssoOnlyAccount(Auth.user)) {
        if (busy) return;
        busy = true;
        Promise.resolve(submit('')).catch((err) => err?.message || String(err))
          .then((res) => { busy = false; if (res !== true) showMsg(msgId, res, 'err'); });
        return;
      }
      row.style.display = 'flex';
      input.value = '';
      input.focus();
    },
    close,
    isConnected: () => row.isConnected,
  };
  _pwGates.add(gate);
  return gate;
}
function _mountSubsonicPassword(host, idPrefix) {
  if (!host) return;
  const msgId = `${idPrefix}-sspw-msg`;
  // "Password sign-in for administrators only": a non-admin's SoniqBoom
  // password signs in to no app — only an app password or an API key does.
  const appOnly = Auth.passwordHidden && !Auth.isAdmin;
  const intro = appOnly
    ? 'On this server your SoniqBoom password doesn’t sign in to apps: generate an app password (or create an API key) and use it in every Subsonic app. It is shown once &mdash; copy it into the app. Changing your password revokes it.'
    : 'Apps that sign in with a token (salt + hash) work with your SoniqBoom password. Optionally generate a separate app password so apps never hold your login password; once you do, token apps must use it. It is shown once &mdash; copy it into the app. Changing your password revokes it.';
  host.innerHTML = `
    <div style="font-size:13px;font-weight:600;margin-bottom:4px">Subsonic app password</div>
    <div class="admin-hint sspw-status" role="status" aria-live="polite" style="margin-bottom:4px"></div>
    <div class="admin-hint sspw-intro" style="font-size:11px;margin-bottom:8px">${intro}</div>
    <div class="admin-io-row">
      <button type="button" class="sspw-generate">Generate new password</button>
      <button type="button" class="btn-secondary sspw-remove">Remove</button>
    </div>
    <div class="subsonic-pw-reveal subsonic-card-row" style="margin-top:8px" hidden>
      <code class="sspw-value" aria-label="New Subsonic app password"></code>
      <button type="button" class="sspw-copy">Copy</button>
    </div>
    <div id="${msgId}" class="admin-msg" style="display:none"></div>`;
  const status = host.querySelector('.sspw-status');
  const gen    = host.querySelector('.sspw-generate');
  const rem    = host.querySelector('.sspw-remove');
  const reveal = host.querySelector('.subsonic-pw-reveal');
  const value  = host.querySelector('.sspw-value');
  const copy   = host.querySelector('.sspw-copy');
  _subsonicPwReveals.add(value);
  let has = !!(Auth.user && Auth.user.subsonic_password);
  // true: a generated app password is in use; false: token apps use the
  // SoniqBoom password; undefined: the server does not say which.
  let custom = (Auth.user && typeof Auth.user.subsonic_password_custom === 'boolean')
    ? Auth.user.subsonic_password_custom : undefined;
  let armed = null, armTimer = null;       // 'generate' | 'remove' awaiting its second click
  const paint = () => {
    status.textContent = !has
      ? 'Token sign-in is off \u2014 generate an app password to let apps that sign in with a token connect.'
      : custom === true ? 'A generated Subsonic app password is in use \u2014 token apps must use it.'
      : appOnly ? 'No app password yet \u2014 generate one: apps can\u2019t sign in with your SoniqBoom password here.'
      : custom === false ? 'Token apps can sign in with your SoniqBoom password.'
      : 'Token sign-in is on \u2014 with your SoniqBoom password, or with your generated app password if you created one.';
    rem.hidden = !has || custom === false;   // nothing generated to remove
  };
  const disarm = () => { armed = null; clearTimeout(armTimer); armTimer = null; };
  const arm = (what, text) => {
    armed = what;
    showMsg(msgId, text, 'warn');
    clearTimeout(armTimer);
    armTimer = setTimeout(() => { if (armed === what) { disarm(); showMsg(msgId, ''); } }, 8000);
  };
  // true, or the error text.  Setting one sends the login password (``current``).
  const put = async (password, current) => {
    // Disabling the clicked button drops keyboard focus to <body>: put it back
    // (on Generate if Remove has just hidden itself).
    const had = document.activeElement;
    gen.disabled = rem.disabled = true;
    try {
      const body = current ? { password, current_password: current } : { password };
      await api('/me/subsonic-password', { method: 'PUT', body: JSON.stringify(body) });
      has = !!password;
      custom = has;
      if (Auth.user) {
        Auth.user.subsonic_password = has;
        Auth.user.subsonic_password_custom = has;
      }
      return true;
    } catch (err) {
      return `Could not save: ${err.message}`;
    } finally {
      gen.disabled = rem.disabled = false;
      paint();
      if ((had === gen || had === rem) && !host.contains(document.activeElement)) {
        (had === rem && !rem.hidden ? rem : gen).focus();
      }
    }
  };
  // Generate asks for the SoniqBoom password (the confirmation too).
  const gate = _pwGate(gen.parentElement, msgId, 'Generate', 'Cancel generating an app password', async (current) => {
    const pw = _randomSubsonicPassword();
    const r = await put(pw, current);
    if (r !== true) return r;
    value.textContent = pw;
    reveal.hidden = false;
    copy.focus();                            // the next step: copy it
    showMsg(msgId, 'Saved. Copy it into your Subsonic app now \u2014 it is not shown again.', 'ok');
    return true;
  });
  gen.addEventListener('click', () => {
    disarm();
    if (!has) showMsg(msgId, 'Enter your SoniqBoom password to generate an app password.', 'info');
    else showMsg(msgId, (custom === false
      ? 'After this, apps that sign in with a token must use the new app password instead of your SoniqBoom password.'
      : 'This replaces your current Subsonic app password \u2014 apps using it will need the new one.')
      + ' Enter your SoniqBoom password to continue.', 'warn');
    gate.open(gen);
  });
  rem.addEventListener('click', async () => {
    if (armed !== 'remove') {
      gate.close(false);
      arm('remove', 'Apps that sign in with a token will stop connecting. Click \u201cRemove\u201d again to confirm.');
      return;
    }
    disarm();
    const r = await put('');
    if (r !== true) { showMsg(msgId, r, 'err'); return; }
    _clearRevealedSecrets();
    showMsg(msgId, 'Removed.', 'ok');
  });
  // After a change of the login password (_afterOwnPasswordChange): what the
  // server says now; false once this block is gone (a closed dialog's).
  _sspwSyncers.add(() => {
    if (!host.isConnected) return false;
    has = !!(Auth.user && Auth.user.subsonic_password);
    custom = (Auth.user && typeof Auth.user.subsonic_password_custom === 'boolean')
      ? Auth.user.subsonic_password_custom : undefined;
    if (!custom) { value.textContent = ''; reveal.hidden = true; }   // (revoked)
    disarm();
    showMsg(msgId, '');
    paint();
    return true;
  });
  copy.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(value.textContent);
      copy.textContent = 'Copied!';
      setTimeout(() => { copy.textContent = 'Copy'; }, 1300);
    } catch {
      const range = document.createRange();
      range.selectNodeContents(value);
      const sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
    }
  });
  paint();
}
_mountSubsonicPassword(document.getElementById('my-subsonic-password'), 'acct');

// ── Subsonic API keys (OpenSubsonic apiKeyAuthentication) ────────────────────
// Per-user keys an app sends as ``apiKey=`` instead of a username + password
// (/api/me/api-keys).  A new key is shown once, with Copy — the server keeps only
// its hash — and wiped with the other revealed secrets; revoking one signs that
// app out.  The list is read when the block mounts and each time Account
// is shown again; a server without key support hides the block.
const _apiKeyRefreshers = [];
function _fmtWhen(sec) {
  return sec ? new Date(sec * 1000).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' }) : 'never';
}
function _mountApiKeys(host, idPrefix) {
  if (!host) return null;
  const msgId = `${idPrefix}-apikey-msg`;
  host.innerHTML = `
    <div style="font-size:13px;font-weight:600;margin-bottom:4px">API keys for Subsonic apps</div>
    <div class="admin-hint" style="font-size:11px;margin-bottom:8px">Apps that support OpenSubsonic API keys can sign in with a key instead of a password. A new key is shown once &mdash; copy it into the app. Revoke a key to sign that app out; changing your password revokes every key.</div>
    <div class="apikey-list" role="list" style="display:none;flex-direction:column;gap:6px;margin-bottom:8px"></div>
    <div class="admin-hint apikey-empty" style="font-size:11px;margin-bottom:8px;display:none">No API keys yet.</div>
    <div class="admin-io-row" style="flex-wrap:wrap">
      <input type="text" class="apikey-name pl-modal-input" maxlength="64" autocomplete="off" spellcheck="false"
             placeholder="Label, e.g. Symfonium on my phone" aria-label="Label for the new API key"
             style="flex:1 1 160px;min-width:0;width:auto;margin:0">
      <button type="button" class="apikey-create">Create key</button>
    </div>
    <div class="subsonic-pw-reveal subsonic-card-row" style="margin-top:8px" hidden>
      <code class="apikey-value" aria-label="New API key" style="word-break:break-all"></code>
      <button type="button" class="apikey-copy">Copy</button>
    </div>
    <div id="${msgId}" class="admin-msg" style="display:none"></div>`;
  const list   = host.querySelector('.apikey-list');
  const empty  = host.querySelector('.apikey-empty');
  const name   = host.querySelector('.apikey-name');
  const create = host.querySelector('.apikey-create');
  const reveal = host.querySelector('.subsonic-pw-reveal');
  const value  = host.querySelector('.apikey-value');
  const copy   = host.querySelector('.apikey-copy');
  _subsonicPwReveals.add(value);
  let armedId = null, armTimer = null;
  const render = (keys) => {
    list.replaceChildren();
    // The empty note sits OUTSIDE the list (a list holds only list items) and
    // the empty list is hidden with it (its inline flex beats [hidden]).
    empty.style.display = keys.length ? 'none' : '';
    list.style.display = keys.length ? 'flex' : 'none';
    if (!keys.length) return;
    for (const k of keys) {
      const row = document.createElement('div');
      row.setAttribute('role', 'listitem');
      row.style.cssText = 'display:flex;align-items:center;gap:8px;font-size:12px';
      const txt = document.createElement('div');
      txt.style.cssText = 'flex:1 1 auto;min-width:0;overflow-wrap:anywhere';
      const nm = document.createElement('strong');
      nm.textContent = k.name || 'Unnamed key';
      const meta = document.createElement('div');
      meta.className = 'admin-hint';
      meta.style.fontSize = '11px';
      meta.textContent = `Created ${_fmtWhen(k.created)} · last used ${_fmtWhen(k.last_used)}`;
      txt.append(nm, meta);
      const rv = document.createElement('button');
      rv.type = 'button';
      rv.className = 'btn-secondary';
      rv.textContent = 'Revoke';
      rv.setAttribute('aria-label', `Revoke API key ${k.name || 'Unnamed key'}`);
      rv.addEventListener('click', async () => {
        if (armedId !== k.id) {
          armedId = k.id;
          clearTimeout(armTimer);
          armTimer = setTimeout(() => { if (armedId === k.id) { armedId = null; showMsg(msgId, ''); } }, 8000);
          showMsg(msgId, `The app using \u201c${k.name || 'Unnamed key'}\u201d will be signed out. Click \u201cRevoke\u201d again to confirm.`, 'warn');
          return;
        }
        armedId = null; clearTimeout(armTimer);
        rv.disabled = true;
        try {
          await api(`/me/api-keys/${encodeURIComponent(k.id)}`, { method: 'DELETE' });
          showMsg(msgId, 'Revoked.', 'ok');
        } catch (err) {
          showMsg(msgId, `Could not revoke: ${err.message}`, 'err');
        }
        refresh();
      });
      row.append(txt, rv);
      list.appendChild(row);
    }
  };
  let loading = null;
  const refresh = () => (loading ||= (async () => {
    try {
      const res = await api('/me/api-keys', { allowNonOK: true });
      // A server without API keys answers 404 — or, behind an older build's SPA
      // fallback, a page of HTML: either way there is nothing to manage here.
      if (res.status === 404 || !/json/i.test(res.headers.get('Content-Type') || '')) {
        host.hidden = true;
        return;
      }
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      host.hidden = false;
      render(((await res.json()) || {}).keys || []);
    } catch (err) {
      showMsg(msgId, `Could not load API keys: ${err.message}`, 'err');
    } finally { loading = null; }
  })());
  // Create key asks for the SoniqBoom password first.
  const gate = _pwGate(create.parentElement, msgId, 'Create key', 'Cancel creating a key', async (current) => {
    create.disabled = true;
    try {
      const res = await api('/me/api-keys', {
        method: 'POST', body: JSON.stringify({ name: name.value.trim(), current_password: current }),
      });
      const j = await res.json();
      value.textContent = j.key || '';
      reveal.hidden = !j.key;
      name.value = '';
      showMsg(msgId, 'Key created. Copy it into your Subsonic app now \u2014 it is not shown again.', 'ok');
      if (j.key) copy.focus();
      refresh();
      return true;
    } catch (err) {
      return `Could not create a key: ${err.message}`;
    } finally {
      create.disabled = false;
    }
  });
  create.addEventListener('click', () => {
    showMsg(msgId, 'Enter your SoniqBoom password to create the key.', 'info');
    gate.open(create);
  });
  _sspwSyncers.add(() => {               // (after a password change: the keys are revoked)
    if (!host.isConnected) return false;
    showMsg(msgId, '');
    return true;
  });
  // Enter in the label field creates the key (and must not submit a dialog around it).
  name.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter') return;
    e.preventDefault();
    e.stopPropagation();
    create.click();
  });
  copy.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(value.textContent);
      copy.textContent = 'Copied!';
      setTimeout(() => { copy.textContent = 'Copy'; }, 1300);
    } catch {
      const range = document.createRange();
      range.selectNodeContents(value);
      const sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
    }
  });
  refresh();
  return refresh;
}
{
  const r = _mountApiKeys(document.getElementById('my-api-keys'), 'acct');
  if (r) _apiKeyRefreshers.push(r);
}

// Public share links (share_dialog.js, loaded on first use): the user's own
// under Account, everyone's under Users (admins).  Hidden
// while sharing is off (the list answers 404).
function _mountShares(host, opts = {}) {
  if (!host) return;
  import('./share_dialog.js')
    .then((m) => {
      const sect = opts.section || null;
      const refresh = m.mountSharesList(host, opts);
      if (sect) {
        // (the section heading follows the list's own visibility)
        new MutationObserver(() => { sect.hidden = host.hidden; })
          .observe(host, { attributes: true, attributeFilter: ['hidden'] });
      }
      return refresh;
    })
    .catch(() => { host.hidden = true; });
}
_mountShares(document.getElementById('my-shares'));

// Channels (channels.js, loaded on first use): the user's own under My
// Account (hidden while there is nothing to show), everyone's under
// Services › Channels (admins; _mountSystemChannels below).
function _mountChannels(host, opts = {}) {
  if (!host) return;
  import('./channels.js')
    .then((m) => m.mountChannelsList(host, opts))
    .catch(() => { host.hidden = true; });
}
_mountChannels(document.getElementById('my-channels'));

// Settings › Services › Channels (admins): every account's channels, shown even
// with none, what plays looked at again every 5 s while Services is on
// screen (mountChannelsList's poll skips a hidden list: another tab, Settings
// closed).  Mounted on first open, then refreshed on each.
function _mountSystemChannels() {
  const host = document.getElementById('system-channels');
  if (!host) return;
  if (!host.dataset.mounted) {
    host.dataset.mounted = '1';
    _mountChannels(host, { all: true, keep: true, pollMs: 5000 });
  } else {
    document.dispatchEvent(new CustomEvent('sb:channels-changed'));
  }
}

// ── Users (admin-only) ───────────────────────────────────────────────────────

async function loadUsers() {
  loadAccountSettings();
  // Settings › Users › Sign-in (proxy header, OpenID Connect): drawn again
  // only while it holds no unsaved changes (_forms); each drawing — the load,
  // a save — is its baseline.
  if (!_forms.isDirty('sso')) {
    import('./sso_settings.js')
      .then((m) => m.loadSsoSettings(document.getElementById('sso-settings'), {
        api, showMsg, onRender: () => {
          mountRowHelp(document.getElementById('sso-settings'));
          _forms.markClean('sso');
        },
        // (the address saved there: the phone cards and links follow)
        onAddress: async () => {
          _extAccess = await (await api('/admin/external-access')).json();
          await _applyExternalAccess();
        } }))
      .catch(() => {});
  }
  {
    const host = document.getElementById('all-shares');
    const sect = document.getElementById('all-shares-section');
    if (host && !host.dataset.mounted) {
      host.dataset.mounted = '1';
      host.hidden = true;
      _mountShares(host, { all: true, section: sect });
    } else if (host) {
      document.dispatchEvent(new CustomEvent('sb:shares-changed'));
    }
  }
  const list = document.getElementById('users-list');
  const status = document.getElementById('users-list-status');
  if (!list || !status) return;
  status.hidden = false;
  status.className = 'users-empty';
  status.textContent = 'Loading…';
  try {
    const { users } = await (await api('/users')).json();
    list.replaceChildren(...users.map(_renderUserRow));
    status.hidden = users.length > 0;
    status.textContent = users.length ? '' : 'No users.';
  } catch (err) {
    list.replaceChildren();
    status.className = 'users-empty users-empty-err';
    status.textContent = `Couldn't load accounts: ${_apiErrText(err)}`;
  }
}

// Sign-up & passwords: "Allow self-registration" and "Require strong
// passwords" (GET/PUT /api/users/settings).
const _ACCOUNT_SETTINGS = {
  'setting-self-registration': {
    key: 'self_registration',
    describe: (on) => on
      ? 'Visitors can create a Read-only account from the sign-in page.'
      : 'The sign-in page no longer offers "Create account".',
  },
  'setting-strong-passwords': {
    key: 'strong_passwords',
    describe: (on) => on
      ? `New passwords must meet the rule: ${STRONG_RULE.toLowerCase()} Existing passwords keep working.`
      : 'Passwords can be any length.',
  },
};
let _accountSettingsBusy = false;

async function loadAccountSettings() {
  if (_accountSettingsBusy) return;          // a save is running; it sets the boxes itself
  try {
    const s = await (await api('/users/settings')).json();
    _applyAccountSettings(s);
  } catch (err) {
    showMsg('users-reg-msg', `Couldn't load these settings: ${_apiErrText(err)}`, 'err');
  }
}

function _applyAccountSettings(s) {
  for (const [id, { key }] of Object.entries(_ACCOUNT_SETTINGS)) {
    const box = document.getElementById(id);
    if (box && typeof s[key] === 'boolean') {
      box.checked = s[key];
      box.disabled = false;
    }
  }
  if (typeof s.strong_passwords === 'boolean') {
    setStrongPasswordsKnown(s.strong_passwords);
    _applyPasswordHints(s.strong_passwords);
  }
}

for (const [id, { key, describe }] of Object.entries(_ACCOUNT_SETTINGS)) {
  document.getElementById(id)?.addEventListener('change', async (e) => {
    const box = e.target;
    const on = box.checked;
    if (_accountSettingsBusy) { box.checked = !on; return; }   // one request at a time
    _accountSettingsBusy = true;
    box.setAttribute('aria-busy', 'true');
    box.setAttribute('aria-disabled', 'true');
    try {
      const s = await (await api('/users/settings', {
        method: 'PUT', body: JSON.stringify({ [key]: on }),
      })).json();
      _applyAccountSettings(s);
      showMsg('users-reg-msg', describe(s[key]), 'ok');
    } catch (err) {
      box.checked = !on;
      showMsg('users-reg-msg', `Could not save the setting: ${_apiErrText(err)}`, 'err');
    } finally {
      _accountSettingsBusy = false;
      box.removeAttribute('aria-busy');
      box.removeAttribute('aria-disabled');
    }
  });
}

function _applyPasswordHints(strong) {
  const pw = document.getElementById('users-new-password');
  if (pw) pw.placeholder = passwordHint(strong);
}

function _renderUserRow(u) {
  const tr = document.createElement('div');
  tr.setAttribute('role', 'listitem');
  tr.dataset.userId = u.id;
  const isSelf = Auth.user && Auth.user.id === u.id;
  const shown = u.display_name || u.username;
  const initial = [...shown][0] || '?';
  const name = _esc(u.username);
  tr.innerHTML = `
    <span class="users-avatar" aria-hidden="true">${_esc(initial.toUpperCase())}</span>
    <div class="users-ident">
      <div class="users-name"><span class="users-name-text">${_esc(shown)}</span>${isSelf ? '<span class="users-tag users-tag-you">You</span>' : ''}<span class="users-tag users-tag-off">Disabled</span><span class="users-tag users-tag-lib" hidden>Limited library</span></div>
      <div class="users-sub"></div>
    </div>
    <select class="role-select" aria-label="Role of ${name}">
      <option value="admin">Admin</option>
      <option value="edit">Edit</option>
      <option value="readonly">Read-only</option>
    </select>
    <label class="users-enabled">
      <input type="checkbox" class="enabled-toggle" aria-label="${name} can sign in"> Enabled
    </label>
    <div class="users-row-actions">
      <button type="button" class="btn-alias-edit btn-lib" aria-expanded="false" aria-controls="users-lib-${_esc(u.id)}">Library</button>
      <button type="button" class="btn-alias-edit btn-set-pw" aria-label="${isSelf ? 'Change your password' : `Set a new password for ${name}`}" title="${isSelf ? 'Change your password' : `Set a new password for ${name}`}">Password</button>
      <button type="button" class="btn-danger btn-delete" ${isSelf
        ? 'aria-disabled="true" aria-label="Delete your own account (not possible while signed in)" title="You can\'t delete the account you\'re signed in with"'
        : `aria-label="Delete ${name}"`}>Delete</button>
    </div>
    <div class="users-lib" id="users-lib-${_esc(u.id)}" hidden></div>
  `;
  const roleSel  = tr.querySelector('.role-select');
  const enToggle = tr.querySelector('.enabled-toggle');
  const libBtn   = tr.querySelector('.btn-lib');
  const libPanel = tr.querySelector('.users-lib');

  // Paint the row from ``u`` — after a save, and to undo a refused change.
  const paint = () => {
    tr.className = 'users-row' + (u.enabled ? '' : ' users-row-disabled');
    roleSel.value = u.role;
    roleSel.className = `role-select role-${u.role}`;
    tr.querySelector('.users-avatar').className = `users-avatar role-${u.role}`;
    enToggle.checked = !!u.enabled;
    // Library access: admins always see everything (the button explains why).
    // An admin keeps a list it had (greyed): it applies again if the account
    // stops being an admin.
    const admin = u.role === 'admin';
    const kept = admin && !!u.library_access;
    const libTag = tr.querySelector('.users-tag-lib');
    libTag.hidden = !u.library_access;
    libTag.classList.toggle('users-tag-dim', kept);
    libTag.textContent = kept ? 'Limited library (off)' : 'Limited library';
    libTag.title = kept ? 'Admins see the whole library. This list applies again if the account stops being an admin.' : '';
    libBtn.toggleAttribute('aria-disabled', admin);
    libBtn.title = kept ? 'Admins see the whole library. The saved list applies again if the account stops being an admin.'
      : admin ? 'Admins always see the whole library'
      : `Choose which folders and collections ${u.username} sees`;
    libBtn.setAttribute('aria-label', libBtn.title);
    if (admin && !libPanel.hidden) _closeLib();
    const last = u.last_login_at
      ? new Date(u.last_login_at * 1000).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })
      : null;
    tr.querySelector('.users-sub').textContent = [
      u.display_name ? `@${u.username}` : '',
      last ? `Last sign-in ${last}` : 'Never signed in',
    ].filter(Boolean).join(' · ');
  };
  paint();

  let busy = false;
  const save = async (patch) => {
    busy = true;
    try {
      const { user } = await (await api(`/users/${u.id}`, {
        method: 'PATCH', body: JSON.stringify(patch),
      })).json();
      Object.assign(u, user);
      showMsg('users-list-msg', `Saved ${u.username}.`, 'ok');
    } catch (err) {
      showMsg('users-list-msg', `Couldn't update ${u.username}: ${_apiErrText(err)}`, 'err');
    } finally {
      busy = false;
      paint();
    }
  };

  roleSel.addEventListener('change', async () => {
    const newRole = roleSel.value;
    const oldRole = u.role;
    if (busy) { paint(); return; }
    if (newRole === oldRole) return;
    // Confirm privilege jumps and downgrades — a misclick on an inline
    // <select> should not silently grant or revoke admin powers.
    const isPromote = newRole === 'admin';
    const isDemote  = oldRole === 'admin';
    if (isPromote || isDemote) {
      const ok = await styledConfirm(
        isPromote
          ? `Make "${u.username}" an admin? They'll be able to manage users and settings.`
          : `Remove admin from "${u.username}"? They'll lose access to user management and settings.`,
        { title: isPromote ? 'Promote to admin' : 'Demote from admin',
          okLabel: isPromote ? 'Promote' : 'Demote',
          dangerColor: isDemote },
      );
      if (!ok) { paint(); return; }
    }
    await save({ role: newRole });
  });

  enToggle.addEventListener('change', async () => {
    const enabled = enToggle.checked;
    if (busy) { paint(); return; }
    if (!enabled) {
      const ok = await styledConfirm(
        `Disable "${u.username}"? They can't sign in and any open sessions are kicked out.`,
        { title: 'Disable account', okLabel: 'Disable', dangerColor: true },
      );
      if (!ok) { paint(); return; }
    }
    await save({ enabled });
  });

  // ── Library access: "All folders and collections" or a checklist ────────
  // (GET /api/users/library-sources, PUT /api/users/{id}/library-access)
  function _closeLib() {
    libPanel.hidden = true;
    libPanel.replaceChildren();
    libBtn.setAttribute('aria-expanded', 'false');
  }
  libBtn.addEventListener('click', async () => {
    if (u.role === 'admin') {
      showMsg('users-list-msg', u.library_access
        ? `Admins see the whole library. ${u.username}'s saved list applies again if it stops being an admin.`
        : 'Admins always see the whole library.', 'warn');
      return;
    }
    if (!libPanel.hidden) { _closeLib(); return; }
    libPanel.hidden = false;
    libBtn.setAttribute('aria-expanded', 'true');
    libPanel.innerHTML = '<div class="users-lib-status" role="status">Loading…</div>';
    let sources;
    try {
      ({ sources } = await (await api('/users/library-sources')).json());
    } catch (err) {
      libPanel.innerHTML = '';
      const e = document.createElement('div');
      e.className = 'users-lib-status users-empty-err';
      e.setAttribute('role', 'status');
      e.textContent = `Couldn't load the folders: ${_apiErrText(err)}`;
      libPanel.append(e);
      return;
    }
    if (libPanel.hidden) return;                     // closed while loading
    _renderLib(sources || []);
  });

  function _renderLib(sources) {
    const acc = u.library_access;
    const have = new Set([...(acc?.roots || []), ...(acc?.collections || []).map((k) => `c:${k}`)]);
    const kindText = { folder: 'Folder', share: 'Network share', collection: 'Online collection' };
    const grp = `lib-mode-${u.id}`;
    libPanel.innerHTML = `
      <fieldset class="users-lib-set">
        <legend class="users-lib-legend">Library of ${name}</legend>
        <label class="users-lib-mode"><input type="radio" name="${_esc(grp)}" value="all"> All folders and collections</label>
        <label class="users-lib-mode"><input type="radio" name="${_esc(grp)}" value="some"> Only these:</label>
        <div class="users-lib-list" role="group" aria-label="Folders and collections ${name} sees"></div>
        <p class="users-lib-hint"></p>
        <div class="users-lib-actions">
          <button type="button" class="users-add-btn users-lib-save">Save</button>
          <button type="button" class="btn-alias-edit users-lib-cancel">Cancel</button>
        </div>
      </fieldset>`;
    const list = libPanel.querySelector('.users-lib-list');
    for (const src of sources) {
      const row = document.createElement('label');
      row.className = 'users-lib-item';
      const box = document.createElement('input');
      box.type = 'checkbox';
      box.value = src.id;
      box.checked = have.has(src.id);
      // A folder's name (its alias, or the last part of its path) over its
      // path; a share's address shows no user name or password.
      const txt = document.createElement('span');
      txt.className = 'users-lib-text';
      const lab = document.createElement('span');
      lab.className = 'users-lib-label';
      const coll = src.kind === 'collection';
      lab.textContent = coll || (src.label && src.label !== src.path) ? src.label
        : rootLabel({ path: src.path });
      txt.append(lab);
      if (!coll && src.path) {
        const where = document.createElement('span');
        where.className = 'users-lib-path';
        where.textContent = src.path;
        txt.title = src.path;
        txt.append(where);
      }
      const meta = document.createElement('span');
      meta.className = 'users-lib-meta';
      const n = Number(src.tracks) || 0;
      meta.dataset.text = `${kindText[src.kind] || 'Folder'} · ${n.toLocaleString()} track${n === 1 ? '' : 's'}`;
      meta.textContent = meta.dataset.text;
      if (!coll) box.dataset.root = src.path || '';
      box.dataset.name = lab.textContent;
      row.append(box, txt, meta);
      list.append(row);
    }
    if (!sources.length) {
      const none = document.createElement('div');
      none.className = 'users-lib-status';
      none.textContent = 'No music folders or collections yet.';
      list.append(none);
    }
    const radios = [...libPanel.querySelectorAll(`input[type="radio"]`)];
    const boxes  = [...list.querySelectorAll('input[type="checkbox"]')];
    const hint   = libPanel.querySelector('.users-lib-hint');
    // A folder inside a ticked one is in the library with it (its tracks lie
    // under the ticked path): shown ticked and locked, and not saved itself.
    const own = new Map(boxes.map((b) => [b, b.checked]));
    const outer = new Map(boxes.map((b) => [b, boxes.filter((a) => a !== b
      && a.dataset.root && b.dataset.root
      && b.dataset.root.startsWith(a.dataset.root.replace(/\/+$/, '') + '/'))]));
    const insideOf = (b) => outer.get(b).find((a) => own.get(a)) || null;
    const sync = () => {
      const some = radios[1].checked;
      list.classList.toggle('is-off', !some);
      for (const b of boxes) {
        const by = some ? insideOf(b) : null;
        b.checked = by ? true : own.get(b);
        b.disabled = !some || !!by;
        const meta = b.closest('.users-lib-item').querySelector('.users-lib-meta');
        meta.textContent = by ? `In ${by.dataset.name}` : meta.dataset.text;
      }
      hint.textContent = some
        ? `A folder or collection added later stays hidden from ${u.username} until you tick it here.`
        : `${u.username} sees every folder and collection, including ones added later.`;
    };
    radios[acc ? 1 : 0].checked = true;
    for (const r of radios) r.addEventListener('change', sync);
    for (const b of boxes) b.addEventListener('change', () => { own.set(b, b.checked); sync(); });
    sync();
    libPanel.querySelector('.users-lib-cancel').addEventListener('click', () => { _closeLib(); libBtn.focus(); });
    const saveBtn = libPanel.querySelector('.users-lib-save');
    saveBtn.addEventListener('click', async () => {
      if (saveBtn.disabled) return;
      let spec = null;
      if (radios[1].checked) {
        const ids = boxes.filter((b) => own.get(b) && !insideOf(b)).map((b) => b.value);
        spec = {
          roots: ids.filter((i) => !i.startsWith('c:')),
          collections: ids.filter((i) => i.startsWith('c:')).map((i) => i.slice(2)),
        };
      }
      saveBtn.disabled = true;
      try {
        const { user } = await (await api(`/users/${u.id}/library-access`, {
          method: 'PUT', body: JSON.stringify({ library_access: spec }),
        })).json();
        Object.assign(u, user);
        const cnt = spec ? spec.roots.length + spec.collections.length : 0;
        showMsg('users-list-msg', !spec ? `${u.username} sees the whole library.`
          : cnt ? `${u.username} sees ${cnt} folder${cnt === 1 ? '' : 's'} or collection${cnt === 1 ? '' : 's'}.`
          : `${u.username} sees no music until you tick a folder or collection.`, 'ok');
        _closeLib();
        paint();
        libBtn.focus();
      } catch (err) {
        saveBtn.disabled = false;
        showMsg('users-list-msg', `Couldn't save the library of ${u.username}: ${_apiErrText(err)}`, 'err');
      }
    });
    (radios.find((r) => r.checked) || radios[0]).focus();
  }

  tr.querySelector('.btn-set-pw').addEventListener('click', async () => {
    const strong = await strongPasswordsRequired({ refresh: true });
    // Own row: the change-password flow that asks for the current password.
    if (isSelf) {
      const r = await styledPasswordDialog({
        title:   'Change my password',
        message: 'You stay signed in on this device.  Other sessions sign out, and your '
               + 'Subsonic API keys and generated Subsonic app password are revoked.',
        requireCurrent: true,
        strong,
      });
      if (!r) return;
      try {
        await Auth.changePassword(r.current, r.password);
        showMsg('users-list-msg', 'Password updated.', 'ok');
        _afterOwnPasswordChange();
      } catch (err) {
        showMsg('users-list-msg', _passwordError(err), 'err');
      }
      return;
    }
    const r = await styledPasswordDialog({
      title:   `Set password for ${u.username}`,
      message: 'The user will need to sign back in with the new password.  Their '
             + 'Subsonic API keys and generated Subsonic app password are revoked.',
      requireCurrent: false,
      strong,
    });
    if (!r) return;
    try {
      await api(`/users/${u.id}/password`, {
        method: 'POST', body: JSON.stringify({ new_password: r.password }),
      });
      showMsg('users-list-msg', `Password updated for ${u.username}.`, 'ok');
    } catch (err) {
      showMsg('users-list-msg', `Couldn't set the password: ${_apiErrText(err)}`, 'err');
    }
  });

  tr.querySelector('.btn-delete').addEventListener('click', async () => {
    if (isSelf) {
      showMsg('users-list-msg', "You can't delete the account you're signed in with. Sign in as another admin to delete it.", 'warn');
      return;
    }
    const ok = await styledConfirm(
      `Delete user "${u.username}"?  Their personal playlists, ratings, and history will be lost.`,
      { title: 'Delete user', okLabel: 'Delete', dangerColor: true },
    );
    if (!ok) return;
    try {
      await api(`/users/${u.id}`, { method: 'DELETE' });
      tr.remove();
      showMsg('users-list-msg', `Deleted ${u.username}.`, 'ok');
    } catch (err) {
      showMsg('users-list-msg', `Couldn't delete ${u.username}: ${_apiErrText(err)}`, 'err');
    }
  });
  return tr;
}

// Users › Accounts › "Add user": opens the form in place, above the list.
function _setAddUserOpen(on, { focus = true } = {}) {
  const btn = document.getElementById('btn-users-add');
  const form = document.getElementById('users-new-form');
  if (!btn || !form) return;
  form.hidden = !on;
  btn.setAttribute('aria-expanded', on ? 'true' : 'false');
  if (!focus) return;
  try { (on ? document.getElementById('users-new-username') : btn).focus(); } catch (_) {}
}
document.getElementById('btn-users-add')?.addEventListener('click', (e) => {
  _setAddUserOpen(e.currentTarget.getAttribute('aria-expanded') !== 'true');
});

document.getElementById('users-new-form')?.addEventListener('submit', async (e) => {
  e.preventDefault();
  const submit   = document.getElementById('users-new-submit');
  if (submit.disabled) return;
  const username = document.getElementById('users-new-username').value.trim();
  const password = document.getElementById('users-new-password').value;
  const role     = document.getElementById('users-new-role').value;
  const display  = document.getElementById('users-new-display').value.trim();
  const problem  = passwordProblem(password, await strongPasswordsRequired());
  if (problem) {
    showMsg('users-new-msg', problem, 'err');
    return;
  }
  submit.disabled = true;
  try {
    await api('/users', {
      method: 'POST',
      body:   JSON.stringify({ username, password, role, display_name: display || null }),
    });
    showMsg('users-new-msg', `Added user "${username}".`, 'ok');
    for (const id of ['users-new-username', 'users-new-password', 'users-new-display']) {
      document.getElementById(id).value = '';
    }
    _setAddUserOpen(false);
    loadUsers();
  } catch (err) {
    showMsg('users-new-msg', `Couldn't add the user: ${_apiErrText(err)}`, 'err');
  } finally {
    submit.disabled = false;
  }
});


// ── Friendly error messages ────────────────────────────────────────────
// Convert raw HTTP failures into human-readable strings.  The previous
// pattern (``Failed: ${data.detail || res.status}``) leaked HTTP codes
// like "Failed: 502" with no recovery hint.  These helpers branch on the
// status to give the user something actionable.

function _networkError(err) {
  return `Couldn't reach the server (${err?.message || err}). ` +
         `Check your connection or try again.`;
}

function _httpStatusError(status, detail) {
  // ``detail`` is the JSON body's "detail" field if present — useful when
  // it's a specific server-supplied message ("Username already taken: …").
  if (detail && status >= 400 && status < 500 && status !== 401) {
    return detail;          // server gave a specific reason — trust it
  }
  switch (status) {
    case 400: return detail || "The server rejected that request — check your input.";
    case 401: return "Your session expired. Sign in again.";
    case 403: return "You don't have permission for that.";
    case 404: return detail || "Not found.";
    case 409: return detail || "That conflicts with an existing record.";
    case 429: return "Too many requests — wait a moment and try again.";
    case 502:
    case 503:
    case 504: return "The server is unavailable. Wait a moment and try again.";
    default:
      if (status >= 500) return "The server hit a snag. Try again in a moment.";
      return detail || `Request failed (${status}).`;
  }
}

function _passwordErrorFromResponse(status, data) {
  // Specialised for password-set failures: the server returns 400 with a
  // detail like "Password can't be empty" — pass that
  // straight through, otherwise fall back to the generic helper.
  if (status === 400 && data?.detail) return data.detail;
  return _httpStatusError(status, data?.detail);
}

function _passwordError(err) {
  // ``Auth.changePassword`` throws Error("status N") on failure.  Try to
  // parse out the HTTP code and route to the friendlier helper.
  const m = /HTTP\s+(\d+)/.exec(err?.message || '');
  if (m) return _httpStatusError(parseInt(m[1], 10), err.message);
  return err?.message || 'Password update failed.';
}

// ── Unsaved changes in grouped forms ────────────────────────────────────────
// The forms with their own Save button (settings_forms.js FormGuard).  One
// with unsaved changes is never refilled from the server (a tab switch, a
// poll), shows "Unsaved changes · Save · Discard" under its Save button, and
// puts a dot on its page's rail entry ("unsaved changes").  Closing Settings, Restart now, an upgrade and
// signing out ask first ("Keep editing" / "Discard" / "Save"); leaving the
// page asks the browser's own question.

// Renderers › Advanced: engine paths: the engines whose path can be set.
const _RENDERER_PATH_NAMES = ['uade123', 'gme', 'adplay', 'psgplay', 'sc68',
  'zxtune123', 'kssrender', 'dsfrender', 'milkyrender', 'mlrender', 'mdxrender',
  'gt2reloc', 'sunvoxrender', 'furnace', 'xmprender', 'sawteethrender',
  'soundmonrender', 'midirender'];

const _byIds = (...ids) => () => ids.map((id) => document.getElementById(id)).filter(Boolean);
const _barAfter = (id) => () => document.getElementById(id)?.parentElement || null;
const _rowOf = (id) => () => document.getElementById(id)?.closest('.admin-setting') || null;

// key → { label (in the close question), tab, fields, save, barAfter, afterRestore }
const _FORM_SPECS = {
  hvsc: { label: 'HVSC song lengths', tab: 'tab-renderers',
    fields: _byIds('hvsc-source-local', 'hvsc-source-online', 'setting-hvsc-path'),
    save: () => _saveHvscSource(), barAfter: _barAfter('btn-save-hvsc'),
    afterRestore: () => { _hvscRadioDirty = false; _hvscShowSource(_hvscSourceChoice()); } },
  sid: { label: 'SID fidelity', tab: 'tab-renderers',
    fields: _byIds('setting-sid-model', 'setting-sid-model-force', 'setting-sid-filter',
                   'setting-sid-fcurve', 'setting-sid-digiboost'),
    save: () => _saveSidOptions(), barAfter: _barAfter('btn-save-sidfid') },
  render: { label: 'Amiga, stereo and endings', tab: 'tab-renderers',
    fields: _byIds('setting-amiga-resampler', 'setting-stereo-width', 'setting-tracker-loops',
                   'setting-tracker-fade', 'setting-chip-loops', 'setting-chip-fade', 'setting-sid-fade'),
    save: () => _saveRenderOptions(), barAfter: _barAfter('btn-save-render-options') },
  midi: { label: 'MIDI synths', tab: 'tab-renderers',
    fields: _byIds('setting-midi-synth', 'setting-game-midi-synth', 'setting-mt32-rom-dir'),
    save: () => _saveMidiSynths(), barAfter: _barAfter('btn-save-midi-synths'),
    afterRestore: () => loadMt32State() },   // (the ROM line: the saved folder's again)
  paths: { label: 'Engine paths', tab: 'tab-renderers',
    fields: () => _RENDERER_PATH_NAMES.map((n) => document.getElementById(`setting-path-${n}`)).filter(Boolean),
    save: () => _saveRendererPaths(), barAfter: _barAfter('btn-save-renderer-paths') },
  convcache: { label: 'Conversion cache size', tab: 'tab-storage',
    fields: _byIds('setting-conv-cache-mb'),
    save: () => _applyConvCacheSize(), barAfter: _rowOf('btn-conv-cache-apply') },
  remotecache: { label: 'Remote cache size', tab: 'tab-storage',
    fields: _byIds('setting-remote-cache-mb'),
    save: () => _applyRemoteCacheSize(), barAfter: _rowOf('btn-remote-cache-apply') },
  tokens: { label: 'Scrobble tokens', tab: 'tab-account',
    fields: _byIds('setting-lb-token', 'setting-lastfm-sk'),
    save: () => _saveTokens(), barAfter: _barAfter('btn-save-account') },
  discogs: { label: 'Discogs token', tab: 'tab-metadata',
    fields: _byIds('setting-discogs-token'),
    save: () => _saveDiscogs(), barAfter: _barAfter('btn-discogs-save') },
  igdb: { label: 'IGDB credentials', tab: 'tab-metadata',
    fields: _byIds('setting-igdb-client-id', 'setting-igdb-client-secret'),
    save: () => _saveIgdb(), barAfter: _barAfter('btn-igdb-save') },
  watchtower: { label: 'Watchtower', tab: 'tab-about',
    fields: _byIds('setting-watchtower-url', 'setting-watchtower-token'),
    save: async () => (await import('./update_notice.js')).saveWatchtower(),
    barAfter: _barAfter('btn-watchtower-save') },
  external: { label: 'External address', tab: 'tab-services',
    fields: _byIds('setting-external-address'),
    save: () => _saveExternalAddress(), barAfter: _barAfter('btn-save-external-address'),
    // (Discard before a first address was saved: the switch goes back too)
    afterRestore: () => { _paintExternalAccess(); showMsg('ext-access-msg', ''); } },
  sso: { label: 'Sign-in', tab: 'tab-users',
    // (the per-account email fields save as they change: not part of it)
    fields: () => [...(document.getElementById('sso-settings')?.querySelectorAll(
      '.sso-grid input, .sso-grid select') || [])],
    save: async () => (await import('./sso_settings.js')).saveSsoSettings(),
    barAfter: () => document.getElementById('sso-save')?.parentElement || null },
};
for (const [key, spec] of Object.entries(_FORM_SPECS)) {
  // (Sign-in is drawn when Users opens: its first drawing is its baseline)
  _forms.register(key, spec, { baseline: key !== 'sso' });
}

// Save a form through its own save; saved, its fields are the new baseline
// but for one typed in meanwhile (FormGuard.save — a Discard meanwhile waits
// for the answer).
async function _saveForm(key) {
  const spec = _forms.spec(key);
  if (!spec) return false;
  return _forms.save(key, () => spec.save());
}

function _formBar(key, spec) {
  if (spec._bar && spec._bar.isConnected) return spec._bar;
  const after = spec.barAfter?.();
  if (!after) return null;
  const bar = document.createElement('div');
  bar.className = 'form-unsaved-bar';
  bar.setAttribute('role', 'group');
  bar.setAttribute('aria-label', `${spec.label}: unsaved changes`);
  bar.hidden = true;
  const txt = document.createElement('span');
  txt.className = 'form-unsaved-text';
  txt.textContent = 'Unsaved changes';
  const saveBtn = document.createElement('button');
  saveBtn.type = 'button';
  saveBtn.className = 'form-unsaved-save';
  saveBtn.textContent = 'Save';
  saveBtn.addEventListener('click', async () => {
    saveBtn.disabled = true;
    try { await _saveForm(key); } finally { saveBtn.disabled = false; }
  });
  const discard = document.createElement('button');
  discard.type = 'button';
  discard.className = 'btn-secondary form-unsaved-discard';
  discard.textContent = 'Discard';
  discard.addEventListener('click', () => _forms.restore(key));
  bar.append(txt, saveBtn, discard);
  after.insertAdjacentElement('afterend', bar);
  spec._bar = bar;
  return bar;
}

function _paintUnsaved(key, dirty, spec) {
  const bar = _formBar(key, spec);
  if (bar) {
    // (focus on a button of the bar that goes moves to the form's first field)
    if (!dirty && bar.contains(document.activeElement)) {
      let first = null;
      try { first = (spec.fields() || []).find((el) => el && el.offsetParent !== null) || null; } catch (_) { /* none */ }
      try { (first || adminPanel).focus({ preventScroll: true }); } catch (_) {}
    }
    bar.hidden = !dirty;
  }
  _paintRailDots();
}

// A dot on the rail entry of each page holding a form with unsaved changes.
function _paintRailDots() {
  const dirty = new Set();
  for (const [, f] of _forms.forms) if (f.dirty && f.spec.tab) dirty.add(pageOf(f.spec.tab));
  for (const [page] of PAGES) _setRailBadge(page, 'unsaved', dirty.has(page) ? 'unsaved changes' : null);
}

// Typing and choosing re-check the form the field belongs to.
function _onFormEdit(e) {
  const t = e.target;
  if (!(t instanceof Element) || !t.matches('input, select, textarea')) return;
  for (const [key, f] of _forms.forms) {
    let els = [];
    try { els = f.spec.fields(); } catch (_) { /* none */ }
    if (els.includes(t)) { _forms.noteEdit(key, t); _forms.check(key); }
  }
}
adminPanel?.addEventListener('input', _onFormEdit);
adminPanel?.addEventListener('change', _onFormEdit);

// Show a form: its page, and its bar scrolled into view in the body.
function _showForm(key) {
  const spec = _forms.spec(key);
  if (!spec) return;
  if (pageOf(spec.tab) !== _page) _showPage(spec.tab, { scroll: false });
  _openFolds(spec.barAfter?.());
  requestAnimationFrame(() => {
    scrollIntoScroller(spec._bar && !spec._bar.hidden ? spec._bar : spec.barAfter?.(), { block: 'center' });
    // (the focus goes to what was changed — back inside the panel)
    const el = _forms.firstChanged(key);
    try { (el && el.offsetParent !== null ? el : spec._bar?.querySelector('.form-unsaved-save'))?.focus({ preventScroll: true }); } catch (_) {}
  });
}

// Before Settings closes, the server restarts or the account signs out:
// unsaved forms are saved, discarded, or kept (the answer false: stay).
// Before a restart or a sign-out, a save already under way is waited for
// first (its request would otherwise reach the server after the restart's or
// the sign-out's — or be refused by it): the question is then about what is
// still unsaved, and a Discard is done before the restart or sign-out goes
// out (the fields and the server agree on the values from before it).  A
// wait longer than a moment says so (a toast); a save still under way after
// _LEAVE_SAVE_WAIT_MS stops the restart or sign-out (the answer false, a
// toast says why) — its request would reach the server after it.  (A second
// restart or sign-out asked for during that wait — no dialog is up then — is
// not done twice: its answer is false.)
const _LEAVE_SAVE_WAIT_MS = 10000;
let _unsavedAsking = null;
let _leaveWaiting = false;
async function _leaveAfterSaves() {
  _leaveWaiting = true;
  const note = setTimeout(() => { try { Toast.info('Waiting for a settings save to finish…'); } catch (_) {} }, 400);
  try {
    if (await _forms.whenSaved(_LEAVE_SAVE_WAIT_MS)) return true;
  } finally { clearTimeout(note); _leaveWaiting = false; }
  try { Toast.error('A settings save is still under way — try again in a moment.'); } catch (_) {}
  return false;
}
function _resolveUnsaved(action = 'close') {
  const leaving = action === 'restart' || action === 'sign-out';
  if (leaving && _leaveWaiting) return Promise.resolve(false);
  if (!_forms.anyDirty() && !(leaving && _forms.anySaving())) return Promise.resolve(true);
  if (_unsavedAsking) return _unsavedAsking;         // one question at a time
  _unsavedAsking = (async () => {
    if (leaving) {
      if (!(await _leaveAfterSaves())) return false;
      if (!_forms.anyDirty()) return true;
    }
    const keys = _forms.dirtyKeys();
    const names = keys.map((k) => _forms.spec(k).label);
    const after = action === 'restart' ? ' before the restart'
      : action === 'sign-out' ? ' before you sign out' : '';
    const choice = await styledChoice(
      `These settings have changes that are not saved: ${names.join(', ')}.\n\nSave them${after}, or discard them?`,
      { title: 'Unsaved changes', okLabel: 'Save', altLabel: 'Discard', cancelLabel: 'Keep editing' });
    if (choice === 'cancel') { if (_isOpen) _showForm(keys[0]); return false; }
    if (choice === 'alt') {
      keys.forEach((k) => _forms.restore(k));
      // (a Discard of a form whose save is still under way is done when it
      // answers — before the restart or sign-out goes out)
      // (only after the save the Discard waited for answered — the
      // restart's and the sign-out's request go out after it)
      if (leaving && !(await _leaveAfterSaves())) return false;
      return true;
    }
    for (const k of keys) {
      let saved = false;
      try { saved = await _saveForm(k); } catch (err) { console.warn('[settings] save failed', k, err); }
      if (!saved) { if (_isOpen) _showForm(k); return false; }
    }
    return true;
  })();
  return _unsavedAsking.finally(() => { _unsavedAsking = null; });
}
// (auth.js's sign-out and update_notice.js's upgrade ask through this)
window.__sbSettingsLeave = (action) => _resolveUnsaved(action);
// (library.js's Back keeps its view while Settings is open: Back closes Settings)
window.__sbSettingsOpen = () => _isOpen;

window.addEventListener('beforeunload', (e) => {
  if (!_forms.anyDirty()) return;
  e.preventDefault();
  e.returnValue = '';
});

export const Admin = { open };
