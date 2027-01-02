// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * channels.js — Channels: a playlist (plain or smart) as an endless MP3 / AAC
 * internet-radio stream with its own URL, for VLC and devices that play
 * internet-radio URLs (loaded on first use by playlist.js and admin.js; the
 * "Make a channel…" menu item's rule is share_link.js publicEntries).
 *
 *   openChannelDialog({ playlistId, playlistName, smart })
 *       name and format (MP3 or AAC, bit rate) → Create → the stream URL
 *       with Copy URL and the M3U / PLS files.  Built on the shared
 *       pl-modal styles (Modern and Retro).
 *   mountChannelsList(host, { all, section, keep, pollMs })
 *       the signed-in user's channels (Settings › Account) —
 *       ``all``: every account's, with the owner (Settings › Services ›
 *       Channels, admins; Settings › Users links there) —
 *       with what plays now, the listeners and since when, Copy URL, M3U
 *       file, PLS file, New URL, Stop (``all`` only, while it plays: the
 *       stream ends and its listeners are cut; the channel and its URL stay),
 *       Revoke URL and Delete (each of the last four asks again on the
 *       button itself, unless there is nothing to end).  Hidden
 *       while there is nothing to show (channels off and none left, or an
 *       account that can't make them and has none) — ``keep``: shown
 *       even then ("No channels yet.").  What plays is looked at again every
 *       ``pollMs`` (15 s) while the list is on screen.  Returns refresh().
 */
import { trapFocus, scrollIntoScroller } from './utils.js';
import { fillWithSettingsLinks } from './settings_open.js';
import { copyText } from './share_link.js';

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

// (the server's choices; the list's ``limits`` names them too)
const FORMATS = {
  mp3: { label: 'MP3', rates: [128, 192, 256, 320], def: 192 },
  aac: { label: 'AAC', rates: [96, 128, 160, 192, 256], def: 160 },
};

async function _call(url, opts = {}) {
  const r = await fetch(url, { credentials: 'same-origin', ...opts });
  let j = null;
  try { j = await r.json(); } catch (_) { j = null; }
  if (!r.ok) {
    const why = j && typeof j.detail === 'string' ? j.detail
      : r.status === 404 ? 'Channels are turned off on this server.' : `HTTP ${r.status}`;
    throw new Error(why);
  }
  return j;
}

// (the list's buttons: compact, as six of them share a row in a narrow dialog)
const SMALL = 'padding:3px 9px;font-size:12px;min-height:0;line-height:1.5';

function _fmtLabel(c) {
  return `${(FORMATS[c.codec] || { label: c.codec.toUpperCase() }).label} · ${c.bitrate} kbit/s`;
}

let _open = null;

/** A URL naming this computer to itself (unreachable from other devices). */
export function isLocalUrl(u) {
  try {
    const h = new URL(u).hostname.replace(/^\[|\]$/g, '').toLowerCase();
    return h === 'localhost' || h.endsWith('.localhost') || /^127\./.test(h) || h === '::1' || h === '0.0.0.0';
  } catch (_) { return false; }
}

export function openChannelDialog({ playlistId, playlistName = '', smart = false } = {}) {
  if (_open) _open();
  const opener = document.activeElement;
  const backdrop = el('div', { class: 'pl-modal-backdrop', id: 'channel-dialog' });
  const dialog = el('div', { class: 'pl-modal-dialog channel-dialog', role: 'dialog', 'aria-modal': 'true',
                             'aria-labelledby': 'chan-dlg-title', style: 'width:min(460px, 92vw)' });
  const hint = 'color:var(--text2,#bbb);font-size:12px;margin:2px 0 10px;line-height:1.4';
  const row = 'display:flex;align-items:center;justify-content:space-between;gap:12px;margin:10px 0 0;font-size:13px';
  dialog.append(
    el('div', { class: 'pl-modal-title', id: 'chan-dlg-title' }, `Make a channel of “${playlistName || 'playlist'}”`),
    fillWithSettingsLinks(el('div', { style: hint }), [
      (smart ? 'The smart playlist’s tracks, as its search finds them, '
             : 'The playlist’s tracks ')
      + 'play shuffled as one internet-radio stream. Anyone with its URL can listen — no account needed — in VLC, a browser or a device that plays internet-radio URLs, until you revoke the URL (a password change made outside this session ends it too). Your channels are listed under ',
      { text: 'Settings › Account', page: 'account', anchor: 'my-channels-title' }, '.']),
  );
  const form = el('div', { class: 'chan-dlg-form' });
  const nameLbl = el('label', { for: 'chan-dlg-name', style: 'display:block;margin:4px 0 4px;font-size:13px' }, 'Channel name');
  const name = el('input', { id: 'chan-dlg-name', class: 'pl-modal-input', maxlength: '80', spellcheck: 'false',
                             style: 'width:100%;margin:0' });
  name.value = (playlistName || '').slice(0, 80);
  const fmtLbl = el('label', { style: row, for: 'chan-dlg-codec' }, 'Format');
  const fmtBox = el('span', { style: 'display:flex;gap:6px' });
  const codec = el('select', { id: 'chan-dlg-codec', class: 'pl-modal-input', style: 'width:84px;margin:0' });
  for (const [k, f] of Object.entries(FORMATS)) codec.append(el('option', { value: k }, f.label));
  const rate = el('select', { id: 'chan-dlg-rate', class: 'pl-modal-input', 'aria-label': 'Bit rate',
                              style: 'width:120px;margin:0' });
  const fillRates = () => {
    const f = FORMATS[codec.value];
    rate.replaceChildren(...f.rates.map((r) => {
      const o = el('option', { value: String(r) }, `${r} kbit/s`);
      if (r === f.def) o.selected = true;
      return o;
    }));
  };
  fillRates();
  codec.addEventListener('change', fillRates);
  fmtBox.append(codec, rate);
  fmtLbl.append(fmtBox);
  const fmtHint = el('div', { style: 'color:var(--text2,#bbb);font-size:11px;margin:4px 0 0;line-height:1.35' },
    'MP3 plays on nearly every device. AAC sounds better at the same bit rate, where the device plays it.');
  form.append(nameLbl, name, fmtLbl, fmtHint);

  const out = el('div', { class: 'chan-dlg-out', hidden: '' });
  const urlLbl = el('label', { for: 'chan-dlg-url', style: 'display:block;margin:12px 0 4px;font-size:13px' }, 'Stream URL');
  const url = el('input', { id: 'chan-dlg-url', class: 'pl-modal-input', readonly: '', spellcheck: 'false',
                            style: 'width:100%;margin:0;font-family:ui-monospace,SF Mono,Menlo,monospace;font-size:12px' });
  const outBtns = el('div', { style: 'display:flex;flex-wrap:wrap;gap:8px;margin-top:8px' });
  const copyUrl = el('button', { type: 'button', class: 'pl-modal-btn pl-modal-cancel' }, 'Copy URL');
  const fileLink = (text) => el('a', { class: 'pl-modal-btn pl-modal-cancel', download: '', target: '_blank', rel: 'noopener',
                                       style: 'text-decoration:none;display:inline-flex;align-items:center' }, text);
  const m3u = fileLink('M3U file');
  const pls = fileLink('PLS file');
  outBtns.append(copyUrl, m3u, pls);
  const outHint = el('div', { style: 'color:var(--text2,#bbb);font-size:11px;margin:8px 0 0;line-height:1.35' },
    'Add the URL as an internet-radio station on the device, or open it in VLC. Some devices play only plain http:// addresses. A listener tunes in at the track playing now; with nobody listening the channel rests and goes on with the next track.');
  // (a device on the network can't reach this computer's own name for itself)
  const localWarn = fillWithSettingsLinks(el('div', { class: 'chan-dlg-local', role: 'note',
                                style: 'color:var(--state-warn,#e0a030);font-size:11px;margin:8px 0 0;line-height:1.35' }),
    ['This URL names this computer (localhost): other devices can’t reach it. Open SoniqBoom at its network address and copy the URL there, or ask an admin to set the public address (',
     { text: 'Settings › Services › External access', page: 'services', anchor: 'public-address' }, ').']);
  localWarn.hidden = true;
  out.append(urlLbl, url, localWarn, outBtns, outHint);

  const msg = el('div', { class: 'chan-dlg-msg', role: 'status', 'aria-live': 'polite', style: 'min-height:1.2em;margin-top:10px;font-size:12px' });
  const actions = el('div', { class: 'pl-modal-actions' });
  const cancel = el('button', { type: 'button', class: 'pl-modal-btn pl-modal-cancel' }, 'Cancel');
  const ok = el('button', { type: 'button', class: 'pl-modal-btn pl-modal-ok' }, 'Create channel');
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
    try { opener && opener.focus && opener.focus(); } catch (_) {}
  };
  _open = close;
  const onKey = (e) => {
    if (e.key === 'Escape') { e.stopPropagation(); e.preventDefault(); close(); }
  };
  document.addEventListener('keydown', onKey, true);
  backdrop.addEventListener('click', (e) => { if (e.target === backdrop) close(); });
  // (a Settings link: the dialog closes, Settings opens — settings_open.js)
  dialog.addEventListener('click', (e) => { if (e.target instanceof Element && e.target.closest('.settings-link')) close(); });
  cancel.addEventListener('click', close);
  let made = null;
  const say = (t, kind = '') => { msg.textContent = t; msg.style.color = kind === 'err' ? 'var(--state-error,#ff6b6b)' : ''; };
  ok.addEventListener('click', async () => {
    if (made) { close(); return; }
    ok.disabled = true;
    say('Making the channel…');
    try {
      made = await _call('/api/channels', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ playlist_id: playlistId, name: name.value.trim(),
                               codec: codec.value, bitrate: Number(rate.value) }),
      });
    } catch (err) {
      say(`Couldn’t make the channel: ${err.message}`, 'err');
      ok.disabled = false;
      return;
    }
    form.hidden = true;
    out.hidden = false;
    url.value = made.url;
    m3u.href = made.m3u;
    pls.href = made.pls;
    localWarn.hidden = !isLocalUrl(made.url);
    ok.textContent = 'Done';
    ok.disabled = false;
    cancel.hidden = true;
    say(`“${made.name}” is ready (${_fmtLabel(made)}).`);
    url.focus();
    // (all of it selected, the caret at its start: the address in view, not the token's end)
    url.setSelectionRange(0, url.value.length, 'backward');
    url.scrollLeft = 0;
    document.dispatchEvent(new CustomEvent('sb:channels-changed'));
  });
  copyUrl.addEventListener('click', async () => {
    say((await copyText(url.value)) ? 'URL copied.' : 'Copy it from the field above.');
  });
  name.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); ok.click(); } });
  name.focus();
  name.select();
  return close;
}

