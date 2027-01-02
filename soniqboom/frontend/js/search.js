// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * search.js — Search bar with debounce, inline preview dropdown, and advanced syntax.
 * Exports: Search singleton
 *
 * Supports advanced syntax: artist:Ghost album:Impera year:>2020 format:FLAC
 * added:<30d length:>5:00 rating:>=4 plays:0 played:<7d, and -term exclusions
 * Values with spaces: artist:"The Ghost Inside"
 */
import { Library }             from './library.js';
import { Player }              from './player.js';
import { artPlaceholderEmoji, Toast, staticArtUrl, artTier } from './utils.js';
import { esc as _esc, fmtDur as _fmtDur } from './utils.js';
import { offlineKind, offlineBadgeHTML } from './offline.js';
import { healthBadgeHTML } from './health.js';
import { listTuneCount, tunesBadgeHTML } from './tunes.js';
import { createStationLookup } from './station_lookup.js';
import { loadStations } from './lazy_panels.js';
import { HINT_OPS, buildCorrectedNote, buildNoMatchHelp, correctedText } from './search_help.js';

const input  = document.getElementById('search-input');
const clear  = document.getElementById('search-clear');

let previewTimer     = null;
let _previewDropdown = null;
let _previewVisible  = false;
let _selectedPreview = -1;   // keyboard-navigated preview index
let _renderedTracks  = null; // track array last rendered (identity check for selection preservation)
// The box holds text typed (or an operator added) since the last search ran or
// the box was filled for one — not yet Entered: a search put back on screen
// (sb:search-shown) leaves it as it is (shownBoxAction).
let _boxEdited       = false;

// Preview art elements have no AbortController — once an Image src is set
// the browser queues the GET and we can't cancel it.  Track every image we
// kick off so the next keystroke can abort outstanding loads by clearing
// `src` (treated as "no longer interested" by the browser).
let _previewArtImgs = [];
// The preview's cover box (app.css ``.sp-art``): the cover size follows it.
const PREVIEW_ART_CSS_PX = 32;

// ── Preview dropdown ────────────────────────────────────────────────────────
function _ensureDropdown() {
  if (_previewDropdown) return _previewDropdown;
  const dd = document.createElement('div');
  dd.id = 'search-preview';
  dd.className = 'search-preview';
  dd.addEventListener('mousedown', (e) => e.preventDefault()); // prevent blur
  // Keyboard focus inside the dropdown (a hint chip) keeps it open; leaving
  // both it and the search box hides it, like the box's own blur.
  dd.addEventListener('focusout', (e) => {
    const to = e.relatedTarget;
    if (to && (to === input || dd.contains(to))) return;
    setTimeout(() => {       // (unless focus came back meanwhile — Tab, Tab)
      const a = document.activeElement;
      if (a === input || dd.contains(a)) return;
      _hidePreview();
    }, 200);
  });
  // The dropdown's buttons sit between the box and the × in the Tab order
  // (in the DOM they come after the ×): Tab from the last goes on to the ×,
  // Shift+Tab from the first back to the box; Escape returns to the box.
  dd.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      e.preventDefault(); e.stopPropagation();
      input.focus(); _hidePreview();
      return;
    }
    if (e.key !== 'Tab' || e.altKey || e.ctrlKey || e.metaKey) return;
    const stops = _ddStops();
    if (e.shiftKey ? e.target === stops[0] : e.target === stops[stops.length - 1]) {
      const to = e.shiftKey ? input : (!clear.hidden ? clear : null);
      if (to) { e.preventDefault(); to.focus(); }
    }
  });
  input.parentElement.appendChild(dd);
  _previewDropdown = dd;
  return dd;
}

// The buttons Tab reaches in the open dropdown ("Only exact matches", the
// operator chips, "Show all →"), in order.
function _ddStops() {
  if (!_previewVisible || !_previewDropdown) return [];
  return Array.from(_previewDropdown.querySelectorAll('button:not([disabled])'))
    .filter(b => b.getClientRects().length);
}

// ── Combobox semantics ───────────────────────────────────────────────────────
// The search box is a combobox; the result rows are options of a listbox
// (#search-preview-list) inside the dropdown — the warning, hint footer and
// operator chips sit OUTSIDE it (controls inside a listbox are invalid ARIA).
// ↓/↑ move ``aria-activedescendant`` so a screen reader announces the row that
// Enter will play.  The passive top-result anchor is NOT a selection (Enter then
// opens full results), so it is never marked selected.
let _optSeq = 0;                       // ids stay unique across re-renders
function _optionize(row) {
  row.id = `sp-opt-${++_optSeq}`;
  row.setAttribute('role', 'option');
  row.setAttribute('aria-selected', 'false');
}
// A labelled group of options (Stations / Music) inside the listbox; ``hdr``
// is the visual header row, named for assistive tech by the group itself.
function _optGroup(listbox, hdr, labelEl) {
  const grp = document.createElement('div');
  grp.setAttribute('role', 'group');
  labelEl.id = `sp-grp-${++_optSeq}`;
  labelEl.setAttribute('aria-hidden', 'true');
  grp.setAttribute('aria-labelledby', labelEl.id);
  hdr.setAttribute('role', 'presentation');
  grp.appendChild(hdr);
  listbox.appendChild(grp);
  return grp;
}
function _setExpanded(on) {
  const list = on && _previewDropdown ? _previewDropdown.querySelector('#search-preview-list') : null;
  input.setAttribute('aria-expanded', list ? 'true' : 'false');
  if (!list) input.removeAttribute('aria-activedescendant');
}
function _markActive(row) {
  if (!_previewDropdown) return;
  _previewDropdown.querySelectorAll('[role="option"][aria-selected="true"]')
    .forEach(r => r.setAttribute('aria-selected', 'false'));
  if (row && row.id) {
    row.setAttribute('aria-selected', 'true');
    input.setAttribute('aria-activedescendant', row.id);
  } else {
    input.removeAttribute('aria-activedescendant');
  }
}

