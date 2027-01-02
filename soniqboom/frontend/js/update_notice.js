// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * update_notice.js — the update notice and upgrade (admins only).
 *
 *  - ``initUpdateNotice()`` (app.js, once an admin is signed in): one toast per
 *    new release (remembered in this browser, ``sb_update_toasted``) with the
 *    release notes and "Skip this version"; and one toast with the result of
 *    the last upgrade (``sb_update_result_seen``).
 *  - ``loadUpdatePanel()`` (admin.js loadAbout): Settings › About — the
 *    badge, the status line, Check now, the "Check for updates daily"
 *    switch, the steps for this install with a copy button, Upgrade now
 *    (ZIP / git installs) or the Watchtower button (Docker), Skip.
 *    Below it, on a ZIP / git install, the players: what the server's own
 *    check (core/players) is updating, updated, or couldn't.
 *  - ``onUpdateEvent(msg)`` (app.js, library WebSocket): ``update_available``,
 *    the upgrade's ``update_progress`` and the players' ``players_update`` frames.
 *
 * Every call is to ``/api/admin/update…`` — admin-only on the server too.
 */

import { Auth } from './auth.js';
import { Toast } from './utils.js';
import { addSettingsLinkToToast } from './settings_open.js';

const API = '/api/admin/update';
const TOAST_KEY = 'sb_update_toasted';
const RESULT_KEY = 'sb_update_result_seen';
const $ = (id) => document.getElementById(id);

let _state = null;
let _wired = false;

/** Is an update offered (a newer release, not skipped)?  For Settings' rail badge. */
export function updateOffered(st = _state) {
  return !!(st && st.available && st.latest && st.skipped !== st.latest.version);
}

// The update state read: kept, and Settings told whether an update is offered.
function _setState(st) {
  _state = st;
  try {
    document.dispatchEvent(new CustomEvent('sb:update-state', { detail: { offered: updateOffered(st) } }));
  } catch (_) { /* no DOM */ }
}

function _ls(key, val) {
  try {
    if (val === undefined) return localStorage.getItem(key);
    localStorage.setItem(key, val);
  } catch (_) { /* private mode */ }
  return null;
}

async function _api(path = '', opts = {}) {
  const res = await fetch(API + path, {
    credentials: 'same-origin',
    ...opts,
    headers: opts.body ? { 'Content-Type': 'application/json' } : undefined,
  });
  let body = null;
  try { body = await res.json(); } catch (_) { body = null; }
  if (!res.ok) throw new Error((body && body.detail) || `HTTP ${res.status}`);
  return body;
}

function _msg(text, type = 'info') {
  const el = $('about-update-msg');
  if (!el) return;
  if (!text) { el.style.display = 'none'; return; }
  el.className = `admin-msg ${type}`;
  el.textContent = text;
  el.style.display = 'block';
  el.setAttribute('role', type === 'err' ? 'alert' : 'status');
}

function _fmtTime(t) {
  if (!t) return 'never';
  try { return new Date(t * 1000).toLocaleString(); } catch (_) { return '—'; }
}

const _KIND_LABEL = {
  zip: 'a release ZIP install', git: 'a git clone', app: 'the Mac app',
  'docker-prebuilt': 'the prebuilt Docker image', 'docker-source': 'a Docker image built from source',
  docker: 'a Docker container',
};

// ── Toasts ───────────────────────────────────────────────────────────────────

function _toastRelease(st) {
  const rel = st.latest;
  if (!st.available || !rel || st.skipped === rel.version) return;
  if (_ls(TOAST_KEY) === rel.version) return;
  _ls(TOAST_KEY, rel.version);
  const el = Toast.action(`SoniqBoom ${rel.version} is available (this server runs ${st.version}). `
    + 'Settings › About shows how to update.', 'Skip this version', () => _skip(rel.version), 20000);
  if (!el) return;
  addSettingsLinkToToast(el, 'Open About', 'about');
  const a = document.createElement('a');
  a.href = rel.url;
  a.target = '_blank';
  a.rel = 'noopener noreferrer';
  a.textContent = 'Release notes';
  a.className = 'sb-update-toast-link';
  a.style.cssText = 'color:#fff;text-decoration:underline;white-space:nowrap;flex:0 0 auto;font:600 12px system-ui,sans-serif;';
  el.insertBefore(a, el.querySelector('button'));
}

// What finishes it where the server can't, in a sentence.
const _finishDo = (win) => (win ? `open ${_WIN_FINISH}` : 'run bash install.sh in the SoniqBoom folder');

