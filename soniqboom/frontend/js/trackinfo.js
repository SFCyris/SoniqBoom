// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * trackinfo.js — iTunes-style track info panel.
 *
 * Shows all metadata, artwork, and audio file details for a track.
 * Navigate between tracks with ◀ ▶ buttons, keyboard arrows, or swipe.
 *
 * Usage:
 *   TrackInfo.open(track, queue, idx)  — open panel for track at idx in queue
 *   TrackInfo.openSingle(track)        — open panel for a single track
 */
import { Player }              from './player.js';
import { compoLabel, parseLRC, artPlaceholderEmoji, trapFocus, isUadeAmigaTrack, ATARI_FORMAT_NAMES, PSF_FORMAT_NAMES, canEditTags, MODULE_FORMAT_NAMES, isModuleFamily, surroundLabel,
         subsongStart, subsongStartOf, subsongWireToTune, subsongTuneToWire } from './utils.js';
import { esc as _escHtml, fmtDur, isPlaceholderArtist } from './utils.js';
import { subsongVirtualTrack, TUNE_CHIP_FORMAT_NAMES } from './tunes.js';
import { healthOf, healthBadge, reportedLine, foundLine, canReport, mark as healthMark, isUnplayable } from './health.js';
import { mountSignalChain }    from './viz/signalchain.js';
import { vizGroupEnabled }     from './viz/engine.js';
import { onUiStyleChange, getUiStyle } from './ui_style.js';
import { csdbSectionHtml, csdbHint } from './csdb_view.js';
import { artIntent } from './art_intent.js';
import { canShare, openShareDialog, shareItems } from './share_link.js';
import { trackLink, copyText } from './routes.js';
import { mountVoicesTab } from './voices/voices_tab.js';
import { canSaveAudio, saveAudio, saveAudioWithSource, exportOptions, sourceOffered,
         logicOffered, midiOffered, midiLabel, saveLogicProject, saveMidi } from './export_audio.js';
import { voicesOffered, trackerOffered } from './voices/warm.js';
import { lyricsOffered, sceneOffered, tagsOffered } from './ti_tabs.js';
import { mountSidViewTab } from './sidview/sid_view.js';

// ── Chapters (E-18) ────────────────────────────────────────────────────────

// AbortControllers for the three track-info panel fetches.  Switching the
// panel's track (open / prev / next / re-open) aborts the previous track's
// in-flight loads so they release their browser connection slot instead of
// racing the new track's data in.  (Folder navigation does NOT abort these —
// the panel may still be showing this track and legitimately wants its data.)
let _chaptersAbort = null;
let _extendedAbort = null;
let _lyricsAbort   = null;
let _patternsAbort = null;
let _sceneAbort    = null;

async function _loadChapters(track) {
  const host = document.getElementById('ti-chapters');
  if (!host) return;
  host.innerHTML = '';
  host.hidden = true;
  if (!track || !track.id) return;
  if (_chaptersAbort) { try { _chaptersAbort.abort(); } catch (_) {} }
  const _c = (typeof AbortController === 'function') ? new AbortController() : null;
  _chaptersAbort = _c;
  try {
    const res = await fetch(`/api/tracks/${encodeURIComponent(track.id)}/chapters`,
                            _c ? { credentials: 'same-origin', signal: _c.signal }
                               : { credentials: 'same-origin' });
    if (!res.ok) return;
    const { chapters } = await res.json();
    if (!Array.isArray(chapters) || chapters.length === 0) return;
    const header = document.createElement('div');
    header.className = 'ti-chapter-header';
    header.textContent = `Chapters (${chapters.length})`;
    const list = document.createElement('div');
    list.className = 'ti-chapter-list';
    list.setAttribute('role', 'list');
    list.setAttribute('aria-label', 'Chapters');
    chapters.forEach((ch, i) => {
      const row = document.createElement('button');
      row.type = 'button';
      row.className = 'ti-chapter-row';
      row.setAttribute('role', 'listitem');
      const start = Number(ch.start) || 0;
      const mm = Math.floor(start / 60);
      const ss = String(Math.floor(start % 60)).padStart(2, '0');
      const label = ch.title || `Chapter ${i + 1}`;
      const timeEl = document.createElement('span');
      timeEl.className = 'ti-chapter-time';
      timeEl.textContent = `${mm}:${ss}`;
      const titleEl = document.createElement('span');
      titleEl.className = 'ti-chapter-title';
      titleEl.textContent = label;
      row.append(timeEl, titleEl);
      row.addEventListener('click', () => {
        const cur = Player.currentTrack;
        if (cur && cur.id === track.id) {
          Player.seek(start);
        } else {
          Player.playTrack(track);
          setTimeout(() => Player.seek(start), 400);
        }
      });
      list.appendChild(row);
    });
    host.append(header, list);
    host.hidden = false;
  } catch { /* silent — best-effort (incl. AbortError on track switch) */ }
  finally { if (_chaptersAbort === _c) _chaptersAbort = null; }
}

// ── Signal-path viz (#4) ──────────────────────────────────────────────────
let _signalChain = null;     // handle from mountSignalChain
let _sigTrack = null;        // the track the chain is currently rendering
let _sigRenderer = null;     // /extended's renderer key for _sigTrack (null: not known yet)

function _mountSignalChainFor(track) {
  if (!_sigTrack || !track || _sigTrack.id !== track.id) _sigRenderer = null;
  _sigTrack = track;
  const section = document.getElementById('ti-section-signal');
  const host = document.getElementById('ti-signal-chain');
  if (!section || !host) return;
  // (A track that doesn't play — no engine decodes it, a package with no
  // tune in it — has no decode path to show.)
  if (!vizGroupEnabled('nowPlaying') || isUnplayable(track)) {
    // Group off (or reduced-motion handled inside the engine) — hide section.
    section.hidden = true;
    if (_signalChain) { _signalChain.unregister(); _signalChain = null; host.textContent = ''; }
    return;
  }
  section.hidden = false;
  if (!_signalChain) {
    _signalChain = mountSignalChain(host, () => ({
      format: _sigTrack?.format || '',
      renderer: _sigRenderer || '',
      ext: _sigSuffix(_sigTrack),
      playing: !!(Player && Player.playing),
    }));
  } else {
    _signalChain.rebuild();
  }
  host.querySelector('ol')?.setAttribute('role', 'list');   // (shown as a list in Retro, unbulleted)
}

// The file's suffix (an archive member's, an online collection tune's).
function _sigSuffix(track) {
  const tail = String(track?.path || '').split('::').pop().split('/').pop();
  const dot = tail.lastIndexOf('.');
  return dot > 0 ? tail.slice(dot) : '';
}

// The engine /extended names for the open track: the signal path draws it
// (the chain's own guess from the format name only before it is known).
function _setSigRenderer(trackId, renderer) {
  if (!_sigTrack || _sigTrack.id !== trackId || (renderer || null) === _sigRenderer) return;
  _sigRenderer = renderer || null;
  _signalChain?.rebuild();
}

// Retro: the signal path sits in the left column under the VFD strip (the
// cover and its facts end far above the card's bottom) and reads as a row of
// printed stages — the chain's own step list, shown (css/trackinfo-styles.css),
// its lit stage following the drawing's.  Modern, and the stacked phone-width
// panel, keep it last on the Info pane.
const _stackedMq = window.matchMedia ? window.matchMedia('(max-width: 600px)') : null;
function _placeSignalSection() {
  const section = document.getElementById('ti-section-signal');
  const left = document.querySelector('#ti-panel .ti-left');
  const pane = document.getElementById('ti-meta-pane');
  if (!section || !left || !pane) return;
  const home = getUiStyle() === 'retro' && !_stackedMq?.matches ? left : pane;
  if (section.parentElement !== home) home.appendChild(section);
  _syncSignalStage();
}
function _syncSignalStage() {
  const host = document.getElementById('ti-signal-chain');
  if (!host || getUiStyle() !== 'retro') return;
  const nodes = [...host.querySelectorAll('.viz-node')];
  const lit = nodes.findIndex((n) => n.classList.contains('active'));
  host.querySelectorAll('.viz-sr-only > li').forEach((li, i) => li.classList.toggle('active', i === lit));
}
{
  const host = document.getElementById('ti-signal-chain');
  if (host && typeof MutationObserver === 'function') {
    new MutationObserver(_syncSignalStage).observe(host, { subtree: true, attributes: true, attributeFilter: ['class'] });
  }
}
_placeSignalSection();
onUiStyleChange(_placeSignalSection);
_stackedMq?.addEventListener?.('change', _placeSignalSection);

// Live re-gate: toggling the now-playing viz while the modal is open must hide
// the WHOLE "Signal path" section (header + canvas) or re-mount it on re-enable.
// The engine only hides the canvas host (#ti-signal-chain); this re-runs the
// section-level mount so the "Signal path" heading doesn't dangle when off and
// the chain comes back when re-enabled with the modal still open.
window.addEventListener('sb:viz-settings', () => {
  if (isOpen() && _sigTrack) _mountSignalChainFor(_sigTrack);
});

// ── DOM refs ──────────────────────────────────────────────────────────────────
const overlay      = document.getElementById('ti-overlay');
const panel        = document.getElementById('ti-panel');
const btnClose     = document.getElementById('ti-close');
const btnPrev      = document.getElementById('ti-prev');
const btnNext      = document.getElementById('ti-next');
const btnShare     = document.getElementById('ti-share');
// "Copy link" (UX8 routes): this server's address of the track shown — its
// album opens with it picked (routes.js); made here, beside Share….
const btnCopyLink  = (() => {
  if (!btnShare || !btnShare.parentNode) return null;
  const b = document.createElement('button');
  b.id = 'ti-copy-link';
  b.type = 'button';
  b.className = 'ti-nav-btn ti-share-btn';
  b.textContent = 'Copy link';
  b.title = 'Copy a link to this track (it opens its album with the track picked)';
  b.setAttribute('aria-label', 'Copy a link to this track');
  btnShare.parentNode.insertBefore(b, btnShare);
  return b;
})();
const btnSave      = document.getElementById('ti-save');
const btnSaveMore  = document.getElementById('ti-save-more');
const saveSplit    = document.getElementById('ti-save-split');
const navLabel     = document.getElementById('ti-nav-label');
const artEl        = document.getElementById('ti-art');
const artImg       = document.getElementById('ti-art-img');
const artPhEl      = document.getElementById('ti-art-ph');

// Tabs
const tabInfo     = document.getElementById('ti-tab-info');
const tabLyrics   = document.getElementById('ti-tab-lyrics');
const tabScene    = document.getElementById('ti-tab-scene');
const metaPane    = document.getElementById('ti-meta-pane');
const lyricsPane  = document.getElementById('ti-lyrics-pane');
const lyricsState = document.getElementById('ti-lyrics-state');
const scenePane   = document.getElementById('ti-scene-pane');
// The Tags tab: every tag of a regular audio file (_loadTags).
const tabTags     = document.getElementById('ti-tab-tags');
const tagsPane    = document.getElementById('ti-tags-pane');
const tagsState   = document.getElementById('ti-tags-state');
const tagsBody    = document.getElementById('ti-tags-body');
// The Voices tab (voices/voices_tab.js: mute / solo / scopes of chip voices).
const tabVoices   = document.getElementById('ti-tab-voices');
const voicesPane  = document.getElementById('ti-voices-pane');
// The Piano tab (sidview/sid_view.js: a C64 SID's notes, registers, slow play).
const tabPiano    = document.getElementById('ti-tab-piano');
const pianoPane   = document.getElementById('ti-piano-pane');
const sceneBody   = document.getElementById('ti-scene-body');

// ── State ─────────────────────────────────────────────────────────────────────
let _queue       = [];
let _idx         = 0;
let _activeTab   = 'info';   // 'info' | 'lyrics' | 'scene'
let _tagsCache = {};          // track_id → {formats, tags, from} | 'loading' | 'error'
let _tagsAbort  = null;
let _peekAbort  = null;
let _lyricsCache = {};        // track_id → {lyrics, synced, source, lines} | 'loading' | 'error'
let _syncedLines = [];        // [{time: seconds, text: '...'}, ...]
let _activeLine  = -1;        // index of currently highlighted line
let _focusReturn = null;      // Element that had focus when the panel opened

// ── Format helpers ────────────────────────────────────────────────────────────
function _fmt(sec) {
  return fmtDur(sec, { empty: '—', hours: true });   // (a mix: hours)
}
function _fmtSize(bytes) {
  if (!bytes) return '—';
  if (bytes >= 1e9) return `${(bytes / 1e9).toFixed(2)} GB`;
  if (bytes >= 1e6) return `${(bytes / 1e6).toFixed(1)} MB`;
  return `${Math.round(bytes / 1e3)} KB`;
}
function _fmtRate(hz) {
  if (!hz) return '—';
  return `${(hz / 1000).toFixed(hz % 1000 === 0 ? 0 : 1)} kHz`;
}
function _fmtBitrate(bps) {
  if (!bps) return '—';
  // Lossless files report bitrate in bits/s (e.g. 16934400 for ALAC)
  const kbps = Math.round(bps / 1000);
  return kbps > 9999
    ? `${(kbps / 1000).toFixed(1)} Mbps`   // lossless: e.g. "16.9 Mbps"
    : `${kbps} kbps`;
}
// A SID's ``channels`` counts its SID chips (1, or 2 / 3 for a 2SID / 3SID
// tune); each chip has three voices — the voices the meter shows.
function _sidVoices(n) { return n > 0 ? n * 3 : null; }
function _fmtChannels(n, track) {
  if (track && track.format === 'SID') {
    const v = _sidVoices(n);
    return v ? `${v} voices` : '—';
  }
  // Module-family "channels" are VOICES (tracker channels, chip voices),
  // not a speaker layout — an 8-channel ScreamTracker module is 8 voices
  // mixed to stereo, not 7.1 Surround.  Speaker-layout labels only apply
  // to real PCM audio.
  if (track && _isModuleFamily(track)) {
    return n === 1 ? '1 channel' : (n ? `${n} channels` : '—');
  }
  return { 1: 'Mono', 2: 'Stereo', 6: '5.1 Surround', 8: '7.1 Surround' }[n] ?? (n ? `${n}ch` : '—');
}
function _fmtDate(ts) {
  if (!ts) return '—';
  return new Date(ts * 1000).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
}
function _val(v) { return (v != null && v !== '' && !(Array.isArray(v) && !v.length)) ? v : null; }
function _show(id, val, formatter) {
  const el = document.getElementById(id);
  if (!el) return;
  const raw = _val(val);
  const text = raw != null ? (formatter ? formatter(raw) : String(raw)) : null;
  el.textContent = text ?? '—';
  el.classList.toggle('ti-empty', !text);
  // Format-aware layout: a row with no value is hidden outright instead of
  // rendering an em-dash — a tracker module structurally has no Album
  // Artist/ISRC/Label, and eleven dashes told the user nothing.  Sections
  // whose rows are ALL hidden collapse too (_updateSectionVisibility).
  const field = el.closest('.ti-field');
  if (field) field.style.display = text ? '' : 'none';
}

// ── Rating: the account's own and the average of every account's ─────────
// (read-only here; the stars of the list / right-click menu set one's own)
// [ti-rating:begin]
function _ratingText(d) {
  if (!d) return null;
  // (the server sends the average only once enough accounts rated the track)
  if (!(d.ratings > 0)) return d.rating > 0 ? `${d.rating}★ yours` : null;
  const avg = Number(d.average).toFixed(1).replace(/\.0$/, '');
  const others = `average ${avg}★ from ${d.ratings} ${d.ratings === 1 ? 'account' : 'accounts'}`;
  return d.rating > 0 ? `${d.rating}★ yours · ${others}` : `Not rated by you · ${others}`;
}
// [ti-rating:end]
let _ratingGenTi = 0;   // only the newest request paints (replies can cross)
async function _loadRating(track, { repaint = false } = {}) {
  const id = track?.id;
  const gen = ++_ratingGenTi;
  if (!repaint) _show('ti-rating', null);       // (a repaint keeps the row meanwhile)
  if (!id) return;
  try {
    const r = await fetch(`/api/tracks/${encodeURIComponent(id)}/rating`, { credentials: 'same-origin' });
    if (!r.ok) return;
    const d = await r.json();
    if (gen !== _ratingGenTi || _shown?.id !== id) return;   // (superseded / another track)
    _show('ti-rating', _ratingText(d));
    _updateSectionVisibility();
  } catch (_) { /* the row stays as it is */ }
}
// A rating changed in the list or its menu (library.js): repaint when it is
// the track shown.
window.addEventListener('sb:rating-changed', (e) => {
  if (_shown && e.detail?.id === _shown.id) _loadRating(_shown, { repaint: true });
});
// Another account signed in (auth.js): the row showed the previous one's
// rating — hide it at once and load the new account's.
document.addEventListener('sb:user-changed', () => {
  if (_shown) _loadRating(_shown);
});

/** Hide any .ti-autohide section whose field rows are all hidden. */
function _updateSectionVisibility() {
  if (!metaPane) return;
  for (const sec of metaPane.querySelectorAll('.ti-section.ti-autohide')) {
    let any = false;
    for (const f of sec.querySelectorAll('.ti-field')) {
      if (f.style.display !== 'none') { any = true; break; }
    }
    sec.style.display = any ? '' : 'none';
  }
}

// Placeholder / "unknown artist" tokens must NOT trigger a bio lookup
// (utils.js PLACEHOLDER_ARTISTS, mirroring artistinfo._PLACEHOLDER_ARTISTS —
// defense in depth): a fuzzy lookup on "<?>" (the SID header's
// unknown-author sentinel) returned a confident-but-wrong bio ("Kenji Kawai").
// Pure-punctuation garbage resolves to found:False on the backend anyway.
const _isPlaceholderArtist = isPlaceholderArtist;