// What a row says about its channel now, and how it is coloured.
// "since 14:05" (today) or "since 3 Dec, 14:05": when a running channel started.
export function sinceLabel(since, now = Date.now()) {
  if (!since) return '';
  const d = new Date(since * 1000);
  const t = d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  return new Date(now).toDateString() === d.toDateString() ? `since ${t}`
    : `since ${d.toLocaleDateString([], { day: 'numeric', month: 'short' })}, ${t}`;
}

function _state(c, { on, all, canNewUrl }) {
  if (!c.url) {
    return { text: canNewUrl ? 'URL revoked — “New URL” makes one'
      : all ? 'URL revoked — only its owner can make a new one' : 'URL revoked', kind: 'off' };
  }
  if (!on) return { text: 'off — plays when an admin turns channels on', kind: 'off' };
  if (c.paused) {
    // (the server's reason names the owner's remedy; the admin's view leaves it out)
    const why = all ? String(c.paused).split(' — ')[0] : c.paused;
    return { text: `paused: ${why}`, kind: 'warn' };
  }
  if (!c.playlist) return { text: 'can’t play: its playlist was deleted', kind: 'warn' };
  if (c.running) {
    const n = c.listeners || 0;
    const who = [`${n} listener${n === 1 ? '' : 's'}`, sinceLabel(c.since)].filter(Boolean).join(' · ');
    return { text: c.now_playing ? `on air: ${c.now_playing} · ${who}` : `starting · ${who}`, kind: 'air' };
  }
  return { text: 'resting — starts when someone tunes in', kind: '' };
}