// Does the server update its players itself after an upgrade (core/players)?
const _playersAuto = (st) => !!(st && st.players && st.players.auto);

// What finishes an upgrade whose release has new players.  The server does it
// itself unless that is switched off; then install.sh.  Installed by the
// Windows installer (GET …/update → ``windows``): its Start-menu entry
// "Finish update (Repair)" does that.
const _WIN_FINISH = 'Start menu \u203a SoniqBoom \u203a Finish update (Repair)';
function _finishWords(st) {
  const win = !!(st && st.windows);
  const auto = _playersAuto(st);
  return {
    toast: auto ? ' Its players are updated in the background — Settings › About shows how far it is.'
      : win ? ` Open ${_WIN_FINISH} to finish it.`
      : ' Run bash install.sh in the SoniqBoom folder to finish it.',
    pending: (to) => (win ? `Open ${_WIN_FINISH} to finish the upgrade to ${to}.`
      : `Run bash install.sh in the SoniqBoom folder to finish the upgrade to ${to}.`),
    confirm: auto ? ' SoniqBoom then updates its players in the background, without another restart.'
      : win ? ` This release also needs ${_WIN_FINISH} afterwards (new system packages or players).`
      : ' This release also needs bash install.sh to be run afterwards '
      + '(new system packages or players).',
  };
}

function _toastResult(st) {
  const r = st.result;
  if (!r || !r.finished) return;
  const key = `${r.to}@${r.finished}`;
  if (_ls(RESULT_KEY) === key) return;
  _ls(RESULT_KEY, key);
  if (r.status === 'ok') {
    Toast.ok(`SoniqBoom was upgraded to ${r.to}.`
      + (r.needs_install ? _finishWords(st).toast : ''));
  } else {
    Toast.error(_resultText(r));
  }
}

// What the last upgrade's result says, for a failure or rollback.
function _resultText(r) {
  const db = r.database;
  const dbText = (db && db.set_aside ? ` The library database from before it was put back from `
      + `${db.restored_from}; the converted files are kept in ${db.set_aside}.` : '')
    + (db && db.incomplete ? ` Putting back the library database from ${db.restored_from} `
      + 'was interrupted: the next start completes it, or refuses to start and says why.' : '');
  if (r.status === 'rolled_back') {
    return `The upgrade to ${r.to} was rolled back: ${r.reason || 'unknown reason'}.`
      + dbText + (r.error ? ` ${r.error}.` : '');
  }
  return `The upgrade to ${r.to} failed: ${r.error || r.reason || 'unknown reason'}.` + dbText;
}

export async function initUpdateNotice() {
  if (!Auth.isAdmin) return;
  try {
    _setState(await _api());
  } catch (_) { return; }
  _toastResult(_state);
  _toastPlayers(_state);
  _toastRelease(_state);
}

// ── Settings › About ────────────────────────────────────────────────────────