// ``wikiOnly``: a retro / scene track — its Scene tab already shows the
// Demozoo identity, so the Info pane takes only an article: the composer's
// Demozoo profile notes (``local_bio``, from the server's Demozoo index; with
// the photo of a Wikipedia article the profile links) or, without notes, a
// Wikipedia article (the bio other artists get, e.g. Ben Daglish) — never the
// same card twice.
async function _loadArtistAbout(track, { wikiOnly = false } = {}) {
  const host = document.getElementById('ti-artist-about');
  if (!host) return;
  host.hidden = true; host.innerHTML = '';
  const artist = ((track && track.artist) || '').trim();
  if (!artist || _isPlaceholderArtist(artist)) return;
  // Guard against a slow response racing into a DIFFERENT track's modal on
  // rapid prev/next (mirrors the artwork loader's reqTrackId check).
  const reqTrackId = track.id;
  // Skeleton while the (external) bio fetch is in flight — pending vs absent
  // were previously indistinguishable (perceived-perf 2.4).
  host.innerHTML = '<div class="ti-bio-skel"><span class="ti-bio-skel-img skel-bar"></span>'
    + '<span class="skel-bar"></span><span class="skel-bar" style="width:92%"></span>'
    + '<span class="skel-bar" style="width:74%"></span></div>';
  host.hidden = false;
  let _bioRendered = false;
  try {
    // Album/track context lets the server pin the right artist for ambiguous
    // names ("Ghost" the band on this record, not anything else).
    let q = '/api/artist/info?name=' + encodeURIComponent(artist);
    if (track.album) q += '&album=' + encodeURIComponent(track.album);
    if (track.title) q += '&track=' + encodeURIComponent(track.title);
    // Format drives Demozoo-first identification for retro/scene music so a
    // scene handle resolves to the demoscene musician, not a mainstream band.
    if (track.format) q += '&format=' + encodeURIComponent(track.format);
    // Explicit scene flag: the uade Amiga-exotica formats (TFMX, Hippel,
    // Hubbard, Whittaker, ProWizard …) carry dynamic playernames that aren't in
    // the server's static retro-format set, yet those composers are exactly the
    // ones whose handles collide with mainstream MusicBrainz entities.  Reuse
    // the same scene detection the pattern/subsong UI uses.
    const _scene = isUadeAmigaTrack(track) || _MODULE_FORMATS.has(track.format)
        || ATARI_FORMAT_NAMES.has(track.format) || PSF_FORMAT_NAMES.has(track.format);
    if (_scene) q += '&retro=1';
    const r = await fetch(q);
    if (_queue[_idx]?.id !== reqTrackId) return;   // user navigated away
    if (!r.ok) return;
    const info = await r.json();
    if (_queue[_idx]?.id !== reqTrackId) return;
    if (!info || !info.found || !info.bio) return;
    // (a scene composer's own Demozoo profile notes count as an article too)
    if (wikiOnly && info.source !== 'Wikipedia' && !info.local_bio) return;
    const esc = _escHtml;
    // Allow-list the URL SCHEME on hrefs — esc() blocks attribute breakout but
    // not a `javascript:`/`data:` URI (a Demozoo scener's user-contributed
    // external link is untrusted).  Only http(s) may become a live anchor.
    const safeUrl = (u) => (/^https?:\/\//i.test(String(u == null ? '' : u)) ? String(u) : '');
    const full = info.bio;
    const bio = full.length > 420 ? full.slice(0, 420).replace(/\s+\S*$/, '') + '…' : full;
    const _imgUrl = safeUrl(info.image);
    const img = _imgUrl
      ? `<img src="${esc(_imgUrl)}" alt="${esc(info.title || artist)}" loading="lazy" decoding="async" style="float:left;width:72px;height:72px;object-fit:cover;border-radius:8px;margin:0 12px 8px 0">`
      : '';
    const _infoUrl = safeUrl(info.url);
    const link = _infoUrl
      ? ` <a href="${esc(_infoUrl)}" target="_blank" rel="noopener" style="white-space:nowrap">Read on ${esc(info.source || 'Wikipedia')} ▸</a>`
      : '';
    // Demozoo enrichment ships an external-links list (Bandcamp / Soundcloud /
    // Wikipedia / Discogs …).  Render them as chips labelled by host so we
    // don't hardcode Demozoo's link_class vocabulary.
    let linksHtml = '';
    if (Array.isArray(info.links) && info.links.length) {
      const chip = (l) => {
        const u = safeUrl(l && l.url);
        if (!u) return '';
        let label = (l && l.label) || l.class || 'link';
        if (!(l && l.label)) {
          try { label = new URL(u).hostname.replace(/^www\./, ''); } catch { /* keep class */ }
        }
        return `<a href="${esc(u)}" target="_blank" rel="noopener" style="display:inline-block;`
          + `font-size:11px;padding:2px 8px;margin:4px 5px 0 0;border-radius:10px;`
          + `background:var(--surface-2,rgba(255,255,255,.08));color:var(--text-2,#bbb);`
          + `text-decoration:none;white-space:nowrap">${esc(label)}</a>`;
      };
      const chips = info.links.slice(0, 10).map(chip).join('');
      if (chips) linksHtml = `<div style="margin-top:6px">${chips}</div>`;
    }
    host.innerHTML =
      `<h4 class="ti-section-hdr ti-about-hdr">About ${esc(info.title || artist)}</h4>` +
      // (pre-line: the paragraphs of a profile's notes stay apart)
      `<div style="overflow:hidden;font-size:var(--fs-12-5, 12.5px);line-height:1.55">${img}<span class="ti-about-bio">${esc(bio)}</span>${link}</div>` +
      (info.local_bio && info.location ? `<div class="ti-about-loc">Location: ${esc(info.location)}</div>` : '') +
      // (a Demozoo bio with a Wikipedia article's photo: the photo's credit)
      (_imgUrl && safeUrl(info.image_page)
        ? `<div class="ti-about-loc">Photo: <a href="${esc(safeUrl(info.image_page))}" target="_blank" rel="noopener">Wikipedia</a></div>`
        : '') +
      linksHtml;
    host.hidden = false;
    _bioRendered = true;
  } catch (e) { /* network/parse issue — leave hidden */ }
  finally {
    // Not rendered (no bio / error) and still on this track → drop the skeleton.
    // If the user navigated away, the newer call owns the host — don't touch it.
    if (!_bioRendered && _queue[_idx]?.id === reqTrackId) { host.hidden = true; host.innerHTML = ''; }
  }
}

// ── Scene tab (retro/demoscene tracks) ─────────────────────────────────────────
// Demozoo-sourced composer identity + discography + this track's release
// details (from the server's Demozoo index — the export, no request to
// Demozoo), fetched from /api/artist/scene (which resolves the scener with the
// same confidence gate as /artist/info).  Baseline module context (Modland
// origin, format) always shows so the tab is never a dead end, even when the
// composer doesn't resolve on Demozoo.  When a production matches this track,
// its canonical release year is reflected into the INFO tab's Year row.
//
// The payload is resolved on EVERY retro-track render (not just when the SCENE
// tab is active) so the Year overwrite reaches the default INFO view, and is
// cached per-track (_sceneCache) so toggling to the tab is instant with no
// re-fetch / skeleton flash.
let _sceneCache = {};   // track_id → payload | 'loading' | 'error'

// The Scene tab's "Composer page" key: the page opens in the library (Back
// returns to the list), Track Info closes.
function _openComposerFrom(e) {
  const b = e.target.closest('button[data-composer]');
  if (!b) return;
  const name = b.dataset.composer;
  close();
  document.dispatchEvent(new CustomEvent('sb:open-composer', { detail: { name } }));
}
sceneBody?.addEventListener('click', _openComposerFrom);
document.getElementById('ti-artist')?.addEventListener('click', _openComposerFrom);

// The INFO tab's Artist row gets the same key (the scene payload is read for
// every retro track, the INFO tab showing or not) — still on this track.
function _applySceneComposer(track, info, reqTrackId) {
  const c = info && info.composer;
  if (!(c && c.name) || _queue[_idx]?.id !== reqTrackId) return;
  const el = document.getElementById('ti-artist');
  if (!el || el.querySelector('button[data-composer]')) return;
  const b = document.createElement('button');
  b.type = 'button';
  b.className = 'ti-scene-chip ti-composer-page';
  b.dataset.composer = c.name;
  b.title = `${c.count} tunes in your library`;
  b.textContent = 'Composer page \u25b8';
  el.append(' ', b);
}

/** Render a resolved scene payload (or an empty-state marker) into the pane. */
function _renderScene(track, info) {
  if (!sceneBody || !track) return;
  const artist  = ((track.artist) || '').trim();
  const esc     = _escHtml;
  const safeUrl = (u) => (/^https?:\/\//i.test(String(u == null ? '' : u)) ? String(u) : '');
  const hostOf  = (u) => { try { return new URL(u).hostname.replace(/^www\./, ''); } catch { return 'link'; } };
  const chip    = (u, label) => {
    const su = safeUrl(u); if (!su) return '';
    return `<a href="${esc(su)}" target="_blank" rel="noopener" class="ti-scene-chip">${esc(label)}</a>`;
  };
  // Baseline context — present for ANY scene track, independent of a Demozoo
  // match, so the tab always shows something.
  const baseline = () => {
    const rows = [];
    if (track.scene_path)
      rows.push(`<div class="ti-scene-b-row"><span class="ti-scene-b-k">Scene archive</span><span>Modland: ${esc(track.scene_path)}</span></div>`);
    if (track.format)
      rows.push(`<div class="ti-scene-b-row"><span class="ti-scene-b-k">Format</span><span>${esc(track.format)}</span></div>`);
    return rows.length ? `<div class="ti-scene-block ti-scene-baseline">${rows.join('')}</div>` : '';
  };
  const empty = (msg) => `<div class="ti-scene-empty">${esc(msg)}</div>`;
  // The musician's composer page (every tune of his in the library, every
  // spelling of his name) — when the library knows him (``info.composer``).
  const cp = info && info.composer && info.composer.name
    ? `<button type="button" class="ti-scene-chip ti-composer-page" data-composer="${esc(info.composer.name)}"`
      + ` title="${esc(info.composer.count)} tunes in your library">Composer page ▸</button>` : '';

  if (!info || !info.found || !info.artist) {
    const msg = info && info.__noartist ? 'No composer name to look up on Demozoo.'
      : info && info.__net             ? 'Couldn’t reach the scene database.'
      : artist                          ? `No demoscene entry found for “${artist}”.`
      :                                   'No demoscene entry found for this track.';
    sceneBody.innerHTML = (cp ? `<div class="ti-scene-chips">${cp}</div>` : '') + baseline() + empty(msg) + _CSDB_HOST;
    _mountCsdb(track, info);
    return;
  }

  const a     = info.artist;
  const rel   = info.release;
  const disco = Array.isArray(info.discography) ? info.discography : [];
  const parts = [];

  // ── Artist block ──
  // The scene handle: NAME-first carries it in track.artist; TITLE-first leaves
  // that blank and the resolved handle arrives in a.name.  Fall back to a.name
  // so the header never renders empty and the handle sub-line isn't a stray “”.
  const handle = artist || (a && a.name) || '';
  let ab = `<div class="ti-scene-artist"><div class="ti-scene-name">${esc(a.real_name || handle)}</div>`;
  const sub = [];
  if (handle && a.real_name && a.real_name.toLowerCase() !== handle.toLowerCase()) sub.push(`“${esc(handle)}”`);
  if (a.location) sub.push(esc(a.location));
  if (Array.isArray(a.groups) && a.groups.length) sub.push('Member of ' + esc(a.groups.slice(0, 5).join(', ')));
  if (sub.length) ab += `<div class="ti-scene-sub">${sub.join(' · ')}</div>`;
  const seen = new Set([handle.toLowerCase(), (a.real_name || '').toLowerCase()]);
  const aliases = (a.aliases || []).filter(n => n && !seen.has(String(n).toLowerCase()));
  if (aliases.length) ab += `<div class="ti-scene-aka">aka ${esc(aliases.slice(0, 6).join(', '))}</div>`;
  // (a link's ``label`` is its site — "Bandcamp", "Discogs" — from the index)
  const aChips = [cp, chip(a.url, 'Demozoo')]
    .concat((a.links || []).slice(0, 20).map(l => chip(l && l.url, (l && l.label) || hostOf(l && l.url))))
    .filter(Boolean).join('');
  if (aChips) ab += `<div class="ti-scene-chips">${aChips}</div>`;
  ab += `</div>`;
  parts.push(ab);

  // ── This release block ──
  if (rel) {
    let rb = `<div class="ti-scene-block"><div class="ti-scene-h">This release</div>`;
    if (rel.title) rb += `<div class="ti-scene-rel-title">${esc(rel.title)}</div>`;
    const meta = [];
    if (rel.year) meta.push(String(rel.year));
    if (rel.type) meta.push(esc(rel.type));
    if (Array.isArray(rel.platforms) && rel.platforms.length) meta.push(esc(rel.platforms.join(', ')));
    if (meta.length) rb += `<div class="ti-scene-meta">${meta.join(' · ')}</div>`;
    (rel.placings || []).slice(0, 4).forEach(p => {
      const where = [p.competition, p.party].filter(Boolean).map(esc).join(' at ');
      const rank  = p.rank ? `#${esc(p.rank)} · ` : '';
      const yr    = p.year ? ` (${p.year})` : '';
      const txt   = `${rank}${where}${yr}`.trim();
      if (txt) rb += `<div class="ti-scene-compo">🏆 ${txt}</div>`;
    });
    (rel.parties || []).slice(0, 3).forEach(pt => {
      if (pt && pt.name) rb += `<div class="ti-scene-compo">▸ Released at ${esc(pt.name)}${pt.year ? ` (${pt.year})` : ''}</div>`;
    });
    // "Featured in": demos/intros this track scored (from the offline index).
    const feat = (Array.isArray(rel.featured_in) ? rel.featured_in : [])
      .filter(f => f && f.title).slice(0, 5);
    if (feat.length) {
      const names = feat.map(f => esc(f.title) + (f.year ? ` (${f.year})` : '')).join(', ');
      rb += `<div class="ti-scene-compo">🎬 Featured in ${names}</div>`;
    }
    const rChips = [chip(rel.url, 'Demozoo')]
      .concat((rel.links || []).slice(0, 12).map(l => chip(l && l.url, (l && l.label) || hostOf(l && l.url))))
      .filter(Boolean).join('');
    if (rChips) rb += `<div class="ti-scene-chips">${rChips}</div>`;
    rb += `</div>`;
    parts.push(rb);
  }
  parts.push(_CSDB_HOST);          // CSDb (a SID): the releases that use the tune

  // ── Discography ──
  if (disco.length) {
    let db = `<div class="ti-scene-block"><div class="ti-scene-h">More by ${esc(a.real_name || handle)}</div><ul class="ti-scene-disco">`;
    disco.forEach(p => {
      const su    = safeUrl(p.url);
      const label = esc(p.title);
      const inner = su ? `<a href="${esc(su)}" target="_blank" rel="noopener">${label}</a>` : label;
      const m     = [p.year, p.type].filter(Boolean).map(esc).join(' · ');
      db += `<li>${inner}${m ? ` <span class="ti-scene-disco-m">${m}</span>` : ''}</li>`;
    });
    db += `</ul>`;
    const allUrl = safeUrl(a.url);
    if (allUrl) db += `<a class="ti-scene-more" href="${esc(allUrl)}" target="_blank" rel="noopener">See all on Demozoo ▸</a>`;
    db += `</div>`;
    parts.push(db);
  }

  parts.push(baseline());
  sceneBody.innerHTML = parts.join('');
  _mountCsdb(track, info);
}

// ── CSDb section (SID tunes; core/csdb.py, js/csdb_view.js) ───────────────────
// Asked when Track Info shows a SID — after the Scene card, whose matched
// Demozoo production may name the tune's CSDb id (the hint) — once per track
// per page (cached); the server asks CSDb at most once per tune not known yet.
// No confident answer, the lookup switched off or CSDb unreachable: the host
// stays empty and nothing shows.
const _CSDB_HOST = '<div class="ti-csdb-host"></div>';
let _csdbCache = {};   // track_id → payload | 'loading'

function _paintCsdb(track, data) {
  if (!sceneBody || _queue[_idx]?.id !== track.id) return;
  const host = sceneBody.querySelector('.ti-csdb-host');
  if (!host) return;
  host.innerHTML = csdbSectionHtml(data);
  const img = host.querySelector('.ti-csdb-shot');
  if (img) {
    // painted on load (never waits on decode()); a missing picture just goes
    const show = () => img.classList.add('loaded');
    if (img.complete && img.naturalWidth > 0) show();
    else {
      img.addEventListener('load', show, { once: true });
      img.addEventListener('error', () => img.remove(), { once: true });
    }
  }
}

async function _mountCsdb(track, info) {
  if (!track || !track.id || track.format !== 'SID') return;
  const id = track.id;
  const cached = _csdbCache[id];
  if (cached === 'loading') return;
  if (cached) { _paintCsdb(track, cached); return; }
  _csdbCache[id] = 'loading';
  let data = null;
  try {
    let q = `/api/scene/csdb?track_id=${encodeURIComponent(id)}`;
    const hint = csdbHint(info);
    if (hint) q += `&sid=${hint}`;
    const r = await fetch(q, { credentials: 'same-origin' });
    data = r.ok ? await r.json() : null;
  } catch (_) { data = null; }
  // Kept for the page: a section, or "CSDb's tune is another one".  Any other
  // answer (off, unreachable, no id known yet — the Scene card's hint may
  // still come) is asked again at the next open.
  if (data && (data.found === true || data.reason === 'no_match')) _csdbCache[id] = data;
  else delete _csdbCache[id];
  if (data) _paintCsdb(track, data);
}

/** Reflect a matched production's canonical release year into the INFO Year row
 *  (display-time overwrite).  Runs regardless of the active tab so the default
 *  INFO view shows the corrected year.  Guarded on the track still being shown. */
function _applySceneYear(track, info, reqTrackId) {
  const rel = info && info.release;
  if (!(rel && rel.year)) return;
  // Only enhance a track with NO persisted year provenance — i.e. one the
  // Demozoo apply hasn't covered yet.  A stored demozoo year is already shown
  // (identical value) and a user-pinned year must never be overridden, so
  // this display-time overwrite stays out of the way of both.
  if (track.year_source === 'demozoo' || track.year_source === 'user'
      || track.year_source === 'songdb') return;
  if (_queue[_idx]?.id !== reqTrackId) return;
  const yEl = document.getElementById('ti-year');
  if (!yEl || Number(rel.year) === Number(track.year)) return;
  yEl.textContent = String(rel.year);
  yEl.title = `Demozoo release year${track.year ? ` · file tag says ${track.year}` : ''}`;
  yEl.classList.remove('ti-empty');
  yEl.classList.add('ti-year-scene');
  const field = yEl.closest('.ti-field');
  if (field) field.style.display = '';
  _updateSectionVisibility();
}

async function _loadScene(track) {
  if (!sceneBody) return;
  const reqTrackId = track && track.id;
  if (!track) { sceneBody.innerHTML = ''; return; }
  const artist = ((track.artist) || '').trim();
  const hasArtist = artist && !_isPlaceholderArtist(artist);
  const title = (track.title || '').trim();

  // Nothing to resolve from (no artist tag AND no song title) → baseline only.
  // With a title but no artist we fall through to a TITLE-first lookup below.
  if (!hasArtist && !title) {
    const payload = { found: false, __noartist: true };
    if (reqTrackId) _sceneCache[reqTrackId] = payload;
    _renderScene(track, payload);
    return;
  }

  const cached = reqTrackId ? _sceneCache[reqTrackId] : null;
  if (cached === 'loading') return;                    // in flight — will render on resolve
  if (cached && cached !== 'error') {                  // resolved payload → instant
    _renderScene(track, cached);
    _applySceneYear(track, cached, reqTrackId);
    _applySceneComposer(track, cached, reqTrackId);
    return;
  }

  if (reqTrackId) _sceneCache[reqTrackId] = 'loading';
  // Skeleton while the (external) Demozoo fetch is in flight.  Written into the
  // pane even when INFO is active (harmless — the pane is hidden) so the tab is
  // pre-populated when opened.
  sceneBody.innerHTML = '<div class="ti-bio-skel"><span class="skel-bar"></span>'
    + '<span class="skel-bar" style="width:88%"></span>'
    + '<span class="skel-bar" style="width:70%"></span></div>';

  if (_sceneAbort) { try { _sceneAbort.abort(); } catch (_) {} }
  const _c = (typeof AbortController === 'function') ? new AbortController() : null;
  _sceneAbort = _c;
  try {
    // NAME-first when the module has an artist tag; TITLE-first otherwise (the
    // server resolves the composer from the song title, narrowed by year/hints).
    let q = '/api/artist/scene?retro=1';
    if (hasArtist)          q += '&name='     + encodeURIComponent(artist);
    if (title)              q += '&track='    + encodeURIComponent(title);
    if (track.format)       q += '&format='   + encodeURIComponent(track.format);
    if (track.id)           q += '&track_id=' + encodeURIComponent(track.id);
    if (track.year != null) q += '&year='     + encodeURIComponent(track.year);
    const r = await fetch(q, _c ? { signal: _c.signal } : undefined);
    if (!r.ok) throw new Error('http ' + r.status);
    const info = await r.json();
    if (reqTrackId) _sceneCache[reqTrackId] = info;    // cache resolved payload
    // Apply the year + render only if still on this track (else the pane/INFO
    // row belong to a newer track; the payload stays cached for a revisit).
    if (_queue[_idx]?.id === reqTrackId) {
      _renderScene(track, info);
      _applySceneYear(track, info, reqTrackId);
      _applySceneComposer(track, info, reqTrackId);
    }
  } catch (e) {
    if (e && e.name === 'AbortError') {
      // Track switched mid-fetch — drop the 'loading' marker so a revisit
      // re-fetches instead of sticking forever.
      if (reqTrackId) delete _sceneCache[reqTrackId];
      return;
    }
    if (reqTrackId) _sceneCache[reqTrackId] = 'error';
    if (_queue[_idx]?.id === reqTrackId) _renderScene(track, { found: false, __net: true });
  } finally {
    if (_sceneAbort === _c) _sceneAbort = null;
  }
}

// ── Tag editing ────────────────────────────────────────────────────────────────
const _TAG_FIELDS = [
  ['title', 'Title'], ['artist', 'Artist'], ['album', 'Album'],
  ['album_artist', 'Album artist'], ['game', 'Game'], ['genre', 'Genre'], ['year', 'Year'],
];
// The editor buttons' pencil, drawn in the button's own colour.
const _PENCIL_SVG = '<svg class="ti-icon" viewBox="0 0 16 16" width="13" height="13" aria-hidden="true" focusable="false" '
  + 'fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round" stroke-linecap="round">'
  + '<path d="M10.8 2.2l3 3L5.5 13.5 2 14l.5-3.5z"/><path d="M9.3 3.7l3 3"/></svg>';
function _renderTagEdit(track) {
  const wrap = document.getElementById('ti-tagedit-wrap');
  if (!wrap) return;
  wrap.innerHTML = '';
  if (!track || !track.id) return;
  if (track.defect === 'empty') return;      // (it left the library: nothing to edit)
  // Tags can only be written to LOCAL files (tagwriter can't write to a network
  // share), so hide the edit affordance entirely for any non-local track rather
  // than showing a disabled button.
  const remote = /^(smb|ftp|webdav|webdavs|https?):\/\//.test(track.path || '');
  // Full tag editor writes the FILE, so it needs a local, mutagen-writable
  // container (MP3/FLAC/M4A/OGG/Opus/WavPack/Musepack).  Remote shares,
  // archive members, modules, SID, chip formats etc. would 422 on a file write.
  if (!remote && canEditTags(track)) {
    const btn = document.createElement('button');
    btn.id = 'ti-edit-tags';
    btn.className = 'ti-tagedit-btn';
    btn.innerHTML = `${_PENCIL_SVG}<span>Edit tags</span>`;
    btn.addEventListener('click', () => _showTagForm(track, wrap));
    wrap.appendChild(btn);
    return;
  }
  // Reaching here means the file-write editor was declined, so this is a track
  // the tagwriter can't touch: a module/SID/chip format, an archive member, OR
  // any file (incl. a plain MP3/FLAC) living on a remote share.  Its metadata is
  // still worth correcting (a wrong Demozoo year, a mojibake title, a blank
  // artist), so offer the STORE-ONLY editor (PUT /meta + /year) for ALL of them
  // — it writes the library, survives rescans, and works regardless of format
  // or source.  (The panel only ever opens for real library tracks, guarded by
  // the ``!track.id`` return above, so there's no non-editable pseudo-track to
  // exclude.)  Previously this was gated on _isModuleFamily, which silently left
  // remote/archive non-module files (e.g. an MP3 on an SMB mount) with no editor
  // at all.
  const btn = document.createElement('button');
  btn.id = 'ti-edit-info';
  btn.className = 'ti-tagedit-btn';
  btn.innerHTML = `${_PENCIL_SVG}<span>Edit info</span>`;
  btn.addEventListener('click', () => _showInfoForm(track, wrap));
  wrap.appendChild(btn);
}

// Store-only info editor (non-taggable formats).  Mirrors the file-write tag
// form's fields but saves to the LIBRARY only (PUT /meta); the Year field keeps
// its Demozoo revert affordance (PUT /year).
const _META_FIELDS = [
  ['title', 'Title'], ['artist', 'Artist'], ['album', 'Album'],
  ['album_artist', 'Album artist'], ['composer', 'Composer'],
  ['game', 'Game'], ['genre', 'Genre'], ['year', 'Year'], ['label', 'Label'],
  ['comment', 'Comment'],
];

function _showInfoForm(track, wrap) {
  wrap.innerHTML = '';
  const form = document.createElement('div');
  form.className = 'ti-tagedit-form';
  form.style.cssText = 'display:grid;grid-template-columns:92px 1fr;gap:6px 10px;align-items:center;font-size:var(--fs-12-5, 12.5px)';
  const inputs = {};
  for (const [key, label] of _META_FIELDS) {
    const lab = document.createElement('label');
    lab.textContent = label; lab.style.opacity = '.7';
    const inp = document.createElement('input');
    inp.type = key === 'year' ? 'number' : 'text';
    if (key === 'year') { inp.min = '1000'; inp.max = '2100'; }
    inp.value = key === 'genre'
      ? (Array.isArray(track.genre) ? track.genre.join(', ') : (track.genre || ''))
      : (track[key] ?? '');
    inp.className = 'ti-tagedit-input';
    inp.style.cssText = 'font-size:var(--fs-12-5, 12.5px);padding:4px 8px;min-width:0';
    inputs[key] = inp;
    form.append(lab, inp);
  }
  const row = document.createElement('div');
  row.style.cssText = 'grid-column:1/-1;display:flex;flex-wrap:wrap;gap:8px;margin-top:4px';
  const save = document.createElement('button');
  save.className = 'ti-tagedit-btn primary';
  save.textContent = 'Save'; save.style.cssText = 'font-size:12px;padding:4px 12px';
  const cancel = document.createElement('button');
  cancel.className = 'ti-tagedit-btn';
  cancel.textContent = 'Cancel';
  cancel.style.cssText = 'font-size:12px;padding:4px 12px';
  cancel.addEventListener('click', () => _renderTagEdit(track));
  row.append(save, cancel);
  // One-click revert for a stamped year with a preserved original.
  if ((track.year_source === 'demozoo' || track.year_source === 'user')
      && track.year_file != null) {
    const rev = document.createElement('button');
    rev.textContent = `↺ Revert year to file (${track.year_file})`;
    rev.className = 'ti-tagedit-btn';
    rev.style.cssText = 'font-size:12px;padding:4px 12px';
    rev.addEventListener('click', () => _saveYear(track, wrap, { revert: true }));
    row.appendChild(rev);
  }
  form.appendChild(row);
  save.addEventListener('click', () => {
    const body = {};
    for (const [key] of _META_FIELDS) {
      const raw = inputs[key].value;
      if (key === 'year') {
        const v = raw.trim();
        const n = v === '' ? null : parseInt(v, 10);
        if (v !== '' && !(n >= 1000 && n <= 2100)) {
          window.Toast?.error?.('Year must be between 1000 and 2100.'); return;
        }
        if (n !== (track.year ?? null)) body.year = n;
      } else if (key === 'genre') {
        const cur = Array.isArray(track.genre) ? track.genre.join(', ') : (track.genre || '');
        if (raw !== cur) body.genre = raw;
      } else if (raw !== (track[key] ?? '')) {
        body[key] = raw;
      }
    }
    if (!Object.keys(body).length) { _renderTagEdit(track); return; }
    _saveMeta(track, wrap, body);
  });
  wrap.appendChild(form);
  inputs.title?.focus();
}

// Tell the open library view which of this track's fields a save changed, so
// its row shows them without a re-navigation (app.js → Library.patchTrack).
// Values are read off ``track`` AFTER the local merge, in the shape the library
// rows carry (genre as a list).  Sent whether or not the panel still shows this
// track — the server has the new values either way.
function _announceEdit(track, applied) {
  const keys = Object.keys(applied || {});
  if (!track || !track.id || !keys.length) return;
  const fields = {};
  for (const k of keys) fields[k] = track[k];
  try {
    document.dispatchEvent(new CustomEvent('soniqboom:track-edited', { detail: { id: track.id, fields } }));
  } catch (_) {}
}

async function _saveMeta(track, wrap, body) {
  try {
    const r = await fetch(`/api/tracks/${encodeURIComponent(track.id)}/meta`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body), credentials: 'same-origin',
    });
    if (!r.ok) {
      let msg = 'Could not update the info.';
      try { msg = (await r.json()).detail || msg; } catch (_) {}
      throw new Error(msg);
    }
    const res = await r.json();
    const applied = res.applied || {};
    Object.assign(track, applied);
    if (applied.genre) track.genre = applied.genre;   // server stores a list
    _announceEdit(track, applied);
    window.Toast?.ok?.('Info updated.');
    if (_queue[_idx]?.id === track.id) _render(track);   // guard against nav during save
  } catch (e) {
    window.Toast?.error?.(e.message || 'Could not update the info.');
  }
}

