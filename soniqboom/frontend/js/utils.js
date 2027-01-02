// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * utils.js — Shared utility functions used across multiple modules.
 * No imports from other SoniqBoom modules (prevents circular deps).
 */

// ── Toast / banner ─────────────────────────────────────────────────────────
// Previously player/search/playlist/admin pushed network failures to
// console.error only — the user saw nothing.  This minimal toast surface
// gives every module a single line of error feedback.
let _toastHost = null;
function _ensureToastHost() {
  if (_toastHost) { _dockToastHost(); return _toastHost; }
  // (made whole before it is kept: a failure leaves none half made)
  const h = document.createElement('div');
  h.className = 'sb-toast-host';      // mobile.css re-docks it (see there)
  // Two PERSISTENT live regions inside a plain container.  A region has to be in
  // the page before its content changes, or screen readers tend to miss it — so
  // the toasts themselves carry no ARIA and are simply appended to the polite or
  // the assertive region.  (Regions are siblings, never nested.)
  h.style.cssText = (
    'position:fixed;left:50%;bottom:24px;transform:translateX(-50%);'
    + 'display:flex;flex-direction:column;gap:0;align-items:center;'   // spacing lives on the toasts (an empty live region must not add a gap)
    // z-index 100000 puts Toast above the playlist/restart modals
    // (10000) and admin overlay (999) — Visual-Test #1 caught the
    // inversion where Toast.error during a playlist-rename was invisible
    // because the modal backdrop sat on top.
    + 'z-index:100000;pointer-events:none;'
  );
  const region = (role, live) => {
    const r = document.createElement('div');
    r.setAttribute('role', role);
    r.setAttribute('aria-live', live);
    r.style.cssText = 'display:flex;flex-direction:column;gap:0;align-items:center;max-width:100%;';
    h.appendChild(r);
    return r;
  };
  h._polite = region('status', 'polite');
  h._alert  = region('alert', 'assertive');
  document.body.appendChild(h);
  _toastHost = h;
  _dockToastHost();
  return _toastHost;
}

// Desktop: sit just ABOVE the player bar, not on it.  At bottom:24px the toasts
// covered the bar's centre — prev / play / next — for the 5 s an error shows
// (while the error itself says "Press Next to move on").  The bar's height is not
// a constant (it wraps at ≤900px, grows by the safe-area inset), so measure it,
// and follow it while it resizes.  The "new version — Refresh" banner (app.js)
// floats in that same spot while it is up, so then go above the banner.  Only
// while the bar can be clicked, though: with Settings or a dialog over it there
// is nothing to keep clear, and low down a toast stays off the dialog's own
// controls.  Measured again for every toast (and by Toast.redock).  The phone
// shell has no #player-bar (mobile.css re-docks the host there, !important);
// with the bar hidden the 24px stays.
let _toastDockObs = null;
function _dockToastHost() {
  const bar = _toastHost && document.getElementById('player-bar');
  if (!bar) return;
  if (!_toastDockObs && typeof ResizeObserver === 'function') {
    _toastDockObs = new ResizeObserver(() => _dockToastHost());
    _toastDockObs.observe(bar, { box: 'border-box' });   // the safe-area inset is padding
  }
  let top = Infinity;
  const r = bar.getBoundingClientRect();
  if (r.height > 0 && r.top > 0 && _barTakesClicks(bar, r)) {
    top = r.top;
    const p = document.getElementById('sb-update-prompt');
    const q = p && p.getBoundingClientRect();
    if (q && q.height > 0 && q.top > 0) top = Math.min(top, q.top);
  }
  const above = top < Infinity ? Math.ceil(window.innerHeight - top) + 12 : 0;
  _toastHost.style.bottom = `${Math.max(24, above)}px`;
}

// Would a click at the bar's centre reach it?  An offer toast there doesn't
// count (it is what docking moves away); plain toasts aren't hit at all.  Nor
// does a confirm dialog fading out (.pl-modal-out, removed ~150 ms later): the
// toast its action raises ("Cleared 6 tracks · Undo") belongs above the bar.
function _barTakesClicks(bar, r) {
  if (typeof document.elementsFromPoint !== 'function') return true;
  const hit = document.elementsFromPoint(r.left + r.width / 2, r.top + r.height / 2)
    .find((el) => !_toastHost.contains(el) && !el.closest?.('.pl-modal-out'));
  return !hit || bar.contains(hit);
}

// Coalesce identical toasts that arrive within a 2s window: a backend
// hiccup hitting 5 concurrent users used to produce 5 stacked toasts;
// we now show one toast with a ``×N`` badge that bumps in place
// (UX-under-load #7).  Cap concurrent visible toasts at 3 — beyond
// that, queue and ratchet through (FIFO) so the screen doesn't fill
// with overlapping rectangles on mobile.
const _COALESCE_WINDOW_MS = 2000;
const _MAX_VISIBLE_TOASTS = 3;
let _toastSeq = 0;            // arrival order, for the visible-toast cap
const _recent = new Map();   // "kind\0msg" → { el, count, expiresAt }

function _toastKey(kind, msg) { return `${kind}\0${msg}`; }

function _emitToast(kind, msg) {
  if (!msg) return;
  const host = _ensureToastHost();
  const key = _toastKey(kind, msg);
  const now = performance.now();
  const recent = _recent.get(key);
  if (recent && recent.expiresAt > now && document.body.contains(recent.el)) {
    // Same toast text within the coalesce window — bump the count badge
    // and reset the dismiss timer rather than spawn a new node.
    recent.count++;
    recent.expiresAt = now + _COALESCE_WINDOW_MS;
    let badge = recent.el.querySelector('.toast-badge');
    if (!badge) {
      badge = document.createElement('span');
      badge.className = 'toast-badge';
      badge.style.cssText = (
        'margin-left:10px;background:rgba(0,0,0,0.35);'
        + 'padding:1px 7px;border-radius:999px;font-size:11px;'
      );
      recent.el.appendChild(badge);
    }
    badge.textContent = `×${recent.count}`;
    clearTimeout(recent.dismissTimer);
    recent.dismissTimer = setTimeout(() => _dismissToast(recent.el), kind === 'error' ? 5000 : 3500);
    return;
  }
  // Cap concurrent toasts: if we already show N, push the oldest out
  // first so the new one is visible.
  // (Oldest by ARRIVAL: the two live regions are siblings, so document order is
  // not age; a toast already fading out no longer counts.)
  // (a progress toast — Toast.action with closable: false — is never pushed
  // out: it holds the only Cancel of what it follows)
  const shown = [...host.querySelectorAll('.sb-toast')]
    .filter(t => !t._sbLeaving && !t._sbSticky)
    .sort((x, y) => (x._sbSeq || 0) - (y._sbSeq || 0));
  for (let i = 0; i <= shown.length - _MAX_VISIBLE_TOASTS; i++) _dismissToast(shown[i]);
  const el = document.createElement('div');
  el.className = 'sb-toast';
  el.dataset.kind = kind;            // (info / ok / warn / error: the Retro lamp)
  el._sbSeq = ++_toastSeq;
  el.textContent = msg;
  const bg = kind === 'error' ? '#7a1f1f'
    : kind === 'warn' ? '#6b5310'
    : kind === 'ok'   ? '#1f5c34'   // success green — matches the info/warn/error dark palette
    : '#1f3f7a';
  // pointer-events:none — a plain toast has nothing to click, so a click on it
  // lands on whatever it covers (a track row, a dialog's button).  Only an offer
  // toast (Toast.action) takes the pointer: its buttons, and hover-to-pause.
  el.style.cssText = (
    `background:${bg};color:#fff;padding:10px 16px;border-radius:6px;`
    + 'box-shadow:0 4px 16px rgba(0,0,0,0.35);font:13px/1.4 system-ui,sans-serif;'
    + 'max-width:520px;overflow-wrap:anywhere;pointer-events:none;opacity:0;transition:opacity 180ms;'
    + 'display:flex;align-items:center;gap:6px;margin-top:8px;'
  );
  // Errors are announced immediately (assertive region); everything else politely.
  (kind === 'error' ? host._alert : host._polite).appendChild(el);
  requestAnimationFrame(() => { el.style.opacity = '1'; });
  const dismissTimer = setTimeout(() => _dismissToast(el), kind === 'error' ? 5000 : 3500);
  _recent.set(key, {
    el,
    count: 1,
    expiresAt: now + _COALESCE_WINDOW_MS,
    dismissTimer,
  });
}