function _cancelInflightArt() {
  // Setting `src = ''` tells the browser we're no longer interested.  This
  // doesn't always cancel an in-flight network request, but it does stop
  // the browser from decoding the response and prevents the onload swap
  // from firing on a stale preview row.
  for (const img of _previewArtImgs) {
    try {
      img.onload = null;
      img.onerror = null;
      img.src = '';
    } catch (_) {}
  }
  _previewArtImgs = [];
}

function _renderStationGroup(listbox, stations) {
  if (!stations || !stations.length) return;
  const hdr = document.createElement('div');
  hdr.className = 'sp-group-hdr sp-group-hdr-row';
  const label = document.createElement('span');
  label.textContent = 'Stations';
  // "Show all →" opens the complete station list in the Stations view — the
  // dropdown only previews 4, so this is how the rest are reached.
  const all = document.createElement('button');
  all.type = 'button';
  all.className = 'sp-show-all';
  all.textContent = 'Show all →';
  all.addEventListener('click', (e) => {
    e.stopPropagation();
    _boxEdited = false;                // (searched: the station list's)
    _cancelPreviewSearch();
    _hidePreview();
    loadStations()
      .then(S => S.showSearchResults(input.value))
      .catch(() => {});        // (told by loadStations, with Reload)
  });
  // A clickable entry inside the listbox is an option too (Tab still reaches it).
  all.setAttribute('role', 'option');
  all.setAttribute('aria-selected', 'false');
  all.setAttribute('aria-label', 'Show all station results');
  hdr.appendChild(label);
  hdr.appendChild(all);
  const grp = _optGroup(listbox, hdr, label);
  stations.slice(0, 4).forEach((st) => {
    const row = document.createElement('div');
    row.className = 'sp-row sp-station-row';
    _optionize(row);
    const best = (st.streams || [])[0];
    row.innerHTML = `
      <div class="sp-art"><span class="sp-art-ph">${st.favorite ? '★' : '📻'}</span></div>
      <div class="sp-info">
        <div class="sp-title">${_esc(st.name || '—')}</div>
        <div class="sp-sub">${_esc(st.tags || 'Internet radio')}${
          best ? ` — ${_esc(best.codec || '')}${best.bitrate ? ' ' + best.bitrate + 'k' : ''}` : ''}</div>
      </div>
      <div class="sp-dur">▶</div>`;
    if (st.favicon) {
      const artBox = row.querySelector('.sp-art');
      const img = new Image();
      img.alt = '';
      if ('fetchPriority' in img) img.fetchPriority = 'low';
      img.onload = () => { if (img.src) { artBox.innerHTML = ''; artBox.appendChild(img); } };
      _previewArtImgs.push(img);
      img.src = st.favicon;
    }
    row.addEventListener('click', () => {
      _cancelPreviewSearch();
      _hidePreview();
      loadStations().then(S => S.play(st)).catch(() => {});
    });
    grp.appendChild(row);
  });
}

// The artists and albums the text names (GET /api/search/names, up to 2 of
// each), as rows over the tracks: a click — or ↓ then Enter — opens the full
// results and over them the artist or the album as their rows do
// (Library.openSearchName), Back leading to the results.
function _renderNameGroup(listbox, names) {
  const artists = ((names && names.artists) || []).slice(0, 2);
  const albums = ((names && names.albums) || []).slice(0, 2);
  if (!artists.length && !albums.length) return false;
  const hdr = document.createElement('div');
  hdr.className = 'sp-group-hdr';
  const lbl = document.createElement('span');
  lbl.textContent = 'Artists and albums';
  hdr.appendChild(lbl);
  const grp = _optGroup(listbox, hdr, lbl);
  const tracks = (n) => `${(Number(n) || 0).toLocaleString()} ${Number(n) === 1 ? 'track' : 'tracks'}`;
  const add = (kind, r) => {
    const row = document.createElement('div');
    row.className = 'sp-row sp-name-row';
    row.dataset.kind = kind;
    _optionize(row);
    const by = kind === 'album' ? (r.compilation ? 'Various artists' : (r.album_artist || r.artist || '')) : '';
    row.innerHTML = `
      <div class="sp-art"><span class="sp-art-ph">${kind === 'artist' ? '🎤' : '💿'}</span></div>
      <div class="sp-info">
        <div class="sp-title">${_esc(kind === 'artist' ? r.artist : r.album)}</div>
        <div class="sp-sub">${kind === 'artist' ? 'Artist' : 'Album'}${by ? ' — ' + _esc(by) : ''} · ${tracks(r.count)}</div>
      </div>
      <div class="sp-dur">→</div>`;
    if (kind === 'album' && r.track_id) {
      const artBox = row.querySelector('.sp-art');
      const img = new Image();
      img.alt = '';
      if ('fetchPriority' in img) img.fetchPriority = 'low';
      img.onload = () => { if (img.src) { artBox.innerHTML = ''; artBox.appendChild(img); } };
      _previewArtImgs.push(img);
      img.src = `/api/art/${encodeURIComponent(r.track_id)}/${artTier(PREVIEW_ART_CSS_PX)}.jpg?fallback=none`;
    }
    row.addEventListener('click', () => {
      _boxEdited = false;              // (the box's text is the search now)
      _cancelPreviewSearch();
      _hidePreview();
      // The search's results first (as Enter opens them), then the row over
      // them: its Back is those results, the box showing their text.
      const text = input.value;
      Library.showSearch(text, { exact: _exactFor === text })
        .then((done) => { if (done === 'ok') Library.openSearchName(kind, r); })
        .catch(() => Library.openSearchName(kind, r));
    });
    grp.appendChild(row);
  };
  artists.forEach((r) => add('artist', r));
  albums.forEach((r) => add('album', r));
  return true;
}