async function _saveYear(track, wrap, body) {
  try {
    const r = await fetch(`/api/tracks/${encodeURIComponent(track.id)}/year`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body), credentials: 'same-origin',
    });
    if (!r.ok) {
      let msg = 'Could not update the year.';
      try { msg = (await r.json()).detail || msg; } catch (_) {}
      throw new Error(msg);
    }
    const res = await r.json();
    Object.assign(track, res.applied || {});     // year, year_source, year_file
    _announceEdit(track, res.applied);
    window.Toast?.ok?.('Year updated.');
    // Guard the post-await repaint: the user may have hit ◀/▶ during the PUT,
    // and re-rendering the old track would overwrite the newer one's panel
    // (mirrors every other async render's _queue[_idx] check).
    if (_queue[_idx]?.id === track.id) _render(track);   // re-render INFO (Year row + marker)
  } catch (e) {
    window.Toast?.error?.(e.message || 'Could not update the year.');
  }
}
function _showTagForm(track, wrap) {
  wrap.innerHTML = '';
  const form = document.createElement('div');
  form.className = 'ti-tagedit-form';
  form.style.cssText = 'display:grid;grid-template-columns:90px 1fr;gap:6px 10px;align-items:center;font-size:var(--fs-12-5, 12.5px)';
  const inputs = {};
  for (const [key, label] of _TAG_FIELDS) {
    const lab = document.createElement('label');
    lab.textContent = label;
    lab.style.opacity = '.7';
    const inp = document.createElement('input');
    inp.type = key === 'year' ? 'number' : 'text';
    inp.value = key === 'genre'
      ? (Array.isArray(track.genre) ? track.genre.join(', ') : (track.genre || ''))
      : (track[key] ?? '');
    inp.className = 'ti-tagedit-input';
    inp.style.cssText = 'font-size:var(--fs-12-5, 12.5px);padding:4px 8px;min-width:0';
    inputs[key] = inp;
    form.appendChild(lab); form.appendChild(inp);
  }
  const row = document.createElement('div');
  row.style.cssText = 'grid-column:1/-1;display:flex;gap:8px;margin-top:4px';
  const save = document.createElement('button');
  save.className = 'ti-tagedit-btn primary';
  save.textContent = 'Save tags';
  save.style.cssText = 'font-size:12px;padding:4px 12px';
  const cancel = document.createElement('button');
  cancel.className = 'ti-tagedit-btn';
  cancel.textContent = 'Cancel';
  cancel.style.cssText = 'font-size:12px;padding:4px 12px';
  cancel.addEventListener('click', () => _renderTagEdit(track));
  save.addEventListener('click', async () => {
    const body = {};
    for (const [key] of _TAG_FIELDS) {
      let v = inputs[key].value.trim();
      if (key === 'genre') {
        const cur = Array.isArray(track.genre) ? track.genre.join(', ') : (track.genre || '');
        // Send the full string — "Rock, Pop" round-trips as one tag value
        // rather than silently dropping everything after the first comma.
        if (v !== cur && v) body.genre = v;
      } else if (key === 'year') {
        const n = parseInt(v, 10);
        if (v && n && n !== track.year) body.year = n;
      } else if (v && v !== (track[key] || '')) {
        body[key] = v;
      } else if (key === 'game' && !v && track.game && track.game_source == null) {
        body.game = '';                     // clearing the field removes the GAME tag
      }
    }
    if (!Object.keys(body).length) { _renderTagEdit(track); return; }
    save.disabled = true; save.textContent = 'Saving…';
    try {
      const r = await fetch(`/api/tracks/${track.id}/tags`, {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      if (!r.ok) {
        let msg = 'Could not save tags.';
        try { msg = (await r.json()).detail || msg; } catch (_) {}
        throw new Error(msg);
      }
      const res = await r.json();
      const applied = { ...(res.applied || {}) };
      Object.assign(track, applied);
      if (applied.genre) track.genre = [applied.genre];
      // ``applied`` is what went into the FILE; the store also stamped the
      // edit's provenance (api/tracks.py update_tags) — mirror it, so a Demozoo
      // year no longer overlays a hand-typed one and this object matches a re-read.
      if ('year' in applied) track.year_source = applied.year_source = 'user';
      if ('game' in applied) track.game_source = applied.game_source = null;
      _announceEdit(track, applied);
      delete _tagsCache[track.id];          // the file's tags changed: read them again
      window.Toast?.ok?.('Tags saved — file and library updated.');
      // Don't repaint a track the user navigated away from during the save.
      if (_queue[_idx]?.id === track.id) _render(track);
    } catch (e) {
      window.Toast?.error?.(e.message || 'Could not save tags.');
      save.disabled = false; save.textContent = 'Save tags';
    }
  });
  row.appendChild(save); row.appendChild(cancel);
  form.appendChild(row);
  wrap.appendChild(form);
  inputs.title?.focus();
}

// ── Render one track ──────────────────────────────────────────────────────────
// The track as the panel last rendered it (a copy): what an update is
// compared with.  The panel's track object is shared with the list, and the
// list takes a re-read row first (app.js ``_refreshTrack`` →
// ``Library.patchTrack``) — compared with the object itself, an opened
// package's new format and length looked unchanged and the panel kept
// showing "LHA package" with no duration.
let _shown = null;

function _render(track) {
  if (!track) return;
  _shown = { ...track };
  if (btnShare) btnShare.hidden = !canShare();
  if (btnSave) btnSave.hidden = !canSaveAudio(track);
  if (saveSplit) saveSplit.hidden = !!btnSave?.hidden;
  _paintSaveMore();
  // (a re-render of the same tune — a length found, a field re-read — keeps
  // an open save menu; another tune, or no ▾ now, closes it)
  if (_saveMenu && (btnSaveMore?.hidden || saveSplit?.hidden || _saveMenuFor !== _menuKey(track))) {
    _closeSaveMenu(false);
  }
  artIntent(track);                // its game's box cover, when IGDB is set up (art_intent.js)

  // ── Artwork ──
  artImg.src = '';
  artImg.style.display = 'none';
  artEl.classList.add('ti-art-loading');
  artEl.classList.remove('ti-has-art');

  // Set format-appropriate placeholder emoji while art loads (or if no art)
  if (artPhEl) artPhEl.textContent = artPlaceholderEmoji(track);

  // Request the ``lg`` thumbnail rather than the raw embedded JPEG —
  // tracks with high-res cover art (1400×1248+) would otherwise download
  // several MB into a ~260×260 dialog box.  The ``lg`` cache is shared
  // with the now-playing overlay so the bytes are typically already on
  // disk by the time the dialog opens.
  //
  // ``fallback=none`` tells the server to return a cacheable 204 (no
  // body) when there's no real art, so the IMG.onerror fires and we
  // keep the format-specific emoji visible.  We previously tried to
  // read the ``X-SoniqBoom-Art`` header via fetch+blob, which forced
  // a full body download per modal open and silently regressed
  // perceived modal latency (D14).
  const img = new Image();
  img.decoding = 'async';
  const reqTrackId = track.id;
  img.onload = () => {
    if (_queue[_idx]?.id !== reqTrackId) return;
    artImg.src = img.src;
    artImg.style.display = 'block';
    artEl.classList.remove('ti-art-loading');
    artEl.classList.add('ti-has-art');
  };
  img.onerror = () => {
    if (_queue[_idx]?.id !== reqTrackId) return;
    artEl.classList.remove('ti-art-loading');
    // Placeholder emoji (above) shows automatically when
    // ``ti-has-art`` is absent.
  };
  img.src = `/api/art/${track.id}/lg.jpg?fallback=none`;

  // ── Navigation label ──
  navLabel.textContent = _navText(track);
  btnPrev.disabled = _idx === 0;
  btnNext.disabled = _idx >= _queue.length - 1;
  btnPrev.classList.toggle('ti-btn-disabled', _idx === 0);
  btnNext.classList.toggle('ti-btn-disabled', _idx >= _queue.length - 1);

  // ── TRACK INFO fields ──
  _show('ti-title',        track.title);
  _show('ti-artist',       track.artist);
  _show('ti-album-artist', track.album_artist);
  _show('ti-album',        track.album);
  // A GUESSED album (Modland file name / folder name) gets a small muted note;
  // a header tag or an exact Modland game folder needs none, and neither does
  // an album the user has edited since.
  const _albEl = document.getElementById('ti-album');
  if (_albEl && track.album
      && !(Array.isArray(track.user_edited) && track.user_edited.includes('album'))) {
    const _albNote = track.album_source === 'modland-filename' ? 'guessed from Modland file name'
                   : track.album_source === 'folder' ? 'guessed from folder name' : '';
    if (_albNote) {
      // A real space before the note, so it reads (and is spoken) as its own
      // phrase rather than running into the album name.
      _albEl.appendChild(document.createTextNode(' '));
      const note = document.createElement('span');
      note.className = 'ti-album-source';
      note.style.cssText = 'color:var(--text2);font-size:max(var(--fs-floor, 0px), 0.85em);margin-left:2px';
      note.title = 'Not from the file’s own tags';
      note.textContent = `(${_albNote})`;
      _albEl.appendChild(note);
    }
  }
  _show('ti-game',         track.game);
  // Where a game came from, as visible text (a tooltip alone can't be reached
  // by keyboard or touch) — except the file's own GAME tag (game_source null)
  // and a game the user typed, which need none.
  const _gameEl = document.getElementById('ti-game');
  if (_gameEl && track.game
      && !(Array.isArray(track.user_edited) && track.user_edited.includes('game'))) {
    const _gNote = {
      'modland-filename': 'guessed from Modland file name',
      'folder':           'guessed from folder name',
      'songdb':           'from the song database',
      'demozoo':          'from Demozoo',
      'archive':          'from the archive name',
      'modland':          'from the Modland game folder',
      'tag':              'from the file header',
      'user-album':       'from the album you set',
    }[track.game_source] || '';
    if (_gNote) {
      _gameEl.appendChild(document.createTextNode(' '));
      const note = document.createElement('span');
      note.className = 'ti-album-source';
      note.style.cssText = 'color:var(--text2);font-size:max(var(--fs-floor, 0px), 0.85em);margin-left:2px';
      note.textContent = `(${_gNote})`;
      _gameEl.appendChild(note);
    }
  }
  // The other names the game goes by (game_aliases — ``game:`` finds them
  // too), each with the source that gives it.
  const _aliases = Array.isArray(track.game_aliases) ? track.game_aliases : [];
  if (_gameEl && track.game && _aliases.length) {
    const _by = [
      ['game_by_tag', 'the file header'], ['game_by_modland', 'Modland'],
      ['game_by_demozoo', 'Demozoo'], ['game_by_songdb', 'the song database'],
      ['game_by_modland_filename', 'a Modland file name'], ['game_by_archive', 'the archive name'],
      ['game_by_folder', 'the folder name'],
    ];
    const _key = (v) => String(v || '').split(/\s+/).join(' ').trim().toLowerCase();
    const also = document.createElement('span');
    also.className = 'ti-game-aliases';
    also.style.cssText = 'display:block;color:var(--text2);font-size:max(var(--fs-floor, 0px), 0.85em);margin-top:2px';
    also.textContent = 'also ' + _aliases.map((a) => {
      const hit = _by.find(([f]) => _key(track[f]) === _key(a));
      return hit ? `${a} (${hit[1]})` : a;
    }).join(' \u00b7 ');
    _gameEl.appendChild(also);
  }
  _show('ti-composer',     track.composer);
  _show('ti-year',         track.year);
  // The party it was released at — its competition and place (Demozoo).
  _show('ti-party',        compoLabel(track) || null);
  // Mark a non-file year from its PERSISTED provenance (the Demozoo backfill or
  // a manual edit both store year_source), so the accent marker + tooltip are
  // right the moment the panel opens — no wait on the scene fetch.  _loadScene
  // may still add the marker for an as-yet-unapplied track (year_source unset).
  const _yEl0 = document.getElementById('ti-year');
  if (_yEl0) {
    const _ys = track.year_source;
    if ((_ys === 'demozoo' || _ys === 'user' || _ys === 'songdb') && track.year != null) {
      _yEl0.classList.add('ti-year-scene');
      _yEl0.title = _ys === 'demozoo'
        ? `Demozoo release year${track.year_file != null ? ` · file tag says ${track.year_file}` : ''}`
        : _ys === 'songdb' ? 'Year from the audacious-uade-tools song database'
        : 'Year set manually';
    } else {
      _yEl0.classList.remove('ti-year-scene');
      _yEl0.title = '';
    }
  }
  _renderHealth(track);

  // ── NUMBERING ──
  const trkStr = track.track_number
    ? `${track.track_number}${track.total_tracks ? ' of ' + track.total_tracks : ''}`
    : null;
  const discStr = track.disc_number
    ? `${track.disc_number}${track.total_discs ? ' of ' + track.total_discs : ''}`
    : null;
  _show('ti-track', trkStr);
  _show('ti-disc',  discStr);

  // ── DETAILS ──
  // The genres the library lists the track under: genres SoniqBoom derived
  // for a retro track whose file names none (category, platform, game /
  // group names — ``genre_derived``) first, then the file's own, each once.
  const _own = Array.isArray(track.genre) ? track.genre : (track.genre ? [track.genre] : []);
  const _derived = Array.isArray(track.genre_derived) ? track.genre_derived : [];
  const _gSeen = new Set();
  const _gAll = [..._derived, ..._own].filter(g => {
    const k = String(g || '').trim().toLowerCase();
    if (!k || _gSeen.has(k)) return false;
    _gSeen.add(k);
    return true;
  });
  _show('ti-genre', _gAll.length ? _gAll.join(', ') : null);
  const _gEl = document.getElementById('ti-genre');
  if (_gEl) {
    _gEl.title = _derived.length
      ? `${_derived.join(', ')}: derived by SoniqBoom (the file names no genre)`
      : '';
  }
  _show('ti-duration', track.duration, _fmt);
  _loadRating(track);
  // (Retro's VFD strip: the length by the format name — css/trackinfo-styles.css)
  const _vfdLen = document.getElementById('ti-vfd-len');
  if (_vfdLen) _vfdLen.textContent = track.duration > 0 ? _fmt(track.duration) : '';
  _show('ti-bpm',      track.bpm);
  _show('ti-comment',  track.comment);
  // Scene provenance from the Modland MD5 join (admin → Scene metadata) —
  // "Format/Author/…/file", the module's home in the scene archive.
  _show('ti-scene-origin', track.scene_path, v => `Modland: ${v}`);
  _show('ti-isrc',     track.isrc);
  _show('ti-label',    track.label);

  // ── FILE ──
  _show('ti-format',      track.format);
  // Surround pill next to the format name — the compact at-a-glance marker that
  // mirrors the track-list badge (the long-form "5.1 Surround" stays on the
  // Channels line below).  Hidden for mono/stereo and for module formats.
  const _surEl = document.getElementById('ti-surround');
  if (_surEl) {
    const _surLbl = surroundLabel(track);
    _surEl.textContent = _surLbl || '';
    _surEl.title = _surLbl ? `${_surLbl} surround` : '';
    _surEl.hidden = !_surLbl;
  }
  _show('ti-bit-depth',   track.bit_depth,   v => `${v}-bit`);
  _show('ti-sample-rate', track.sample_rate, _fmtRate);
  _show('ti-channels',    track.channels,    v => _fmtChannels(v, track));
  _show('ti-bitrate',     track.bitrate,     _fmtBitrate);
  _show('ti-file-size',   track.file_size,   _fmtSize);
  _syncStatRows(isUnplayable(track));
  // (A catalogue tune listed by the first build carries added_at 1 — it sorts
  // as the oldest — and has no meaningful "added" date: the row is hidden.)
  _show('ti-added',       (track.added_at || 0) > 86400 ? track.added_at : null, _fmtDate);
  _show('ti-path',        track.path);

  // ── Chapters (podcast/audiobook) — appended after the regular tags
  // when the file has them.  Click jumps the player.
  _loadChapters(track);
  // Scene/retro tracks route the artist identity to the SCENE tab (richer:
  // discography, release, links); the INFO pane shows their bio only when it
  // is a Wikipedia article (as for regular audio), never the Demozoo card twice.
  const _scene = sceneOffered(track);
  _loadArtistAbout(track, { wikiOnly: _scene });
  _renderTagEdit(track);
  _loadPatterns(track);

  // Format-aware section order: for module-family tracks the module
  // identity (details, pattern grid, song message) leads, right after the
  // main tag block; PCM audio keeps the classic tag-centric order.  The
  // nodes are MOVED (insertBefore), so listeners and state survive.
  _reorderSections(track);
  _updateSectionVisibility();

  // Tab set (ti_tabs.js, one rule for every format): INFO always; retro music
  // shows SCENE (MIDI files excepted); Lyrics only for regular audio and
  // Standard MIDI files (karaoke) — never for chip tunes, trackers, SID, rips,
  // AdLib or game MIDI.  Lyrics is never dropped for regular tracks even when
  // empty: the empty state is the affordance that lazily fetches lyrics.
  const _lyrics = lyricsOffered(track);
  // Tags: regular audio.  A local file that turns out to have none drops the
  // tab again (_peekTags); a network-share file is never looked at before the
  // tab is opened — no share traffic for opening Track Info.
  const _tags = tagsOffered(track);
  if (tabScene)  tabScene.hidden  = !_scene;
  if (tabLyrics) tabLyrics.hidden = !_lyrics;
  if (tabTags)   tabTags.hidden   = !_tags;
  // Navigating prev/next across a retro↔regular boundary can leave the active
  // tab hidden — fall back to Info so no invisible pane is "current".
  if ((_activeTab === 'lyrics' && !_lyrics) || (_activeTab === 'scene' && !_scene)
      || (_activeTab === 'tags' && !_tags)) {
    _switchTab('info');
  } else if (_activeTab === 'tags') {
    _loadTags(track);
  }
  if (_tags && !_onShare(track)) _peekTags(track);

  // Resolve the SCENE data for EVERY retro track (not just when the SCENE tab
  // is active) so the Year overwrite reaches the default INFO view and the pane
  // is pre-populated for an instant tab-open.  _loadScene is cached + idempotent
  // per track.  Non-retro: clear the pane.
  if (_scene) {
    _loadScene(track);
  } else if (sceneBody) {
    sceneBody.innerHTML = '';
  }

  // Reset lyrics pane if navigating away from current lyrics
  if (_activeTab === 'lyrics') {
    _loadLyrics(track);
  } else {
    // Reset to "not loaded" state so it fetches fresh on tab switch
    lyricsPane.innerHTML = '<div id="ti-lyrics-state" class="ti-lyrics-state"></div>';
  }

  // Load extended module/SID/MIDI info
  _loadExtendedInfo(track);

  // Signal-path viz (#4): per-format decode pipeline.  Mounted lazily and
  // gated on the now-playing viz group.  ``getState`` reads the DISPLAYED
  // track's format (illustrative of how that format decodes) and the global
  // play state (the signal flows while audio plays, freezes when paused).
  _mountSignalChainFor(track);

  // Notify app.js which track this modal is currently DISPLAYING
  // (which may not be the track currently PLAYING — the user can
  // browse with the ◀ ▶ navigation buttons).  app.js uses this to
  // decide whether to park the VU/FFT overlay on the modal's cover
  // art: only when displayed == playing, otherwise the overlay
  // shows the wrong track's analysis (e.g. a SID's FFT spectrum
  // sitting on an XM's info card, which the user pointed out as a
  // visual lie).
  try {
    overlay.dispatchEvent(new CustomEvent('trackinfo:render', {
      detail: { trackId: track?.id || null, track: track || null }
    }));
  } catch (_) {}
}

// ── Module / SID / MIDI extended info ─────────────────────────────────────────
// MODULE_FORMAT_NAMES + isModuleFamily moved to utils.js so the track-list
// surround badge shares ONE definition of "what is a module" with this panel.
// Local aliases keep every existing reference in this file working unchanged.
const _MODULE_FORMATS = MODULE_FORMAT_NAMES;
const _isModuleFamily = isModuleFamily;

// (Which tabs a track gets — Lyrics, Scene, Voices, Piano: ti_tabs.js.)

// Sections that participate in the format-aware reorder, in DOM units.
const _SECTION_ORDER_AUDIO = [
  'ti-section-main', 'ti-section-numbering', 'ti-section-details',
  'ti-section-module', 'ti-section-subsongs', 'ti-section-stil', 'ti-section-patterns',
  'ti-section-message', 'ti-section-file',
];
const _SECTION_ORDER_MODULE = [
  'ti-section-main', 'ti-section-module', 'ti-section-subsongs', 'ti-section-stil',
  'ti-section-patterns', 'ti-section-message', 'ti-section-details', 'ti-section-numbering',
  'ti-section-file',
];

function _reorderSections(track) {
  const anchor = document.getElementById('ti-chapters');
  if (!metaPane || !anchor) return;
  const order = _isModuleFamily(track) ? _SECTION_ORDER_MODULE : _SECTION_ORDER_AUDIO;
  for (const id of order) {
    const el = document.getElementById(id);
    if (el) metaPane.insertBefore(el, anchor);
  }
}

// ── Subsong picker ────────────────────────────────────────────────────────────
// Multi-tune files (SID/SNDH/AHX/SC68/UADE/GME/tracker) expose N subsongs; the
// backend renders any one via ?subsong=<wire>.  A "virtual track" is the base
// track object plus the wire index in ``subsong``, ``subsongTotal`` and the
// file's start song in ``subsongStart`` — the player forwards ``subsong`` to the
// stream URL (see player.js _streamUrlFor) and shows "Tune N / total".  DISPLAY
// is the tune's number ("Tune 1".."Tune N", in that order); the wire index is
// NOT always the number minus one — for a SID / SNDH wire 0 is the file's
// start song.  utils.js subsongWireToTune / subsongTuneToWire hold the one
// mapping; never persist/forward a tune number as a wire.  The row marked
// "default" is the tune a plain play of the file plays (/extended
// ``default_tune``: the start song, or for an Amiga module / console rip its
// first tune that isn't empty).
const _subSection = document.getElementById('ti-section-subsongs');
const _subListEl  = document.getElementById('ti-sub-list');
const SUB_CAP     = 60;                 // rows rendered up-front; "jump to #" reaches the tail
let   _subState   = null;               // { track, count, start, def, lengths, stilTitles }
let   _extendedFor = null;              // the track id whose /extended reply may still render

function _subFmtLen(sec) {
  if (!(sec > 0)) return '';
  const m = Math.floor(sec / 60), s = Math.round(sec % 60);
  return `${m}:${String(s).padStart(2, '0')}`;
}

const _subWire = (tune) => subsongTuneToWire(tune, _subState ? _subState.start : 1, _subState ? _subState.count : 0);
const _subTune = (wire) => subsongWireToTune(wire, _subState ? _subState.start : 1, _subState ? _subState.count : 0);

function _subVirtual(base, wire) {
  // Carry only what playback needs; ``subsong`` is the wire index (utils.js).
  const st = _subState;
  return subsongVirtualTrack(base, wire, st ? { count: st.count, start: st.start,
                                                lengths: st.lengths, def: st.def }
                                            : {});
}

// Per-tune lengths from /extended, in tune order: HVSC's (SID), else the
// file's own (``tune_lengths``: SNDH, NSFe, AY); null when neither.
function _mergedLengths(data) {
  const a = Array.isArray(data && data.hvsc_lengths) ? data.hvsc_lengths : null;
  const b = Array.isArray(data && data.tune_lengths) ? data.tune_lengths : null;
  if (!a || !b) return a || b;
  return Array.from({ length: Math.max(a.length, b.length) },
    (_, i) => (Number(a[i]) > 0 ? a[i] : (Number(b[i]) || 0)));
}

// HVSC STIL: parse the raw blob's ``(#N)`` subtune markers into a
// { N-1 → title } map, keyed by tune (``(#N)`` is tune N, as displayed).  We
// take the FIRST ``TITLE:`` inside each block; ARTIST/COMMENT are left for the
// raw commentary panel.  Files without ``(#N)`` markers (a single file-level
// TITLE) yield null — the picker then shows bare tune numbers, which is the
// correct graceful degrade.
function _parseStilTitles(blob) {
  if (!blob || typeof blob !== 'string') return null;
  const titles = {};
  let idx = -1;
  for (const raw of blob.split('\n')) {
    const mk = raw.match(/^\s*\(#(\d+)\)/);
    if (mk) { idx = parseInt(mk[1], 10) - 1; continue; }
    if (idx < 0) continue;
    const tm = raw.match(/^\s*TITLE:\s?(.+?)\s*$/);
    if (tm && titles[idx] === undefined) titles[idx] = tm[1].trim();
  }
  return Object.keys(titles).length ? titles : null;
}

// Settings → "Skip short tunes" (Player.skipShortSecs): is tune ``tune``
// (1-based) known to be shorter?  Its own length must be known (HVSC).
function _subShortSecs() { return Number(Player.skipShortSecs) || 0; }
// (The player's own judgement of the tune entry — the same rule it skips by.)
function _subLen(tune) {
  const st = _subState; if (!st) return 0;
  try { return Number(Player.tuneLength?.(_subVirtual(st.track, _subWire(tune)))) || 0; } catch (_) { return 0; }
}
function _subIsShort(tune) {
  const secs = _subShortSecs();
  if (!_subState || !secs) return false;
  const n = _subLen(tune);
  return n > 0 && n < secs;
}
function _subShortCount() {
  const st = _subState; if (!st) return 0;
  let n = 0;
  for (let t = 1; t <= st.count; t++) if (_subIsShort(t)) n++;
  return n;
}

function _subRowHtml(tune) {
  const st = _subState;
  const wire = _subWire(tune);
  const isDef = st && tune === st.def;
  const short = _subIsShort(tune);
  const len = (st && Array.isArray(st.lengths)) ? _subFmtLen(st.lengths[tune - 1]) : '';
  const title = (st && st.stilTitles) ? st.stilTitles[tune - 1] : '';
  const titleHtml = title
    ? ` <span class="ti-sub-title" title="${_escHtml(title)}"><span class="ti-sub-dot">· </span>${_escHtml(title)}</span>`
    : '';
  const shortSr = short ? `, ${len}, skipped when playing through (under ${_subShortSecs()} s)` : '';
  return `<div class="ti-sub-row${short ? ' ti-sub-row--short' : ''}" role="listitem" data-wire="${wire}" tabindex="0" aria-label="Tune ${tune}${isDef ? ' (default)' : ''}${title ? ': ' + _escHtml(title) : ''}${shortSr}">`
    + `<span class="ti-sub-eq" aria-hidden="true"><i></i><i></i><i></i></span>`
    // (The word and the number are their own spans: Retro shows the number
    // alone on a lamp key, the rest on the line under it.)
    + `<span class="ti-sub-name"><span class="ti-sub-word">Tune </span><span class="ti-sub-n">${tune}</span><span class="ti-sub-info">${isDef ? ' <span class="ti-sub-def">default</span>' : ''}${short ? ` <span class="ti-sub-short" title="Under ${_subShortSecs()} s — skipped when playing through; click to play it">short</span>` : ''}${titleHtml}</span></span>`
    + `<span class="ti-sub-len">${len}</span>`
    + `<span class="ti-sub-rowacts">`
    +   `<button type="button" class="ti-sub-rbtn" data-act="play" tabindex="-1" aria-label="Play tune ${tune}" title="Play">&#9654;</button>`
    +   `<button type="button" class="ti-sub-rbtn" data-act="queue" tabindex="-1" aria-label="Add tune ${tune} to queue" title="Add to queue">&#65291;</button>`
    +   `<button type="button" class="ti-sub-rbtn" data-act="playlist" tabindex="-1" aria-label="Add tune ${tune} to a playlist" title="Add to playlist">&#9776;</button>`
    + `</span></div>`;
}

function _renderSubsongPicker(track, count, defaultTrack1, lengths, stilTitles, defaultTune1) {
  if (!_subSection || !_subListEl) return;
  if (_extendedFor !== track.id) return;             // a reply for an earlier track
  if (!(count > 1)) { _subSection.hidden = true; _subState = null; return; }
  const start = subsongStart(defaultTrack1, count);
  _subState = {
    track,
    count,
    // default_track is the 1-based start song (PSID/SNDH header); the first
    // tune when the file doesn't record one (or records one out of range).
    start,
    // The tune a plain play of the file plays (marked "default").
    def: subsongStart(defaultTune1 ?? start, count),
    // Per-tune lengths / HVSC STIL titles, both in tune order (index = tune-1),
    // or null — the rows then show bare "Tune N".
    lengths: Array.isArray(lengths) ? lengths : null,
    stilTitles: (stilTitles && typeof stilTitles === 'object') ? stilTitles : null,
  };
  _paintSubCounts();
  const shown = Math.min(count, SUB_CAP);
  const rows = [];
  for (let t = 1; t <= shown; t++) rows.push(_subRowHtml(t));
  _subListEl.innerHTML = rows.join('');
  const moreEl = document.getElementById('ti-sub-more');
  if (moreEl) moreEl.textContent = count > SUB_CAP ? `+ ${count - SUB_CAP} more — use “jump to #”` : '';
  _subSection.hidden = false;
  _highlightPlayingSubsong();
  // (A re-render of the same file's list — new marks, a default tune found
  // — leaves the list where the user scrolled it.)
  if (_subRevealFor !== track.id) { _subRevealFor = track.id; _subRevealPending = true; }
  if (_subRevealPending) _revealPlayingSub();
}

// Scroll the tune list (only the list, never the pane) to the loaded tune's
// row / key: once when the file's list first shows (or, if the Info pane was
// hidden then, when it shows), when the player moves to another of its tunes,
// and when the look changes (rows ↔ a grid of keys put it somewhere else).
let _subRevealFor = null;               // the track whose list was revealed
let _subRevealPending = false;          // …still to do (the list wasn't laid out)
function _revealPlayingSub() {
  if (!_subListEl || _subSection.hidden || !_subListEl.clientHeight) return;
  _subRevealPending = false;
  const row = _subListEl.querySelector('.ti-sub-row.playing');
  if (!row) return;
  const top = row.offsetTop - _subListEl.offsetTop;
  const h = _subListEl.clientHeight;
  if (top < _subListEl.scrollTop || top + row.offsetHeight > _subListEl.scrollTop + h) {
    _subListEl.scrollTop = Math.max(0, top - Math.round((h - row.offsetHeight) / 2));
  }
}
onUiStyleChange(() => { if (isOpen()) _revealPlayingSub(); });

// The header's tune count, the "Add all" label and the note under the header,
// with "Skip short tunes" on: how many tunes are passed by, or — when this
// file's tune lengths are unknown — that none is.
function _paintSubCounts() {
  const st = _subState; if (!st) return;
  const secs = _subShortSecs();
  const short = _subShortCount();
  const cntEl = document.getElementById('ti-sub-count');
  if (cntEl) cntEl.textContent = `· ${st.count} tunes` + (short ? ` · ${short} under ${secs} s skipped` : '');
  const addLbl = document.getElementById('ti-sub-addall-lbl');
  if (addLbl) addLbl.textContent = short ? `Add ${st.count - short} · ${short} short left out` : `Add all · ${st.count}`;
  const note = document.getElementById('ti-sub-note');
  if (note) {
    let known = false;
    for (let t = 1; t <= st.count && !known; t++) known = _subLen(t) > 0;
    note.textContent = secs && !known
      ? 'Tune lengths unknown — no tunes are skipped here.'
      : (short === st.count ? `All ${st.count} tunes are under ${secs} s — nothing to play through. Click a tune to play it.` : '');
    note.hidden = !note.textContent;
  }
}

// Every tune of the file, in tune order (1..N), as wire indexes.
function _subAllWires() {
  const st = _subState; if (!st) return [];
  const out = [];
  for (let t = 1; t <= st.count; t++) out.push(_subWire(t));
  return out;
}
// …without the tunes "Skip short tunes" passes by (bulk adds count as playing
// through: the queue / a playlist would only skip them again).
function _subPlayableWires() {
  const st = _subState; if (!st) return [];
  const out = [];
  for (let t = 1; t <= st.count; t++) if (!_subIsShort(t)) out.push(_subWire(t));
  return out;
}
function _subAllVirtual() {
  const st = _subState; if (!st) return [];
  return _subAllWires().map(w => _subVirtual(st.track, w));
}

// The wire of this file's tune now loaded in the player, else null.
function _currentSubWire() {
  const st = _subState, cur = Player.currentTrack;
  if (!st || !cur || cur.id !== st.track.id) return null;
  // A plain play of the file (no ``subsong``) plays its default tune.
  return Number.isInteger(cur.subsong) ? cur.subsong
    : subsongTuneToWire(st.def, st.start, st.count);
}

function _subAction(act, wire, anchor) {
  const st = _subState; if (!st || !(wire >= 0)) return;
  // The loaded tune: pause / resume — unless it failed (then ▶ tries it again).
  if (act === 'play' && wire === _currentSubWire() && !Player.audio?.error) {
    Player.playPause();
    return;
  }
  if (act === 'queue') {
    Player.addToQueue(_subVirtual(st.track, wire));
    window.Toast?.ok?.(`Added tune ${_subTune(wire)} to the queue`);
  } else if (act === 'playlist') {
    _subToPlaylist([{ id: st.track.id, subsong: wire }], anchor);
  } else {
    Player.setQueue([_subVirtual(st.track, wire)], 0, { oneOff: true });   // 'play' (default; on its own: no autoplay after it)
  }
}

async function _subToPlaylist(entries, anchor) {
  try {
    const mod = await import('./playlist.js');
    mod.Playlist.showAddDropdownForEntries(anchor || _subListEl, entries);
  } catch (_) { window.Toast?.error?.('Could not open playlists.'); }
}

// The loaded tune's row is highlighted and its ▶ is a pause / resume button.
function _highlightPlayingSubsong() {
  if (!_subListEl) return;
  _subListEl.querySelectorAll('.ti-sub-row.playing').forEach(r => {
    r.classList.remove('playing');
    _paintSubPlayBtn(r, false);
  });
  const wire = _currentSubWire();
  if (wire === null) return;
  const row = _subListEl.querySelector(`.ti-sub-row[data-wire="${wire}"]`);
  if (row) { row.classList.add('playing'); _paintSubPlayBtn(row, Player.playing); }
}

function _paintSubPlayBtn(row, playing) {
  const b = row.querySelector('.ti-sub-rbtn[data-act="play"]'); if (!b) return;
  const tune = b.getAttribute('aria-label').replace(/^(Play|Pause) /, '');
  b.innerHTML = playing ? '&#9646;&#9646;' : '&#9654;';
  b.title = playing ? 'Pause' : 'Play';
  b.setAttribute('aria-label', `${playing ? 'Pause' : 'Play'} ${tune}`);
}

// One delegated handler covers any tune count (even 256) — no per-row listeners.
if (_subListEl) {
  _subListEl.addEventListener('click', (e) => {
    const row = e.target.closest('.ti-sub-row'); if (!row) return;
    const btn = e.target.closest('.ti-sub-rbtn');
    _subAction(btn ? btn.dataset.act : 'play', parseInt(row.dataset.wire, 10), btn || row);
  });
  _subListEl.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    const row = e.target.closest('.ti-sub-row'); if (!row) return;
    e.preventDefault();
    e.stopPropagation();                  // not the page's Space play/pause as well
    _subAction('play', parseInt(row.dataset.wire, 10));
  });
}
function _subNothingToPlay() {
  const st = _subState;
  window.Toast?.info?.(`All ${st.count} tunes are under ${_subShortSecs()} s — nothing to play through. Click a tune to play it.`);
}
document.getElementById('ti-sub-playall')?.addEventListener('click', () => {
  if (_subState && _subShortCount() === _subState.count) { _subNothingToPlay(); return; }
  const list = _subAllVirtual(); if (list.length) Player.setQueue(list, 0, { explicit: false });   // "Play all": a dead first tune is skipped, like the library's; short tunes too
});
document.getElementById('ti-sub-shuffle')?.addEventListener('click', () => {
  // The player owns shuffling: it starts on a random tune, deals the rest, and
  // lights the shuffle button (a local shuffle here played a shuffled order
  // while the button stayed dark).
  if (_subState && _subShortCount() === _subState.count) { _subNothingToPlay(); return; }
  const list = _subAllVirtual();
  if (list.length) Player.setQueue(list, 0, { shuffle: true });
});
document.getElementById('ti-sub-addall')?.addEventListener('click', () => {
  const st = _subState; if (!st) return;
  const wires = _subPlayableWires();
  if (!wires.length) { _subNothingToPlay(); return; }
  Player.addAllToQueue(wires.map(w => _subVirtual(st.track, w)));
  const left = st.count - wires.length;
  window.Toast?.ok?.(left ? `Added ${wires.length} tunes to the queue — ${left} short left out`
                          : `Added all ${wires.length} tunes to the queue`);
});
document.getElementById('ti-sub-addall-pl')?.addEventListener('click', (e) => {
  const st = _subState; if (!st) return;
  const wires = _subPlayableWires();
  if (!wires.length) { _subNothingToPlay(); return; }
  _subToPlaylist(wires.map(w => ({ id: st.track.id, subsong: w })), e.currentTarget);
});
document.getElementById('ti-sub-jump-in')?.addEventListener('keydown', (e) => {
  if (e.key !== 'Enter') return;
  const n = parseInt(e.target.value, 10);           // the TUNE number, as displayed
  if (_subState && n >= 1 && n <= _subState.count) { _subAction('start', _subWire(n)); e.target.value = ''; }
});
// "Skip short tunes" changed (offline.js has passed it to the player, then
// fires this): the open picker re-marks its short tunes and counts.
document.addEventListener('soniqboom:availability-changed', () => {
  const st = _subState;
  if (st && isOpen()) _renderSubsongPicker(st.track, st.count, st.start, st.lengths, st.stilTitles, st.def);
});
Player.on?.('trackchange', () => { _highlightPlayingSubsong(); if (isOpen()) _revealPlayingSub(); });
Player.on?.('statechange', () => _highlightPlayingSubsong());

// ── HVSC STIL commentary + SID chip badge ─────────────────────────────────────
// STIL is the SID Tune Information List — per-file (and per-subtune) trivia.
// We render the raw blob (human-authored; reads well as-is, and mirrors how
// SID players surface STIL); the per-tune titles are separately parsed into the
// picker rows via _parseStilTitles.
const _stilSection = document.getElementById('ti-section-stil');
const _stilBody    = document.getElementById('ti-stil-body');
// STIL lines its fields up in a fixed-width column ("  TITLE:", " ARTIST:")
// and indents a field's wrapped lines under it: shown flush left, each line
// where the source breaks it.
function _stilText(blob) {
  return String(blob).replace(/\r\n?/g, '\n').replace(/^[ \t]+/gm, '').trim();
}
function _renderStil(blob) {
  if (!_stilSection || !_stilBody) return;
  const text = (typeof blob === 'string') ? _stilText(blob) : '';
  if (!text) { _stilSection.hidden = true; _stilBody.textContent = ''; return; }
  _stilBody.textContent = text;
  _stilSection.hidden = false;
}

// SID chip model (6581 / 8580 / 6581/8580) from the PSID header — a field in the
// module-details section, styled as a chip badge.  Hidden when unknown.
const _sidChipField = document.getElementById('ti-field-sidchip');
const _sidChipEl    = document.getElementById('ti-sidchip');
function _renderSidChip(model) {
  if (!_sidChipField || !_sidChipEl) return;
  const m = (typeof model === 'string') ? model.trim() : '';
  _vfdSpec('chip', m);
  if (!m) { _sidChipField.style.display = 'none'; _sidChipEl.textContent = ''; return; }
  _sidChipEl.textContent = m;
  _sidChipField.style.display = '';
}

// Retro's VFD strip under the art: the chip (above) and the renderer that
// plays the file (/extended ``renderer``) on one line, hidden while neither
// is known.  (The chip there is aria-hidden — the SID chip row says it.)
function _vfdSpec(which, value) {
  const item = document.getElementById(`ti-vfd-${which}-item`);
  const el = document.getElementById(`ti-vfd-${which}`);
  const row = document.getElementById('ti-vfd-specs');
  if (!item || !el || !row) return;
  const v = (typeof value === 'string') ? value.trim() : '';
  el.textContent = v;
  item.hidden = !v;
  row.hidden = [...row.querySelectorAll('.ti-vfd-spec')].every((i) => i.hidden);
}

// Playback problems (health.js) — a "Status" row at the top of Track Info with
// the row's badge and who / when / which renderer (a reported problem) or the
// detail (one found at scan); hidden for a healthy track.  Below it, for users
// with edit rights, "Playback": No problem · Glitched · Broken and a note.
const _defectField  = document.getElementById('ti-field-defect');
const _defectBadge  = document.getElementById('ti-defect-badge');
const _defectDetail = document.getElementById('ti-defect-detail');
const _reportField  = document.getElementById('ti-field-report');
const _reportGroup  = document.getElementById('ti-report');
const _reportNote   = document.getElementById('ti-report-note');
const _reportHelp   = document.getElementById('ti-report-help');
const _REPORT_HELP  = _reportHelp ? _reportHelp.textContent : '';
let   _healthTrack  = null;             // the track the Status / Playback rows show
function _renderHealth(track) {
  _healthTrack = track || null;
  _renderPlayability(track);
  if (_defectField && _defectBadge) {
    const h = healthOf(track);
    _defectBadge.textContent = '';
    if (!h) {
      _defectField.style.display = 'none';
      if (_defectDetail) _defectDetail.textContent = '';
    } else {
      const b = healthBadge(track);
      if (b) { b.style.marginLeft = '0'; _defectBadge.appendChild(b); }
      if (_defectDetail) {
        const reported = h.key === 'broken' || h.key === 'glitched';
        _defectDetail.textContent = reported
          ? [reportedLine(track), track.health_note ? `“${track.health_note}”` : ''].filter(Boolean).join(' · ')
          : h.key === 'unplayable'
            ? [track.defect_detail ? `${String(track.defect_detail).replace(/[.\s]+$/, '')}.` : '', foundLine(track)]
                .filter(Boolean).join(' ')
            : (track.defect_detail || '');
      }
      _defectField.style.display = '';
    }
  }
  if (!_reportField || !_reportGroup) return;
  // "Playback: No problem · Glitched · Broken" reports how a track plays — not
  // for one that doesn't play at all (health.js isUnplayable), unless a report
  // is on it to clear.
  const can = !!track && canReport() && !track.isStation && (!isUnplayable(track) || !!track.health);
  _reportField.hidden = !can;
  if (!can) return;
  const cur = track.health === 'broken' || track.health === 'glitched' ? track.health : '';
  _reportGroup.querySelectorAll('button[data-state]').forEach((b) => {
    b.setAttribute('aria-pressed', (b.dataset.state || '') === cur ? 'true' : 'false');
  });
  if (_reportNote) {
    _reportNote.hidden = !cur;
    if (document.activeElement !== _reportNote) _reportNote.value = track.health_note || '';
  }
  if (_reportHelp) {
    const n = Number(track.subsongs) || 0;
    _reportHelp.textContent = _REPORT_HELP + (n > 1 ? ` Applies to the whole file (all ${n} tunes).` : '');
  }
}
// The audio facts under the cover show only what is known: a part with no
// value is left out with its separator ("16 channels", not "16 channels · —"),
// a row with nothing known is hidden — as are the audio facts of a track
// that doesn't play (the note says why instead; its size stays).
const _STAT_ROWS = [['ti-bit-depth', 'ti-sample-rate'], ['ti-channels', 'ti-bitrate'], ['ti-file-size']];
function _syncStatRows(bad) {
  for (const ids of _STAT_ROWS) {
    const audio = ids[0] !== 'ti-file-size';
    const parts = ids.map((id) => document.getElementById(id)).filter(Boolean);
    const row = parts[0]?.closest('.ti-stat-row');
    if (!row) continue;
    const known = parts.map((el) => !el.classList.contains('ti-empty') && el.textContent.trim() !== '—');
    parts.forEach((el, i) => { el.hidden = !known[i]; });
    const sep = row.querySelector('.ti-stat-sep');
    if (sep) sep.hidden = !known.every(Boolean);
    row.hidden = (bad && audio) || !known.some(Boolean);
  }
}
// A track that doesn't play (health.js isUnplayable: no engine decodes it,
// an archive that can't be opened, one its renderer refused twice, a
// package with no tune in it): the box
// under the art says so in place of the audio facts, and
// no decode path is drawn.
function _unplayableWord(t) {
  if (t.defect === 'empty') return 'No playable tunes';
  if (t.defect === 'unplayable') return 'Can’t be played here';
  return /^The archive is damaged/.test(String(t.defect_detail || '')) ? 'Can’t be opened' : 'Can’t be decoded';
}
// "Track 5 of 19 · title" — just the title for a track that left the library
// (a package with no tune in it: it is no longer one of the list's tracks).
function _navText(track) {
  const title = (track && (track.title || track.path?.split('/').pop())) || '—';
  return track && track.defect === 'empty' ? title : `Track ${_idx + 1} of ${_queue.length}  ·  ${title}`;
}
function _renderPlayability(track) {
  const bad = isUnplayable(track);
  if (track && track.defect === 'empty') {
    // Gone from the library while the panel shows it: no list position, no editor.
    if (_queue[_idx] && _queue[_idx].id === track.id) navLabel.textContent = _navText(track);
    const wrap = document.getElementById('ti-tagedit-wrap');
    if (wrap) wrap.innerHTML = '';
  }
  const fmtRow = document.getElementById('ti-format')?.closest('.ti-stat-row');
  const box = fmtRow ? fmtRow.parentElement : null;
  const rows = ['ti-bit-depth', 'ti-channels']
    .map((id) => document.getElementById(id)?.closest('.ti-stat-row')).filter(Boolean);
  _syncStatRows(bad);
  let note = document.getElementById('ti-unplayable');
  if (bad && !note && box && rows[0]) {
    note = document.createElement('div');
    note.id = 'ti-unplayable';
    note.className = 'ti-stat-row ti-unplayable';
    box.insertBefore(note, rows[0]);
  }
  if (note) {
    note.hidden = !bad;
    note.textContent = bad ? _unplayableWord(track) : '';
  }
  if (box) box.classList.toggle('ti-stats-unplayable', bad);
  if (bad && _sigTrack && track && _sigTrack.id === track.id) _mountSignalChainFor(track);
}
async function _report(state) {
  const t = _healthTrack;
  if (!t) return;
  const note = state && _reportNote ? _reportNote.value.trim() : null;
  const fields = await healthMark(t, state || null, note);
  if (fields && _healthTrack && _healthTrack.id === t.id) {
    Object.assign(_healthTrack, fields);
    _renderHealth(_healthTrack);
  }
}
if (_reportGroup) {
  // (Toggle buttons — a choice is made by a click / Enter / Space, never by
  // moving through them: each choice is saved and shared.)
  _reportGroup.addEventListener('click', (e) => {
    const b = e.target.closest('button[data-state]');
    if (!b || b.getAttribute('aria-pressed') === 'true') return;
    _report(b.dataset.state || '');
  });
}
if (_reportNote) {
  // The track the note is typed for (not whatever the panel shows by the
  // time it is saved).
  let _noteFor = null;
  _reportNote.addEventListener('focus', () => { _noteFor = _healthTrack; });
  const saveNote = async () => {
    const t = _noteFor || _healthTrack;
    if (!t || !t.health || (_reportNote.value.trim() === (t.health_note || ''))) return;
    const fields = await healthMark(t, t.health, _reportNote.value.trim(), { quiet: true });
    if (fields) {
      Object.assign(t, fields);
      _renderHealth(t);
      window.Toast?.ok?.('Note saved.');
    }
  };
  _reportNote.addEventListener('change', saveNote);
  _reportNote.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); _reportNote.blur(); } });
}
// A report made elsewhere (the row menu, the queue, another tab's sync): follow it.
document.addEventListener('soniqboom:health-changed', (e) => {
  const d = (e && e.detail) || {};
  if (_healthTrack && Array.isArray(d.ids) && d.ids.includes(_healthTrack.id)) {
    Object.assign(_healthTrack, d.fields || {});
    _renderHealth(_healthTrack);
  }
});

