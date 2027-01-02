// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * share_dialog.js — the desktop's "Share…" dialog and the share-link lists
 * (loaded on first use by share_link.js and admin.js).
 *
 *   openShareDialog(items, { title, playlistId, returnFocus })
 *       expiry (1 day … 1 year, never; 30 days first), a note, "Allow
 *       download", "Show my name", the page's look (Retro hi-fi — chosen
 *       first — or Modern: LOOKS); Create link → the link with Copy link,
 *       Copy embed code and Open.  ``items``: ids or {id, subsong}; or a
 *       playlist (``playlistId``: its tracks as they are now).  Built on the
 *       shared pl-modal styles (Modern and Retro).
 *   mountSharesList(host, { all })
 *       the signed-in user's links (Settings › Account) —
 *       ``all``: every user's, with the owner (Settings › Users, admins) —
 *       with visits, expiry, Copy link and Revoke (asks again).  A server
 *       with sharing off answers 404: the host is hidden.  Returns refresh().
 *   openServiceOffDialog(service, { returnFocus })
 *       an admin chose "Share a link…" / "Make a channel…" while Public share
 *       links / Channels is off: what it does, and a button to the switch in
 *       Settings › Services (SERVICE_OFF).  ``returnFocus``: where
 *       focus goes on close when the element it was opened from is gone or
 *       hidden (a menu item).
 */
import { trapFocus } from './utils.js';
import { fillWithSettingsLinks } from './settings_open.js';
import { copyText, createShare, embedCode } from './share_link.js';

// The share page's looks (core/shares.py LOOKS): the first is the default.
export const LOOKS = [['retro', 'Retro hi-fi'], ['modern', 'Modern']];

const EXPIRY = [
  [86400, '1 day'], [7 * 86400, '7 days'], [30 * 86400, '30 days'],
  [90 * 86400, '90 days'], [365 * 86400, '1 year'], [0, 'Never'],
];

function el(tag, attrs = {}, text) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === 'class') e.className = v;
    else if (k === 'style') e.style.cssText = v;
    else e.setAttribute(k, v);
  }
  if (text != null) e.textContent = text;
  return e;
}

// Focus back where the dialog was opened from — or, when that is gone or
// hidden (a menu item: the menu closed as the dialog opened), ``fallback``.
function _refocus(opener, fallback) {
  const ok = (e) => e && e !== document.body && e.isConnected && e.focus && !e.closest('[hidden]')
    && e.getClientRects().length > 0;
  const to = ok(opener) ? opener : ok(fallback) ? fallback : null;
  try { if (to) to.focus(); } catch (_) {}
}

