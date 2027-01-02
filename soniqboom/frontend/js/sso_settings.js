// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * sso_settings.js — Settings › Users › Sign-in (admins): sign-in through a
 * reverse proxy's user header, and OpenID Connect (api/sso.py
 * GET/PUT /api/auth/sso/settings, POST /api/auth/sso/oidc/test,
 * PUT /api/auth/sso/accounts/{id}, DELETE /api/auth/sso/accounts/{id}/oidc).
 * Loaded by admin.js when the Users tab opens.  The client secret is never
 * sent back by the server: the field stays empty ("unchanged") unless a new
 * one is typed.
 */

import { esc } from './utils.js';

let _api = null;
let _showMsg = null;
let _host = null;
let _doc = null;
let _onAddress = null;  // told after a save that changed the public address
let _onRender = null;   // told after every drawing (admin.js: the form's baseline)

const MSG = 'sso-msg';

function _field(id, label, value, { type = 'text', placeholder = '', tip = '', max = 512 } = {}) {
  return `<div class="admin-setting">
      <label for="${id}">${esc(label)}</label>${tip ? `
      <p class="setting-desc">${esc(tip)}</p>` : ''}
      <input id="${id}" type="${type}" maxlength="${max}" value="${esc(value ?? '')}"
             placeholder="${esc(placeholder)}" autocomplete="off" autocapitalize="off"
             autocorrect="off" spellcheck="false" data-1p-ignore data-lpignore="true">
    </div>`;
}

function _check(id, label, on, tip = '') {
  return `<div class="admin-setting">
      <label for="${id}">${esc(label)}</label>${tip ? `
      <p class="setting-desc">${esc(tip)}</p>` : ''}
      <input id="${id}" type="checkbox"${on ? ' checked' : ''}>
    </div>`;
}

function _role(id, value) {
  return `<div class="admin-setting">
      <label for="${id}">Role of new accounts</label>
      <select id="${id}">
        <option value="readonly"${value === 'readonly' ? ' selected' : ''}>Read-only</option>
        <option value="edit"${value === 'edit' ? ' selected' : ''}>Edit</option>
      </select>
    </div>`;
}