function _dismissToast(el) {
  if (!el || el._sbLeaving) return;
  // An offer toast stops its timer and hands focus back first (whoever closes it).
  if (el._sbOnLeave) { try { el._sbOnLeave(); } catch (_) {} }
  el._sbLeaving = true;
  el.style.opacity = '0';
  setTimeout(() => el.remove(), 220);
  // Purge from the coalesce map.
  for (const [k, rec] of _recent) {
    if (rec.el === el) { _recent.delete(k); break; }
  }
}

// An offer the listener can take or leave: an info toast with one action
// button and a ×, shown longer than a plain toast (``ms``), never coalesced.
// ``onAction`` runs once, on the button; the toast then goes.  The countdown
// pauses while the pointer is over the toast or focus is in it (and gives at
// least 3 s more after), Escape closes it, and closing it while it holds focus
// puts focus back where it was before.  ``Toast.dismiss(el)`` closes it early.
// ``opts`` (optional): ``closable: false`` — a progress toast: no ×, no
// timer (``ms`` unused), never pushed out by newer toasts; Escape in it only
// hands focus back (it never closes what it follows); it goes by its action
// or ``Toast.dismiss``.  ``kind``: 'info' (the default), 'progress' (a job
// under way: info's colour), 'ok' (done: the success green) or 'error' (the
// error colour, read out at once — the assertive region); ``data-kind`` on
// the toast (the Retro lamp).  ``hide: true`` — a second key, Hide, that
// only removes the toast (what it follows goes on).  ``className``: a class
// more on the toast (``sb-toast-tip``: a tip, css/app.css).
function _emitActionToast(msg, label, onAction, ms = 15000, opts = {}) {
  if (!msg || !label) return;
  const closable = opts?.closable !== false;
  const kind = ['progress', 'ok', 'error'].includes(opts?.kind) ? opts.kind : 'info';
  const isError = kind === 'error';
  const bg = isError ? '#7a1f1f' : kind === 'ok' ? '#1f5c34' : '#1f3f7a';
  const host = _ensureToastHost();
  const ae = document.activeElement;
  let returnTo = (ae && ae !== document.body) ? ae : null;
  const el = document.createElement('div');
  const extraCls = typeof opts?.className === 'string' ? opts.className.trim() : '';
  el.className = 'sb-toast sb-toast-action' + (extraCls ? ` ${extraCls}` : '');
  el.dataset.kind = kind;
  el._sbSeq = ++_toastSeq;
  if (!closable) el._sbSticky = true;
  el.style.cssText = (
    `background:${bg};color:#fff;padding:8px 10px 8px 16px;border-radius:6px;`
    + 'box-shadow:0 4px 16px rgba(0,0,0,0.35);font:13px/1.4 system-ui,sans-serif;'
    + 'max-width:520px;overflow-wrap:anywhere;pointer-events:auto;opacity:0;transition:opacity 180ms;'
    + 'display:flex;align-items:center;gap:10px;margin-top:8px;'
  );
  const text = document.createElement('span');
  text.textContent = msg;
  text.style.cssText = 'flex:1 1 auto;min-width:0;';
  // The buttons keep their word whole (the message wraps, not "Res-ume").
  const btnCss = 'font:600 12px system-ui,sans-serif;border-radius:4px;cursor:pointer;padding:4px 10px;'
    + 'flex:0 0 auto;white-space:nowrap;overflow-wrap:normal;min-height:28px;min-width:28px;';   // (≥ 24 px targets)
  const act = document.createElement('button');
  act.type = 'button';
  act.textContent = label;
  act.style.cssText = btnCss + `background:#fff;color:${bg};border:0;`;
  const close = document.createElement('button');
  close.type = 'button';
  close.textContent = '\u00d7';
  close.setAttribute('aria-label', 'Dismiss');
  close.style.cssText = btnCss + 'background:none;color:#fff;border:0;font-size:16px;padding:0 6px;';
  let left = ms, t0 = 0, timer = null, hover = false, focus = false;
  const arm = () => {
    if (!closable) return;                 // (a progress toast: no timer)
    t0 = Date.now(); timer = setTimeout(() => _dismissToast(el), left);
  };
  const pause = () => {
    if (!timer) return;
    clearTimeout(timer); timer = null;
    left -= Date.now() - t0;
  };
  const resume = () => {
    if (hover || focus || timer || el._sbLeaving) return;
    left = Math.max(left, 3000);
    arm();
  };
  const focusBack = () => {
    if (!el.contains(document.activeElement)) return;
    const back = (returnTo && returnTo.isConnected) ? returnTo
      : document.querySelector('#btn-play, #m-mp-play');
    try { if (back) back.focus({ preventScroll: true }); } catch (_) {}
    if (el.contains(document.activeElement)) { try { document.activeElement.blur(); } catch (_) {} }
  };
  el._sbOnLeave = () => {
    clearTimeout(timer); timer = null;
    focusBack();
  };
  el.addEventListener('mouseenter', () => { hover = true; pause(); });
  el.addEventListener('mouseleave', () => { hover = false; resume(); });
  el.addEventListener('focusin', (e) => {
    if (!focus && e.relatedTarget && !el.contains(e.relatedTarget)) returnTo = e.relatedTarget;
    focus = true; pause();
  });
  el.addEventListener('focusout', (e) => {
    if (e.relatedTarget && el.contains(e.relatedTarget)) return;   // moving between its buttons
    focus = false; resume();
  });
  el.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    e.stopPropagation();
    if (closable) _dismissToast(el);
    else focusBack();                      // (dismiss is not cancel: it goes on)
  });
  // Once: a second click while it fades out lands on a closing toast.
  act.addEventListener('click', () => {
    if (el._sbLeaving) return;
    _dismissToast(el);
    try { onAction(); } catch (_) {}
  });
  close.addEventListener('click', () => _dismissToast(el));
  if (closable) el.append(text, act, close);
  else el.append(text, act);
  if (opts?.hide) {
    const hide = document.createElement('button');
    hide.type = 'button';
    hide.textContent = 'Hide';
    hide.className = 'sb-toast-hide';
    hide.style.cssText = btnCss + 'background:none;color:#fff;border:1px solid rgba(255,255,255,0.6);';
    hide.addEventListener('click', () => _dismissToast(el));
    el.append(hide);
  }
  (isError ? host._alert : host._polite).appendChild(el);
  requestAnimationFrame(() => { el.style.opacity = '1'; });
  arm();
  return el;
}