function _render(st) {
  _setState(st);
  const box = $('about-update');
  if (!box) return;
  box.hidden = false;
  const ver = $('about-version');
  if (ver && st.version) ver.textContent = st.version;     // (new after an upgrade)
  const rel = st.latest;
  const avail = !!(st.available && rel);
  const skipped = avail && st.skipped === rel.version;
  const badge = $('about-update-badge');
  if (badge) {
    badge.hidden = !avail || skipped;
    badge.textContent = avail ? `${rel.version} available` : '';
  }
  let status;
  if (st.progress && st.progress.running) {
    status = st.progress.message || 'Upgrading…';
  } else if (avail) {
    status = `SoniqBoom ${rel.version} is available — this server runs ${st.version}`
      + (skipped ? ' (skipped)' : '') + '.';
  } else if (st.offline) {
    status = 'Offline mode is on: SoniqBoom doesn’t look for updates.';
  } else if (rel) {
    status = `Up to date (latest release ${rel.version}).`;
  } else {
    status = st.check_enabled ? 'Not checked yet.' : 'The daily check is off.';
  }
  if (avail && st.supervisor && !(st.progress && st.progress.running)) {
    status += ` This server runs as a ${st.supervisor.kind} service, so it isn’t upgraded `
      + 'from here: use the steps under “Update by hand”.';
  }
  $('about-update-status').textContent = status;
  const when = $('about-update-when');
  if (when) {
    when.textContent = st.last_error ? st.last_error : `Last checked: ${_fmtTime(st.last_check)}`
      + ` · ${_KIND_LABEL[st.install_type] || st.install_type}`;
  }
  const notes = $('about-update-notes');
  if (notes) {
    notes.hidden = !avail;
    if (avail) notes.href = rel.url;
  }
  const chk = $('setting-update-check');
  if (chk) { chk.checked = !!st.check_enabled; chk.disabled = false; }
  const checkBtn = $('btn-update-check');
  if (checkBtn) checkBtn.disabled = !!st.offline;
  const skipBtn = $('btn-update-skip');
  if (skipBtn) skipBtn.hidden = !avail || skipped;
  const running = !!(st.progress && st.progress.running);
  const up = $('btn-update-upgrade');
  if (up) {
    up.hidden = !(avail && st.one_click === 'native');
    up.disabled = running || !!st.offline;
    up.textContent = avail ? `Upgrade to ${rel.version}` : 'Upgrade';
  }
  const wt = $('about-watchtower');
  if (wt) wt.hidden = st.one_click !== 'watchtower';
  const wtUrl = $('setting-watchtower-url');
  // (an address typed and not saved yet stays: Settings' unsaved-changes guard
  // refills only a form without unsaved changes)
  if (wtUrl) _fillHook(() => { wtUrl.value = st.watchtower?.url || ''; });
  const wtTok = $('setting-watchtower-token');
  if (wtTok) {
    wtTok.placeholder = st.watchtower?.token_set
      ? `Saved (…${st.watchtower.ends_with || ''}) — type to replace` : 'Watchtower API token';
  }
  const wtBtn = $('btn-update-watchtower');
  if (wtBtn) {
    wtBtn.hidden = !avail;
    wtBtn.disabled = !(st.watchtower?.url && st.watchtower?.token_set);
  }
  // The steps for this install, each with a copy button.
  const steps = $('about-update-steps');
  const wrap = $('about-update-steps-wrap');
  if (steps && wrap) {
    steps.replaceChildren();
    for (const s of st.steps || []) {
      const fig = document.createElement('div');
      fig.className = 'about-update-step';
      const cap = document.createElement('div');
      cap.className = 'about-update-step-title';
      cap.textContent = s.title;
      const pre = document.createElement('pre');
      pre.className = 'about-update-cmd';
      pre.textContent = s.commands;
      const copy = document.createElement('button');
      copy.type = 'button';
      copy.className = 'btn-secondary about-update-copy';
      copy.textContent = 'Copy';
      copy.setAttribute('aria-label', `Copy: ${s.title}`);
      copy.addEventListener('click', async () => {
        try {
          await navigator.clipboard.writeText(s.commands);
          copy.textContent = 'Copied';
        } catch (_) {
          const r = document.createRange();
          r.selectNodeContents(pre);
          const sel = getSelection(); sel.removeAllRanges(); sel.addRange(r);
          copy.textContent = 'Selected — press Ctrl/Cmd+C';
        }
        setTimeout(() => { copy.textContent = 'Copy'; }, 2500);
      });
      fig.append(cap, pre, copy);
      steps.appendChild(fig);
    }
    wrap.hidden = !(st.steps || []).length;
    if (avail && !wrap.dataset.opened) { wrap.open = true; wrap.dataset.opened = '1'; }
  }
  _renderPlayers(st);
  if (st.progress && st.progress.error && !running) {
    _msg(st.progress.error, 'err');
  } else if (!running && st.install_pending && st.result) {
    _msg(_finishWords(st).pending(st.result.to), 'info');
  } else if (!running && st.result && st.result.status !== 'ok'
             && st.result.from === st.version) {
    _msg(_resultText(st.result), 'err');
  }
}

const _names = (list) => list.map((p) => `${p.key} (${p.label})`).join(', ');

/** The players' status line, rows, hint and button label for ``st.players``. */
export function playersView(pl, win = false) {
  const rows = [
    ...pl.failed.map((p) => `${p.key} (${p.label}): not updated — ${p.error}`),
    ...pl.pending.map((p) => `${p.key} (${p.label}): ${p.have ? 'an older version' : 'not installed'}`),
    ...pl.manual.map((p) => `${p.key} (${p.label}): ${p.have || 'not installed'}`
      + (p.want ? ` — this version of SoniqBoom uses ${p.want}` : '')),
  ];
  let status;
  if (pl.state === 'waiting') status = 'The players are checked shortly after the start.';
  else if (pl.state === 'checking') status = 'Checking the players…';
  else if (pl.state === 'updating' && pl.current) {
    status = `Updating ${pl.current.key} (${pl.current.label})… This can take a few minutes; `
      + 'everything else keeps playing.';
  } else if (pl.state === 'stopped') {
    status = 'The check was interrupted. It runs again after the next start.';
  } else if (pl.state === 'error') {
    status = `The players couldn't be checked: ${pl.error}`;
  } else {
    const left = rows.length;
    status = (pl.updated.length ? `Updated: ${_names(pl.updated)}. ` : '')
      + (left ? `${left} player${left === 1 ? ' needs' : 's need'} attention:`
        : (pl.updated.length ? '' : 'All players are up to date.'));
  }
  const finish = _finishDo(win);
  let hint = '';
  if (pl.state === 'done') {
    if (pl.manual.length) hint = `What the server can't update itself: ${finish}.`;
    else if (pl.failed.some((p) => p.install)) hint = `Try again, or ${finish}.`;
  }
  const button = pl.failed.length ? 'Try again' : (pl.pending.length ? 'Update players now' : 'Check players');
  return { status: status.trim(), rows, hint, button, busy: pl.state === 'checking' || pl.state === 'updating' };
}