// ``fix``: the page answer's near-match fields (``corrected``, ``corrected_q``)
// — the search ran near matches of misspelt words (search_help.js).
// ``names``: the artists and albums the text names (_renderNameGroup).
function _showPreview(tracks, stations = [], total = null, fix = null, names = null) {
  const dd = _ensureDropdown();
  // Drop refs to art images from the prior preview before we rebuild — any
  // loads still in flight no longer have a target row.
  _cancelInflightArt();
  // Preserve an active keyboard selection across a re-render of the SAME track
  // list (a late Stations injection re-calls _showPreview with the same array)
  // — otherwise the user's ↓ selection is silently discarded and the highlight
  // snaps back to row 0.  A genuinely new keystroke passes a different `tracks`
  // array, so the selection correctly resets there.  Capture the selected TRACK
  // row's stable ``data-idx`` (NOT its raw NodeList position): a Stations-view
  // injection prepends station rows, which would shift a raw index onto the
  // wrong (station) row — and Enter would then play a station, not the track.
  let _priorIdx = null;
  if (tracks === _renderedTracks && _previewVisible && _selectedPreview >= 0) {
    const _sel = _previewDropdown?.querySelectorAll('.sp-row')[_selectedPreview];
    _priorIdx = (_sel && _sel.dataset.idx != null) ? _sel.dataset.idx : null;  // track rows only; stations carry none
  }
  _renderedTracks = tracks;
  dd.innerHTML = '';
  _selectedPreview = -1;

  // Flag tokens that look like field operators but aren't supported — this
  // is the most common reason a "syntactically valid" query returns nothing.
  const badOps = _detectBadOperators(input.value);
  _renderBadOpsWarning(dd, badOps);

  // The rows live in the listbox; everything else in the dropdown sits outside it.
  const listbox = document.createElement('div');
  listbox.id = 'search-preview-list';
  listbox.setAttribute('role', 'listbox');
  listbox.setAttribute('aria-label', 'Search suggestions');
  dd.appendChild(listbox);

  // Station matches exist only while the Stations view is open (the header is
  // a station search there — _lookupStations): they lead, tracks follow.
  const stationsFirst = !document.getElementById('stations-view')?.hidden;
  if (stationsFirst) _renderStationGroup(listbox, stations);
  const named = !stationsFirst && _renderNameGroup(listbox, names);

  if (!tracks.length) {
    if (!tracks.length && !stations.length && !named) {
      // (what to try instead: the spelling, fewer words, a field's chips)
      dd.appendChild(buildNoMatchHelp(document, input.value, _insertOperator,
                                      'sp-nomatch', 'sp-hint-op'));
    }
    dd.classList.add('visible');
    _previewVisible = true;
    _setExpanded(true);
    return;
  }

  // Near matches shown: say so, with the way back to exact matches only.
  const fixed = correctedText(fix);
  if (fixed) {
    dd.insertBefore(buildCorrectedNote(document, fixed, () => {
      input.focus();         // (the re-render takes the focused button away)
      _exactFor = input.value;
      _quickSearch(input.value, true);
    }, 'sp-fix'), listbox);
  }

  let trackBox = listbox;
  if (tracks.length && ((stations.length && stationsFirst) || named)) {
    const hdr = document.createElement('div');
    hdr.className = 'sp-group-hdr';
    const lbl = document.createElement('span');
    lbl.textContent = named ? 'Tracks' : 'Music';
    hdr.appendChild(lbl);
    trackBox = _optGroup(listbox, hdr, lbl);
  }

  tracks.slice(0, 8).forEach((t, i) => {
    const row = document.createElement('div');
    // A track that can't play right now (its drive / share is offline) is
    // dimmed and badged, like the library rows.
    const offKind = offlineKind(t);
    const tunes = listTuneCount(t);
    row.className = 'sp-row' + (offKind ? ' track-offline' : '');
    const health = healthBadgeHTML(t);
    row.dataset.idx = i;
    _optionize(row);

    // Always show emoji placeholder immediately; swap to real art async if available
    row.innerHTML = `
      <div class="sp-art"><span class="sp-art-ph">${artPlaceholderEmoji(t)}</span></div>
      <div class="sp-info">
        <div class="sp-title${offKind || tunes || health ? ' sp-title--badged' : ''}">${offKind || tunes || health
          ? `<span class="sp-title-text">${_esc(t.title || '—')}</span>${tunes ? tunesBadgeHTML(tunes) : ''}${health}${offKind ? offlineBadgeHTML(offKind) : ''}`
          : _esc(t.title || '—')}</div>
        <div class="sp-sub">${_esc(t.artist || t.album_artist || '')}${t.album ? ' — ' + _esc(t.album) : ''}</div>
      </div>
      <div class="sp-dur">${_fmtDur(t.duration)}</div>`;

    // Async art load — swaps emoji for real thumbnail once the image is ready.
    // ``track.cover_art`` is only populated when the scanner extracted art
    // at scan time; for FTP/SMB/ZIP tracks it's null, but ``/api/art/{id}``
    // extracts on demand.  Try ``cover_art`` first (free if non-null) and
    // fall back to the on-demand endpoint so search previews show art
    // consistently with the bottom-left player and row covers.
    // ``fetchpriority=low`` keeps these preview thumbnails from competing
    // with the actual /api/search request that produced the dropdown, and
    // we stash a ref so the next keystroke can cancel by clearing ``src``.
    // (``xs`` where the 32 px box takes at most 64 device pixels: DPR ≤ 2)
    const tier = artTier(PREVIEW_ART_CSS_PX);
    const _previewSrc = staticArtUrl(t.cover_art, tier) || (t.id ? `/api/art/${t.id}/${tier}.jpg?fallback=none` : '');
    if (_previewSrc) {
      const artBox = row.querySelector('.sp-art');
      const img = new Image();
      img.alt = '';
      if ('fetchPriority' in img) img.fetchPriority = 'low';
      else img.setAttribute('fetchpriority', 'low');
      img.onload = () => {
        if (!img.src) return;     // cancelled before load completed
        artBox.innerHTML = '';
        artBox.appendChild(img);
      };
      // No onerror handler needed — the placeholder remains in the DOM
      // until ``onload`` swaps it; a 204 (no art) just leaves the emoji visible.
      _previewArtImgs.push(img);
      img.src = _previewSrc;  // fires request; onload swaps content when ready
    }

    row.addEventListener('click', () => {
      Player.setQueue([t], 0, { oneOff: true });   // (on its own: no autoplay after it)
      _hidePreview();
      // Also do a full search to populate the library
      query(input.value);
    });
    trackBox.appendChild(row);
  });

  // Always show "press Enter" hint so behaviour is discoverable.  In the
  // Stations view Enter opens the full station list, not the song search, so
  // the hint reflects that (the footer's "more" count only applies to songs).
  // ``total``: the exact number of matches (the full results list every one).
  const shown = Math.min(tracks.length, 8);
  const more = !stationsFirst && typeof total === 'number' && total > shown;
  const hint = document.createElement('div');
  hint.className = more ? 'sp-more' : 'sp-hint';
  hint.textContent = stationsFirst
    ? '↵ all station results · ↓ to play a row'
    : (more
        ? `${total.toLocaleString()} matches — ↵ all results · ↓ to play a row`
        : '↵ full results · ↓ to play a row');
  if (named) hint.textContent = hint.textContent.replace('↓ to play a row', '↓ to open or play a row');
  // (how the matches split — "12 in my music · 31 online" — once its counts
  // are in: _paintPreviewCounts)
  if (!stationsFirst && _lastCountsText != null && _lastCountsText === _lastTracksText && _lastCountsLine) {
    _appendPreviewCounts(hint, _lastCountsLine);
  }
  dd.appendChild(hint);

  // Restore a preserved keyboard selection (same-list re-render), else anchor
  // the top result as a passive visual cue.  Either way Enter opens full
  // results until the user has actually arrowed into the list (_selectedPreview
  // >= 0); the anchor uses a distinct, subtler class so it never reads as an
  // actionable selection.
  const _restore = (_priorIdx != null) ? dd.querySelector(`.sp-row[data-idx="${_priorIdx}"]`) : null;
  dd.classList.add('visible');
  _previewVisible = true;
  _setExpanded(true);
  if (_restore) {
    _selectedPreview = Array.from(dd.querySelectorAll('.sp-row')).indexOf(_restore);
    _restore.classList.add('sp-highlighted');
    _markActive(_restore);               // rebuilt rows carry new ids
  } else {
    _anchorFirstRow();
    _markActive(null);
  }
}