// A line for screen readers only ("Moved to position 3"): read out by the
// toasts' polite region, nothing shows.  Gone again after a moment.
function _announce(msg) {
  if (!msg) return;
  const host = _ensureToastHost();
  const el = document.createElement('span');
  el.className = 'sb-announce';
  el.textContent = msg;
  el.style.cssText = 'position:absolute;width:1px;height:1px;margin:-1px;padding:0;border:0;'
    + 'overflow:hidden;clip:rect(0 0 0 0);clip-path:inset(50%);white-space:nowrap;';
  host._polite.appendChild(el);
  setTimeout(() => el.remove(), 1500);
}

export const Toast = {
  info:  (msg) => _emitToast('info',  msg),
  warn:  (msg) => _emitToast('warn',  msg),
  error: (msg) => _emitToast('error', msg),
  // Success confirmations (green).  Several call sites already prefer
  // ``Toast.ok`` — trackinfo's tag-save used ``?.ok`` (silently no-op'd
  // without this) and auth's password-update called ``Toast.ok`` directly
  // (a hard TypeError without this).
  ok:    (msg) => _emitToast('ok',    msg),
  action: (msg, label, onAction, ms, opts) => _emitActionToast(msg, label, onAction, ms, opts),
  // Close a toast early (e.g. an offer that no longer applies).
  dismiss: (el) => _dismissToast(el),
  announce: (msg) => _announce(msg),
  // Measure again where the toasts sit (the update banner came or went).
  redock: () => _dockToastHost(),
};


/**
 * Placeholder / "unknown artist" tokens: a name that names nobody ("<?>" is
 * the SID / NSF header's unknown-author sentinel) — mirrors
 * artistinfo._PLACEHOLDER_ARTISTS on the backend.  Track Info skips the bio
 * lookup for them; Home's words treat them as no name ("SX-64 Demo", not
 * "SX-64 Demo by <?>").  Only the explicit sentinels — NOT "all-symbol"
 * names: "!!!" (Chk Chk Chk), "☭" etc. are real acts.
 */
export const PLACEHOLDER_ARTISTS = new Set([
  '<?>', '?', '??', '???', '<no artist>', '<unknown>', '<unknown artist>',
  'unknown', 'unknown artist', 'various', 'various artists', 'va', 'n/a',
  'none', 'no artist', 'untitled',
]);
export function isPlaceholderArtist(name) {
  return typeof name === 'string' && PLACEHOLDER_ARTISTS.has(name.trim().toLowerCase());
}

/**
 * Tracker format names as reported by mutagen / openmpt123.
 * Used both for VU-meter detection and for placeholder emoji selection.
 */
export const TRACKER_FORMAT_NAMES = new Set([
  'ProTracker', 'ScreamTracker 3', 'FastTracker 2', 'Impulse Tracker',
  'MultiTracker', 'OctaMED', 'Composer 669', 'DigiBooster Pro',
  'AHX', 'HivelyTracker', 'UltraTracker', 'ScreamTracker 2',
  'Farandole', 'ASYLUM/DMP', 'General DigiMusic', 'Imago Orpheus',
  'Oktalyzer', 'SoundFX', 'Grave Composer', 'DSIK', 'Face The Music',
  // (libopenmpt, also under other names)
  'Astroidea XMF', 'Digital Symphony', 'Digital Tracker', 'X-Tracker', 'DSMI Compact', 'Software Visions',
  'Digitrakker', 'Unreal Music', 'Epic MegaGames MASI', 'Galaxy Music System', 'MO3', 'OggMod',
  'OpenMPT MPTM', 'Real Tracker', 'STMIK', 'Poly Tracker', 'ProTracker IFF', 'ChipTracker',
]);

/**
 * The modules xmprender (libxmp) plays — the formats only libxmp reads and
 * the packed Amiga modules the server converts to ProTracker for it.  They
 * render on the one-tune route (PSF_FORMAT_NAMES); the packed modules have
 * per-channel VU data (the converted module's, libopenmpt), the others none.
 * Names mirror metadata.py XMP_EXT_NAMES / PW_EXT_NAMES.
 */
export const XMP_FORMAT_NAMES = new Set([
  'Archimedes Tracker', 'Coconizer', 'FlexTrax', 'Funktracker', 'Liquid Tracker',
  'Megatracker', 'Titanics Player', 'STIM', 'The Dark Demon', 'Eureka Packer',
  'Ben Replay', 'Binary Packer', 'Devils Replay', 'GnoiPacker', 'Gnu Protected Module',
  'GnuPlayer', 'HCD Protector', 'Newtron Packer 1.0', 'Newtron Packer 2.0',
  'Perfect Song 1', 'Perfect Song 2', 'Module-Patterncompressor', 'NoiseTracker Compressed',
  'The Player 2.2A', 'The Player 3.0A',
]);

/**
 * AdPlug AdLib / OPL2 FM formats.  adplay renders these to the tune's NATURAL
 * end, so the served WAV carries the real length while the scanner only stores
 * a 180s placeholder — the library's duration backfill + live row-patch are
 * scoped to exactly this set (mirrors backend _ADLIB_EXTS + id IMF).
 * Names mirror metadata.py FORMAT_NAMES.
 */
export const ADLIB_FORMAT_NAMES = new Set([
  'AdLib IMF', 'AdLib ROL', 'Creative Music', 'EdLib', 'Reality AdLib',
  'LucasArts AdLib', 'Sierra AdLib', 'DOSBox OPL', 'HSC AdLib', 'RIX OPL',
  'AdLib Tracker 2', 'AdLib', "Bob's AdLib", "Ken's AdLib", 'AMUSIC AdLib',
  // (the rest of AdPlug's formats — metadata.py _ADLIB_VERIFY_NAMES — and
  // those whose suffix another engine owns — ADLIB_SHARED_FORMATS)
  'XMS-Tracker', 'Digital-FM', 'Mlat AdLib Tracker', 'AdLib MUS', 'AdLib MIDIPlay',
  'MKJamz', 'BoomTracker', 'TwinTeam', 'MPU-401 Trakker', 'Master Tracker', 'Raw AdLib',
  'Surprise! AdLib Tracker', 'XAD AdLib', 'BMF AdLib Tracker', 'LOUDNESS', 'PALLADIX',
  'Ultima 6 Music', 'eXtra Simple Music', 'Beni Tracker', 'AdLib MSC', 'JBM AdLib',
  'God of Thunder', 'Note Sequencer', 'HERAD', 'AdLib IMS', 'AdLib SNG', 'DeFy AdLib Tracker',
]);

/**
 * The ZX Spectrum (SAM Coupé, Amstrad CPC) tracker modules zxtune123 plays on
 * the one-tune route (PSF_FORMAT_NAMES).  Names mirror metadata.py ZX_FORMATS.
 */