const KIND_COLOR = { air: '', warn: 'var(--state-error,#ff6b6b)', off: '' };

function _paintState(st, s) {
  st.replaceChildren();
  if (s.kind === 'air') {
    // (the green lamp: signal / now playing — the Retro lamp legend, both styles)
    st.append(el('span', { 'aria-hidden': 'true', style: 'color:#4caf7a;margin-right:4px' }, '●'));
  }
  st.append(document.createTextNode(s.text));
  st.dataset.state = s.kind || 'rest';
  st.style.color = KIND_COLOR[s.kind] || '';
}

const ARM_MS = 8000;      // a second click within this acts …
const ARM_GUARD_MS = 500; // … but not one this soon (a double-click, a held key)

export function mountChannelsList(host, { all = false, section = null, keep = false, pollMs = 15000 } = {}) {
  if (!host) return null;
  host.replaceChildren();
  const head = el('div', { style: 'font-size:13px;font-weight:600;margin-bottom:4px', role: 'heading', 'aria-level': all ? '4' : '3' }, all ? 'Channels of all users' : 'Channels');
  if (host.id) head.id = `${host.id}-title`;      // (a link to the list lands here: channel dialog)
  const hint = el('div', { class: 'admin-hint', style: 'font-size:11px;margin-bottom:8px' });
  const offNote = el('div', { class: 'admin-hint', style: 'font-size:11px;margin-bottom:8px' },
    '');
  offNote.hidden = true;
  const list = el('div', { class: 'channel-list', role: 'list', style: 'display:flex;flex-direction:column;gap:10px;margin-bottom:6px' });
  const empty = el('div', { class: 'admin-hint', style: 'font-size:11px' }, 'No channels yet.');
  const msg = el('div', { class: 'admin-msg', role: 'status', 'aria-live': 'polite', style: 'display:none' });
  host.append(head, hint, offNote, list, empty, msg);
  const follow = () => { if (section) section.hidden = host.hidden; };
  const show = (t, kind) => {
    msg.textContent = t;
    msg.className = `admin-msg ${kind || ''}`;
    msg.style.display = t ? '' : 'none';
    if (t) { scrollIntoScroller(msg); }
  };
  // One armed button at a time: its label asks for the second click.  An
  // armable button holds both labels in one grid cell (armBtn), the one not
  // shown kept invisible: it is as wide armed as not, so the second click
  // finds it where the first one did (a wider label re-wrapped the row).
  let armed = null;       // { key, btn, at, timer }
  const showArmed = (b, on) => {
    const a = b.querySelector('.arm-label'), q = b.querySelector('.arm-question');
    if (!a || !q) return;
    a.style.visibility = on ? 'hidden' : '';
    q.style.visibility = on ? '' : 'hidden';
    a.setAttribute('aria-hidden', on ? 'true' : 'false');
    q.setAttribute('aria-hidden', on ? 'false' : 'true');
    b.setAttribute('aria-label', on ? b.dataset.armLabel : b.dataset.label);
    b.style.color = on ? 'var(--state-error,#ff6b6b)' : '';
  };
  const disarm = () => {
    if (!armed) return;
    clearTimeout(armed.timer);
    if (armed.btn.isConnected) showArmed(armed.btn, false);
    armed = null;
  };
  const say = (row, t, kind) => {
    const m = row && row.querySelector('.channel-msg');
    if (!m) { show(t, kind); return; }
    m.textContent = t;
    m.className = `admin-msg channel-msg ${kind || ''}`;
    m.style.display = t ? '' : 'none';
    if (t) { scrollIntoScroller(m); }
  };
  // (true: this click acts.  The first arms the button — its label becomes
  // the question — and a second one within ARM_MS acts.)
  const confirmed = (btn, key, text) => {
    const now = Date.now();
    if (armed && armed.key === key) {
      if (now - armed.at < ARM_GUARD_MS) return false;
      disarm();
      return true;
    }
    disarm();
    armed = { key, btn, at: now,
              timer: setTimeout(() => { const r = btn.closest('.channel-row'); disarm(); lastAct = null; say(r, ''); }, ARM_MS) };
    showArmed(btn, true);
    say(btn.closest('.channel-row'), text, 'warn');
    return false;
  };
  let lastAct = null;     // (focus goes back to this button of this channel after a rebuild)
  // (``done``: the message, or a function of the server's answer giving it)
  const act = async (btn, method, apiPath, done) => {
    const row = btn.closest('.channel-row');
    const cid = row && row.dataset.channel;
    say(row, '');           // (the armed question is answered)
    btn.disabled = true;
    let ok = false, res = null;
    try {
      res = await _call(apiPath, { method });
      ok = true;
    } catch (err) {
      say(row, `Couldn’t do that: ${err.message}`, 'err');
    }
    btn.disabled = false;
    await refresh(true);
    lastAct = null;         // (used by that rebuild, if any: never by a later one)
    if (ok) {
      if (typeof done === 'function') done = done(res);
      // (in the channel's row while it is listed — under the list once it is gone)
      const r = cid && list.querySelector(`.channel-row[data-channel="${CSS.escape(cid)}"]`);
      if (r) say(r, done, 'ok'); else show(done, 'ok');
    }
  };
  const linkBtn = (text, href, label) => el('a', {
    class: 'btn-secondary', href, download: '', target: '_blank', rel: 'noopener', 'aria-label': label,
    'data-act': text, style: `${SMALL};text-decoration:none;display:inline-flex;align-items:center`,
  }, text);
  const btn = (text, label) => el('button', { type: 'button', class: 'btn-secondary', style: SMALL,
                                               'aria-label': label, 'data-act': text }, text);
  // (a button that asks again: ``text`` and, when armed, ``question`` — see showArmed)
  const armBtn = (text, question, name) => {
    const b = el('button', { type: 'button', class: 'btn-secondary', 'aria-label': `${text} — ${name}`,
                             'data-act': text, 'data-label': `${text} — ${name}`,
                             'data-arm-label': `${question} — ${name}`,
                             style: `${SMALL};display:inline-grid;justify-items:center` });
    b.append(el('span', { class: 'arm-label', 'aria-hidden': 'false', style: 'grid-area:1/1' }, text),
             el('span', { class: 'arm-question', 'aria-hidden': 'true', style: 'grid-area:1/1;visibility:hidden' }, question));
    return b;
  };
  let shape = '';          // (what the rows are built from: rebuilt only when it changes)
  let ctx = { on: true, all, canNewUrl: false };
  const build = (chans, canEdit) => {
    const focused = document.activeElement && host.contains(document.activeElement)
      ? { ch: document.activeElement.closest('.channel-row')?.dataset.channel,
          act: document.activeElement.dataset.act } : lastAct;
    disarm();
    list.replaceChildren();
    for (const c of chans) {
      const r = el('div', { role: 'listitem', class: 'channel-row', 'data-channel': c.id,
                            style: 'display:flex;flex-wrap:wrap;align-items:center;gap:6px 8px;font-size:12px;'
                              + 'padding-top:8px;border-top:1px solid var(--glass-border,rgba(255,255,255,.12))' });
      const txt = el('div', { style: 'flex:1 1 220px;min-width:0;overflow-wrap:anywhere' });
      const nm = el('strong', {}, c.name);
      const meta = el('div', { class: 'admin-hint', style: 'font-size:11px' });
      const bits = [];
      if (all) bits.push(c.owner ? `by ${c.owner}` : 'by a deleted account');
      bits.push(c.playlist ? `${c.playlist.smart ? 'smart playlist' : 'playlist'} “${c.playlist.name}”` : 'its playlist was deleted');
      bits.push(_fmtLabel(c));
      meta.textContent = bits.join(' · ');
      const st = el('div', { class: 'admin-hint channel-status', style: 'font-size:11px' });
      const canNewUrl = canEdit && !all;
      _paintState(st, _state(c, { ...ctx, canNewUrl }));
      txt.append(nm, meta, st);
      const btns = el('div', { style: 'display:flex;flex-wrap:wrap;gap:6px' });
      const nmLabel = c.name || 'this channel';
      // (a paused URL doesn't play: nothing to copy until it does again)
      if (c.url && !c.paused) {
        const cp = btn('Copy URL', `Copy URL — ${nmLabel}`);
        cp.addEventListener('click', async () => {
          say(r, (await copyText(c.url)) ? 'URL copied.' : c.url, 'ok');
        });
        btns.append(cp, linkBtn('M3U file', c.m3u, `M3U file — ${nmLabel}`),
                    linkBtn('PLS file', c.pls, `PLS file — ${nmLabel}`));
      }
      // (only the owner makes a new URL: it is bound to the owner's password)
      if (canNewUrl) {
        const nu = armBtn('New URL', 'Confirm new URL', nmLabel);
        nu.addEventListener('click', () => {
          lastAct = { ch: c.id, act: 'New URL' };
          if (c.url && !confirmed(nu, `new:${c.id}`,
            `The current URL of “${nmLabel}” stops working (listeners are cut) and a new one replaces it. Click “Confirm new URL” to go ahead.`)) return;
          act(nu, 'POST', `/api/channels/${encodeURIComponent(c.id)}/new-url`, `A new URL for “${nmLabel}” is ready — copy it from the list.`);
        });
        btns.append(nu);
      }
      // (an admin's Stop: shown while the channel plays — update() follows it)
      if (all) {
        const sp = armBtn('Stop', 'Confirm stop', nmLabel);
        sp.classList.add('channel-stop');
        sp.hidden = !c.running;
        sp.addEventListener('click', () => {
          lastAct = { ch: c.id, act: 'Stop' };
          if (!confirmed(sp, `stop:${c.id}`,
            `“${nmLabel}” stops playing now and its listeners are cut; the channel and its URL stay, and it starts again when someone tunes in — a player that reconnects by itself starts it again at once (“Revoke URL” ends the URL). Click “Confirm stop” to go ahead.`)) return;
          act(sp, 'POST', `/api/channels/${encodeURIComponent(c.id)}/stop`,
              (j) => (j && j.stopped === false ? `“${nmLabel}” isn’t playing.`
                : `“${nmLabel}” is stopped. It starts again when someone tunes in.`));
        });
        btns.append(sp);
      }
      if (c.url) {
        const rv = armBtn('Revoke URL', 'Confirm revoke', nmLabel);
        rv.addEventListener('click', () => {
          lastAct = { ch: c.id, act: 'Revoke URL' };
          if (!confirmed(rv, `rv:${c.id}`,
            `Anyone using the URL of “${nmLabel}” loses it at once; the channel stays. Click “Confirm revoke” to go ahead.`)) return;
          act(rv, 'POST', `/api/channels/${encodeURIComponent(c.id)}/revoke`, `The URL of “${nmLabel}” is revoked.`);
        });
        btns.append(rv);
      }
      const del = armBtn('Delete', 'Confirm delete', nmLabel);
      del.addEventListener('click', () => {
        lastAct = { first: true };
        if (!confirmed(del, `del:${c.id}`,
          `“${nmLabel}” and its URL go for good (the playlist stays). Click “Confirm delete” to go ahead.`)) return;
        act(del, 'DELETE', `/api/channels/${encodeURIComponent(c.id)}`, `“${nmLabel}” is deleted.`);
      });
      btns.append(del);
      const rowMsg = el('div', { class: 'admin-msg channel-msg', role: 'status', 'aria-live': 'polite',
                                 style: 'display:none;flex:1 1 100%;margin:0' });
      r.append(txt, btns, rowMsg);
      list.append(r);
    }
    // (focus where it was: the same button of the same channel, else the list's first)
    if (focused && (focused.ch || focused.first)) {
      const r = focused.ch && list.querySelector(`.channel-row[data-channel="${CSS.escape(focused.ch)}"]`);
      const shown = (root, sel) => [...root.querySelectorAll(sel)].find((x) => !x.hidden);
      const b = (r && (shown(r, `[data-act="${CSS.escape(focused.act || '')}"]`) || shown(r, 'button, a')))
        || shown(list, 'button, a');
      if (b) b.focus();
    }
    lastAct = null;
  };
  // Only what plays changed (the 15 s look): the status lines in place —
  // focus, an armed button and a row's message stay as they are.
  const update = (chans, canEdit) => {
    for (const c of chans) {
      const r = list.querySelector(`.channel-row[data-channel="${CSS.escape(c.id)}"]`);
      const st = r && r.querySelector('.channel-status');
      if (st) _paintState(st, _state(c, { ...ctx, canNewUrl: canEdit && !all }));
      const sp = r && r.querySelector('.channel-stop');
      if (sp && sp.hidden !== !c.running) {
        if (!c.running && armed && armed.btn === sp) { disarm(); say(r, ''); }
        // (its own click disabled it while it acted, which drops the focus to the page)
        const ae = document.activeElement;
        const had = ae === sp || ((!ae || ae === document.body)
          && !!lastAct && lastAct.ch === c.id && lastAct.act === 'Stop');
        sp.hidden = !c.running;
        // (a Stop that just acted: the focus goes on to the row's next button)
        if (had && sp.hidden) {
          const bs = [...r.querySelectorAll('button')].filter((b) => !b.hidden || b === sp);
          const i = bs.indexOf(sp);
          const next = bs[i + 1] || bs[i - 1];
          if (next) next.focus();
        }
      }
    }
  };
  let loading = null, again = false;
  const load = async () => {
    try {
      const res = await fetch(all ? '/api/channels?all=1' : '/api/channels', { credentials: 'same-origin' });
      if (res.status === 404 || res.status === 403 || !/json/i.test(res.headers.get('Content-Type') || '')) {
        host.hidden = true;
        return;
      }
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const j = (await res.json()) || {};
      const chans = j.channels || [];
      const on = j.enabled !== false;
      const canEdit = on && !!j.can_create;
      // Off (or an account that can't make channels): the list stays while
      // channels are left, to revoke or delete one; with none it is hidden.
      host.hidden = !keep && !chans.length && (!on || (!all && !j.can_create));
      offNote.hidden = on;
      offNote.textContent = chans.length
        ? 'Channels are turned off: these URLs don’t play until an admin turns channels on again. Revoking and deleting still work.'
        : 'Channels are turned off (Services).';
      hint.textContent = all
        ? 'Every channel on this server. Stop ends a channel’s stream now and cuts its listeners; it starts again when someone tunes in. Revoking a URL ends it (its owner can make a new one); deleting a channel ends it for good.'
        : j.can_create
          ? 'Playlists as internet-radio streams (“Make a channel…” in a playlist’s ⋯ menu). Anyone with a URL can listen; “New URL” or “Revoke URL” ends the old one at once.'
          : 'Your channels. Your account can’t make or renew channels any more; revoking and deleting still work.';
      empty.hidden = chans.length > 0;
      list.style.display = chans.length ? 'flex' : 'none';
      ctx = { on, all };
      const sig = JSON.stringify([on, canEdit, chans.map((c) => [c.id, c.name, c.url, c.paused, c.codec, c.bitrate,
                                                               c.owner, c.playlist && c.playlist.name, c.playlist && c.playlist.smart])]);
      if (sig !== shape) { shape = sig; build(chans, canEdit); } else update(chans, canEdit);
    } catch (err) {
      host.hidden = false;
      show(`Could not load the channels: ${err.message}`, 'err');
    } finally { follow(); }
  };
  // (``force``: a load already under way may have started before a change —
  // one more follows it)
  const refresh = (force = false) => {
    if (loading) {
      if (force) again = true;
      return loading;
    }
    loading = (async () => {
      do { again = false; await load(); } while (again);
      loading = null;
    })();
    return loading;
  };
  const onChange = () => {
    if (!host.isConnected) { document.removeEventListener('sb:channels-changed', onChange); return; }
    refresh(true);
  };
  document.addEventListener('sb:channels-changed', onChange);
  // What plays now changes by itself: look again every ``pollMs`` while the list is on screen.
  const tick = setInterval(() => {
    if (!host.isConnected) {
      clearInterval(tick);
      document.removeEventListener('sb:channels-changed', onChange);
      return;
    }
    if (document.visibilityState === 'visible' && host.offsetParent !== null && !host.hidden) refresh();
  }, pollMs);
  refresh();
  return refresh;
}
