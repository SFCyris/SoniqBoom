// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * app_password.js — a Subsonic app password for a page without Settings'
 * own block (the phone page; the desktop's Settings › Account has its own in
 * admin.js).  No DOM.
 *
 *   generateAppPassword(len = 24) → a random password from an unambiguous
 *       alphabet (no 0/O, 1/l/I), unbiased (rejection sampling) — the rule
 *       of admin.js ``_randomSubsonicPassword``.
 *   setAppPassword(password, currentPassword, { fetchImpl }) →
 *       { ok, status, user, error } — ``PUT /api/me/subsonic-password``.
 *       The server asks for the login password (``currentPassword``) and
 *       answers 403 without it, 400 for a password equal to the login one,
 *       409 when the login password was reset meanwhile.  Never throws: a
 *       network failure is { ok: false, status: 0, error }.
 */

const ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789';

export function generateAppPassword(len = 24, rand = (n) => crypto.getRandomValues(new Uint8Array(n))) {
  const limit = 256 - (256 % ALPHABET.length);
  let out = '';
  while (out.length < len) {
    for (const b of rand(len * 2)) {
      if (b < limit && out.length < len) out += ALPHABET[b % ALPHABET.length];
    }
  }
  return out;
}

export async function setAppPassword(password, currentPassword, opts = {}) {
  const f = opts.fetchImpl || ((...a) => fetch(...a));
  let res;
  try {
    res = await f('/api/me/subsonic-password', {
      method: 'PUT',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ password, current_password: currentPassword || '' }),
    });
  } catch (err) {
    return { ok: false, status: 0, user: null,
             error: "Couldn't reach the server \u2014 try again." };
  }
  let body = null;
  try { body = await res.json(); } catch { /* not JSON */ }
  if (res.ok) return { ok: true, status: res.status, user: body?.user || null, error: null };
  const detail = typeof body?.detail === 'string' ? body.detail : `Could not save (${res.status}).`;
  return { ok: false, status: res.status, user: null, error: detail };
}