function _hidePreview() {
  if (_previewDropdown) {
    _previewDropdown.classList.remove('visible');
    _previewVisible = false;
    _selectedPreview = -1;
  }
  _setExpanded(false);
  // Cancel any pending art loads — the rows they were targeting are about
  // to be replaced or removed.
  _cancelInflightArt();
}

// Passive "top result" anchor.  _selectedPreview stays -1, so Enter still opens
// full results (the chosen "Enter = full results" model); the anchor uses a
// distinct, subtler class than the active keyboard selection so it reads as
// "top hit" rather than "selected".  The first ↓ clears it (see _navigatePreview)
// and formally selects a row.
function _anchorFirstRow() {
  const first = _previewDropdown?.querySelector('.sp-row');
  if (first) first.classList.add('sp-anchored');
}

function _navigatePreview(delta) {
  if (!_previewVisible || !_previewDropdown) return;
  const rows = _previewDropdown.querySelectorAll('.sp-row');
  if (!rows.length) return;
  // Strip both the active selection AND the passive anchor before re-applying —
  // navigating supersedes the anchor.
  rows.forEach(r => r.classList.remove('sp-highlighted', 'sp-anchored'));
  _selectedPreview = Math.max(-1, Math.min(rows.length - 1, _selectedPreview + delta));
  if (_selectedPreview >= 0) {
    rows[_selectedPreview].classList.add('sp-highlighted');
    _markActive(rows[_selectedPreview]);
  } else {
    _anchorFirstRow();   // arrowed back above the top → restore the passive top-result cue
    _markActive(null);
  }
}

