// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * phone_card.js — "SoniqBoom on your phone": a QR code of the address a
 * phone can open, the apps that connect, and "Create an app password".
 * Settings › Account (compact: the QR only, beside the Subsonic card), the
 * desktop Home card and the phone page build it from here.  Styles:
 * css/phone-card.css.
 *
 *   phoneTarget({ publicUrl, origin, isAdmin }) →
 *       { url, source: 'public' | 'origin' }   — the Public address
 *           (ui-config ``public_url``) first, else this page's own origin —
 *           either only when its host is not a loopback one;
 *       { url: null, reason: 'loopback', admin } — only a loopback origin
 *           and no Public address: a phone can't reach it.
 *   phoneAppAddress({ publicUrl, origin }) → the server address an app on
 *       THIS device is given: the Public address, else this page's own origin
 *       (the phone page: the phone reached it), whatever its host.
 *   renderPhoneCard(el, { target, clients, onCreatePassword,
 *                         canCreatePassword, compact, appAddress }) → { url }
 *       Fills ``el``.  ``appAddress`` (the phone page, ``phoneAppAddress``):
 *       no QR code and no Public-address hint — the card is already on the
 *       phone — but the server address to type into an app.  ``onCreatePassword``: each shell's own flow (the
 *       desktop opens Settings › Account at the app-password block, the phone
 *       uses app_password.js); no key without it, nor when
 *       ``canCreatePassword`` is false (ui-config
 *       ``can_create_app_password``).  ``compact``: the QR and its caption
 *       only.  ``onSetAddress`` (administrators, the desktop): a link under
 *       the address to Settings › Services › External access.
 */

import { encode, toSvg } from './qr.js';
import { SUBSONIC_CLIENTS, clientsByPlatform } from './subsonic_clients.js';

const LEAD = 'Open it on your phone, or use an app \u2014 offline, CarPlay, Android Auto';
const ADMIN_NO_ADDRESS = 'Open SoniqBoom at this server\u2019s network address, or set an external address in Settings \u203a Services, to show a code for your phone.';
const APP_ADDRESS_LEAD = 'In the app, enter this server address, then your user name and an app password:';
const USER_NO_ADDRESS = 'This page is open at an address only this computer can reach. '
  + 'Ask your administrator for the address to use on your phone.';

/** ``host`` (URL.hostname) names this computer only. */
export function isLoopbackHost(host) {
  const h = String(host || '').toLowerCase().replace(/^\[|\]$/g, '');
  if (!h) return true;
  if (h === 'localhost' || h.endsWith('.localhost')) return true;
  if (h === '0.0.0.0' || h === '::' || h === '::1' || h === '0:0:0:0:0:0:0:1') return true;
  if (/^127\.\d{1,3}\.\d{1,3}\.\d{1,3}$/.test(h)) return true;
  // (an IPv4-mapped loopback, as URL writes it: ::ffff:7f00:1)
  if (/^::ffff:(127\.|7f[0-9a-f]{2}:)/.test(h)) return true;
  return false;
}

function _httpUrl(text) {
  if (typeof text !== 'string' || !text.trim()) return null;
  try {
    const u = new URL(text.trim());
    if (u.protocol !== 'http:' && u.protocol !== 'https:') return null;
    return u;
  } catch { return null; }
}

export function phoneTarget({ publicUrl, origin, isAdmin } = {}) {
  const pub = _httpUrl(publicUrl);
  // (a Public address naming this computer is no help to a phone either)
  if (pub && !isLoopbackHost(pub.hostname)) return { url: pub.href.replace(/\/+$/, ''), source: 'public' };
  const own = _httpUrl(origin);
  if (own && !isLoopbackHost(own.hostname)) return { url: own.origin, source: 'origin' };
  return { url: null, reason: 'loopback', admin: !!isAdmin };
}