// /extended answers before a slow default-tune probe has finished
// (``default_tune_pending``): ask again a few times while this track's panel
// is open, and re-mark the picker's default tune once it is known.
const _DEFAULT_TUNE_RETRY_MS = [1500, 3000, 6000];
function _followPendingDefault(track, picker, attempt = 0) {
  if (attempt >= _DEFAULT_TUNE_RETRY_MS.length) return;
  setTimeout(async () => {
    if (_extendedFor !== track.id) return;
    let data = null;
    try {
      const res = await fetch(`/api/tracks/${encodeURIComponent(track.id)}/extended`);
      if (res.ok) data = await res.json();
    } catch (_) { /* offline for a moment: ask again */ }
    if (_extendedFor !== track.id) return;
    if (data && data.default_tune != null) {
      // A pick that is still provisional is shown, and followed further.
      _renderSubsongPicker(track, picker.count, picker.defaultTrack, picker.lengths,
                           picker.stilTitles, data.default_tune);
    }
    if (!data || data.default_tune_pending) _followPendingDefault(track, picker, attempt + 1);
  }, _DEFAULT_TUNE_RETRY_MS[attempt]);
}

async function _loadExtendedInfo(track) {
    const section = document.getElementById('ti-section-module');
    if (!section) return;
    // A reply still on its way for the previous track must not render into
    // this one (aborted here; checked again before the picker renders).
    if (_extendedAbort) { try { _extendedAbort.abort(); } catch (_) {} _extendedAbort = null; }
    _extendedFor = track.id;
    // Reset the subsong picker for the new track — re-shown below only when the
    // file has >1 tune, so an early-return (non-module track) leaves it hidden
    // instead of showing the previous track's tunes.
    if (_subSection) { _subSection.hidden = true; }
    _subState = null;
    _subRevealFor = null;                 // (its list shows the loaded tune again)
    // STIL panel + chip badge are SID-only extras — clear them up-front so a
    // non-SID track (or the early-return below) never shows the prior track's.
    _renderStil(null);
    _renderSidChip(null);
    _vfdSpec('renderer', null);

    // Beyond the static tracker/SID/MIDI names: exotic-Amiga uade formats
    // (dynamic names, genre-keyed), Atari ST, and PSF console rips all
    // carry module-style extras (subsongs especially).
    const _isScene = isUadeAmigaTrack(track)
        || ATARI_FORMAT_NAMES.has(track.format)
        || PSF_FORMAT_NAMES.has(track.format);
    if (!_MODULE_FORMATS.has(track.format) && !_isScene) {
        section.style.display = 'none';
        // An online collection's tune (HVSC, Aminet, scene.org — over
        // http(s)) not read yet: opening its Track Info reads it — an unopened
        // package is opened, a file fetched (a big one: its tags only, by
        // ranges) — and the page takes the result when it lands
        // (track_updated).  The server does nothing for any other track.
        if (track.id && (/ package$/.test(track.format || '')
                         || /^https?:\/\//i.test(track.path || ''))) {
          fetch(`/api/tracks/${encodeURIComponent(track.id)}/extended`,
                { credentials: 'same-origin' }).catch(() => {});
        }
        // Multi-tune console rips (NSF, GBS, …) have no module details, but
        // their tunes are listed (count + default tune from /extended).
        if (TUNE_CHIP_FORMAT_NAMES.has(track.format)) _loadChipTunes(track);
        return;
    }

    section.style.display = '';
    // Set section header based on format type
    const hdr = section.querySelector('.ti-section-hdr');
    if (track.format === 'SID') hdr.textContent = 'SID Details';
    else if (track.format === 'MIDI') hdr.textContent = 'MIDI Details';
    else hdr.textContent = 'Module Details';

    if (_extendedAbort) { try { _extendedAbort.abort(); } catch (_) {} }
    const _c = (typeof AbortController === 'function') ? new AbortController() : null;
    _extendedAbort = _c;
    try {
        const res = await fetch(`/api/tracks/${encodeURIComponent(track.id)}/extended`,
                                _c ? { signal: _c.signal } : undefined);
        const data = await res.json();
        if (_extendedFor !== track.id) return;          // a reply for an earlier track

        // Channels
        const chField = document.getElementById('ti-field-channels-ext');
        const chEl = document.getElementById('ti-channels-ext');
        const chLabel = chField.querySelector('.ti-label');
        const isSid = track.format === 'SID';
        if (chLabel) chLabel.textContent = isSid ? 'Voices' : 'Channels';
        if (data.channels) {
            chEl.textContent = isSid ? _sidVoices(data.channels) : data.channels;
            chField.style.display = '';
        } else {
            chField.style.display = 'none';
        }

        // Patterns
        const patField = document.getElementById('ti-field-patterns');
        const patEl = document.getElementById('ti-patterns');
        if (data.patterns) {
            patEl.textContent = data.patterns;
            patField.style.display = '';
        } else {
            patField.style.display = 'none';
        }

        // Subsongs — the extended endpoint knows tracker/SID counts; the
        // new scene formats (uade/SNDH/SC68) carry theirs on the track
        // metadata itself, so fall back to it.
        const subField = document.getElementById('ti-field-subsongs');
        const subEl = document.getElementById('ti-subsongs');
        const subCount = (data.subsongs && data.subsongs > 1)
            ? data.subsongs
            : (track.subsongs && track.subsongs > 1 ? track.subsongs : null);
        if (subCount) {
            subEl.textContent = subCount;
            subField.style.display = '';
        } else {
            subField.style.display = 'none';
        }
        // Interactive tune list (SID/SNDH/AHX/… with >1 subsong).  default_track
        // + hvsc_lengths + stil come from /extended when the server has them
        // (older servers omit them → picker falls back to first-tune-default, no
        // times, bare tune numbers).
        const stilTitles = _parseStilTitles(data.stil);
        const defaultTrack = data.default_track ?? subsongStartOf(track);
        _renderSubsongPicker(track, subCount, defaultTrack, _mergedLengths(data), stilTitles,
                             data.default_tune);
        if (data.default_tune_pending && subCount > 1) {
            _followPendingDefault(track, { count: subCount, defaultTrack,
                                           lengths: _mergedLengths(data), stilTitles });
        }
        _renderStil(data.stil);
        _renderSidChip(data.sid_model);
        _vfdSpec('renderer', data.renderer);
        _setSigRenderer(track.id, data.renderer);

        // Instruments
        const instField = document.getElementById('ti-field-instruments');
        const instList = document.getElementById('ti-instrument-list');
        if (data.instruments && data.instruments.length) {
            instList.innerHTML = data.instruments
                .map((name, i) => `<div class="ti-instrument">${i + 1}. ${_escHtml(name)}</div>`)
                .join('');
            instField.style.display = '';
        } else {
            instField.style.display = 'none';
        }
        // No detail known (an Amiga module whose player reports none, a
        // catalogue tune not read yet): no empty "Module Details" heading.
        section.style.display = [...section.querySelectorAll('.ti-field')]
            .some((f) => f.style.display !== 'none') ? '' : 'none';
    } catch (e) {
        if (e && e.name === 'AbortError') return;   // track switched; new load owns the UI
        section.style.display = 'none';
    } finally {
        if (_extendedAbort === _c) _extendedAbort = null;
    }
}

// The tune picker alone, for a console rip (no Module Details section).
async function _loadChipTunes(track) {
    if (_extendedAbort) { try { _extendedAbort.abort(); } catch (_) {} }
    const _c = (typeof AbortController === 'function') ? new AbortController() : null;
    _extendedAbort = _c;
    try {
        const res = await fetch(`/api/tracks/${encodeURIComponent(track.id)}/extended`,
                                _c ? { signal: _c.signal } : undefined);
        if (!res.ok) return;
        const data = await res.json();
        if (_extendedFor !== track.id) return;
        _vfdSpec('renderer', data.renderer);
        _setSigRenderer(track.id, data.renderer);
        const count = (data.subsongs > 1) ? data.subsongs
            : (track.subsongs > 1 ? track.subsongs : 0);
        const defaultTrack = data.default_track ?? subsongStartOf(track);
        // (the lengths the file states — NSFe, AY, an XMIDI file's songs — as the module path's)
        const lengths = _mergedLengths(data);
        _renderSubsongPicker(track, count, defaultTrack, lengths, null, data.default_tune);
        if (data.default_tune_pending && count > 1) {
            _followPendingDefault(track, { count, defaultTrack, lengths,
                                           stilTitles: null });
        }
    } catch (e) {
        /* aborted (track switched) or offline: the picker stays hidden */
    } finally {
        if (_extendedAbort === _c) _extendedAbort = null;
    }
}

// ── Pattern grid (tracker modules) ────────────────────────────────────────────
// Fed by GET /api/tracks/{id}/patterns (core/tracker_patterns.py contract):
// order list + per-pattern cell grid + row→time map + song message + tempo.
// AHX/HivelyTracker are absent by design — libopenmpt can't parse them, so
// they'd cost a fetch that always answers ``available: false``.
const _PATTERN_FORMATS = new Set([
  'ProTracker', 'ScreamTracker 3', 'ScreamTracker 2', 'FastTracker 2',
  'Impulse Tracker', 'MultiTracker', 'OctaMED', 'Composer 669',
  'DigiBooster Pro', 'UltraTracker', 'Farandole', 'ASYLUM/DMP',
  'General DigiMusic', 'Imago Orpheus', 'Oktalyzer', 'SoundFX',
  'Grave Composer', 'DSIK', 'Face The Music',
  'Astroidea XMF', 'Digital Symphony', 'Digital Tracker', 'X-Tracker', 'DSMI Compact', 'Software Visions',
  'Digitrakker', 'Unreal Music', 'Epic MegaGames MASI', 'Galaxy Music System', 'MO3', 'OggMod',
  'OpenMPT MPTM', 'Real Tracker', 'STMIK', 'Poly Tracker', 'ProTracker IFF', 'ChipTracker',
]);

const _patSection   = document.getElementById('ti-section-patterns');
const _patOrderEl   = document.getElementById('ti-pat-order');
const _patWrapEl    = document.getElementById('ti-pat-gridwrap');
const _patGridEl    = document.getElementById('ti-pat-grid');
const _patNoteEl    = document.getElementById('ti-pat-note');
const _patFollowBtn = document.getElementById('ti-pat-follow');
const _patPosEl     = document.getElementById('ti-pat-pos');
const _msgSection   = document.getElementById('ti-section-message');
const _msgPre       = document.getElementById('ti-message');
const _msgScrollBtn = document.getElementById('ti-msg-scroll');
const _msgMarquee   = document.getElementById('ti-msg-marquee');
const _msgMarqueeText = document.getElementById('ti-msg-marquee-text');

let _pat = null;   // {trackId, data, byIndex, orderPos, curRow, follow,
                   //  flatTimes/flatOrder/flatRow, rowEls, chipEls}

function _resetPatterns() {
  _pat = null;
  if (_patSection) _patSection.hidden = true;
  if (_msgSection) _msgSection.hidden = true;
  if (_patGridEl)  {
    _patGridEl.innerHTML = '';
    // Clear the per-column VU custom properties — the <table> element
    // survives re-renders, so without this a track that ISN'T playing
    // would show the PREVIOUS track's frozen wash on its columns.
    for (let c = 0; c < 64; c++) _patGridEl.style.removeProperty(`--vu${c}`);
  }
  if (_patOrderEl) _patOrderEl.innerHTML = '';
  if (_patPosEl)   _patPosEl.textContent = '';
  if (_patNoteEl)  { _patNoteEl.hidden = true; _patNoteEl.textContent = ''; }
  // Scroller: collapse back to the plain message on every track switch.
  if (_msgMarquee) _msgMarquee.hidden = true;
  if (_msgScrollBtn) _msgScrollBtn.setAttribute('aria-pressed', 'false');
  if (_msgMarqueeText) _msgMarqueeText.textContent = '';
  // "Made with" is populated only from the libopenmpt tracker field (via the
  // patterns payload) and lives in the always-present Module Details section,
  // so it MUST be reset per track — otherwise a SID / uade / any non-pattern
  // track keeps the previous tracker's value ("SID … made with FastTracker 2").
  const mwField = document.getElementById('ti-field-madewith');
  const mwEl    = document.getElementById('ti-madewith');
  if (mwField) mwField.style.display = 'none';
  if (mwEl)    mwEl.textContent = '—';
}

async function _loadPatterns(track) {
  _resetPatterns();
  if (!track || !track.id || !_PATTERN_FORMATS.has(track.format)) return;
  if (_patternsAbort) { try { _patternsAbort.abort(); } catch (_) {} }
  const _c = (typeof AbortController === 'function') ? new AbortController() : null;
  _patternsAbort = _c;
  try {
    const res = await fetch(`/api/tracks/${encodeURIComponent(track.id)}/patterns`,
                            _c ? { signal: _c.signal } : undefined);
    if (!res.ok) return;
    const data = await res.json();
    if (_queue[_idx]?.id !== track.id) return;   // user navigated away
    _applyModuleExtras(track, data);
    if (!data.available || !Array.isArray(data.patterns) || !data.patterns.length) return;

    const byIndex = new Map(data.patterns.map(p => [p.index, p]));
    // Flatten the time map for binary search.  Full per-row map when the
    // server sent one; otherwise order starts only (rows interpolated).
    let flatTimes = null, flatOrder = null, flatRow = null;
    if (Array.isArray(data.row_times) && data.row_times.length) {
      flatTimes = []; flatOrder = []; flatRow = [];
      data.row_times.forEach((rows, o) => rows.forEach((t, r) => {
        flatTimes.push(t); flatOrder.push(o); flatRow.push(r);
      }));
    } else if (Array.isArray(data.order_times) && data.order_times.length) {
      flatTimes = data.order_times.slice();
      flatOrder = data.order_times.map((_, o) => o);
      flatRow   = data.order_times.map(() => 0);
    }

    const playingThis = Player.currentTrack && Player.currentTrack.id === track.id;
    _pat = {
      trackId: track.id, data, byIndex, orderPos: 0, curRow: -1,
      follow: !!(playingThis && flatTimes),
      flatTimes, flatOrder, flatRow, rowEls: [], chipEls: [],
    };
    if (_pat.follow) {
      const i = _timeIndex(Player.currentTime || 0);
      if (i >= 0) _pat.orderPos = _pat.flatOrder[i];
    } else {
      const fo = data.order.findIndex(pi => pi >= 0 && byIndex.has(pi));
      _pat.orderPos = fo >= 0 ? fo : 0;
    }
    _renderOrderStrip();
    _renderPatternGrid();
    _syncFollowBtn();
    _patSection.hidden = false;
    if (Array.isArray(data.truncated) && data.truncated.length) {
      _patNoteEl.textContent =
        `${data.truncated.length} large pattern${data.truncated.length > 1 ? 's' : ''} ` +
        'skipped to keep the grid payload small.';
      _patNoteEl.hidden = false;
    }
  } catch (e) {
    if (e && e.name === 'AbortError') return;
    // Anything else: section simply stays hidden (best-effort, like chapters).
  } finally {
    if (_patternsAbort === _c) _patternsAbort = null;
  }
}

/** Song message / BPM / "Made with" ride the patterns payload. */
function _applyModuleExtras(track, data) {
  const msg = (data && typeof data.message === 'string') ? data.message.replace(/\s+$/, '') : '';
  if (msg && _msgSection && _msgPre) {
    _msgPre.textContent = msg;      // textContent — never innerHTML: scene text is untrusted
    // Scroller line: the message flattened to one row, ◆-separated (classic
    // demoscene scrolltext).  textContent again — untrusted scene text.
    if (_msgMarqueeText) {
      _msgMarqueeText.textContent =
        msg.split('\n').map(s => s.trim()).filter(Boolean).join('  ◆  ');
    }
    _msgSection.hidden = false;
  }
  if (data && data.tempo && !track.bpm) {
    // Initial tempo ≈ BPM for the overwhelming majority of module formats.
    _show('ti-bpm', Math.round(data.tempo));
  }
  const mw = ((data && data.tracker) || '').trim();
  const mwField = document.getElementById('ti-field-madewith');
  const mwEl    = document.getElementById('ti-madewith');
  if (mwField && mwEl) {
    mwEl.textContent = mw || '—';
    mwField.style.display = mw ? '' : 'none';
  }
  _updateSectionVisibility();
}

/** Last index in the flat time map with time <= t (binary search). */
function _timeIndex(t) {
  const a = _pat && _pat.flatTimes;
  if (!a || !a.length) return -1;
  let lo = 0, hi = a.length - 1, ans = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (a[mid] <= t) { ans = mid; lo = mid + 1; } else { hi = mid - 1; }
  }
  return ans;
}