export const ZX_FORMAT_NAMES = new Set([
  'Pro Tracker 3', 'Pro Tracker 2', 'Pro Tracker 1', 'Sound Tracker', 'Sound Tracker 3',
  'Sound Tracker Pro', 'ASC Sound Master', 'SQ-Tracker', 'Pro Sound Creator',
  'Pro Sound Maker', 'Global Tracker', 'Fast Tracker (ZX)', 'VTX (AY)', 'PSG (AY)',
  'AYC (Amstrad CPC)', 'Chip Tracker (ZX)', 'Sample Tracker', 'Digital Studio',
  'SQ Digital Tracker', 'Digital Music Maker', 'Extreme Tracker', 'ProDigi Tracker',
  'TFM Music Maker', 'TurboFM', 'E-Tracker (SAM Coupé)',
]);

/**
 * The MIDI family: Standard MIDI files and the game MIDI formats midirender
 * plays (XMI, DMX MUS, HMI / HMP, GMF, KLM).  Names mirror metadata.py
 * MIDI_VARIANT_FORMATS / GAME_MIDI_FORMATS.  (A game MIDI song scanned without
 * midirender stores no length: its first play stores it.)
 */
export const GAME_MIDI_FORMAT_NAMES = new Set([
  'XMIDI', 'DMX MUS', 'HMI MIDI', 'HMP MIDI', 'GMF MIDI', 'KLM',
]);
export const MIDI_FORMAT_NAMES = new Set(['MIDI', 'RIFF MIDI', ...GAME_MIDI_FORMAT_NAMES]);

/**
 * Chip / FM formats rendered server-side (libgme console chiptunes + AdPlug
 * AdLib/OPL).  No per-voice VUMR sidecar exists for them, so they fall back to
 * the FFT spectrum — but they still must pass the VU gate to show it at all.
 * Names mirror metadata.py FORMAT_NAMES.
 */
export const CHIP_FORMAT_NAMES = new Set([
  // libgme console chiptunes
  'NSF', 'NSFe', 'SPC', 'GBS', 'VGM', 'VGZ', 'AY', 'KSS', 'SAP', 'GYM', 'HES',
  // AdPlug AdLib / OPL2 FM
  ...ADLIB_FORMAT_NAMES,
]);

/**
 * UADE/HVL Amiga formats (.ahx / .hvl).  They're listed in TRACKER_FORMAT_NAMES,
 * but openmpt123 can't decode them, so the scanner stores duration 0 and the
 * real length only exists in the server-rendered WAV (uade123 / hvl2wav play to
 * natural end).  Kept SEPARATE from CHIP_FORMAT_NAMES — that set also gates
 * VU/spectrum behaviour these tracker formats must NOT inherit — and used only
 * for the duration backfill/probe below.
 */
export const UADE_FORMAT_NAMES = new Set(['AHX', 'HivelyTracker']);

/**
 * Atari ST + PSF console-rip families (server-rendered; scan stores 0 for
 * SC68 and for untagged PSF rips, so they join the duration probe).  YM and
 * tagged PSF carry REAL scan durations; SNDH defaults to the server cap.
 * The PSF set also holds the other one-tune files the same route renders —
 * S98 register dumps and Farbrausch V2 songs (zxtune123), X68000 MDX songs
 * (mdxrender), SunVox projects (sunvoxrender), MSX MGSDRV songs (kssrender),
 * GoatTracker 2 songs (gt2reloc + sidplayfp), FamiTracker and DefleMask
 * modules (Furnace), C64 Sidplayer songs (sidplayfp), Sawteeth songs
 * (sawteethrender) and the modules xmprender plays
 * (XMP_FORMAT_NAMES); their scan reads the length (a FamiTracker / DefleMask module's is
 * learned from its first render; a Sidplayer song plays for the SID length).
 */
export const ATARI_FORMAT_NAMES = new Set(['SNDH', 'YM', 'SC68']);
export const PSF_FORMAT_NAMES = new Set([
  'PSF', 'PSF2', 'USF', 'GSF', '2SF', 'SSF', 'DSF (Dreamcast)', 'NCSF', 'S98', 'V2M', 'MDX',
  'SunVox', 'MGSDRV', 'GoatTracker', 'FamiTracker', 'DefleMask', 'Furnace', 'C64 Sidplayer',
  'Sawteeth', ...XMP_FORMAT_NAMES, ...ZX_FORMAT_NAMES,
]);

/**
 * Every render-only format whose real duration is learned at render time and
 * backfilled because there's no reliable scan-time length: the chip formats plus
 * UADE/HVL/SC68/PSF.  Gates both the background duration probe and the live
 * row-patch.
 */
export const RENDER_DURATION_FORMAT_NAMES = new Set([
  ...CHIP_FORMAT_NAMES, ...UADE_FORMAT_NAMES, 'SC68', ...PSF_FORMAT_NAMES,
]);

/**
 * The ~175 exotic-Amiga uade formats carry DYNAMIC names from uade's own
 * player list ("TFMX Pro", "SoundMon 2.0", "Jochen Hippel ST", …) — no
 * static set can enumerate them.  Their extractor stamps genre
 * ["Amiga", "Module"], so genre is the reliable signal.
 */
export function isUadeAmigaTrack(t) {
  const g = t && t.genre;
  if (!Array.isArray(g)) return false;
  return g.includes('Amiga') && g.includes('Module');
}

// ── Multi-tune files: wire index ↔ tune number ──────────────────────────────
// ``?subsong=`` (the "wire" index a queue entry carries in ``subsong``) is not
// the tune's number minus one when the file's default tune — its header's start
// song, 1-based — is not tune 1: wire 0 is ALWAYS the default tune, so the bare
// id (no ?subsong) plays it.  With start song s of N tunes:
//   s == 1  → wire w is tune w+1;
//   s != 1  → wire 0 is tune s, wire s-1 is tune 1 (the swap), and every other
//             wire w is tune w+1.
// Every tune has exactly one wire.  The server (renderers, Subsonic tune ids)
// uses the same mapping; a start song outside 1..N counts as 1.
export function subsongStart(start, count) {
  const s = Math.floor(Number(start));
  return (s >= 1 && (!(Number(count) > 0) || s <= Number(count))) ? s : 1;
}
// The 1-based start song a track object carries: the picker's
// ``subsongStart``, the extended info's ``default_track`` (1-based), or a
// scan's ``start_subsong`` (the default tune's 0-based index); else 1.
export function subsongStartOf(t) {
  if (!t) return 1;
  for (const v of [t.subsongStart, t.default_track]) {
    if (Number(v) >= 1) return Math.floor(Number(v));
  }
  const z = t.start_subsong;
  return (Number.isInteger(z) && z >= 0) ? z + 1 : 1;
}
export function subsongWireToTune(wire, start, count) {
  const s = subsongStart(start, count);
  const w = Math.max(0, Math.floor(Number(wire) || 0));
  if (w === 0) return s;
  if (s !== 1 && w === s - 1) return 1;
  return w + 1;
}
export function subsongTuneToWire(tune, start, count) {
  const s = subsongStart(start, count);
  const t = Math.floor(Number(tune));
  if (t === s) return 0;
  if (s !== 1 && t === 1) return s - 1;
  return t - 1;
}

