// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * settings_link.js — Settings' pages and their addresses, without the DOM.
 *
 * Settings is one dialog of 13 pages in three groups (index.html: the rail of
 * #admin-panel; admin.js shows them).  A page's address is
 * ``#settings/<page>[/<anchor>]``: read once when the page loads (app.js), kept
 * up to date with ``history.replaceState`` while Settings is open and removed
 * when it closes (admin.js).  Settings never adds a history entry and never
 * opens on ``hashchange`` / ``popstate`` (the browser's Back while it is open
 * closes it, through the unsaved-changes question, and the view under it
 * stays).  The views' own addresses (``#/…``, routes.js) are the history's
 * entries; while Settings is open its address stands in for the view's, which
 * comes back on close (``urlWithoutSettings``: the entry's ``sbRoute``).
 *
 * Other modules open Settings with
 * ``document.dispatchEvent(new CustomEvent('sb:open-settings', { detail: { page, anchor } }))``
 * (app.js loads admin.js and calls ``Admin.open``) — only app.js imports
 * admin.js.
 */

/** The pages in rail order: [slug, group]. */
export const PAGES = [
  ['playback', 'you'], ['appearance', 'you'], ['account', 'you'],
  ['music-folders', 'library'], ['library-options', 'library'],
  ['online-collections', 'library'], ['metadata', 'library'],
  ['renderers', 'server'], ['services', 'server'], ['users', 'server'],
  ['storage', 'server'], ['log', 'server'], ['about', 'server'],
];
const _SLUGS = new Set(PAGES.map(([p]) => p));

/** The pages every signed-in account has (the rest are an admin's). */
export const YOU_PAGES = new Set(PAGES.filter(([, g]) => g === 'you').map(([p]) => p));

/** The tab ids Settings had before its pages (old links, data-tab-target). */
export const OLD_TABS = {
  'tab-library': 'music-folders', 'tab-renderers': 'renderers', 'tab-backup': 'storage',
  'tab-system': 'services', 'tab-metadata': 'metadata', 'tab-collections': 'online-collections',
  'tab-users': 'users', 'tab-log': 'log',
};

/** Short anchors an address may use instead of an element id. */
export const ANCHORS = {
  sharing: 'svc-toggle-sharing', channels: 'system-channels-section',
  cast: 'cast-settings-section', subsonic: 'subsonic-options-section',
  'public-address': 'services-public-address', updates: 'about-update',
  restart: 'btn-restart-app', 'sign-in': 'sso-section', hvsc: 'hvsc-section',
  scrobbling: 'account-scrobbling-section', password: 'account-password-section',
  backup: 'btn-admin-export', 'log-levels': 'setting-log-level',
};

/** The page a slug, a pane id (``tab-<slug>``) or an old tab id names; null for none. */
export function pageOf(x) {
  if (typeof x !== 'string' || !x) return null;
  if (_SLUGS.has(x)) return x;
  if (Object.hasOwn(OLD_TABS, x)) return OLD_TABS[x];
  if (x.startsWith('tab-') && _SLUGS.has(x.slice(4))) return x.slice(4);
  return null;
}

/**
 * The rail's keys: from entry ``i`` of ``n``, where Up / Down (wrapping),
 * Home and End go; null for any other key.
 */
export function railTarget(key, i, n) {
  if (!(n > 0) || i < 0 || i >= n) return null;
  if (key === 'ArrowDown') return (i + 1) % n;
  if (key === 'ArrowUp') return (i - 1 + n) % n;
  if (key === 'Home') return 0;
  if (key === 'End') return n - 1;
  return null;
}

/** The pane id of a page. */
export const paneOf = (page) => `tab-${page}`;

/** The element id an anchor names (a short name, else the id itself). */
export function anchorId(anchor) {
  if (typeof anchor !== 'string' || !anchor) return null;
  return Object.hasOwn(ANCHORS, anchor) ? ANCHORS[anchor] : anchor;
}

const _ANCHOR_RE = /^[A-Za-z][\w-]{0,79}$/;

/**
 * ``#settings``, ``#settings/<page>`` or ``#settings/<page>/<anchor>`` →
 * ``{ page, anchor }`` (``page`` null: Settings' own choice); anything else → null.
 * An unknown page reads as null (the default page), a malformed anchor as none.
 */
export function parseSettingsHash(hash) {
  if (typeof hash !== 'string') return null;
  let h = hash.startsWith('#') ? hash.slice(1) : hash;
  try { h = decodeURIComponent(h); } catch { return null; }
  if (h !== 'settings' && !h.startsWith('settings/')) return null;
  const [, page = '', anchor = ''] = h.split('/');
  return {
    page: pageOf(page),
    anchor: _ANCHOR_RE.test(anchor) ? anchor : null,
  };
}

/** The address of a page (and anchor). */
export function settingsHash(page, anchor = null) {
  const p = pageOf(page);
  if (!p) return '#settings';
  return `#settings/${p}${anchor && _ANCHOR_RE.test(anchor) ? `/${anchor}` : ''}`;
}

/** Is ``hash`` a Settings address? */
export const isSettingsHash = (hash) => parseSettingsHash(hash) !== null;

// A hash another part of the page may have put there (``#top``): one '#',
// not a Settings address.  Anything else counts as no hash.
const _plainHash = (h) => (typeof h === 'string' && /^#[^#]*$/.test(h) && h !== '#'
  && !isSettingsHash(h) ? h : '');

/**
 * ``loc``'s path and query with the address of a Settings page (and anchor)
 * as its hash.  A URL has one hash: the Settings address takes the place of
 * any other (``hashBefore`` keeps that one, for ``urlWithoutSettings``).
 */
export function urlWithSettings(page, anchor = null, loc = globalThis.location) {
  return `${loc.pathname}${loc.search}${settingsHash(page, anchor)}`;
}

/**
 * The hash a Settings address is about to take the place of: ``loc``'s own,
 * unless that already is a Settings address (then ``kept``, the one taken
 * the first time).  '' for none.
 */
export function hashBefore(loc = globalThis.location, kept = '') {
  const h = (loc && loc.hash) || '';
  return isSettingsHash(h) ? _plainHash(kept) : _plainHash(h);
}

/**
 * ``loc``'s path, query and hash — without a Settings address.  When the
 * hash is a Settings address, the address of the view under Settings comes
 * back in its place: the entry's own (``state.sbRoute``, library.js routes —
 * a view opened while Settings was open counts; none for a view with no
 * address), else ``restore`` (the hash it took the place of — ``hashBefore``)
 * on an entry the library never wrote.
 */
export function urlWithoutSettings(loc = globalThis.location, restore = '', state = globalThis.history?.state) {
  const h = (loc && loc.hash) || '';
  // (an entry of a view with no address — sbRoute '' — comes back with none)
  const mine = state && typeof state === 'object' && typeof state.sbRoute === 'string';
  const hash = !h ? '' : isSettingsHash(h) ? (mine ? _plainHash(state.sbRoute) : _plainHash(restore)) : h;
  return `${loc.pathname}${loc.search}${hash}`;
}

/**
 * Why this account has no password to change here (null: it has one).
 * "Password sign-in for administrators only" (another account's password
 * signs in nowhere), or an account the sign-in proxy or OpenID Connect made
 * whose password is one nobody was told (``local_password`` false: no
 * administrator has set one, and it never signed in with one).
 */
export function ssoOnlyAccount(user) {
  return !!user && (user.auth_source === 'oidc' || user.auth_source === 'proxy')
    && user.local_password !== true;
}
export function accountPasswordNote(user, { passwordHidden = false } = {}) {
  if (!user) return null;
  if (user.auth_source === 'oidc' && ssoOnlyAccount(user)) {
    return 'You sign in with OpenID Connect, so there is no SoniqBoom password to change here.';
  }
  if (user.auth_source === 'proxy' && ssoOnlyAccount(user)) {
    return 'You sign in through this server’s sign-in proxy, so there is no SoniqBoom password to change here.';
  }
  if (passwordHidden && user.role !== 'admin') {
    return 'On this server, accounts other than administrators sign in with the sign-in provider, so there is no SoniqBoom password to change. Subsonic apps use an app password or an API key (below).';
  }
  return null;
}
