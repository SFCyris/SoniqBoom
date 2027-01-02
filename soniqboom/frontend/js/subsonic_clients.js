// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * subsonic_clients.js — the one list of Subsonic apps the pages name
 * (Settings › Account › Subsonic apps, the Services hint, the phone card).
 * No DOM.
 *
 * ``status``: 'tested' — checked against this server (``tested_on``, the
 * date); 'reported' — reported compatible, not checked here.  Names and
 * platforms only: no store links.
 */

export const PLATFORM_LABELS = { ios: 'iPhone and iPad', android: 'Android', desktop: 'Computer' };

export const SUBSONIC_CLIENTS = Object.freeze([
  { name: 'Amperfy',       platforms: ['ios'],            status: 'tested', tested_on: '2026-10-30' },
  { name: 'DSub',          platforms: ['android'],        status: 'reported' },
  { name: 'Substreamer',   platforms: ['ios', 'android'], status: 'reported' },
  { name: 'play:Sub',      platforms: ['ios'],            status: 'reported' },
  { name: 'Symfonium',     platforms: ['android'],        status: 'reported' },
  { name: 'Tempo',         platforms: ['android'],        status: 'reported' },
  { name: 'Feishin',       platforms: ['desktop'],        status: 'reported' },
  { name: 'Sublime Music', platforms: ['desktop'],        status: 'reported' },
].map((c) => Object.freeze({ ...c, platforms: Object.freeze([...c.platforms]) })));

/** The apps with ``status`` ('tested' | 'reported'), in list order. */
export function clientsWithStatus(status, list = SUBSONIC_CLIENTS) {
  return list.filter((c) => c.status === status);
}

/** The apps per platform: [{ platform, label, clients }] for the platforms
 *  that have any, tested apps first within each. */
export function clientsByPlatform(list = SUBSONIC_CLIENTS) {
  const out = [];
  for (const platform of Object.keys(PLATFORM_LABELS)) {
    const clients = list.filter((c) => c.platforms.includes(platform));
    clients.sort((a, b) => (a.status === 'tested' ? 0 : 1) - (b.status === 'tested' ? 0 : 1));
    if (clients.length) out.push({ platform, label: PLATFORM_LABELS[platform], clients });
  }
  return out;
}

/** The names as one line ("Amperfy, DSub, …"), tested apps first. */
export function clientsLine(list = SUBSONIC_CLIENTS) {
  return [...clientsWithStatus('tested', list), ...clientsWithStatus('reported', list)]
    .map((c) => c.name).join(', ');
}