// ── Volume leveling: ReplayGain tags, else the measured loudness ───────────
// A file's own ReplayGain tags level it (Per track / Per album / Auto); a
// track without them is levelled by the loudness the server MEASURED
// (core/loudness.py: EBU R128 of the render or the file) — ``loudness`` on the
// track, ``{tune key: [LUFS, true peak(, sample peak)]}`` — as a track gain of
// LEVELING_REF_LUFS − LUFS dB (ReplayGain 2.0's −18 LUFS reference).  The tune
// key is the render's tune index (``stream.tune_index``): the wire for SID /
// SNDH (0 for a bare play), else the wire, or for a bare play the file's
// default tune (``default_subsong``).
export const LEVELING_REF_LUFS = -18;

export function loudnessTuneKey(t) {
  if (!t) return '0';
  const w = Number.isInteger(t.subsong) && t.subsong >= 0 ? t.subsong : null;
  const fam = String(t.format || '').split('/')[0].trim().toUpperCase();
  if (fam === 'SID' || fam === 'SNDH') return String(w ?? 0);
  if (w !== null) return String(w);
  const d = t.default_subsong;
  return String(Number.isInteger(d) && d >= 0 ? d : 0);
}

function _loudEntry(e) {
  return Array.isArray(e) && e.length >= 2 && e.every((v) => typeof v === 'number' && Number.isFinite(v))
      && e[1] > 0 ? e : null;
}

/** ``[gain dB, peak | null]`` of the track's iTunes Sound Check tag, or null. */
export function soundCheck(t) {
  const g = t ? _rgDb(t.soundcheck_gain) : null;
  if (g === null) return null;
  const p = _rgDb(t.soundcheck_peak);
  return [g, p !== null && p > 0 ? p : null];
}

/** The measured loudness entry of the tune ``t`` plays, or null. */
export function measuredLoudness(t) {
  const m = t && t.loudness;
  if (!m || typeof m !== 'object') return null;
  return _loudEntry(m[loudnessTuneKey(t)]);
}

function _rgDb(val) {
  if (val === null || val === undefined) return null;
  if (typeof val === 'number') return Number.isFinite(val) ? val : null;
  const m = String(val).match(/(-?\d+(\.\d+)?)/);
  return m ? parseFloat(m[1]) : null;
}

/**
 * The linear gain the player's ReplayGain node applies to track ``t``.
 * ``mode``: 'off' | 'track' | 'album' | 'auto' ('auto' = album gain while the
 * queue plays an album in order — ``albumRun`` — else track gain).
 * ``render``: an overloaded float render's 1 / peak (render-status ``peak``),
 * applied with tags or with no gain at all; a measured loudness was taken of
 * that render and its true-peak cap covers it.  ``measured``: an entry learnt
 * this page load, when the track object has none.
 * Tags: the mode's gain, else the other one, each with its OWN peak (else the
 * other peak) as the clip cap 0.99 / peak; without ReplayGain, an iTunes Sound
 * Check gain (``soundcheck_gain`` / ``soundcheck_peak``).  ``useTags`` false
 * (Settings › "Use loudness tags" off): no tag counts, only a measurement.
 * Measured: REF − LUFS, capped at 0.99 / true peak.  Always within −60 …
 * +12 dB (0.001 … 3.98).
 */
export function levelingGain(t, mode, { render = 1, measured = null, albumRun = false,
                                        useTags = true } = {}) {
  const rf = Number.isFinite(render) && render > 0 ? render : 1;
  if (mode === 'off' || !t) return rf;
  const eff = mode === 'auto' ? (albumRun ? 'album' : 'track') : mode;
  const albumDb = useTags ? _rgDb(t.replaygain_album_gain) : null;
  const trackDb = useTags ? _rgDb(t.replaygain_track_gain) : null;
  const albumPeak = useTags ? _rgDb(t.replaygain_album_peak) : null;
  const trackPeak = useTags ? _rgDb(t.replaygain_track_peak) : null;
  let db = null, peak = null, factor = rf;
  if (eff === 'album') {
    if (albumDb !== null) { db = albumDb; peak = albumPeak; }
    else                  { db = trackDb; peak = trackPeak; }
  } else {
    if (trackDb !== null) { db = trackDb; peak = trackPeak; }
    else                  { db = albumDb; peak = albumPeak; }
  }
  if (db !== null && (peak === null || peak === undefined)) {
    peak = trackPeak !== null ? trackPeak : (albumPeak !== null ? albumPeak : null);
  }
  if (db === null && useTags) {
    const sc = soundCheck(t);
    if (sc) {
      db = sc[0];
      // (no peak in the tag: a measurement's true peak caps it)
      const m = sc[1] === null ? (measuredLoudness(t) || _loudEntry(measured)) : null;
      peak = sc[1] !== null ? sc[1] : (m ? m[1] : null);
    }
  }
  if (db === null) {
    const e = measuredLoudness(t) || _loudEntry(measured);
    if (!e) return rf;                   // nothing to level by: unity (but an overloaded render's)
    db = LEVELING_REF_LUFS - e[0];
    peak = e[1];
    factor = 1;
  }
  let linear = Math.pow(10, db / 20);
  if (peak !== null && peak > 0) linear = Math.min(linear, 0.99 / peak);
  linear = Math.max(0.001, Math.min(linear, 3.98));
  const out = linear * factor;
  return Number.isFinite(out) ? out : 1.0;
}

/** Render-only duration semantics, name-based OR genre-based (uade). */
export function isRenderOnlyDuration(t) {
  return !!t && (RENDER_DURATION_FORMAT_NAMES.has(t.format) || isUadeAmigaTrack(t));
}

/**
 * Static tracker / SID / MIDI format names.  Kept here (not in trackinfo.js) so
 * both the info panel and the track list agree on what a "module" is — the
 * surround badge must never disagree with the panel's channel label.
 */
export const MODULE_FORMAT_NAMES = new Set([
  'SID', 'MIDI', 'ProTracker', 'ScreamTracker 3', 'FastTracker 2',
  'Impulse Tracker', 'MultiTracker', 'OctaMED', 'Composer 669',
  'DigiBooster Pro', 'AHX', 'HivelyTracker', 'UltraTracker',
  'ScreamTracker 2', 'Farandole', 'ASYLUM/DMP', 'General DigiMusic',
  'Imago Orpheus', 'Oktalyzer', 'SoundFX', 'Grave Composer', 'DSIK', 'Face The Music',
  'Astroidea XMF', 'Digital Symphony', 'Digital Tracker', 'X-Tracker', 'DSMI Compact', 'Software Visions',
  'Digitrakker', 'Unreal Music', 'Epic MegaGames MASI', 'Galaxy Music System', 'MO3', 'OggMod',
  'OpenMPT MPTM', 'Real Tracker', 'STMIK', 'Poly Tracker', 'ProTracker IFF', 'ChipTracker',
  'C64 Sidplayer', ...XMP_FORMAT_NAMES,
]);

/** Module-family test: static tracker/SID/MIDI names plus the dynamic-name
 *  scene families (uade Amiga exotica, Atari ST, PSF console rips).  These
 *  formats' ``channels`` are synth VOICES, not a speaker layout. */
