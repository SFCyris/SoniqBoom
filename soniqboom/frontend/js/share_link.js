// SPDX-FileCopyrightText: 2026 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * share_link.js — public share links from the signed-in pages (desktop and
 * phone).  Small on purpose: the desktop's dialog and the share lists load on
 * first use (share_dialog.js).
 *
 *   sharingOn()          Settings › Services › Public share links (ui-config's
 *                        ``sharing``; the phone asks for it once)
 *   canShare()           sharing is on and this account may share (admin / edit)
 *   shareItems(track)    the item the API takes for a row: its id, and its tune
 *                        when the row is one tune of a multi-tune file
 *   createShare(body)    POST /api/shares → the share (``url`` …); throws an
 *                        Error with the server's reason
 *   copyText(text)       the clipboard (a hidden textarea where it is refused)
 *   embedCode(url, title, tall)  the <iframe> snippet of a link's embed
 *   openShareDialog(items, opts) the desktop dialog (share_dialog.js)
 *   quickShare(items, title)     the phone: a link with the defaults (30 days),
 *                        handed to the system share sheet, else copied
 */
import { Auth } from './auth.js';
import { Toast } from './utils.js';

let _fetched = null;            // the phone: ui-config's flag, once
let _asked = false;

function _ask() {
  if (_asked) return;
  _asked = true;
  fetch('/api/ui-config', { credentials: 'same-origin' })
    .then((r) => (r.ok ? r.json() : null))
    .then((c) => { if (c) _fetched = !!c.sharing; })
    .catch(() => {});
}

// The phone page has no ui-config of its own at hand: ask at once, so the
// first track sheet already knows (the desktop's app.js reads it at start).
if (typeof location !== 'undefined' && /^\/m(\/|$)/.test(location.pathname || '')) _ask();

export function sharingOn() {
  const cfg = typeof window !== 'undefined' ? window.__sbConfig : null;
  if (cfg && typeof cfg.sharing === 'boolean') return cfg.sharing;
  if (_fetched === null) _ask();
  return !!_fetched;
}

/** Settings › Services switched it: this page follows at once. */
export function setSharingOn(on) {
  _fetched = !!on;
  if (typeof window !== 'undefined' && window.__sbConfig) {
    window.__sbConfig = { ...window.__sbConfig, sharing: !!on };
  }
  try { document.dispatchEvent(new CustomEvent('sb:sharing', { detail: { on: !!on } })); } catch (_) {}
}

export function canShare() {
  let role = null;
  try { role = Auth.user && Auth.user.role; } catch (_) { role = null; }
  return sharingOn() && (role === 'admin' || role === 'edit');
}

export function shareItems(track) {
  if (!track || !track.id) return null;
  return (Number.isInteger(track.subsong) && track.subsong >= 0)
    ? { id: track.id, subsong: track.subsong } : track.id;
}

export async function createShare(body) {
  const r = await fetch('/api/shares', {
    method: 'POST', credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  let j = null;
  try { j = await r.json(); } catch (_) { j = null; }
  if (!r.ok) {
    const why = j && typeof j.detail === 'string' ? j.detail
      : r.status === 404 ? 'Sharing is turned off on this server.' : `HTTP ${r.status}`;
    throw new Error(why);
  }
  return j;
}

export async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch (_) {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0';
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try { ok = document.execCommand('copy'); } catch (_) { ok = false; }
    ta.remove();
    return ok;
  }
}

function _escAttr(s) {
  return String(s).replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

export function embedCode(url, title, tall = false) {
  return `<iframe src="${_escAttr(url)}/embed" width="100%" height="${tall ? 340 : 176}" `
    + 'style="border:0;max-width:560px" allow="autoplay; encrypted-media" loading="lazy" '
    + `title="${_escAttr('SoniqBoom player: ' + (title || 'shared music'))}"></iframe>`;
}

export function openShareDialog(items, opts = {}) {
  return import('./share_dialog.js').then((m) => m.openShareDialog(items, opts));
}

export async function quickShare(items, title) {
  let sh;
  try {
    sh = await createShare({ items });
  } catch (err) {
    Toast.error(`Couldn’t make a link: ${err.message}`);
    return null;
  }
  const url = sh.url;
  if (navigator.share) {
    try {
      await navigator.share({ title: title || 'Shared music', url });
      return sh;
    } catch (err) {
      if (err && err.name === 'AbortError') return sh;   // (the sheet was closed: the link stays)
    }
  }
  if (await copyText(url)) Toast.ok('Link copied — it plays for 30 days.');
  else Toast.info(url);
  return sh;
}