function _renderOrderStrip() {
  if (!_patOrderEl || !_pat) return;
  _patOrderEl.innerHTML = '';
  _pat.chipEls = [];
  _pat.data.order.forEach((pi, pos) => {
    const chip = document.createElement('button');
    chip.type = 'button';
    chip.className = 'ti-pat-chip';
    if (pi < 0) {
      chip.classList.add('ti-pat-marker');
      chip.textContent = '—';
      chip.title = `Order ${pos}: marker`;
    } else if (!_pat.byIndex.has(pi)) {
      chip.classList.add('ti-pat-marker');
      chip.textContent = String(pi).padStart(2, '0');
      chip.title = `Order ${pos}: pattern ${pi} (grid data skipped)`;
    } else {
      chip.textContent = String(pi).padStart(2, '0');
      chip.title = `Order ${pos}: pattern ${pi}`;
      chip.addEventListener('click', () => {
        _pat.orderPos = pos;
        _pat.follow = false;          // manual navigation pauses follow
        _syncFollowBtn();
        _updateActiveChip();
        _renderPatternGrid();
      });
    }
    _patOrderEl.appendChild(chip);
    _pat.chipEls.push(chip);
  });
  _updateActiveChip();
}

function _updateActiveChip() {
  if (!_pat) return;
  _pat.chipEls.forEach((c, pos) => c.classList.toggle('active', pos === _pat.orderPos));
  const active = _pat.chipEls[_pat.orderPos];
  if (active && _patOrderEl) {
    _patOrderEl.scrollLeft = active.offsetLeft - _patOrderEl.clientWidth / 2 + active.offsetWidth / 2;
  }
  if (_patPosEl) {
    _patPosEl.textContent =
      `position ${String(_pat.orderPos).padStart(2, '0')} / ${_pat.data.order.length}`;
  }
}