export function isModuleFamily(t) {
  if (!t) return false;
  return MODULE_FORMAT_NAMES.has(t.format)
      || isUadeAmigaTrack(t)
      || ATARI_FORMAT_NAMES.has(t.format)
      || PSF_FORMAT_NAMES.has(t.format);
}

/**
 * Speaker-layout tag for a REAL multichannel PCM track ("5.1", "7.1", …), or
 * null for mono/stereo AND for every module/chip format (whose ``channels`` are
 * synth voices — an 8-voice .s3m is NOT 7.1).  Single source of truth for the
 * surround badge in both the track list and the info panel; mirrors the panel's
 * long-form ``_fmtChannels`` label (6→5.1, 8→7.1).
 */
// ── Party competitions (Demozoo: scene_party / scene_compo / scene_place) ──
// "1st", "2nd", "3rd", "11th" …
export function ordinal(n) {
  const v = Math.abs(n) % 100;
  const suf = (v >= 11 && v <= 13) ? 'th' : ({ 1: 'st', 2: 'nd', 3: 'rd' })[v % 10] || 'th';
  return `${n}${suf}`;
}
// A track's place in its competition: "2nd of 9", "2nd", or '' (none known).
export function compoPlaceLabel(t) {
  const p = t && t.scene_place;
  if (!Number.isInteger(p) || p < 1) return '';
  const n = t.scene_compo_entries;
  return Number.isInteger(n) && n >= p ? `${ordinal(p)} of ${n}` : ordinal(p);
}
// "Revision 2019 · Oldskool Music · 2nd of 9" (``party: false``: without the
// party — a list that is that party's); '' for a track with no party.
export function compoLabel(t, { party = true } = {}) {
  if (!t || !t.scene_party) return '';
  const parts = [];
  if (party) parts.push(t.scene_party);
  if (t.scene_compo) parts.push(t.scene_compo);
  const place = compoPlaceLabel(t);
  if (place && t.scene_compo) parts.push(place);
  return parts.join(' \u00b7 ');
}

export function surroundLabel(t) {
  if (!t || isModuleFamily(t)) return null;
  const n = t.channels;
  if (!n || n <= 2) return null;
  return { 3: '2.1', 4: '4.0', 6: '5.1', 7: '6.1', 8: '7.1' }[n] || `${n}ch`;
}

/**
 * Containers whose tags core/tagwriter.py (mutagen, easy interface) can
 * actually WRITE: ID3/EasyMP3, EasyMP4, VorbisComment, APEv2.  An
 * ALLOWLIST by extension, not a format-name denylist, because (a) the
 * deny side is unbounded — uade format names are dynamic (see
 * isUadeAmigaTrack) — and (b) the 'AAC' format label is ambiguous:
 * .m4a AAC is writable, raw ADTS .aac is not.  WAV/AIFF/DSD open in
 * mutagen but reject easy keys; modules/SID/SNDH/PSF/GME/AdLib/MIDI
 * aren't loadable by mutagen at all.
 */
export const TAG_WRITABLE_EXTS = new Set([
  '.mp3', '.flac', '.m4a', '.mp4', '.ogg', '.opus', '.wv', '.mpc',
]);

/** True when the tag editor should be offered for *t* — extension the
 *  backend can write, and not an archive member (never writable). The
 *  local-vs-remote check stays with the caller. */
export function canEditTags(t) {
  const p = (t && t.path) || '';
  if (p.includes('::')) return false;
  const m = /\.[^./\\]+$/.exec(p);
  return !!m && TAG_WRITABLE_EXTS.has(m[0].toLowerCase());
}

/**
 * Background duration probe — ask the server to compute the real length of any
 * render-only tracks in *tracks* that still carry a default-duration placeholder
 * (AdLib/IMF at 180s, and GME chiptunes — NSF/SPC/GBS/… — at the server's
 * sid_default_duration), so any view can show it without the user playing each
 * tune.  AdLib placeholders are recognised client-side; GME rows are handed to
 * the server which renders only genuine placeholders.  The server renders once
 * (throwaway) and persists the result, so it's a one-time cost; each track id is
 * requested at most once per session (shared across the desktop library, the
 * playlist editor and mobile).  Resolves to ``{track_id: seconds}``; the caller
 * patches its own rows + cached track objects.
 */
const _durProbed = new Set();      // attempted (success OR fail) — don't re-fetch
const _durKnown = new Map();       // id -> real seconds (successful), shared across views
export async function probeAdlibDurations(tracks) {
  const result = {};
  const ids = [];
  const seen = new Set();
  for (const t of (tracks || [])) {
    if (!t || !t.id || seen.has(t.id)) continue;
    seen.add(t.id);
    if (!isRenderOnlyDuration(t)) continue; // AdLib + GME + UADE/HVL + Amiga + SC68/PSF
    const cur = (+t.duration) || 0;
    // AdLib stores a 180s placeholder we can recognise client-side, so skip AdLib
    // rows that already carry a real length.  GME chiptunes store the server's
    // sid_default_duration (unknown to the client), so we let the SERVER gate them:
    // it renders only true placeholders and returns already-real lengths cheaply.
    if (ADLIB_FORMAT_NAMES.has(t.format) && !(cur === 0 || Math.abs(cur - 180) < 0.5)) continue;
    // UADE/Amiga/SC68/PSF store 0 until rendered — any row with a real length
    // is already done; only probe the still-0 ones.
    if ((UADE_FORMAT_NAMES.has(t.format) || isUadeAmigaTrack(t)
         || t.format === 'SC68' || PSF_FORMAT_NAMES.has(t.format)) && cur > 0) continue;
    if (_durKnown.has(t.id)) { result[t.id] = _durKnown.get(t.id); continue; }  // another view already probed it
    if (_durProbed.has(t.id)) continue;                        // attempted (maybe undecodable) — don't hammer
    _durProbed.add(t.id);
    ids.push(t.id);
  }
  if (ids.length) {
    try {
      const res = await fetch('/api/stream/probe-durations', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ track_ids: ids }),
      });
      if (res.ok) {
        const map = await res.json();
        for (const id in map) {
          const sec = map[id];
          if (sec > 0) { _durKnown.set(id, sec); result[id] = sec; }
        }
        // An open Track Info of one of these tracks takes its length too.
        document.dispatchEvent(new CustomEvent('soniqboom:durations-probed',
          { detail: { durations: map } }));
      } else {
        ids.forEach(id => _durProbed.delete(id));              // allow retry
      }
    } catch (_) {
      ids.forEach(id => _durProbed.delete(id));                // network error
    }
  }
  return result;
}

/** File extension fallback list (lower-case, no dot). */
const TRACKER_EXTS = new Set([
  'mod', 's3m', 'xm', 'it', 'mtm', 'med', 'oct', '669',
  'dbm', 'ahx', 'hvl', 'ult', 'stm', 'far', 'amf',
  'gdm', 'imf', 'okt', 'sfx', 'wow', 'dsm', 'ftm',
]);