function _render() {
  const p = _doc.proxy;
  const o = _doc.oidc;
  const oidcState = !o.enabled ? 'Off.'
    : o.available ? `On: the sign-in page shows “Sign in with ${o.label}”.`
      : `On, but not available: ${o.reason || 'incomplete settings.'}`;
  _host.innerHTML = `
    <p class="admin-hint">Both ways end in an ordinary SoniqBoom session. Password sign-in stays
      available; Subsonic apps keep using API keys and app passwords
      (<button type="button" class="settings-link" data-settings-page="account" data-settings-anchor="my-api-keys">Settings › Account</button>).</p>

    <h4 class="sso-sub">Public address</h4>
    <div class="admin-settings-grid sso-grid">
      ${_field('sso-base', 'Public address', _doc.public_base_url, { placeholder: 'https://music.example.com', tip: 'The address people open SoniqBoom at. OpenID Connect returns there (never to the address a request names), and share links start with it while Settings › Services › External access is on.' })}
    </div>

    <h4 class="sso-sub">Reverse-proxy header</h4>
    <div class="admin-settings-grid sso-grid">
      ${_check('sso-p-enabled', 'Sign in with the proxy’s user header', p.enabled, 'Signs requests from the trusted proxy addresses below in as the user named in the proxy’s user header, for a proxy that signs every request in (Authelia, Authentik, Caddy forward_auth, nginx auth_request); from any other address the header is ignored.')}
      ${_field('sso-p-trusted', 'Trusted proxy addresses', p.trusted, { placeholder: '172.18.0.5', max: 2048, tip: 'The proxy’s own address(es), or a network of at most /16 (IPv6 /64) holding only proxies — never a Docker gateway while SoniqBoom’s port is published. A request from any other address is never signed in by the header.' })}
      ${_field('sso-p-header', 'User header', p.user_header, { placeholder: 'Remote-User', max: 64 })}
      ${_field('sso-p-groups', 'Groups header', p.groups_header, { placeholder: 'Remote-Groups (optional)', max: 64 })}
      ${_field('sso-p-admin', 'Admin group', p.admin_group, { placeholder: 'optional', max: 128, tip: 'Members of this group are administrators. An account the header created goes back to the default role when it leaves the group.' })}
      ${_check('sso-p-auto', 'Create accounts for new users', p.auto_create)}
      ${_role('sso-p-role', p.default_role)}
      ${_field('sso-p-logout', 'Proxy logout address', p.logout_url, { placeholder: 'https://auth.example.com/logout (optional)', tip: 'Sign out sends the browser here, so the proxy ends its own sign-in too.' })}
    </div>
    <div class="admin-hint sso-peer">${_doc.proxy.peer_exact
      ? `This page reached the server from <code>${esc(_doc.your_address || '?')}</code>.`
      : 'Header sign-in needs the server started with the <code>soniqboom</code> command.'}</div>

    <h4 class="sso-sub">OpenID Connect</h4>
    <div class="admin-settings-grid sso-grid">
      ${_check('sso-o-enabled', 'Sign in with an OpenID Connect provider', o.enabled)}
      ${_field('sso-o-label', 'Button label', o.label, { placeholder: 'Authentik', max: 40, tip: 'The sign-in page shows “Sign in with <label>”.' })}
      ${_field('sso-o-issuer', 'Issuer', o.issuer, { placeholder: 'https://auth.example.com/application/o/soniqboom/', tip: 'The provider’s issuer address; its /.well-known/openid-configuration is read from there.' })}
      ${_field('sso-o-client', 'Client ID', o.client_id, { max: 256 })}
      ${_field('sso-o-secret', 'Client secret', '', { type: 'password', max: 1024, placeholder: o.client_secret_set ? 'saved — type to replace' : 'none' })}
      ${_field('sso-o-scopes', 'Scopes', o.scopes, { placeholder: 'openid profile email' })}
      ${_field('sso-o-uclaim', 'User name claim', o.username_claim, { placeholder: 'preferred_username', max: 64 })}
      ${_field('sso-o-gclaim', 'Groups claim', o.groups_claim, { placeholder: 'groups (optional)', max: 64 })}
      ${_field('sso-o-admin', 'Admin group', o.admin_group, { placeholder: 'optional', max: 128, tip: 'Members of this group are administrators. An account the provider created goes back to the default role when it leaves the group.' })}
      ${_check('sso-o-auto', 'Create accounts for new users', o.auto_create)}
      ${_role('sso-o-role', o.default_role)}
      ${_check('sso-o-linkname', 'Link an existing account by user name', o.link_by_username, 'At the first sign-in, links the account with the same user name to the provider — turn it on only when the provider controls the user names (your own Authelia, Authentik or Keycloak): with a provider where people pick their own name, someone could take over a matching account. Off by default. An administrator’s account is linked this way only for a member of the admin group.')}
      ${_check('sso-o-linkmail', 'Link an existing account by verified email', o.link_by_email, 'At the first sign-in, links the account whose email (below) is the provider’s verified email to the provider.')}
      ${_check('sso-o-hide', 'Password sign-in for administrators only', o.hide_password, 'Other users sign in with the provider, and their account password works nowhere else either: Subsonic apps that use it stop working and need a Subsonic app password or an API key; stream links need an app password (Settings › Account). Administrators keep their password, so they can always get in.')}
    </div>
    <div class="admin-hint">Return address to register at the provider:
      <code>${esc(o.redirect_uri || 'set the public address first')}</code></div>
    <div class="admin-hint" role="status" aria-live="polite">Status: ${esc(oidcState)}</div>
    <div class="admin-io-row" style="gap:8px;flex-wrap:wrap;margin-top:8px">
      <button type="button" id="sso-save">Save sign-in settings</button>
      <button type="button" id="sso-test" class="btn-secondary">Test provider</button>
    </div>
    <div id="${MSG}" class="admin-msg" style="display:none"></div>

    <h4 class="sso-sub">Accounts</h4>
    <div class="admin-hint">The email address an OpenID Connect sign-in may link by, and which
      accounts are linked to the provider.</div>
    <div id="sso-accounts" class="sso-accounts"></div>`;
  _host.querySelector('#sso-save').addEventListener('click', _save);
  _host.querySelector('#sso-test').addEventListener('click', _test);
  _loadAccounts();
  try { _onRender?.(); } catch (_) { /* the caller's */ }
}

function _val(id) { return _host.querySelector(`#${id}`)?.value ?? ''; }
function _on(id) { return !!_host.querySelector(`#${id}`)?.checked; }