function _renderPatternGrid() {
  if (!_patGridEl || !_pat) return;
  const pi = _pat.data.order[_pat.orderPos];
  const pattern = pi >= 0 ? _pat.byIndex.get(pi) : null;
  _pat.curRow = -1;
  _pat.rowEls = [];
  if (!pattern || !pattern.rows.length) { _patGridEl.innerHTML = ''; return; }
  const nCh = _pat.data.channels;
  const hueBase = _pat.data.channels_total || nCh;
  const esc = _escHtml;

  let html = '<thead><tr><th class="tprn" scope="col"></th>';
  for (let c = 0; c < nCh; c++) {
    const hue = Math.round((c * 360 / hueBase) + 15);
    html += `<th scope="col" style="--h:${hue}">${c + 1}` +
            `<span class="tpdot" style="--h:${hue};--vc:var(--vu${c},0)"></span></th>`;
  }
  html += '</tr></thead><tbody>';
  pattern.rows.forEach((row, r) => {
    html += `<tr${r % 4 === 0 ? ' class="tpb"' : ''}>` +
            `<td class="tprn">${String(r).padStart(2, '0')}</td>`;
    for (let c = 0; c < nCh; c++) {
      const hue = Math.round((c * 360 / hueBase) + 15);
      const cell = row[c] || '';
      // libopenmpt fixed 13-wide layout (pad=1):
      //   note[0:3] sep[3] inst[4:6] vol[6:9] sep[9] fx[10:13]
      // The volume column is THREE chars — command letter + 2 digits
      // ("v20"/"p3A"), or " .." when empty — so it starts at index 6 and
      // has no separator before it (the leading space handles alignment).
      // Slicing at [7:9] silently dropped the command letter.
      const empty = /^[.\s]+$/.test(cell);
      const body = empty
        ? `<span class="tpe">${esc(cell)}</span>`
        : `<span class="tpn">${esc(cell.slice(0, 3))}</span> ` +
          `<span class="tpi">${esc(cell.slice(4, 6))}</span>` +
          `<span class="tpv">${esc(cell.slice(6, 9))}</span> ` +
          `<span class="tpf">${esc(cell.slice(10, 13))}</span>`;
      html += `<td class="tpc" style="--h:${hue};--vc:var(--vu${c},0)">${body}</td>`;
    }
    html += '</tr>';
  });
  html += '</tbody>';
  _patGridEl.innerHTML = html;
  const tbody = _patGridEl.tBodies[0];
  _pat.rowEls = tbody ? Array.from(tbody.rows) : [];
  _patResized();
}

// Channels past the grid's right edge: the cut edge fades (css
// .ti-pat-more-r) so it reads as "scroll for more" — short of the vertical
// scrollbar (--ti-pat-sb, its width), which stays whole.
function _patEdges() {
  if (!_patWrapEl) return;
  const w = _patWrapEl;
  const max = w.scrollWidth - w.clientWidth;
  w.classList.toggle('ti-pat-more-r', max > 1 && w.scrollLeft < max - 1);
}
function _patResized() {
  if (!_patWrapEl) return;
  const w = _patWrapEl;
  const cs = getComputedStyle(w);
  const sb = w.offsetWidth - w.clientWidth - parseFloat(cs.borderLeftWidth) - parseFloat(cs.borderRightWidth);
  w.style.setProperty('--ti-pat-sb', `${Math.max(0, Math.round(sb))}px`);
  _patEdges();
}
if (_patWrapEl) {
  _patWrapEl.addEventListener('scroll', _patEdges, { passive: true });
  if (typeof ResizeObserver === 'function') new ResizeObserver(_patResized).observe(_patWrapEl);
}

function _setPlayheadRow(r) {
  if (!_pat || r === _pat.curRow) return;
  const prev = _pat.rowEls[_pat.curRow];
  if (prev) prev.classList.remove('tph');
  const cur = _pat.rowEls[r];
  if (cur) {
    cur.classList.add('tph');
    // Scroll the grid's own container — scrollIntoView would also scroll
    // the modal pane behind it.
    if (_patWrapEl) {
      _patWrapEl.scrollTop = cur.offsetTop - _patWrapEl.clientHeight / 2 + cur.offsetHeight / 2;
    }
  }
  _pat.curRow = r;
}