function _playHighlighted() {
  if (_selectedPreview < 0 || !_previewDropdown) return false;
  // Click by NodeList position (not data-idx): station rows are interleaved
  // with track rows and carry no data-idx, so position is the stable key.
  const rows = _previewDropdown.querySelectorAll('.sp-row');
  const row = rows[_selectedPreview];
  if (row) { row.click(); return true; }
  return false;
}

// ── Helpers ──────────────────────────────────────────────────────────────────

// ── Syntax helper / operator hints ──────────────────────────────────────────
//
// The first time the user focuses an empty search box we surface the
// supported field operators (artist:, album:, year:, format:, …) in a
// dismissable hint inside the preview dropdown.  When a query contains
// what looks like an operator (``word:value``) that isn't one we know
// about, we highlight that token red so the user understands why the
// preview is empty.
// EXACTLY the operators the backend advanced-query parser implements
// (api/search.py _parse_advanced_query: artist, album_artist, album — a word
// start in the name — game — a case-insensitive prefix match on the game or
// its other names, or on the title of a SID / Atari ST tune without a sure
// game — genre, year, track, disc / disk — the track and disc number —
// format / type — a format name, a file extension or a family — length,
// added, rating, plays / played — the signed-in user's own ratings and plays — folder, path,
// group, party, status, composer, title, lossless, bitdepth, samplerate,
// bitrate, source, bpm, tunes, chip, dup, channels, has, place, compo).  A leading ``-``
// (``-format:mp3``) excludes; it is not part of the name.  Keeping this in lockstep with the backend means an
// unsupported field surfaces an honest "Unknown field" hint instead of wrong
// results (test-guarded: tests/test_search_filters_phase1.py).  If the backend
// gains a field, add it here in the same change.
const _SUPPORTED_OPS = new Set([
  'artist', 'album_artist', 'album', 'game',
  'year', 'track', 'disc', 'disk', 'genre', 'format', 'type',
  'length', 'added', 'rating', 'plays', 'played',
  'folder', 'path', 'group', 'party', 'status', 'composer', 'title',
  'lossless', 'bitdepth', 'samplerate', 'bitrate', 'source',
  'bpm', 'tunes', 'chip', 'dup', 'channels', 'has', 'place', 'compo',
]);
let _syntaxHintShown = false;

function _detectBadOperators(text) {
  // Match tokens of shape ``word:value`` — quoted values are OK, year:>NNN
  // and year:<NNN are OK because we accept the operator name (year).  An
  // exclusion's ``-`` (``-genre:podcast``) is no part of the name, and the
  // inside of a quoted value (``album:"back on track: 2"``) is no operator.
  const unquoted = text.replace(/"[^"]*"/g, '""');
  const bad = [];
  for (const m of unquoted.matchAll(/(?:^|[^a-zA-Z0-9_])-?([a-zA-Z_]+):/g)) {
    const name = m[1].toLowerCase();
    if (!_SUPPORTED_OPS.has(name)) bad.push(name);
  }
  // Dedupe while preserving order
  return [...new Set(bad)];
}

// Each chip adds its operator at the caret (``data-op``; the label may show an
// example value).  The dropdown's mousedown preventDefault keeps focus in the
// search box, so the hint stays open for the next chip or the value.
const _HINT_OPS = HINT_OPS;           // (search_help.js: the no-matches help offers them too)

function _insertOperator(op) {
  const v = input.value;
  const start = input.selectionStart ?? v.length;
  const end = input.selectionEnd ?? v.length;
  const before = v.slice(0, start);
  const sep = before && !/\s$/.test(before) ? ' ' : '';
  input.value = before + sep + op + v.slice(end);
  _boxEdited = true;
  const caret = start + sep.length + op.length;
  input.focus();
  try { input.setSelectionRange(caret, caret); } catch { /* not a text field */ }
  // No search for a bare operator — the value typed next runs it (the
  // 'input' handler).  The clear button and Save search follow the new value.
  clear.hidden = !input.value;
  input.dispatchEvent(new Event('sb:search-set'));   // (app.js: Save as smart playlist)
}

function _renderSyntaxHint(container) {
  const hint = document.createElement('div');
  hint.className = 'sp-syntax-hint';
  const title = document.createElement('div');
  title.className = 'sp-hint-title';
  title.textContent = 'Try field operators:';
  const ops = document.createElement('div');
  ops.className = 'sp-hint-ops';
  for (const [op, label] of _HINT_OPS) {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'sp-hint-op';
    b.dataset.op = op;
    b.textContent = label;
    b.setAttribute('aria-label', `Add ${op} to the search`);
    ops.append(b, ' ');
  }
  ops.addEventListener('click', (e) => {
    const b = e.target.closest('.sp-hint-op');
    if (b) _insertOperator(b.dataset.op);
  });
  hint.append(title, ops);
  container.appendChild(hint);
}