export function phoneAppAddress({ publicUrl, origin } = {}) {
  const pub = _httpUrl(publicUrl);
  if (pub && !isLoopbackHost(pub.hostname)) return pub.href.replace(/\/+$/, '');
  const own = _httpUrl(origin);
  return own ? own.origin : null;
}

function _el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

export function renderPhoneCard(el, opts = {}) {
  const { target = { url: null }, clients = SUBSONIC_CLIENTS, onCreatePassword,
          canCreatePassword = true, compact = false, appAddress = null, onSetAddress } = opts;
  el.textContent = '';
  el.classList.add('phone-card');
  el.classList.toggle('phone-card--compact', !!compact);
  const onPhone = typeof appAddress === 'string' && !!appAddress;
  const url = onPhone ? null : (target.url || null);
  el.classList.toggle('phone-card--no-qr', !url);
  el.classList.toggle('phone-card--on-phone', onPhone);
  if (url) {
    const fig = _el('figure', 'phone-card-qr');
    let svg = '';
    try {
      svg = toSvg(encode(url, { ecc: 'M' }), { quiet: 4, label: `QR code of ${url}` });
    } catch { /* too long for a QR code: the address in text stays */ }
    if (svg) {
      const box = _el('div', 'phone-card-qr-img');
      box.innerHTML = svg;                      // (built here: no outside markup)
      fig.appendChild(box);
      fig.appendChild(_el('figcaption', 'phone-card-qr-caption', 'Scan with your phone\u2019s camera'));
      el.appendChild(fig);
    }
  }
  if (compact) {
    if (!url) {
      el.appendChild(_el('p', 'phone-card-note', target.admin ? ADMIN_NO_ADDRESS : USER_NO_ADDRESS));
    }
    return { url };
  }
  const body = _el('div', 'phone-card-body');
  if (onPhone) {
    body.appendChild(_el('p', 'phone-card-lead', APP_ADDRESS_LEAD));
    const row = _el('div', 'phone-card-url');
    row.appendChild(_el('code', null, appAddress));
    body.appendChild(row);
  } else if (url) {
    const row = _el('div', 'phone-card-url');
    row.appendChild(_el('code', null, url));
    body.appendChild(row);
    body.appendChild(_el('p', 'phone-card-lead', LEAD));
  } else {
    body.appendChild(_el('p', 'phone-card-note', target.admin ? ADMIN_NO_ADDRESS : USER_NO_ADDRESS));
  }
  if (!onPhone && typeof onSetAddress === 'function') {
    const set = _el('button', 'settings-link phone-card-set',
      target.source === 'public' ? 'Change the external address' : 'Behind a proxy? Set the external address');
    set.type = 'button';
    set.addEventListener('click', () => onSetAddress(set));
    body.appendChild(set);
  }
  const apps = _el('div', 'phone-card-apps');
  for (const group of clientsByPlatform(clients)) {
    const line = _el('div', 'phone-card-platform');
    line.appendChild(_el('span', 'phone-card-platform-label', group.label));
    const names = _el('span', 'phone-card-platform-apps');
    group.clients.forEach((c) => {
      const chip = _el('span', 'phone-card-app' + (c.status === 'tested' ? ' is-tested' : ''), c.name);
      if (c.status === 'tested') {
        chip.title = c.tested_on ? `Tested with SoniqBoom (${c.tested_on})` : 'Tested with SoniqBoom';
        chip.appendChild(_el('span', 'phone-card-app-tag', 'tested'));
      } else {
        chip.title = 'Reported compatible';
      }
      names.appendChild(chip);
    });
    line.appendChild(names);
    apps.appendChild(line);
  }
  body.appendChild(apps);
  if (typeof onCreatePassword === 'function' && canCreatePassword !== false) {
    const btn = _el('button', 'phone-card-pw', 'Create an app password');
    btn.type = 'button';
    btn.addEventListener('click', () => onCreatePassword(btn));
    body.appendChild(btn);
  }
  el.appendChild(body);
  return { url };
}