const PLAYERS_KEY = 'sb_players_toasted';

/** One notice per set of players the server's check left over — also after an
 *  update by hand, when nothing else says so. */
function _toastPlayers(st) {
  const pl = st && st.players;
  if (!pl || pl.state !== 'done') return;
  const left = [...pl.failed.filter((p) => p.install), ...pl.manual];
  if (!left.length) return;
  const key = left.map((p) => `${p.key}:${p.want || p.error}`).sort().join('|');
  if (_ls(PLAYERS_KEY) === key) return;
  _ls(PLAYERS_KEY, key);
  Toast.error(`Players that need attention: ${left.map((p) => p.key).join(', ')}. See Settings › About.`);
}

function _renderPlayers(st) {
  const box = $('about-players');
  if (!box) return;
  const pl = st.players;
  box.hidden = !pl || pl.state === 'none';
  if (box.hidden) return;
  const v = playersView(pl, !!st.windows);
  $('about-players-status').textContent = v.status;
  const ul = $('about-players-list');
  ul.hidden = !v.rows.length;
  ul.replaceChildren(...v.rows.map((t) => {
    const li = document.createElement('li');
    li.textContent = t;
    return li;
  }));
  const hint = $('about-players-hint');
  hint.hidden = !v.hint;
  hint.textContent = v.hint;
  const btn = $('btn-players-update');
  btn.textContent = v.button;
  btn.disabled = v.busy;
  const auto = $('setting-players-auto');
  auto.checked = !!pl.auto;
  auto.disabled = false;
}

async function _skip(version) {
  try {
    const st = await _api('/skip', { method: 'POST', body: JSON.stringify({ version }) });
    if ($('about-update')) _render(st);
    else _setState(st);            // (Settings' badge, before About was ever drawn)
    Toast.info(`SoniqBoom ${version} skipped — the next release will be announced.`);
  } catch (e) {
    Toast.error(`Couldn't skip: ${e.message}`);
  }
}

async function _upgrade() {
  const st = _state;
  const rel = st && st.latest;
  if (!rel) return;
  let needsInstall = null;
  try { needsInstall = (await _api('/preflight')).needs_install; } catch (_) { /* unknown */ }
  const confirm = window.__sbConfirm || ((m) => Promise.resolve(window.confirm(m)));
  const ok = await confirm(
    `Upgrade SoniqBoom ${st.version} to ${rel.version}? The release is downloaded from GitHub and `
    + 'checked against its SHA-256, the packages are updated and the server restarts for '
    + 'everyone. If the new version doesn’t start, the previous one is put back.'
    + (needsInstall ? _finishWords(st).confirm : ''),
    { title: 'Upgrade SoniqBoom', okLabel: 'Upgrade' });
  if (!ok) return;
  // (the server restarts: unsaved Settings forms are asked about — admin.js)
  if (typeof window.__sbSettingsLeave === 'function' && !(await window.__sbSettingsLeave('restart'))) return;
  _msg('Starting the upgrade…', 'info');
  try {
    await _api('/upgrade', { method: 'POST', body: JSON.stringify({ version: rel.version }) });
    const up = $('btn-update-upgrade');
    if (up) up.disabled = true;
  } catch (e) {
    _msg(`The upgrade didn’t start: ${e.message}`, 'err');
  }
}

async function _watchtower() {
  const confirm = window.__sbConfirm || ((m) => Promise.resolve(window.confirm(m)));
  const ok = await confirm('Ask Watchtower to pull the new SoniqBoom image and recreate the '
    + 'container? The server restarts for everyone.', { title: 'Update with Watchtower', okLabel: 'Update' });
  if (!ok) return;
  // (the server restarts: unsaved Settings forms are asked about — admin.js)
  if (typeof window.__sbSettingsLeave === 'function' && !(await window.__sbSettingsLeave('restart'))) return;
  try {
    const r = await _api('/watchtower', { method: 'POST' });
    _msg(r.message || 'Watchtower is updating SoniqBoom.', 'ok');
  } catch (e) {
    _msg(e.message, 'err');
  }
}