function _syncFollowBtn() {
  if (!_patFollowBtn || !_pat) return;
  _patFollowBtn.style.display = _pat.flatTimes ? '' : 'none';
  _patFollowBtn.setAttribute('aria-pressed', _pat.follow ? 'true' : 'false');
}

if (_patFollowBtn) {
  _patFollowBtn.addEventListener('click', () => {
    if (!_pat || !_pat.flatTimes) return;
    _pat.follow = !_pat.follow;
    _syncFollowBtn();
    if (_pat.follow) _patFollowTick(Player.currentTime || 0);
  });
}

// Song-message scroller toggle — reveal the one-line demoscene marquee.
if (_msgScrollBtn && _msgMarquee) {
  _msgScrollBtn.addEventListener('click', () => {
    const show = _msgMarquee.hidden;
    _msgMarquee.hidden = !show;
    _msgScrollBtn.setAttribute('aria-pressed', show ? 'true' : 'false');
  });
}

function _patFollowTick(t) {
  if (!_pat || !_pat.follow || !isOpen() || !_patSection || _patSection.hidden) return;
  if (!Player.currentTrack || Player.currentTrack.id !== _pat.trackId) return;
  const i = _timeIndex(t);
  if (i < 0) return;
  const o = _pat.flatOrder[i];
  if (o !== _pat.orderPos) {
    _pat.orderPos = o;
    _updateActiveChip();
    _renderPatternGrid();
  }
  let r = _pat.flatRow[i];
  if (!_pat.data.row_times) {
    // Order-start times only — interpolate the row inside this order.
    // Mid-pattern speed commands drift within the pattern and re-sync at
    // the next order boundary; the full map avoids this when available.
    const times = _pat.data.order_times;
    const start = times[o];
    const end   = (o + 1 < times.length) ? times[o + 1] : (_pat.data.duration || start + 1);
    const nRows = _pat.rowEls.length;
    if (end > start && nRows > 0) {
      r = Math.max(0, Math.min(nRows - 1, Math.floor((t - start) / (end - start) * nRows)));
    }
  }
  _setPlayheadRow(r);
}

Player.on('timeupdate', ({ current }) => { _patFollowTick(current); });

// ── Live VU → pattern-column backdrop ─────────────────────────────────────────
// app.js's VU tick (66 ms) calls this with the per-channel levels it just
// painted onto the meter bars; we mirror them onto the grid's per-column
// custom properties.  Alpha is clamped to ≤0.16 so cell text never fights
// the wash.  Self-guarding: costs one comparison when the grid isn't open.
window.__sbVuTap = function (levels, count) {
  if (!_pat || !_patSection || _patSection.hidden || !isOpen()) return;
  if (!Player.currentTrack || Player.currentTrack.id !== _pat.trackId) return;
  if (!_patGridEl) return;
  const n = Math.min(count, _pat.data.channels);
  for (let c = 0; c < n; c++) {
    _patGridEl.style.setProperty(`--vu${c}`, (levels[c] * 0.16).toFixed(3));
  }
};

// ── Tab switching ─────────────────────────────────────────────────────────────
// Mark the panes as tabpanels once at startup so screen readers see the
// pair as a real tab/tabpanel relationship instead of two unrelated divs.
if (metaPane && lyricsPane) {
  metaPane.setAttribute('role', 'tabpanel');
  metaPane.setAttribute('aria-labelledby', 'ti-tab-info');
  metaPane.tabIndex = 0;
  lyricsPane.setAttribute('role', 'tabpanel');
  lyricsPane.setAttribute('aria-labelledby', 'ti-tab-lyrics');
  lyricsPane.tabIndex = 0;
}
if (tagsPane) {
  tagsPane.setAttribute('role', 'tabpanel');
  tagsPane.setAttribute('aria-labelledby', 'ti-tab-tags');
  tagsPane.tabIndex = 0;
}
if (scenePane) {
  scenePane.setAttribute('role', 'tabpanel');
  scenePane.setAttribute('aria-labelledby', 'ti-tab-scene');
  scenePane.tabIndex = 0;
}

function _switchTab(tab) {
  _activeTab = tab;
  tabInfo.classList.toggle('active', tab === 'info');
  tabLyrics.classList.toggle('active', tab === 'lyrics');
  if (tabScene) tabScene.classList.toggle('active', tab === 'scene');
  tabInfo.setAttribute('aria-selected',   tab === 'info'   ? 'true' : 'false');
  tabLyrics.setAttribute('aria-selected', tab === 'lyrics' ? 'true' : 'false');
  if (tabScene) tabScene.setAttribute('aria-selected', tab === 'scene' ? 'true' : 'false');
  // Single show/hide convention: every pane defaults to ``hidden`` and we
  // add ``active`` for the visible one.  Previously meta used ``hidden``
  // while lyrics used ``active``, so during the open animation both
  // panes could be visible (Visual-Test #1 caught the race).
  metaPane.classList.toggle('active', tab === 'info');
  metaPane.classList.toggle('hidden', tab !== 'info');
  lyricsPane.classList.toggle('active', tab === 'lyrics');
  lyricsPane.classList.toggle('hidden', tab !== 'lyrics');
  if (scenePane) {
    scenePane.classList.toggle('active', tab === 'scene');
    scenePane.classList.toggle('hidden', tab !== 'scene');
  }
  if (tabTags && tagsPane) {
    tabTags.classList.toggle('active', tab === 'tags');
    tabTags.setAttribute('aria-selected', tab === 'tags' ? 'true' : 'false');
    tagsPane.classList.toggle('active', tab === 'tags');
    tagsPane.classList.toggle('hidden', tab !== 'tags');
  }
  if (tabVoices && voicesPane) {
    tabVoices.classList.toggle('active', tab === 'voices');
    tabVoices.setAttribute('aria-selected', tab === 'voices' ? 'true' : 'false');
    voicesPane.classList.toggle('active', tab === 'voices');
    voicesPane.classList.toggle('hidden', tab !== 'voices');
  }
  if (tabPiano && pianoPane) {
    tabPiano.classList.toggle('active', tab === 'piano');
    tabPiano.setAttribute('aria-selected', tab === 'piano' ? 'true' : 'false');
    pianoPane.classList.toggle('active', tab === 'piano');
    pianoPane.classList.toggle('hidden', tab !== 'piano');
  }
  try { overlay.dispatchEvent(new CustomEvent('trackinfo:tab', { detail: { tab } })); } catch (_) {}
  if (tab === 'lyrics') _loadLyrics(_queue[_idx]);
  else if (tab === 'tags') _loadTags(_queue[_idx]);
  else if (tab === 'scene') _loadScene(_queue[_idx]);
  else if (_subRevealPending) _revealPlayingSub();
}

tabInfo.addEventListener('click',   () => _switchTab('info'));
tabLyrics.addEventListener('click', () => _switchTab('lyrics'));
if (tabScene) tabScene.addEventListener('click', () => _switchTab('scene'));
if (tabTags) tabTags.addEventListener('click', () => _switchTab('tags'));
if (tabVoices && voicesPane) {
  tabVoices.addEventListener('click', () => _switchTab('voices'));
  mountVoicesTab({ overlay, tabBtn: tabVoices, pane: voicesPane, tabInfo });
}
if (tabPiano && pianoPane) {
  tabPiano.addEventListener('click', () => _switchTab('piano'));
  mountSidViewTab({ overlay, tabBtn: tabPiano, pane: pianoPane, tabInfo,
                    panel: document.getElementById('ti-panel'),
                    // The queue moved on from the tune shown: show the one
                    // that plays — its entry in the list ◀ ▶ walk (the next
                    // one first; a plain list is searched), else that track
                    // alone (a long windowed list isn't read through).
                    showPlaying: (t) => {
                      if (!isOpen() || !t) return;
                      let i = -1;
                      const n = _queue[_idx + 1];
                      if (n && n.id === t.id) i = _idx + 1;
                      else if (Array.isArray(_queue)) i = _queue.findIndex((x) => x && x.id === t.id);
                      if (i >= 0) _idx = i;
                      else { _queue = [t]; _idx = 0; }
                      _render(_queue[_idx]);
                    } });
}

// ── Lyrics loading ────────────────────────────────────────────────────────────
function _setLyricsState(html) {
  // Remove any existing lyrics text node and source node, restore state div
  lyricsPane.innerHTML = `<div id="ti-lyrics-state" class="ti-lyrics-state">${html}</div>`;
}

// The lyrics panel's parser ([offset:] applied, ID tags dropped) — timed lines only, in time order.
function _parseLRC(text) {
  return parseLRC(text).filter(l => l.time != null).sort((a, b) => a.time - b.time);
}

function _showLyrics(data) {
  _syncedLines = [];
  _activeLine  = -1;

  if (data.synced) {
    _syncedLines = _parseLRC(data.lyrics);
    if (_syncedLines.length) {
      lyricsPane.innerHTML = `
        <div class="ti-lyrics-synced" id="ti-lyrics-synced">
          ${_syncedLines.map((l, i) =>
            `<div class="lrc-line" data-idx="${i}">${_escHtml(l.text) || '&nbsp;'}</div>`
          ).join('')}
        </div>
        <div class="ti-lyrics-source">${_escHtml(data.source)}</div>`;
      // Prime the active line immediately so the user sees the current
      // verse highlighted the moment lyrics load — previously this had to
      // wait for the next ``timeupdate`` tick (up to 250 ms) which felt
      // like the lyrics were "behind" the audio (REG-3).
      try { _updateSyncedLine(Player.currentTime); } catch (_) {}
      return;
    }
  }

  // Plain lyrics fallback
  lyricsPane.innerHTML = `
    <div class="ti-lyrics-text">${_escHtml(data.lyrics)}</div>
    <div class="ti-lyrics-source">${_escHtml(data.source)}</div>`;
}

// ── Tags tab ──────────────────────────────────────────────────────────────────
// Every tag of the file (GET /api/tracks/{id}/tags, core/tag_dump.py), read on
// every open of the tab.  ``_peekTags`` (every local regular track shown) asks
// with ``peek``: a file with no tags hides the tab.  A share file is not
// looked at until the tab is opened (then a file with none says so).
const _TAG_LONG = 400;                       // characters: a scrolling value past this
// A network-share (or online-collection) file: read on the tab's open only.
const _onShare = (t) => /^(smb|ftp|webdav|webdavs|https?):\/\//i.test((t && t.path) || '');

function _setTagsState(msg) {
  if (!tagsState || !tagsBody) return;
  tagsState.textContent = msg;
  tagsState.hidden = false;
  tagsBody.hidden = true;
  tagsBody.replaceChildren();
}

function _showTags(data) {
  if (!tagsState || !tagsBody) return;
  const rows = Array.isArray(data.tags) ? data.tags : [];
  if (!rows.length) { _setTagsState('This file has no tags.'); return; }
  const sec = document.createElement('div');
  sec.className = 'ti-section';
  const hdr = document.createElement('div');
  hdr.className = 'ti-section-hdr';
  const fmts = (data.formats || []).join(' + ');
  hdr.textContent = fmts ? `Tags · ${fmts}` : 'Tags';
  sec.append(hdr);
  for (const t of rows) {
    const f = document.createElement('div');
    f.className = 'ti-field';
    const lab = document.createElement('span');
    lab.className = 'ti-label';
    lab.textContent = t.name || t.key;
    if (t.key && t.key !== t.name) {
      const k = document.createElement('span');
      k.className = 'ti-tag-key';
      k.textContent = t.key;
      lab.append(k);
    }
    const val = document.createElement('span');
    val.className = 'ti-value';
    const v = String(t.value ?? '');
    if (v.length > _TAG_LONG) {
      const box = document.createElement('span');
      box.className = 'ti-tag-long';
      box.textContent = v;
      val.append(box);
    } else {
      val.textContent = v || '—';
      if (!v) val.classList.add('ti-empty');
    }
    f.append(lab, val);
    sec.append(f);
  }
  const note = document.createElement('div');
  note.className = 'ti-tags-note';
  note.textContent = `${rows.length} tag${rows.length === 1 ? '' : 's'}`
    + (data.from && data.from !== 'file' ? ` · read from the ${data.from}` : '')
    + (data.note ? ` · ${data.note}` : '');
  sec.append(note);
  tagsBody.replaceChildren(sec);
  tagsState.hidden = true;
  tagsBody.hidden = false;
}

function _tagsReply(id, data) {
  // A file with no tags: no tab (the pane, if open, says so and Info takes over
  // on the next track).
  if (Array.isArray(data.tags) && !data.tags.length && tabTags
      && _queue[_idx]?.id === id && _activeTab !== 'tags') tabTags.hidden = true;
}

async function _peekTags(track) {
  const id = track && track.id;
  if (!id) return;
  const cached = _tagsCache[id];
  if (cached && typeof cached === 'object') { _tagsReply(id, cached); return; }
  if (cached) return;                         // loading / error
  // One look at a time: moving on (◀ ▶) drops the look at the track left.
  if (_peekAbort) { try { _peekAbort.abort(); } catch (_) {} }
  const ac = (typeof AbortController === 'function') ? new AbortController() : null;
  _peekAbort = ac;
  try {
    const res = await fetch(`/api/tracks/${encodeURIComponent(id)}/tags?peek=true`,
                            ac ? { signal: ac.signal } : undefined);
    if (!res.ok) return;
    const data = await res.json();
    if (Array.isArray(data.tags)) {
      if (!_tagsCache[id] || _tagsCache[id] === 'error') _tagsCache[id] = data;
      _tagsReply(id, data);
    }
  } catch (_) { /* the tab stays; opening it reads again */
  } finally {
    if (_peekAbort === ac) _peekAbort = null;
  }
}

async function _loadTags(track) {
  if (!track) { _setTagsState('No track selected.'); return; }
  const id = track.id;
  const cached = _tagsCache[id];
  if (cached === 'loading') return;
  // A reply already here shows at once; the tab still reads again (the server
  // keeps the reply, so this is cheap) — the file may have changed since, e.g.
  // fetched lyrics written into it.
  const shown = cached && cached !== 'error';
  if (shown) _showTags(cached);
  _tagsCache[id] = 'loading';
  if (!shown) _setTagsState('Reading tags…');
  if (_tagsAbort) { try { _tagsAbort.abort(); } catch (_) {} }
  const ac = (typeof AbortController === 'function') ? new AbortController() : null;
  _tagsAbort = ac;
  const here = () => _queue[_idx]?.id === id && _activeTab === 'tags';
  try {
    const res = await fetch(`/api/tracks/${encodeURIComponent(id)}/tags`,
                            ac ? { signal: ac.signal } : undefined);
    let data = null;
    try { data = await res.json(); } catch (_) {}
    if (!res.ok) {
      if (shown) { _tagsCache[id] = cached; return; }   // (keep what is shown)
      _tagsCache[id] = 'error';
      if (here()) _setTagsState((data && data.detail) || 'Could not read the tags.');
      return;
    }
    if (data && data.not_fetched) {
      delete _tagsCache[id];
      if (here()) _setTagsState('Play the track once to read its tags — it is not downloaded yet.');
      return;
    }
    _tagsCache[id] = data;
    if (here()) _showTags(data);
  } catch (e) {
    if (shown) { _tagsCache[id] = cached; return; }
    if (e && e.name === 'AbortError') { delete _tagsCache[id]; return; }
    _tagsCache[id] = 'error';
    if (here()) _setTagsState('Could not read the tags.');
  } finally {
    if (_tagsAbort === ac) _tagsAbort = null;
  }
}

async function _loadLyrics(track) {
  if (!track) { _setLyricsState('No track selected.'); return; }
  const id = track.id;
  const cached = _lyricsCache[id];
  if (cached === 'loading') return;
  if (cached && cached !== 'error') { _showLyrics(cached); return; }

  _lyricsCache[id] = 'loading';
  _setLyricsState('<div class="ti-lyrics-spinner"></div>Fetching lyrics…');
  if (_lyricsAbort) { try { _lyricsAbort.abort(); } catch (_) {} }
  const _lc = (typeof AbortController === 'function') ? new AbortController() : null;
  _lyricsAbort = _lc;

  try {
    const res  = await fetch(`/api/tracks/${encodeURIComponent(id)}/lyrics`,
                             _lc ? { signal: _lc.signal } : undefined);
    const data = await res.json();
    if (data.lyrics) {
      _lyricsCache[id] = data;
      if (_queue[_idx]?.id === id && _activeTab === 'lyrics') {
        _showLyrics(data);
      }
    } else {
      _lyricsCache[id] = 'error';
      if (_queue[_idx]?.id === id && _activeTab === 'lyrics') {
        _setLyricsState('No lyrics found for this track.');
      }
    }
  } catch (e) {
    if (e && e.name === 'AbortError') {
      // Track switched mid-fetch — drop the 'loading' marker so a later
      // revisit re-fetches instead of sticking on the spinner forever.
      delete _lyricsCache[id];
      return;
    }
    _lyricsCache[id] = 'error';
    if (_queue[_idx]?.id === id && _activeTab === 'lyrics') {
      _setLyricsState('Could not load lyrics.');
    }
  } finally {
    if (_lyricsAbort === _lc) _lyricsAbort = null;
  }
}

// ── Synced lyrics highlight on timeupdate ─────────────────────────────────────
function _updateSyncedLine(currentTime) {
  if (!_syncedLines.length || _activeTab !== 'lyrics') return;
  // Find the last line whose time <= currentTime
  let idx = -1;
  for (let i = _syncedLines.length - 1; i >= 0; i--) {
    if (_syncedLines[i].time <= currentTime) { idx = i; break; }
  }
  if (idx === _activeLine) return;
  _activeLine = idx;

  const container = document.getElementById('ti-lyrics-synced');
  if (!container) return;
  container.querySelectorAll('.lrc-line.active').forEach(el => el.classList.remove('active'));
  if (idx >= 0) {
    const el = container.querySelector(`.lrc-line[data-idx="${idx}"]`);
    if (el) {
      el.classList.add('active');
      // ``smooth`` adds a ~300 ms scroll animation per line, which on fast
      // verses (rap, chiptune) cumulatively makes the visible highlight
      // trail the audio.  Instant scroll keeps the active verse pinned to
      // centre without the trailing animation; the ``transition`` on
      // ``.lrc-line.active`` still gives the colour fade (REG-3).
      el.scrollIntoView({ block: 'center', behavior: 'auto' });
    }
  }
}

Player.on('timeupdate', ({ current }) => {
  if (isOpen()) _updateSyncedLine(current);
});

// Re-sync the active lyric line the instant a seek lands, instead of
// waiting for the next ``timeupdate`` tick (~250 ms).  Fixes the
// perception that lyrics drift after scrubbing the seek bar (REG-3).
Player.on('seeked', ({ current }) => {
  if (isOpen()) {
    // Force-refresh the highlight by invalidating the cached line index.
    _activeLine = -1;
    _updateSyncedLine(current);
  }
});

// ── Navigation ────────────────────────────────────────────────────────────────
function _go(dir) {
  const next = _idx + dir;
  if (next < 0 || next >= _queue.length) return;
  _idx = next;
  _render(_queue[_idx]);
}

btnPrev.addEventListener('click', () => _go(-1));
btnNext.addEventListener('click', () => _go(+1));

// ── Open / close ──────────────────────────────────────────────────────────────
// trapFocus release callback held across open/close so close() can let go.
let _focusTrapRelease = null;