function _renderBadOpsWarning(container, badOps) {
  if (!badOps.length) return;
  const warn = document.createElement('div');
  warn.className = 'sp-bad-ops';
  // Build content manually so the user-supplied bad-op names go through
  // textContent rather than innerHTML interpolation.
  const prefix = document.createElement('span');
  prefix.textContent = `Unknown field${badOps.length > 1 ? 's' : ''}: `;
  warn.appendChild(prefix);
  badOps.forEach((op, i) => {
    if (i > 0) warn.appendChild(document.createTextNode(', '));
    const tag = document.createElement('span');
    tag.className = 'sp-bad-op';
    tag.textContent = `${op}:`;
    warn.appendChild(tag);
  });
  container.appendChild(warn);
}

// ── Main search ─────────────────────────────────────────────────────────────
// The box emptied or cleared: back to the view the search was started from
// (Library.leaveSearch; the Stations view's own search goes back to the
// station list it came from) — with no search results showing, nothing moves.
function _leaveSearch() {
  if (_inStationsView()) {
    loadStations({ quiet: true }).then((S) => S.leaveSearch && S.leaveSearch()).catch(() => {});
    return;
  }
  Promise.resolve(Library.leaveSearch()).catch(() => {});
}

async function query(text) {
  _boxEdited = false;                // (the box's text is the search now)
  _cancelPreviewSearch();
  _hidePreview();
  if (!text.trim()) { _leaveSearch(); return; }
  // The whole result set, paged like All Tracks (Library.showSearch — a view
  // entry: a newer search or a nav click wins over a late answer).  A failure
  // is said and the prior view stays.
  try {
    await Library.showSearch(text, { exact: _exactFor === text });
  } catch (err) {
    console.error('Search failed:', err);
    Toast.error('Search failed — check the server log.');
  }
}

// Abort the previous in-flight request when the user keeps typing — Perf
// #2 caught a race where stale responses from earlier keystrokes could
// arrive after newer ones, briefly showing the wrong preview.
let _quickAbort = null;
let _searchGen = 0;        // monotonic — guards two independent async sources
let _lastTracks = [];
let _lastTotal = null;        // the exact number of matches _lastTracks are the first of
let _lastTracksText = null;   // the text _lastTracks answer
let _lastFix = null;          // _lastTracks' answer when it holds near matches (corrected)
let _lastNames = null;        // the artists and albums _lastTracksText names (/api/search/names)
let _exactFor = null;         // the text "Only exact matches" was asked for (no near matches)
let _lastCountsText = null;   // the text _lastCountsLine counts
let _lastCountsLine = '';     // "12 in my music · 31 online" (Library.searchCounts), '' for none
let _curStations = [];