export function fmtWhen(ts) {
  if (!ts) return 'never';
  try { return new Date(ts * 1000).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' }); }
  catch (_) { return '—'; }
}

let _open = null;

export function openShareDialog(items, { title = '', playlistId = null, returnFocus = null } = {}) {
  if (_open) _open();
  const opener = document.activeElement;
  const backdrop = el('div', { class: 'pl-modal-backdrop', id: 'share-dialog' });
  const dialog = el('div', { class: 'pl-modal-dialog share-dialog', role: 'dialog', 'aria-modal': 'true',
                             'aria-labelledby': 'share-dlg-title', style: 'width:min(440px, 92vw)' });
  const head = playlistId ? `Share the playlist “${title || 'playlist'}”`
    : (Array.isArray(items) && items.length > 1) ? `Share ${items.length} tracks`
    : `Share “${title || 'track'}”`;
  const hint = 'color:var(--text2,#bbb);font-size:12px;margin:2px 0 10px;line-height:1.4';
  const row = 'display:flex;align-items:center;justify-content:space-between;gap:12px;margin:10px 0 0;font-size:13px';
  dialog.append(
    el('div', { class: 'pl-modal-title', id: 'share-dlg-title' }, head),
    fillWithSettingsLinks(el('div', { style: hint }), ['Anyone with the link can listen in a browser — no account needed — until it expires or you revoke it. Your links are listed under ',
      { text: 'Settings › Account', page: 'account', anchor: 'my-shares-title' }, '.']),
  );
  const form = el('div', { class: 'share-dlg-form' });
  const expLbl = el('label', { style: row, for: 'share-dlg-exp' }, 'Link works for');
  const exp = el('select', { id: 'share-dlg-exp', class: 'pl-modal-input', style: 'width:130px;margin:0' });
  for (const [v, l] of EXPIRY) {
    const o = el('option', { value: String(v) }, l);
    if (v === 30 * 86400) o.selected = true;
    exp.append(o);
  }
  expLbl.append(exp);
  const descLbl = el('label', { for: 'share-dlg-desc', style: 'display:block;margin:12px 0 4px;font-size:13px' }, 'Note shown with the music (optional)');
  const desc = el('textarea', { id: 'share-dlg-desc', class: 'pl-modal-input', maxlength: '500', rows: '2',
                                style: 'width:100%;resize:vertical;margin:0;font:inherit' });
  const dlLbl = el('label', { style: row, for: 'share-dlg-dl' }, 'Allow download of the original file');
  const dl = el('input', { id: 'share-dlg-dl', type: 'checkbox' });
  dlLbl.append(dl);
  const ownLbl = el('label', { style: row, for: 'share-dlg-own' }, 'Show my name on the page');
  const own = el('input', { id: 'share-dlg-own', type: 'checkbox' });
  ownLbl.append(own);
  // The page's and the embed's look: a radio group, Retro hi-fi first and chosen
  const lookSet = el('div', { role: 'radiogroup', 'aria-labelledby': 'share-dlg-look-l', class: 'share-dlg-look', style: row });
  const lookL = el('span', { id: 'share-dlg-look-l' }, 'Look of the page');
  const lookOpts = el('span', { style: 'display:inline-flex;gap:14px;flex-wrap:wrap;justify-content:flex-end' });
  for (const [v, l] of LOOKS) {
    const id = `share-dlg-look-${v}`;
    const r = el('input', { id, type: 'radio', name: 'share-dlg-look', value: v });
    if (v === LOOKS[0][0]) r.checked = true;
    const lab = el('label', { for: id, style: 'display:inline-flex;align-items:center;gap:5px;cursor:pointer' });
    lab.append(r, document.createTextNode(l));
    lookOpts.append(lab);
  }
  lookSet.append(lookL, lookOpts);
  const dlHint = el('div', { style: 'color:var(--text2,#bbb);font-size:11px;margin:2px 0 0;line-height:1.35' },
    'Off only hides the Download button. For MP3, FLAC, Ogg, Opus, WAV and AAC (ALAC in Safari) the listener\u2019s browser receives the original file to play it, tags and embedded cover included; SID, modules and other rendered formats send rendered audio, not the file. A single tune of a multi-tune file never offers the file.');
  form.append(expLbl, descLbl, desc, dlLbl, dlHint, ownLbl, lookSet);

  const out = el('div', { class: 'share-dlg-out', hidden: '' });
  const linkLbl = el('label', { for: 'share-dlg-url', style: 'display:block;margin:12px 0 4px;font-size:13px' }, 'Link');
  const url = el('input', { id: 'share-dlg-url', class: 'pl-modal-input', readonly: '', spellcheck: 'false',
                            style: 'width:100%;margin:0;font-family:ui-monospace,SF Mono,Menlo,monospace;font-size:12px' });
  const outBtns = el('div', { style: 'display:flex;flex-wrap:wrap;gap:8px;margin-top:8px' });
  const copyLink = el('button', { type: 'button', class: 'pl-modal-btn pl-modal-cancel' }, 'Copy link');
  const copyEmbed = el('button', { type: 'button', class: 'pl-modal-btn pl-modal-cancel' }, 'Copy embed code');
  const openA = el('a', { class: 'pl-modal-btn pl-modal-cancel', target: '_blank', rel: 'noopener', style: 'text-decoration:none;display:inline-flex;align-items:center' }, 'Open ↗');
  outBtns.append(copyLink, copyEmbed, openA);
  out.append(linkLbl, url, outBtns);

  const msg = el('div', { class: 'share-dlg-msg', role: 'status', 'aria-live': 'polite', style: 'min-height:1.2em;margin-top:10px;font-size:12px' });
  const actions = el('div', { class: 'pl-modal-actions' });
  const cancel = el('button', { type: 'button', class: 'pl-modal-btn pl-modal-cancel' }, 'Cancel');
  const ok = el('button', { type: 'button', class: 'pl-modal-btn pl-modal-ok' }, 'Create link');
  actions.append(cancel, ok);
  dialog.append(form, out, msg, actions);
  backdrop.append(dialog);
  document.body.append(backdrop);
  const untrap = trapFocus(dialog);
  const close = () => {
    untrap();
    backdrop.remove();
    document.removeEventListener('keydown', onKey, true);
    _open = null;
    _refocus(opener, returnFocus);
  };
  _open = close;
  const onKey = (e) => {
    if (e.key === 'Escape') { e.stopPropagation(); e.preventDefault(); close(); }
  };
  document.addEventListener('keydown', onKey, true);
  backdrop.addEventListener('click', (e) => { if (e.target === backdrop) close(); });
  // (the Settings link: the dialog closes, Settings opens — settings_open.js)
  dialog.addEventListener('click', (e) => { if (e.target instanceof Element && e.target.closest('.settings-link')) close(); });
  cancel.addEventListener('click', close);
  let made = null;
  const say = (t, kind = '') => { msg.textContent = t; msg.style.color = kind === 'err' ? 'var(--state-error,#ff6b6b)' : ''; };
  ok.addEventListener('click', async () => {
    if (made) { close(); return; }
    ok.disabled = true;
    say('Making the link…');
    const body = {
      description: desc.value.trim(),
      expires_in: Number(exp.value),
      allow_download: dl.checked,
      show_owner: own.checked,
      look: chosenLook(lookSet),
    };
    if (playlistId) body.playlist_id = playlistId; else body.items = items;
    try {
      made = await createShare(body);
    } catch (err) {
      say(`Couldn’t make a link: ${err.message}`, 'err');
      ok.disabled = false;
      return;
    }
    form.hidden = true;
    out.hidden = false;
    url.value = made.url;
    openA.href = made.url;
    ok.textContent = 'Done';
    ok.disabled = false;
    cancel.hidden = true;
    say(made.expires ? `The link works until ${fmtWhen(made.expires)}.` : 'The link works until you revoke it.');
    url.focus();
    url.select();
    document.dispatchEvent(new CustomEvent('sb:shares-changed'));
  });
  copyLink.addEventListener('click', async () => {
    say((await copyText(url.value)) ? 'Link copied.' : 'Copy it from the field above.');
  });
  copyEmbed.addEventListener('click', async () => {
    const tall = !!playlistId || (Array.isArray(items) && items.length > 1);
    say((await copyText(embedCode(url.value, made ? made.title : title, tall)))
      ? 'Embed code copied — paste it into a web page.' : 'Copying was refused by the browser.');
  });
  exp.focus();
  return close;
}

// "Share a link…" / "Make a channel…" while the service is off (an admin's
// menu only): what the entry does and where its switch is.
export const SERVICE_OFF = {
  sharing: {
    title: 'Public share links are off',
    text: 'A share link lets anyone with its address listen in a browser, without an account, and gives an embed code for web pages. Turn on Public share links under Settings › Services, then choose Share a link… again.',
  },
  channels: {
    title: 'Channels are off',
    text: 'A channel plays a playlist round the clock as an internet-radio stream: anyone with its URL can listen in VLC, a network player or a browser. Turn on Channels under Settings › Services, then choose Make a channel… again.',
  },
};

/** Settings › Services, with the service's switch scrolled into view and
 *  focused once the services list is there (``sb:open-settings``: app.js
 *  opens Settings; admin.js waits for the switch). */
export function openServiceSwitch(service) {
  document.dispatchEvent(new CustomEvent('sb:open-settings', {
    detail: { page: 'services', anchor: `svc-toggle-${service}` } }));
  return true;
}

export function openServiceOffDialog(service, { returnFocus = null } = {}) {
  const what = SERVICE_OFF[service];
  if (!what) return null;
  if (_open) _open();
  const opener = document.activeElement;
  const backdrop = el('div', { class: 'pl-modal-backdrop', id: 'service-off-dialog' });
  const dialog = el('div', { class: 'pl-modal-dialog', role: 'dialog', 'aria-modal': 'true',
                             'aria-labelledby': 'svc-off-title', 'aria-describedby': 'svc-off-text',
                             style: 'width:min(420px, 92vw)' });
  const actions = el('div', { class: 'pl-modal-actions' });
  const cancel = el('button', { type: 'button', class: 'pl-modal-btn pl-modal-cancel' }, 'Close');
  const go = el('button', { type: 'button', class: 'pl-modal-btn pl-modal-ok' }, 'Open Services settings');
  actions.append(cancel, go);
  dialog.append(
    el('div', { class: 'pl-modal-title', id: 'svc-off-title' }, what.title),
    el('p', { id: 'svc-off-text', style: 'color:var(--text1,#ccc);font-size:13px;line-height:1.45;margin:4px 0 14px' }, what.text),
    actions,
  );
  backdrop.append(dialog);
  document.body.append(backdrop);
  const untrap = trapFocus(dialog);
  const onKey = (e) => {
    if (e.key === 'Escape') { e.stopPropagation(); e.preventDefault(); close(); }
  };
  const close = (refocus = true) => {
    untrap();
    backdrop.remove();
    document.removeEventListener('keydown', onKey, true);
    _open = null;
    if (refocus) _refocus(opener, returnFocus);
  };
  _open = close;
  document.addEventListener('keydown', onKey, true);
  backdrop.addEventListener('click', (e) => { if (e.target === backdrop) close(); });
  cancel.addEventListener('click', () => close());
  go.addEventListener('click', () => { close(false); openServiceSwitch(service); });
  go.focus();
  return close;
}

/** The look a dialog's radio group says (the default when none is checked). */
export function chosenLook(group) {
  const r = group ? [...group.querySelectorAll('input[type="radio"]')].find((x) => x.checked) : null;
  return r && LOOKS.some(([v]) => v === r.value) ? r.value : LOOKS[0][0];
}

export function mountSharesList(host, { all = false } = {}) {
  if (!host) return null;
  host.replaceChildren();
  const head = el('div', { style: 'font-size:13px;font-weight:600;margin-bottom:4px', role: 'heading', 'aria-level': all ? '4' : '3' }, all ? 'Share links of all users' : 'Share links');
  if (host.id) head.id = `${host.id}-title`;      // (a link to the list lands here: share dialog)
  const hint = el('div', { class: 'admin-hint', style: 'font-size:11px;margin-bottom:8px' },
    all ? 'Every public link on this server. Revoking one stops it at once, also for a listener in the middle of a track.'
      : 'Links you made with “Share a link…”. Anyone with a link can listen without an account until it expires; revoke one to stop it at once.');
  const list = el('div', { class: 'share-list', role: 'list', style: 'display:flex;flex-direction:column;gap:6px;margin-bottom:6px' });
  const empty = el('div', { class: 'admin-hint', style: 'font-size:11px' }, 'No share links yet.');
  const msg = el('div', { class: 'admin-msg', role: 'status', 'aria-live': 'polite', style: 'display:none' });
  const offNote = el('div', { class: 'admin-hint', style: 'font-size:11px;margin-bottom:8px' },
    'Public share links are turned off: these links don\u2019t play until an admin turns sharing on again. Revoking still works.');
  offNote.hidden = true;
  host.append(head, hint, offNote, list, empty, msg);
  let armed = null, armTimer = 0;
  const show = (t, kind) => {
    msg.textContent = t;
    msg.className = `admin-msg ${kind || ''}`;
    msg.style.display = t ? '' : 'none';
  };
  const render = (shares) => {
    list.replaceChildren();
    empty.hidden = shares.length > 0;
    list.style.display = shares.length ? 'flex' : 'none';
    for (const s of shares) {
      const r = el('div', { role: 'listitem', style: 'display:flex;align-items:center;gap:8px;font-size:12px' });
      const txt = el('div', { style: 'flex:1 1 auto;min-width:0;overflow-wrap:anywhere' });
      const name = el('strong', {}, s.title || 'Shared music');
      const meta = el('div', { class: 'admin-hint', style: 'font-size:11px' });
      const bits = [];
      if (all && s.owner) bits.push(`by ${s.owner}`);
      bits.push(`${s.visits} visit${s.visits === 1 ? '' : 's'}`);
      bits.push(s.expired ? 'expired' : s.expires ? `expires ${fmtWhen(s.expires)}` : 'never expires');
      if (s.allow_download) bits.push('download on');
      if (s.look === 'modern') bits.push('Modern look');
      if (s.via && s.via !== 'session') bits.push('made in a Subsonic app');
      if (s.paused) bits.push(`paused (${s.paused})`);
      meta.textContent = bits.join(' · ');
      txt.append(name, meta);
      if (s.description) txt.append(el('div', { class: 'admin-hint', style: 'font-size:11px;font-style:italic' }, s.description));
      const cp = el('button', { type: 'button', class: 'btn-secondary', 'aria-label': `Copy the link of ${s.title || 'this share'}` }, 'Copy link');
      cp.addEventListener('click', async () => {
        show((await copyText(s.url)) ? 'Link copied.' : s.url, 'ok');
      });
      const rv = el('button', { type: 'button', class: 'btn-secondary', 'aria-label': `Revoke the link of ${s.title || 'this share'}` }, 'Revoke');
      rv.addEventListener('click', async () => {
        if (armed !== s.id) {
          armed = s.id;
          clearTimeout(armTimer);
          armTimer = setTimeout(() => { if (armed === s.id) { armed = null; show(''); } }, 8000);
          show(`Anyone using the link to “${s.title || 'this share'}” loses it. Click “Revoke” again to confirm.`, 'warn');
          return;
        }
        armed = null;
        clearTimeout(armTimer);
        rv.disabled = true;
        try {
          const res = await fetch(`/api/shares/${encodeURIComponent(s.id)}`, { method: 'DELETE', credentials: 'same-origin' });
          if (!res.ok) {
            let why = `HTTP ${res.status}`;
            try { const j = await res.json(); if (j && typeof j.detail === 'string') why = j.detail; } catch (_) {}
            throw new Error(why);
          }
          show('Revoked.', 'ok');
        } catch (err) {
          show(`Could not revoke: ${err.message}`, 'err');
        }
        refresh();
      });
      r.append(txt, cp, rv);
      list.append(r);
    }
  };
  let loading = null;
  const refresh = () => (loading ||= (async () => {
    try {
      const res = await fetch(all ? '/api/shares?all=1' : '/api/shares', { credentials: 'same-origin' });
      if (res.status === 404 || res.status === 403 || !/json/i.test(res.headers.get('Content-Type') || '')) {
        host.hidden = true;                 // sharing off (or not an admin): nothing to manage
        return;
      }
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const j = (await res.json()) || {};
      const shares = j.shares || [];
      // Sharing off: the list stays while links are left (to revoke one
      // without turning sharing on); with none it is hidden.
      const off = j.sharing === false;
      host.hidden = off && !shares.length;
      offNote.hidden = !off;
      render(shares);
    } catch (err) {
      show(`Could not load the share links: ${err.message}`, 'err');
    } finally { loading = null; }
  })());
  document.addEventListener('sb:shares-changed', () => { if (host.isConnected) refresh(); });
  document.addEventListener('sb:sharing', () => { if (host.isConnected) refresh(); });
  refresh();
  return refresh;
}