function _wire() {
  if (_wired) return;
  _wired = true;
  $('btn-update-check')?.addEventListener('click', async () => {
    _msg('Checking…', 'info');
    try {
      _render(await _api('/check', { method: 'POST' }));
      _msg(_state.last_error || '', _state.last_error ? 'err' : 'ok');
    } catch (e) { _msg(e.message, 'err'); }
  });
  $('setting-update-check')?.addEventListener('change', async (e) => {
    try {
      _render(await _api('/settings', { method: 'PUT', body: JSON.stringify({ check: e.target.checked }) }));
    } catch (err) { _msg(err.message, 'err'); e.target.checked = !e.target.checked; }
  });
  $('btn-players-update')?.addEventListener('click', async (e) => {
    e.target.disabled = true;
    try {
      await _api('/players', { method: 'POST' });        // (its frames draw the rest)
    } catch (err) { _msg(err.message, 'err'); e.target.disabled = false; }
  });
  $('setting-players-auto')?.addEventListener('change', async (e) => {
    try {
      _render(await _api('/settings', { method: 'PUT', body: JSON.stringify({ players: e.target.checked }) }));
    } catch (err) { _msg(err.message, 'err'); e.target.checked = !e.target.checked; }
  });
  $('btn-update-skip')?.addEventListener('click', () => {
    if (_state?.latest) _skip(_state.latest.version);
  });
  $('btn-update-upgrade')?.addEventListener('click', _upgrade);
  $('btn-update-watchtower')?.addEventListener('click', _watchtower);
  // (Save: admin.js routes it through the unsaved-changes guard → saveWatchtower)
}

// How the Watchtower address is filled from the server: Settings sets a hook
// that skips a form with unsaved changes (admin.js); alone, it just fills.
let _fillHook = (fn) => fn();
export function setWatchtowerFill(hook) { _fillHook = typeof hook === 'function' ? hook : ((fn) => fn()); }

/** Save the Watchtower address and token: true when the server took them. */
export async function saveWatchtower() {
  const body = { watchtower_url: $('setting-watchtower-url').value.trim() };
  const tok = $('setting-watchtower-token').value.trim();
  if (tok) body.watchtower_token = tok;
  try {
    const st = await _api('/settings', { method: 'PUT', body: JSON.stringify(body) });
    $('setting-watchtower-token').value = '';
    $('setting-watchtower-url').value = st.watchtower?.url || '';
    _render(st);
    _msg('Watchtower settings saved.', 'ok');
    return true;
  } catch (e) { _msg(e.message, 'err'); return false; }
}

export async function loadUpdatePanel() {
  const box = $('about-update');
  if (!box) return;
  if (!Auth.isAdmin) { box.hidden = true; return; }
  _wire();
  try {
    _render(await _api());
  } catch (e) {
    box.hidden = false;
    $('about-update-status').textContent = `Update status unavailable: ${e.message}`;
  }
}

// ── WebSocket frames ─────────────────────────────────────────────────────────

let _restartStarted = false;

export async function onUpdateEvent(msg) {
  if (!Auth.isAdmin || !msg) return;
  if (msg.event === 'update_available') {
    await initUpdateNotice();
    if ($('about-update') && !$('about-update').hidden) loadUpdatePanel();
    return;
  }
  if (msg.event === 'players_update') {
    if (!_state || !msg.players) return;
    _setState({ ..._state, players: msg.players });
    _toastPlayers(_state);
    _renderPlayers(_state);
    return;
  }
  if (msg.event !== 'update_progress') return;
  const type = msg.error ? 'err' : (msg.step === 'restart' ? 'ok' : 'info');
  _msg(msg.message || '', type);
  if (msg.step === 'failed') {
    Toast.error(`The upgrade failed: ${msg.error || msg.message}`);
    if (_state) _render({ ..._state, progress: msg });
  }
  if (msg.step === 'restart' && !_restartStarted) {
    _restartStarted = true;
    const { runRestartFlow } = await import('./restart.js');
    // (the frame comes before the old server stops answering; a rollback
    // can take the health watch's whole wait and the previous version's start)
    await runRestartFlow({ requireDown: true, version: msg.version, timeoutMs: 15 * 60 * 1000 });
    _restartStarted = false;
    await initUpdateNotice();
    if ($('about-update')) loadUpdatePanel();
  }
}