// Station matches come from the Radio Browser directory (a third party), so
// they are asked for only while the Stations view is open — the box is a
// station search there; in the library it searches the library alone — and
// only once typing paused, with the stale request aborted and recent answers
// kept (station_lookup.js).
const _stationLookup = createStationLookup({
  fetchRows: (text, signal) =>
    fetch(`/api/stations/search?q=${encodeURIComponent(text)}&limit=4`, { signal })
      .then((r) => (r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`)))),
});
function _inStationsView() {
  const v = document.getElementById('stations-view');
  return !!v && !v.hidden;
}
function _lookupStations(text) {
  _curStations = [];                 // an older text's stations never pair with this one
  if (!_inStationsView()) { _stationLookup.cancel(); return; }
  _stationLookup.request(text, (rows) => {
    if (!_inStationsView() || input.value !== text) return;
    _curStations = rows;
    // (No stations and the tracks not in yet: the track preview paints both.)
    if (!rows.length && _lastTracksText !== text) return;
    _showPreview(_lastTracksText === text ? _lastTracks : [], _curStations,
                 _lastTracksText === text ? _lastTotal : null,
                 _lastTracksText === text ? _lastFix : null,
                 _lastTracksText === text ? _lastNames : null);
  });
}

// The quick preview is no longer wanted (Enter ran the full search, a row was
// picked, Escape, focus left): drop the pending keystroke timer, retire the
// in-flight track + station lookups (their ``gen`` checks then discard late
// replies) and abort them — otherwise a reply landing after the full results
// reopens the dropdown over them, and costs a search nobody reads.  Rows
// already rendered stay, so a highlighted row can still be played.
function _cancelPreviewSearch() {
  clearTimeout(previewTimer);
  previewTimer = null;
  _stationLookup.cancel();
  _searchGen++;
  if (_quickAbort) {
    try { _quickAbort.abort(); } catch {}
    _quickAbort = null;
  }
}
async function _quickSearch(text, exact = false) {
  if (!text.trim()) { _hidePreview(); return; }
  const gen = ++_searchGen;
  if (_quickAbort) {
    try { _quickAbort.abort(); } catch {}
  }
  const ctl = new AbortController();
  _quickAbort = ctl;
  _lastTracks = [];   // avoid an early station injection pairing with stale tracks
  _lastTotal = null;
  _lastTracksText = null;
  _lastFix = null;
  _lastNames = null;
  // (Station matches run on their own — _lookupStations, from the keystroke.)
  try {
    // The artists and albums the text names, beside the tracks (the library's
    // search only — not in the radio view); a failure leaves
    // them out.
    const namesP = _inStationsView() ? Promise.resolve(null)
      : fetch(`/api/search/names?q=${encodeURIComponent(text)}&limit=2`, { signal: ctl.signal })
        .then((r) => (r.ok ? r.json() : null)).catch(() => null);
    // The first rows of the very result set the full results list (the same
    // endpoint, order and rows — /api/search/page), with its exact total.
    const res = await fetch(
      `/api/search/page?q=${encodeURIComponent(text)}&limit=8&fields=list${exact ? '&exact=1' : ''}`,
      { signal: ctl.signal },
    );
    const j = res.ok ? await res.json() : null;
    const names = await namesP;
    const tracks = j && Array.isArray(j.tracks) ? j.tracks : [];
    // Only render if we're still the latest request (another keystroke
    // could have replaced the generation while we were awaiting json).
    if (gen === _searchGen) {
      _lastTracks = tracks;
      _lastTotal = j && typeof j.total === 'number' ? j.total : null;
      _lastTracksText = text;
      _lastFix = j && j.corrected ? j : null;
      _lastNames = names;
      _showPreview(_lastTracks, _curStations, _lastTotal, _lastFix, _lastNames);
      if (_lastTotal && !_inStationsView()) _paintPreviewCounts(gen, (j && j.corrected_q) || text);
    }
  } catch (err) {
    if (err && err.name === 'AbortError') return;
    if (gen === _searchGen) _hidePreview();
  } finally {
    if (_quickAbort === ctl) _quickAbort = null;
  }
}

// The preview's footer line gets the counts line of the search — the same
// two counts the results header shows (Library.searchCounts: only while the
// account has music of both kinds; '' otherwise).  A reply for an older
// keystroke is dropped (``_searchGen``).
function _paintPreviewCounts(gen, text) {
  const counts = Library.searchCounts;
  if (typeof counts !== 'function') return;
  counts(text).then((line) => {
    if (gen !== _searchGen) return;
    _lastCountsText = _lastTracksText;
    _lastCountsLine = line || '';
    if (!line || !_previewDropdown) return;
    const hint = _previewDropdown.querySelector('.sp-hint, .sp-more');
    if (hint) _appendPreviewCounts(hint, line);
  }).catch(() => {});
}
function _appendPreviewCounts(hint, line) {
  let c = hint.querySelector('.sp-counts');
  if (!c) {
    c = document.createElement('span');
    c.className = 'sp-counts';
    hint.appendChild(c);
  }
  c.textContent = ` \u00b7 ${line}`;
}

// ── Event handlers ──────────────────────────────────────────────────────────
input.addEventListener('input', () => {
  const val = input.value;
  _boxEdited = true;
  // If the clear button currently has focus and we're about to hide it,
  // move focus back to the input so it doesn't drop to body.
  if (!val && !clear.hidden && document.activeElement === clear) {
    input.focus();
  }
  clear.hidden = !val;
  _exactFor = null;                  // (another text: near matches again)

  // Show preview dropdown while typing — no automatic full search.
  // Full search only fires on Enter (keydown handler) or dropdown item click.
  clearTimeout(previewTimer);
  if (val.trim()) {
    previewTimer = setTimeout(() => _quickSearch(val), 100);
    _lookupStations(val);
  } else {
    _stationLookup.cancel();
    _curStations = [];
    _hidePreview();
    _leaveSearch();
  }
});

input.addEventListener('keydown', (e) => {
  if (e.key === 'Tab' && !e.shiftKey && !e.altKey && !e.ctrlKey && !e.metaKey) {
    // Into the open dropdown before the × (the preview stays open).
    const first = _ddStops()[0];
    if (first) { e.preventDefault(); first.focus(); }
    return;
  }
  if (e.key === 'ArrowDown') {
    e.preventDefault();
    _navigatePreview(1);
  } else if (e.key === 'ArrowUp') {
    e.preventDefault();
    _navigatePreview(-1);
  } else if (e.key === 'Enter') {
    e.preventDefault();
    _cancelPreviewSearch();
    if (!_playHighlighted()) {
      _hidePreview();
      // Full results for the ACTIVE category: while the Stations view is open,
      // Enter opens the complete station list (the parallel to how Enter fills
      // the Library with every song match); otherwise it runs the song search.
      const stationsFirst = !document.getElementById('stations-view')?.hidden;
      if (stationsFirst) {
        _boxEdited = false;          // (searched: the station list's)
        loadStations()
          .then(S => S.showSearchResults(input.value))
          .catch(() => {});    // (told by loadStations, with Reload)
      } else {
        query(input.value);
      }
    }
  } else if (e.key === 'Escape') {
    // type=search clears itself on Escape in Chromium and Firefox — and the
    // 'input' that follows would throw the results away for All Tracks.
    // Escape closes the dropdown (or leaves the box); the × clears.
    e.preventDefault();
    _cancelPreviewSearch();
    if (_previewVisible) {
      e.stopPropagation();
      _hidePreview();
    } else {
      input.blur();
    }
  }
});

input.addEventListener('blur', (e) => {
  // Tabbing into the dropdown (a hint chip) keeps it open.
  if (_previewDropdown && e.relatedTarget && _previewDropdown.contains(e.relatedTarget)) return;
  // Small delay to allow click on preview items; a lookup still running when
  // focus has gone must not bring the dropdown back.
  setTimeout(() => {
    if (document.activeElement === input) return;       // focus came back meanwhile
    if (_previewDropdown && _previewDropdown.contains(document.activeElement)) return;
    _cancelPreviewSearch();
    _hidePreview();
  }, 200);
});

input.addEventListener('focus', () => {
  if (input.value.trim() && _previewDropdown?.children.length) {
    _previewDropdown.classList.add('visible');
    _previewVisible = true;
    _setExpanded(true);
    return;
  }
  // Empty input + first focus this session → show the operator hint (no
  // listbox: aria-expanded stays false; its chips are reached with Tab).
  if (!input.value.trim() && !_syntaxHintShown) {
    const dd = _ensureDropdown();
    dd.innerHTML = '';
    _renderSyntaxHint(dd);
    dd.classList.add('visible');
    _previewVisible  = true;
    _syntaxHintShown = true;
    _setExpanded(false);
  }
});

// ── Edge password-manager suppression ────────────────────────────────────────
// Edge's built-in password manager offers the site's saved LOGIN on any field it
// classifies as a username — which, only in Edge, includes this search box: it
// ignores the type="search" + autocomplete="off" hints that keep Safari/Firefox
// (and Chrome) out of the way, because a logged-in SPA has no visible login form
// for it to target.  Autofill never fires on a READONLY field, so in desktop Edge
// only (UA token "Edg/"; every other browser gets a plain editable box, which
// screen readers, touch keyboards and dictation need) the box is made readonly
// while it is not focused, and that is dropped the instant the user acts:
// keydown fires BEFORE the character is inserted, so the first keystroke is not
// lost; contextmenu covers right-click → Paste; a touch or pen pointerdown fires
// before focus lands, so the on-screen keyboard opens on a normal field.  Mouse
// clicks keep the protection until the first key.  Re-armed on blur so the box is
// readonly again at every focus (the moment Edge decides whether to offer).
// Programmatic changes (the clear button, search restore) set .value directly and
// are unaffected — readonly only blocks USER text entry, not scripted writes.
const _isEdge = /\bEdg\//.test(navigator.userAgent || '');
if (_isEdge) {
  const _armSearchReadonly  = () => input.setAttribute('readonly', '');
  const _dropSearchReadonly = () => input.removeAttribute('readonly');
  if (document.activeElement !== input) _armSearchReadonly();
  input.addEventListener('keydown', _dropSearchReadonly);
  input.addEventListener('contextmenu', _dropSearchReadonly);
  input.addEventListener('pointerdown', (e) => { if (e.pointerType !== 'mouse') _dropSearchReadonly(); });
  input.addEventListener('blur', _armSearchReadonly);
}

clear.addEventListener('click', () => {
  input.value = '';
  _boxEdited = false;
  clear.hidden = true;
  input.dispatchEvent(new Event('sb:search-set'));   // (app.js: Save as smart playlist)
  input.focus();  // clear is now hidden — keep keyboard focus on the search field
  _hidePreview();
  _leaveSearch();
  input.focus();
});

// Another view asks for a search (a track row's Artist link): the box shows
// the query and the full results open, as if it were typed and Entered.
document.addEventListener('sb:search-for', (e) => {
  const text = String(e.detail?.q || '');
  if (!text.trim()) return;
  clearTimeout(previewTimer);
  _stationLookup.cancel();
  input.value = text;
  clear.hidden = false;
  input.dispatchEvent(new Event('sb:search-set'));   // (app.js: Save as smart playlist)
  query(text);
});

// [search-shown:begin] — tests/js/search_shown.test.mjs runs this region as is
// What a search put back on screen (sb:search-shown, query ``q``) does to the
// box holding ``value``: 'fill' — show ``q`` again; 'keep' — leave the box:
// it shows ``q`` already, there is no query, or it holds text typed since
// the last search that wasn't Entered (``edited``) — a draft Back must not
// overwrite.
function shownBoxAction(value, q, edited) {
  const text = String(q || '');
  if (!text.trim() || value === text) return 'keep';
  if (edited && String(value || '').trim()) return 'keep';
  return 'fill';
}
// [search-shown:end]

// A search's results put back on screen (library.js: the Back of a view opened
// from them): the box shows that search's text again — nothing is searched —
// unless it holds text typed and not yet Entered (shownBoxAction).
document.addEventListener('sb:search-shown', (e) => {
  const text = String(e.detail?.q || '');
  if (input.value === text) _boxEdited = false;     // (the box shows this search: no draft)
  if (shownBoxAction(input.value, text, _boxEdited) !== 'fill') return;
  _boxEdited = false;
  clearTimeout(previewTimer);
  _stationLookup.cancel();
  _hidePreview();
  input.value = text;
  clear.hidden = false;
  input.dispatchEvent(new Event('sb:search-set'));   // (app.js: Save as smart playlist)
});

// The results' "no matches" help (library.js) adds a field operator to the box.
document.addEventListener('sb:search-insert-op', (e) => {
  const op = String(e.detail?.op || '');
  if (op) _insertOperator(op);
});

export const Search = { query };