function open(queue, idx) {
  // ``queue`` can be:
  //   1. A plain Array (small-library views, group views, Player.queue)
  //   2. A WindowedTrackStore Proxy (the All Tracks view above 5,000
  //      tracks).  The proxy implements ``.length`` and numeric indexing
  //      so it walks like an array — but ``Array.isArray`` returns false
  //      on it, so the old code wrapped it as ``[proxy]`` and tried to
  //      render the proxy itself as a track, which produced an info
  //      panel with "Track 1 of 1 · —" and every field empty.
  //   3. A single track object (legacy callers; openSingle path)
  // Accept (1) and (2) as-is; only wrap (3).
  const isArrayLike =
    Array.isArray(queue) ||
    (queue && queue._isWindowedStore);
  _queue = isArrayLike ? queue : [queue];
  _idx   = Math.max(0, Math.min(_queue.length - 1, idx ?? 0));
  // Capture the previously-focused element so close() can restore focus
  // there — keyboard users expect to land back at the row/button they
  // activated, not on document.body.  Skip null/body to avoid sending
  // focus to no-op targets.
  const prev = document.activeElement;
  _focusReturn = (prev && prev !== document.body) ? prev : null;
  // Always open on Info tab
  _switchTab('info');
  overlay.classList.remove('hidden');
  document.body.classList.add('ti-open');
  // Notify app.js so it can reparent the VU/FFT meters onto the
  // cover-art box as a spectrum overlay (app.js _placeVUContainer).
  // The event is fired AFTER the ``hidden`` class is removed so the
  // listener sees the open state.
  try { overlay.dispatchEvent(new CustomEvent('trackinfo:open')); } catch (_) {}

  // Windowed store: nudge the chunk containing this index in case the
  // LRU has evicted it.  ``ensureRange`` is async fire-and-forget; the
  // synchronous render below sees whatever's already cached.  If the
  // chunk hasn't arrived yet we poll up to ~3 seconds for it to land
  // and re-render once.  We deliberately don't hook the store's
  // ``setOnChunkLoad`` because library.js already owns that single slot
  // (table virtual-scroll repaint).
  if (_queue._isWindowedStore && typeof _queue.ensureRange === 'function') {
    try { _queue.ensureRange(_idx, _idx + 1); } catch (_) {}
  }

  let t = _queue[_idx];
  _render(t);

  if (!t && _queue._isWindowedStore) {
    // Poll briefly for the chunk to arrive; bail when it lands or the
    // panel closes / navigates away.  6 retries × 500ms = 3 s budget,
    // matches the user's tolerance for "did the click do something?".
    const capturedIdx = _idx;
    let tries = 0;
    const pump = setInterval(() => {
      tries += 1;
      if (!isOpen() || _idx !== capturedIdx || tries > 6) {
        clearInterval(pump);
        return;
      }
      const arrived = _queue[capturedIdx];
      if (arrived) {
        clearInterval(pump);
        _render(arrived);
      }
    }, 500);
  }
  // Trap focus inside the panel so Tab doesn't escape into the dimmed
  // app behind (WCAG 2.4.3).  Defer to next tick so the just-revealed
  // overlay's focusable elements are queryable.
  try {
    if (_focusTrapRelease) { _focusTrapRelease(); _focusTrapRelease = null; }
    requestAnimationFrame(() => {
      // (a notice's keys — an export's Cancel / Download again — take
      // their turn after the panel's: Tab reaches them while it is open.
      // Closed meanwhile: no trap — its document listener would outlive it)
      if (overlay.classList.contains('hidden')) return;
      if (_focusTrapRelease) { try { _focusTrapRelease(); } catch (_) {} }
      try { _focusTrapRelease = trapFocus(panel || overlay, _toastKeys); }
      catch (_) { _focusTrapRelease = null; }
      // Focus moves in, so keys stop reaching what the overlay covers (the
      // lyrics panel's line keys / Esc acted behind it).
      const root = panel || overlay;
      if (root && !root.contains(document.activeElement)) {
        (document.getElementById('ti-close') || root).focus({ preventScroll: true });
      }
    });
  } catch (_) {}
}

function _toastKeys() {
  return [...document.querySelectorAll('.sb-toast-action button')]
    .filter((b) => !b.closest('.sb-toast')?._sbLeaving);
}

function openSingle(track) {
  open([track], 0);
}

function close() {
  // Release the focus trap BEFORE moving focus, otherwise the trap's
  // refocus-on-blur logic fights the restore.
  if (_focusTrapRelease) {
    try { _focusTrapRelease(); } catch (_) {}
    _focusTrapRelease = null;
  }
  _closeSaveMenu(false);
  overlay.classList.add('hidden');
  document.body.classList.remove('ti-open');
  _releaseHold();
  // Dispatch AFTER the ``hidden`` class lands so app.js's
  // _placeVUContainer reads ``modalOpen=false`` and returns the
  // VU meters to the player bar.  If we dispatched first the
  // listener would still see ``modalOpen=true`` and skip the
  // reparent — verified in preview.
  try { overlay.dispatchEvent(new CustomEvent('trackinfo:close')); } catch (_) {}
  // Restore focus to the element that opened the panel.  Guarded against
  // the element being removed from the DOM in the meantime (defensive —
  // ``focus`` is a no-op on detached nodes but we don't want to throw if
  // the host is null / undefined).
  if (_focusReturn && typeof _focusReturn.focus === 'function') {
    try { _focusReturn.focus(); } catch (_) {}
  }
  _focusReturn = null;
}

function isOpen() { return !overlay.classList.contains('hidden'); }

// The open panel takes new stored fields of its track in place.  A panel
// showing one tune keeps that tune's own subsong and length.  It redraws only
// when something it shows changed, and an open edit form keeps what is being
// typed (the next open shows the rest).
function _keptFields(t) {
  return Number.isInteger(t.subsong) ? { subsong: t.subsong, duration: t.duration } : {};
}
function _panelBase(t) {
  return (_shown && t && _shown.id === t.id) ? _shown : t;
}
function _applyFields(id, fields) {
  if (!isOpen() || !_queue || !id || !fields) return false;
  const t = _queue[_idx];
  if (!t || t.id !== id) return false;
  const keep = _keptFields(t);
  const base = _panelBase(t);
  const changed = Object.keys(fields).filter((k) => !(k in keep)
    && JSON.stringify(fields[k] ?? null) !== JSON.stringify(base[k] ?? null));
  Object.assign(t, fields, keep);
  if (!changed.length) return true;
  const wrap = document.getElementById('ti-tagedit-wrap');
  if (wrap && wrap.querySelector('input, textarea, select')) {
    // (An edit in progress is not redrawn; the fields count as taken, so a
    // follow-up read doesn't hand them on again.)
    if (_shown && _shown.id === id) Object.assign(_shown, fields, keep);
    return true;
  }
  _render(t);
  return true;
}

// What the server adds after it re-read a track — derived genres, scene
// credits, a length — lands in passes that follow the re-read without a
// notice of their own: the open panel reads its track again a little later,
// and the player bar and list rows take the same fields.
const _FOLLOW_DELAYS_MS = [2500, 6000, 15000];
let _followTimer = null;
let _followGen = 0;
function _followUp(id) {
  clearTimeout(_followTimer);
  const gen = ++_followGen;
  let step = 0;
  const current = () => {
    const t = isOpen() && _queue ? _queue[_idx] : null;
    return gen === _followGen && t && t.id === id ? t : null;
  };
  const run = async () => {
    if (!current()) return;
    try {
      const r = await fetch('/api/tracks/meta/batch', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ids: [id] }), credentials: 'same-origin',
      });
      const row = r.ok ? (await r.json()).find((x) => x && x.id === id) : null;
      const cur = current();
      if (!cur) return;
      if (row) {
        const keep = _keptFields(cur);
        const base = _panelBase(cur);
        const changed = {};
        for (const k of Object.keys(row)) {
          if (k === 'id' || k in keep) continue;
          if (JSON.stringify(row[k] ?? null) !== JSON.stringify(base[k] ?? null)) changed[k] = row[k];
        }
        if (Object.keys(changed).length) {
          try { Player.patchTrackFields?.(id, changed); } catch (_) {}
          document.dispatchEvent(new CustomEvent('soniqboom:track-edited',
            { detail: { id, fields: changed } }));       // list rows (app.js)
          _applyFields(id, changed);
        }
      }
    } catch (_) { /* the next step tries again */ }
    if (gen === _followGen && ++step < _FOLLOW_DELAYS_MS.length) {
      _followTimer = setTimeout(run, _FOLLOW_DELAYS_MS[step]);
    }
  };
  _followTimer = setTimeout(run, _FOLLOW_DELAYS_MS[0]);
}

// The server re-read the track on show (a catalogue tune's first play): the
// panel shows the stored row — tabs, details, tunes — as for a scanned file.
document.addEventListener('soniqboom:track-refreshed', (e) => {
  const d = (e && e.detail) || {};
  if (_applyFields(d.id, d.fields)) _followUp(d.id);
});

// A length the duration probe measured for a row (utils.js) — the open
// panel's track among them shows it at once.  (Compared with what the panel
// shows, not with the track: the queue's copy, the same object, took it first.)
document.addEventListener('soniqboom:durations-probed', (e) => {
  const map = (e && e.detail && e.detail.durations) || {};
  const t = isOpen() && _queue ? _queue[_idx] : null;
  if (t && !Number.isInteger(t.subsong) && map[t.id] > 0
      && map[t.id] !== _panelBase(t).duration) {
    _applyFields(t.id, { duration: map[t.id] });
  }
});

// ── Keyboard ──────────────────────────────────────────────────────────────────
document.addEventListener('keydown', (e) => {
  if (!isOpen()) return;
  if (e.key === 'Escape')     { close(); return; }
  if (e.defaultPrevented) return;
  // Arrow keys move between tracks — not while they move a text cursor or
  // belong to a control (the note field, a select, the report buttons).
  const tgt = e.target;
  if (tgt && tgt.closest && tgt.closest('input, textarea, select, [contenteditable="true"], #ti-report')) return;
  if (e.key === 'ArrowLeft')  { _go(-1); e.preventDefault(); }
  if (e.key === 'ArrowRight') { _go(+1); e.preventDefault(); }
});

// ── Close on backdrop click ───────────────────────────────────────────────────
// Only a click pressed AND released on the backdrop: a text selection dragged
// out of the panel, or a press outside let go inside, clicks the overlay (the
// common ancestor) and leaves the panel open.  (mousedown / mouseup, not
// pointer events: WebKit sends no pointerdown for the first click after a
// drag-and-drop — the cover image dragged — and that click must still close.)
let _downOnBackdrop = false, _upOnBackdrop = false;
overlay.addEventListener('mousedown', (e) => { _downOnBackdrop = e.target === overlay; });
overlay.addEventListener('mouseup', (e) => { _upOnBackdrop = e.target === overlay; });
overlay.addEventListener('click', (e) => {
  const onBackdrop = _downOnBackdrop && _upOnBackdrop;
  _downOnBackdrop = _upOnBackdrop = false;
  if (e.target === overlay && onBackdrop) close();
});

// ── A steady panel ────────────────────────────────────────────────────────────
// While open the panel never shrinks (css: min-height from --ti-hold; it
// hangs from a fixed top): a shorter tab, or a pane emptied for a moment
// (the Voices rows while the next tune's are read), would leave backdrop
// where the pointer was — a quick second click there closed the panel.
// Released on close.  (offsetHeight: the layout height, not the open
// animation's scaled one.)
let _hold = 0;
function _releaseHold() {
  _hold = 0;
  if (panel) panel.style.removeProperty('--ti-hold');
}
if (panel && typeof ResizeObserver === 'function') {
  new ResizeObserver(() => {
    if (overlay.classList.contains('hidden')) return;
    const h = panel.offsetHeight;
    if (h > _hold) { _hold = h; panel.style.setProperty('--ti-hold', `${h}px`); }
  }).observe(panel);
}
btnClose.addEventListener('click', close);
// "Copy link": this server's address of the track shown — at the place it
// plays at, when it is the playing one (no request: routes.js builds it).
btnCopyLink?.addEventListener('click', () => {
  const t = _shown;
  if (!t || !t.id) return;
  const link = trackLink(location.origin, t, Player.currentTrackId === t.id ? Player.currentTime : null);
  if (!link) return;
  copyText(link, { clipboard: navigator.clipboard || null, doc: document }).then((ok) => {
    if (ok) window.Toast?.ok?.('Link copied — it opens the track’s album with the track picked.');
    else window.Toast?.error?.(`Couldn’t copy the link: ${link}`);
  });
});
// A public link to the track shown (its tune when it is one of a file's).
btnShare?.addEventListener('click', () => {
  const t = _shown;
  const item = t && shareItems(t);
  if (item) openShareDialog([item], { title: t.title || '' }).catch(() => {});
});

// The tune shown, as heard, as a FLAC file (export_audio.js).
btnSave?.addEventListener('click', () => {
  const t = _shown;
  if (canSaveAudio(t)) saveAudio(t);
});

// ── More ways to save (▾ joined to Save audio): a menu of Audio only (FLAC),
// Audio and source (ZIP) — for the tunes export_audio.sourceOffered names,
// for the accounts the server's options allow — and, with the server's
// switch on, Logic Pro project (ZIP) and a tracker module's MIDI file
// (logicOffered / midiOffered).  ▾ shows when one of them is.  The menu is in the
// panel (its focus trap covers it); its keys are its own (Escape closes it,
// not the panel; ←/→ don't change the track).
let _saveOpts = null, _saveMenu = null;
let _saveMenuFor = '';             // (the tune it was opened for: _menuKey)
const _menuKey = (t) => (t ? `${t.id}|${t.subsong ?? ''}` : '');
function _paintSaveMore() {
  if (!btnSaveMore || !btnSave) return;
  const t = _shown;
  const on = !btnSave.hidden && (sourceOffered(t, _saveOpts, voicesOffered) || logicOffered(t, _saveOpts));
  const had = !on && document.activeElement === btnSaveMore;
  btnSaveMore.hidden = !on;
  if (had) btnSave.focus({ preventScroll: true });        // (▾ gone under focus: Save audio beside it)
  btnSave.classList.toggle('is-split', on);
  if (!on && _saveMenu) _closeSaveMenu(false);
  if (!_saveOpts && t && canSaveAudio(t)) {
    exportOptions().then((o) => { if (o && !_saveOpts) { _saveOpts = o; if (isOpen()) _paintSaveMore(); } });
  }
}
// (a tune found to have no Voices tab after all: its ▾, where only those get one)
globalThis.addEventListener?.('sb:voices-offer', () => { if (_shown && isOpen()) _paintSaveMore(); });
// (the options changed — Logic Pro and MIDI turned on or off: read again; ▾
// and its menu as they are until the new ones are in — the latest read wins)
let _saveOptsGen = 0;
globalThis.addEventListener?.('sb:export-options', () => {
  const my = ++_saveOptsGen;
  exportOptions().then((o) => {
    if (!o || my !== _saveOptsGen) return;
    _saveOpts = o;
    if (_shown && isOpen()) _paintSaveMore();
  });
});

function _saveMenuItems() { return _saveMenu ? [..._saveMenu.querySelectorAll('.ctx-item')] : []; }

function _openSaveMenu() {
  _closeSaveMenu(false);
  if (!panel || !btnSaveMore || btnSaveMore.hidden) return;
  _saveMenuFor = _menuKey(_shown);
  const m = document.createElement('div');
  m.className = 'ctx-menu ti-save-menu';
  m.setAttribute('role', 'menu');
  m.setAttribute('aria-labelledby', 'ti-save-more');
  const item = (text, sub, fn) => {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'ctx-item';
    b.setAttribute('role', 'menuitem');
    b.tabIndex = -1;
    b.textContent = text;
    if (sub) {
      const s = document.createElement('span');
      s.className = 'ctx-item-sub';
      s.textContent = sub;
      b.appendChild(s);
    }
    b.addEventListener('click', () => {
      const t = _shown;
      _closeSaveMenu(true);
      if (canSaveAudio(t)) fn(t);
    });
    m.appendChild(b);
  };
  const t = _shown;
  item('Audio only (FLAC)', '', saveAudio);
  if (sourceOffered(t, _saveOpts, voicesOffered)) {
    item('Audio and source (ZIP)', 'The FLAC and the tune’s source, with About these files.txt', saveAudioWithSource);
  }
  if (logicOffered(t, _saveOpts)) item('Logic Pro project (ZIP)', '', saveLogicProject);
  if (midiOffered(t, _saveOpts, trackerOffered)) item(midiLabel(t, _saveOpts), '', saveMidi);
  m.addEventListener('keydown', _onSaveMenuKey);
  // Under ▾, its right edge on ▾'s; above it when there is no room below.
  m.style.cssText = 'position:absolute;left:0;top:0;visibility:hidden';
  m.style.maxWidth = `${Math.max(160, Math.min(320, panel.clientWidth - 24))}px`;
  panel.appendChild(m);
  const o = m.getBoundingClientRect(), r = btnSaveMore.getBoundingClientRect();
  const below = r.bottom + 4 + o.height <= window.innerHeight - 6;
  const x = Math.max(6, r.right - o.width), y = below ? r.bottom + 4 : Math.max(6, r.top - 4 - o.height);
  m.style.left = `${Math.round(x - o.left)}px`;
  m.style.top = `${Math.round(y - o.top)}px`;
  m.style.visibility = '';
  _saveMenu = m;
  btnSaveMore.setAttribute('aria-expanded', 'true');
  document.addEventListener('mousedown', _onSaveMenuOutside, true);
  _saveMenuItems()[0]?.focus({ preventScroll: true });
}

// ``back``: focus goes to ▾ (a key closed it, or an item was chosen).
function _closeSaveMenu(back) {
  if (!_saveMenu) return;
  const had = _saveMenu.contains(document.activeElement);
  _saveMenu.remove();
  _saveMenu = null;
  btnSaveMore?.setAttribute('aria-expanded', 'false');
  document.removeEventListener('mousedown', _onSaveMenuOutside, true);
  if (!(back || had)) return;
  // (▾ gone meanwhile — its tune lost the offer: Save audio beside it)
  const to = btnSaveMore && !btnSaveMore.hidden ? btnSaveMore : btnSave && !btnSave.hidden ? btnSave : null;
  to?.focus({ preventScroll: true });
}

// The key after ``el`` in the panel's Tab order (the last: the first).
function _focusAfter(el) {
  const all = [...panel.querySelectorAll('a[href], button:not([disabled]), '
    + 'input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), '
    + '[tabindex]:not([tabindex="-1"])')].filter(
    (x) => !x.closest('[hidden]') && x.offsetParent !== null && x.getAttribute('tabindex') !== '-1');
  const i = all.indexOf(el);
  if (i >= 0 && all.length > 1) all[(i + 1) % all.length].focus({ preventScroll: true });
}

function _onSaveMenuOutside(e) {
  if (_saveMenu && !_saveMenu.contains(e.target) && e.target !== btnSaveMore) _closeSaveMenu(false);
}

function _onSaveMenuKey(e) {
  const items = _saveMenuItems();
  const at = items.indexOf(document.activeElement);
  const k = e.key;
  if (k === 'Escape') { e.preventDefault(); e.stopPropagation(); _closeSaveMenu(true); return; }
  if (k === 'Tab') {
    // (the menu is ▾'s: Tab goes on to the key after ▾, Shift+Tab back to ▾ —
    // over whatever the panel's focus trap did first)
    e.preventDefault();
    _closeSaveMenu(true);
    if (!e.shiftKey) _focusAfter(btnSaveMore);
    return;
  }
  if (k === 'ArrowLeft' || k === 'ArrowRight') { e.preventDefault(); e.stopPropagation(); return; }
  let to = -1;
  if (k === 'ArrowDown') to = (at + 1) % items.length;
  else if (k === 'ArrowUp') to = (at - 1 + items.length) % items.length;
  else if (k === 'Home') to = 0;
  else if (k === 'End') to = items.length - 1;
  if (to < 0) return;
  e.preventDefault();
  e.stopPropagation();
  items[to]?.focus({ preventScroll: true });
}

btnSaveMore?.addEventListener('click', () => {
  if (_saveMenu) _closeSaveMenu(true); else _openSaveMenu();
});
btnSaveMore?.addEventListener('keydown', (e) => {
  if (e.key === 'ArrowDown' && !_saveMenu) { e.preventDefault(); _openSaveMenu(); }
});

export const TrackInfo = { open, openSingle, close, isOpen };
