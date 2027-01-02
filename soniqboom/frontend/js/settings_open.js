// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * settings_open.js — links into Settings from the rest of the page.
 *
 * Text that names a Settings page ("Settings › Music folders") is a link for
 * an account that can open that page: a button (``.settings-link``, drawn as
 * a link) that dispatches ``sb:open-settings`` with its page and anchor, which
 * app.js hands to admin.js.  For an account that can't (an admin page, not an
 * admin) it stays plain words.
 *
 *   openSettings(page, anchor)       open Settings at a page (and anchor)
 *   canOpenSettings(page, isAdmin)   may this account open ``page``?
 *   settingsLink(text, page, anchor, {isAdmin})
 *                                    the link (or plain words) as an element
 *   fillWithSettingsLinks(el, parts)  text with links in it
 *   addSettingsLinkToToast(el, text, page, anchor)
 *                                    a link in an action toast
 *   upgradeSettingsPaths(root, isAdmin)
 *                                    markup's <span class="settings-path"
 *                                    data-settings-page="…"> become links
 * A click on any ``.settings-link[data-settings-page]`` opens Settings (one
 * listener on document, installed when this module loads).
 */

import { pageOf, YOU_PAGES } from './settings_link.js';

/** Open Settings at ``page`` (and ``anchor``: an element id or a short name). */
export function openSettings(page, anchor = null) {
  document.dispatchEvent(new CustomEvent('sb:open-settings', { detail: { page, anchor } }));
}

/**
 * Does this page have Settings?  The desktop page (app.js sets
 * ``window.__sbSettingsHost``) does; the phone page (/m), which shares
 * player.js and health.js, does not — its text stays plain words.
 * (No window at all — the tests — counts as a page with Settings.)
 */
export function hasSettings() {
  return typeof window === 'undefined' || !!window.__sbSettingsHost;
}

/** May an account (``isAdmin``) open ``page`` here? */
export function canOpenSettings(page, isAdmin) {
  const p = pageOf(page);
  return !!p && hasSettings() && (!!isAdmin || YOU_PAGES.has(p));
}

/**
 * ``text`` as a link to Settings' ``page`` (and ``anchor``) — or as plain
 * words (a <span>) for an account that can't open the page.
 */
export function settingsLink(text, page, anchor = null, { isAdmin = false } = {}) {
  if (!canOpenSettings(page, isAdmin)) {
    const s = document.createElement('span');
    s.textContent = text;
    return s;
  }
  const b = document.createElement('button');
  b.type = 'button';
  b.className = 'settings-link';
  b.setAttribute('data-settings-page', pageOf(page));
  if (anchor) b.setAttribute('data-settings-anchor', anchor);
  b.textContent = text;
  return b;
}

/** Is the signed-in account an admin (auth.js's window.__sbAuth)? */
export function isAdminNow() {
  try { return hasSettings() && !!(globalThis.window && window.__sbAuth && window.__sbAuth.isAdmin); } catch { return false; }
}

/**
 * Fill ``el`` with ``parts``: strings as text, ``{ text, page, anchor }`` as a
 * Settings link (plain words for an account that can't open the page).
 * Returns ``el``.
 */
export function fillWithSettingsLinks(el, parts, { isAdmin = isAdminNow() } = {}) {
  el.textContent = '';
  for (const p of parts) {
    el.append(typeof p === 'string' ? p : settingsLink(p.text, p.page, p.anchor || null, { isAdmin }));
  }
  return el;
}

/**
 * A Settings link in an action toast (utils.js Toast.action's element),
 * before its buttons — for an account that can open the page; nothing
 * otherwise.  Returns the link (null: none).
 */
export function addSettingsLinkToToast(toastEl, text, page, anchor = null, { isAdmin = isAdminNow() } = {}) {
  if (!toastEl || !canOpenSettings(page, isAdmin)) return null;
  const a = settingsLink(text, page, anchor, { isAdmin });
  a.classList.add('sb-toast-settings-link');
  toastEl.insertBefore(a, toastEl.querySelector('button'));
  // (the toast closes as Settings opens: its × does what the toast's own keys do)
  if (typeof a.addEventListener === 'function') {
    a.addEventListener('click', () => toastEl.querySelector('button[aria-label="Dismiss"]')?.click());
  }
  return a;
}

/** The markup's Settings paths (``span.settings-path``) as links where allowed. */
export function upgradeSettingsPaths(root, isAdmin) {
  if (!root || typeof root.querySelectorAll !== 'function') return;
  for (const span of root.querySelectorAll('span.settings-path[data-settings-page]')) {
    const page = span.dataset.settingsPage;
    if (!canOpenSettings(page, isAdmin)) continue;
    span.replaceWith(settingsLink(span.textContent, page, span.dataset.settingsAnchor || null, { isAdmin }));
  }
}

if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
  document.addEventListener('click', (e) => {
    const a = e.target instanceof Element ? e.target.closest('.settings-link[data-settings-page]') : null;
    if (!a) return;
    e.preventDefault();
    openSettings(a.dataset.settingsPage, a.dataset.settingsAnchor || null);
  });
}