/**
 * Return the format-appropriate placeholder emoji for a track with no art.
 *
 *   🕹️  SID / PSID         (C64 chiptune)
 *   🎼  MIDI               (MIDI music)
 *   💾  Tracker / module   (MOD, S3M, XM, IT …)
 *   🎵  FLAC               (lossless, compressed)
 *   🎧  ALAC               (Apple Lossless)
 *   💿  WAV / AIFF         (uncompressed PCM)
 *   📀  DSD / DSF / DFF    (high-resolution 1-bit audio — SACD-derived)
 *   🔊  Everything else    (MP3, OGG, Opus, AAC …)
 */
export function artPlaceholderEmoji(track) {
  // Memoize on the track object — a track's format/path are immutable per id,
  // so the emoji never changes once computed.  This kills the ~9-branch +
  // ``.split('.')`` recompute that otherwise ran for every visible row on
  // every virtual-scroll frame.  Stored non-enumerable so it never leaks into
  // ``JSON.stringify`` / ``{...track}`` clones (a clone is a cache miss → it
  // simply recomputes, which is correct).
  if (track && track._phEmoji) return track._phEmoji;
  const emoji = _computeArtPlaceholderEmoji(track);
  if (track) {
    try {
      Object.defineProperty(track, '_phEmoji', {
        value: emoji, enumerable: false, configurable: true, writable: true,
      });
    } catch (_) { /* frozen/sealed track object — skip caching */ }
  }
  return emoji;
}

function _computeArtPlaceholderEmoji(track) {
  const fmt   = track?.format || '';     // raw mutagen format name — see metadata.py FORMAT_NAMES
  const fmtUp = fmt.toUpperCase();

  // SID / PSID
  if (fmtUp === 'SID' || fmtUp === 'PSID') return '\u{1F579}\uFE0F'; // 🕹️

  // MIDI (and the game MIDI formats)
  if (fmtUp === 'MID' || MIDI_FORMAT_NAMES.has(fmt)) return '\u{1F3BC}'; // 🎼

  // Tracker — primary check via mutagen format name (exact, case-sensitive)
  if (TRACKER_FORMAT_NAMES.has(fmt)) return '\u{1F4BE}';              // 💾

  // Exotic Amiga (uade: TFMX / Future Composer / SidMon / … — dynamic
  // names, genre-keyed) share the tracker floppy.
  if (isUadeAmigaTrack(track)) return '\u{1F4BE}';                    // 💾

  // Atari ST + PSF console rips
  if (ATARI_FORMAT_NAMES.has(fmt)) return '\u{1F579}\uFE0F';          // 🕹️
  if (fmt === 'V2M') return '\u{1F3B9}';                              // 🎹 (a software synth)
  if (fmt === 'SunVox') return '\u{1F39B}\uFE0F';                    // 🎛️ (a modular synth)
  if (PSF_FORMAT_NAMES.has(fmt)) return '\u{1F3AE}';                  // 🎮

  // Tracker — fallback: check file extension
  const ext = ((track?.path || '').split('.').pop() || '').toLowerCase();
  if (TRACKER_EXTS.has(ext)) return '\u{1F4BE}';                      // 💾

  // FLAC — lossless compressed
  if (fmtUp === 'FLAC') return '\u{1F3B5}';                           // 🎵

  // ALAC — Apple Lossless (stored as "ALAC" by metadata.py)
  if (fmtUp === 'ALAC') return '\u{1F3A7}';                           // 🎧

  // WAV / AIFF — uncompressed PCM
  if (fmtUp === 'WAV' || fmtUp === 'WAVE' || fmtUp === 'AIFF') return '\u{1F4BF}'; // 💿

  // DSD / DSF / DFF — high-resolution 1-bit audio (SACD-derived).  The
  // DVD-disc glyph (📀) pairs visually with 💿 used for WAV/AIFF so the
  // two physical-medium PCM/DSD formats land near each other, and reads
  // as "some kind of disc" even to users who don't know what DSD is.
  if (fmtUp === 'DSD' || fmtUp.startsWith('DSD')
      || fmtUp === 'DSF' || fmtUp === 'DFF') return '\u{1F4C0}'; // 📀

  return '\u{1F50A}'; // 🔊 default (MP3, OGG, Opus, AAC, WavPack …)
}


// ── Scroll within one box ───────────────────────────────────────────────────
/**
 * Bring ``el`` into view by scrolling its nearest scrolling ancestor only
 * (``overflow-y`` auto / scroll, with something to scroll).  Unlike
 * ``el.scrollIntoView()``, no other ancestor moves: a dialog whose body
 * scrolls keeps its header in place (``scrollIntoView`` also scrolled the
 * clipped dialog box itself, taking the header and its close button out of
 * view).  ``block``: 'start' | 'center' | 'nearest' (the default: only as far
 * as needed).  ``smooth``: animated, unless reduced motion is asked for.
 * Returns the box scrolled, or null (none, or already in view).
 */
export function scrollIntoScroller(el, { block = 'nearest', smooth = false } = {}) {
  if (!el || !el.isConnected) return null;
  let box = el.parentElement;
  while (box && box !== document.body && box !== document.documentElement) {
    const oy = getComputedStyle(box).overflowY;
    if ((oy === 'auto' || oy === 'scroll') && box.scrollHeight > box.clientHeight) break;
    box = box.parentElement;
  }
  if (!box || box === document.body || box === document.documentElement) return null;
  const b = box.getBoundingClientRect();
  const r = el.getBoundingClientRect();
  const viewTop = b.top + box.clientTop;                 // the box's content edge on screen
  const at = r.top - viewTop + box.scrollTop;            // el's offset in the box's content
  let to;
  if (block === 'start') to = at;
  else if (block === 'center') to = at - (box.clientHeight - r.height) / 2;
  else if (r.top < viewTop) to = at;
  else if (r.bottom > viewTop + box.clientHeight) to = at + r.height - box.clientHeight;
  else return null;
  const reduce = typeof matchMedia === 'function' && matchMedia('(prefers-reduced-motion: reduce)').matches;
  box.scrollTo({ top: Math.max(0, Math.round(to)), behavior: smooth && !reduce ? 'smooth' : 'auto' });
  return box;
}


// ── Focus trap ──────────────────────────────────────────────────────────────
/**
 * Trap focus inside ``rootEl`` — used by modal overlays (auth, trackinfo,
 * playlist edit, etc.) so Tab / Shift+Tab cycle within the modal instead
 * of leaking back into the dimmed app underneath.
 *
 * Returns a ``release()`` callback that detaches the listener.  Callers
 * are responsible for invoking ``release()`` on close, AND for restoring
 * focus to wherever the user was before the modal opened (capture
 * ``document.activeElement`` before invoking ``trapFocus`` — see the
 * auth + admin modules for the WCAG 2.4.3 restore pattern).
 *
 * Example:
 *
 *   const prevFocus = document.activeElement;
 *   modal.classList.remove('hidden');
 *   const release = trapFocus(modal);
 *   modal.querySelector('input').focus();
 *   // ...later, on close:
 *   release();
 *   prevFocus?.focus?.();
 *
 * @param {HTMLElement} rootEl
 * @returns {() => void} release callback
 */