async function _save(e) {
  const btn = e?.currentTarget || _host?.querySelector('#sso-save');
  if (!btn) return false;
  const body = {
    proxy: {
      enabled: _on('sso-p-enabled'), trusted: _val('sso-p-trusted'),
      user_header: _val('sso-p-header'), groups_header: _val('sso-p-groups'),
      admin_group: _val('sso-p-admin'), auto_create: _on('sso-p-auto'),
      default_role: _val('sso-p-role'), logout_url: _val('sso-p-logout'),
    },
    oidc: {
      enabled: _on('sso-o-enabled'), label: _val('sso-o-label'), issuer: _val('sso-o-issuer'),
      client_id: _val('sso-o-client'), scopes: _val('sso-o-scopes'),
      username_claim: _val('sso-o-uclaim'), groups_claim: _val('sso-o-gclaim'),
      admin_group: _val('sso-o-admin'), auto_create: _on('sso-o-auto'),
      default_role: _val('sso-o-role'), link_by_username: _on('sso-o-linkname'),
      link_by_email: _on('sso-o-linkmail'), hide_password: _on('sso-o-hide'),
    },
  };
  // (the public address only while its field is here: a body without it
  // leaves the saved one as it is — an absent field must never clear it)
  // (nor one not changed here: Services › External access may have saved
  // another since this form was drawn)
  if (_host.querySelector('#sso-base') && _val('sso-base') !== (_doc.public_base_url || '')) {
    body.public_base_url = _val('sso-base');
  }
  const secret = _val('sso-o-secret');
  if (secret) body.oidc.client_secret = secret;
  if (body.proxy.enabled && !body.proxy.trusted.trim()) {
    _showMsg(MSG, 'Enter the trusted proxy address first.', 'err');
    return false;
  }
  btn.disabled = true;
  try {
    _doc = await (await _api('/auth/sso/settings', { method: 'PUT', body: JSON.stringify(body) })).json();
    _render();
    _showMsg(MSG, 'Saved.', 'ok');
    if ('public_base_url' in body) Promise.resolve(_onAddress?.()).catch(() => {});
    return true;
  } catch (err) {
    _showMsg(MSG, `Not saved: ${err.message}`, 'err');
    return false;
  } finally {
    if (btn.isConnected) btn.disabled = false;
  }
}

/** Save the Sign-in form as its Save button does (admin.js: the unsaved-changes
 *  bar and the close question).  True when saved. */
export function saveSsoSettings() {
  return _host ? _save() : Promise.resolve(false);
}

async function _test(e) {
  const btn = e.currentTarget;
  btn.disabled = true;
  try {
    const j = await (await _api('/auth/sso/oidc/test', { method: 'POST' })).json();
    const warn = (j.warnings || []).join(' ');
    _showMsg(MSG, `The provider answers: ${j.keys} signing key(s).${warn ? ` ${warn}` : ''}`,
      warn ? 'warn' : 'ok');
  } catch (err) {
    _showMsg(MSG, err.message, 'err');
  } finally {
    btn.disabled = false;
  }
}

async function _loadAccounts() {
  const box = _host.querySelector('#sso-accounts');
  try {
    const { users } = await (await _api('/users')).json();
    box.replaceChildren(...users.map(_accountRow));
  } catch (err) {
    box.textContent = `Couldn't load accounts: ${err.message}`;
  }
}

function _accountRow(u) {
  const row = document.createElement('div');
  row.className = 'sso-account';
  const how = u.auth_source === 'oidc' ? 'created by OpenID Connect'
    : u.auth_source === 'proxy' ? 'created by the proxy header' : '';
  row.innerHTML = `
    <span class="sso-account-name">${esc(u.username)}${how ? ` <em>(${esc(how)})</em>` : ''}</span>
    <input type="text" class="sso-account-email" maxlength="254" placeholder="email"
           aria-label="Email of ${esc(u.username)}" value="${esc(u.email || '')}"
           autocomplete="off" spellcheck="false">
    <span class="sso-account-link">${u.oidc_sub ? 'linked' : 'not linked'}</span>
    <button type="button" class="btn-secondary sso-unlink"${u.oidc_sub ? '' : ' hidden'}>Unlink</button>`;
  const input = row.querySelector('.sso-account-email');
  input.addEventListener('change', async () => {
    try {
      await _api(`/auth/sso/accounts/${encodeURIComponent(u.id)}`, {
        method: 'PUT', body: JSON.stringify({ email: input.value.trim() }) });
      _showMsg(MSG, `Saved the email of ${u.username}.`, 'ok');
    } catch (err) {
      _showMsg(MSG, `Not saved: ${err.message}`, 'err');
      input.value = u.email || '';
    }
  });
  row.querySelector('.sso-unlink').addEventListener('click', async () => {
    try {
      await _api(`/auth/sso/accounts/${encodeURIComponent(u.id)}/oidc`, { method: 'DELETE' });
      _showMsg(MSG, `${u.username} is no longer linked to the provider.`, 'ok');
      _loadAccounts();
    } catch (err) {
      _showMsg(MSG, `Not unlinked: ${err.message}`, 'err');
    }
  });
  return row;
}

export async function loadSsoSettings(host, { api, showMsg, onRender = null, onAddress = null }) {
  if (!host) return;
  _host = host;
  _api = api;
  _showMsg = showMsg;
  _onRender = onRender;
  _onAddress = onAddress;
  try {
    _doc = await (await api('/auth/sso/settings')).json();
    _render();
  } catch (err) {
    host.textContent = `Couldn't load the sign-in settings: ${err.message}`;
  }
}