export function trapFocus(rootEl, extra = null) {
  if (!rootEl) return () => {};
  const FOCUSABLE_SELECTOR = (
    'a[href], button:not([disabled]), '
    + 'input:not([disabled]):not([type="hidden"]), '
    + 'select:not([disabled]), textarea:not([disabled]), '
    + 'details > summary, '
    + '[tabindex]:not([tabindex="-1"])'
  );
  if (typeof extra === 'function') {
    // ``extra()``: more elements in the cycle after the root's (a toast's
    // buttons while a dialog is open — they sit outside the root, whose own
    // listener never sees a Tab pressed in them: listen on the document, in
    // the capture phase).  Focus is never moved into them by itself.
    const shown = (el) => el && el.isConnected && !el.disabled && !el.closest('[hidden]')
      && el.offsetParent !== null;
    const _onDocKey = (e) => {
      if (e.key !== 'Tab') return;
      const more = (extra() || []).filter(shown);
      const ae = document.activeElement;
      if (!rootEl.contains(ae) && !more.includes(ae)) return;
      // (a key out of the Tab order — tabindex -1, a roving list's other keys
      // — is no stop: Tab leaves such a list in one step)
      const all = [...rootEl.querySelectorAll(FOCUSABLE_SELECTOR)].filter(
        (el) => !el.closest('[hidden]') && el.offsetParent !== null && el.getAttribute('tabindex') !== '-1').concat(more);
      if (!all.length) return;
      const i = all.indexOf(ae);
      const n = all.length;
      if (i < 0) {
        if (!rootEl.contains(ae)) return;   // (an element of its own: the browser's order)
        // focus on a key out of the Tab order: on from where it sits
        const nx = all.findIndex((el) => ae.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING);
        e.preventDefault();
        all[e.shiftKey ? (nx < 0 ? n - 1 : (nx - 1 + n) % n) : (nx < 0 ? 0 : nx)].focus();
        return;
      }
      e.preventDefault();
      all[(i + (e.shiftKey ? n - 1 : 1)) % n].focus();
    };
    document.addEventListener('keydown', _onDocKey, true);
    return () => document.removeEventListener('keydown', _onDocKey, true);
  }
  const _onKey = (e) => {
    if (e.key !== 'Tab') return;
    // Re-query every time — modal content can change while open (e.g.
    // the auth overlay toggles a display-name field, the password
    // dialog hides the "current password" row in set mode).
    const focusables = rootEl.querySelectorAll(FOCUSABLE_SELECTOR);
    // Filter to visibly-rendered nodes only (skip ``hidden`` ancestors).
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
  };
  rootEl.addEventListener('keydown', _onKey);
  return () => rootEl.removeEventListener('keydown', _onKey);
}


// ``/api/art/{id}`` (as the scanner stores in ``cover_art``, optionally with
// ``?size=…&…``) → ``/api/art/{id}/{size}.jpg?…`` — the same response, at a
// path a reverse proxy's security tool (CrowdSec) counts as a static file
// rather than as crawling (GitHub #40).  Anything else is returned as is.
// ``size``: the size when ``u`` names none (``artTier``); default ``sm``.
export function staticArtUrl(u, size) {
  if (typeof u !== 'string') return u;
  const m = /^((?:https?:\/\/[^/]+)?\/api\/art\/)([^/?#]+)(?:\?([^#]*))?$/.exec(u);
  if (!m) return u;
  const qs = new URLSearchParams(m[3] || '');
  size = qs.get('size') || size || 'sm';
  qs.delete('size');
  const rest = qs.toString();
  return `${m[1]}${m[2]}/${size}.jpg${rest ? `?${rest}` : ''}`;
}

// The cover size for a picture drawn ``cssPx`` CSS pixels square: ``xs`` (64
// device pixels on its shorter side, about a fifth of ``sm``'s bytes) when the
// screen draws it with at most that many — a 28 px list row up to a device
// pixel ratio of 2.28, the 32 px search preview up to 2 — else ``sm`` (200).
// ``dpr`` changes with the browser zoom and the screen the window is on.
export const XS_ART_PX = 64;
export function artTier(cssPx, dpr = (typeof window !== 'undefined' && window.devicePixelRatio) || 1) {
  return cssPx * dpr <= XS_ART_PX ? 'xs' : 'sm';
}

// ── Lyrics (LRC) ───────────────────────────────────────────────────────────
// LRC ID tags ([ar:…], [ti:…], [offset:…] …) are not lyrics.
const _LRC_ID_TAG = /^\[(ar|ti|al|au|by|re|ve|ver|tool|la|id|key|length|offset|#)\s*:.*\]\s*$/i;
const _LRC_OFFSET = /^\[offset\s*:\s*([+-]?\d+)\s*\]\s*$/i;

/**
 * Parse LRC format into structured lines.
 * Input: "[00:12.34] Some lyrics line\n[00:16.00] Next line"
 * Returns: [{ time: 12.34, text: "Some lyrics line" }, ...] in file order;
 * a line without a time (not an ID tag) comes back with time null.
 */
export function parseLRC(raw) {
  const lines = [];
  const re = /^\[(\d{1,2}):(\d{2})[.:](\d{2,3})\]\s*(.*)/;
  // [offset:+n] (ms): a positive offset shows every line n ms sooner.
  const off = raw.split('\n').map(l => l.trim().match(_LRC_OFFSET)).find(Boolean);
  const shift = off ? parseInt(off[1], 10) / 1000 : 0;
  for (const line of raw.split('\n')) {
    const m = line.match(re);
    if (m) {
      const mins = parseInt(m[1], 10);
      const secs = parseInt(m[2], 10);
      const ms   = m[3].length === 2 ? parseInt(m[3], 10) * 10 : parseInt(m[3], 10);
      lines.push({ time: Math.max(0, mins * 60 + secs + ms / 1000 - shift), text: m[4] });
    } else if (line.trim() && !_LRC_ID_TAG.test(line.trim())) {
      lines.push({ time: null, text: line.trim() });
    }
  }
  return lines;
}

// ── HTML escape / duration text ──────────────────────────────────────────────
const _ESC = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

/** Text → safe HTML text or quoted attribute value (``& < > " '``);
 *  null / undefined → ''.  For HTML only: not for a URL, a selector or a
 *  ``textContent``. */
export function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, (c) => _ESC[c]);
}

/** Seconds → "3:07" (``hours``: "1:02:05" from an hour up).  An unknown
 *  length (0, null, NaN, ±Infinity or below 0) → ``empty`` ('' unless given:
 *  '—' for a table cell, '0:00' for a clock). */
export function fmtDur(sec, { empty = '', hours = false } = {}) {
  if (!sec || !isFinite(sec) || sec < 0) return empty;
  const h = hours ? Math.floor(sec / 3600) : 0;
  const m = Math.floor((h ? sec % 3600 : sec) / 60);
  const ss = Math.floor(sec % 60).toString().padStart(2, '0');
  return h ? `${h}:${m.toString().padStart(2, '0')}:${ss}` : `${m}:${ss}`;
}

// The toast host's live regions are in the page from the start (P10): a
// region made in the same task as its first toast's words is often not read
// out.  (Here at the end: everything the host's docking uses is defined.)
function _toastHostAtLoad() {
  try { _ensureToastHost(); } catch (_) { /* made at the first toast, then */ }
}
if (typeof document !== 'undefined' && typeof document.readyState === 'string') {
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', _toastHostAtLoad, { once: true });
  else _toastHostAtLoad();
}
