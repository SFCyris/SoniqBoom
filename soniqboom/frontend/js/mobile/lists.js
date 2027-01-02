// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * lists.js — the phone Library's group lists and album pages (pure: no DOM,
 * no fetch; tests/js/m_lists.test.mjs).
 *
 * - The A–Z strip beside a long list by name (Artists, Albums, Genres …):
 *   which letter a name files under, where a letter's rows start, which
 *   letter a finger on the strip is at.
 * - The filter over a group list: the same word-start test as the folder
 *   filter (folders.js), each name folded once per list.
 * - An album's page: the track number in front of each row (the disc too on
 *   an album of several discs), and which album a track's "Go to album"
 *   opens (``albumOfTrack``: the desktop's Album link rule).
 */
import { foldName, foldedMatcher } from './folders.js';

/** The strip's letters, top to bottom: '#' (a digit, a sign, any other
 *  script) at the foot, as on the desktop's rail and a phone's index. */
export const AZ_LETTERS = Object.freeze([
  'A', 'B', 'C', 'D', 'E', 'F', 'G', 'H', 'I', 'J', 'K', 'L', 'M',
  'N', 'O', 'P', 'Q', 'R', 'S', 'T', 'U', 'V', 'W', 'X', 'Y', 'Z', '#',
]);

/** The group lists that are in order by name (Years are by number). */
export const AZ_GROUPS = Object.freeze(new Set([
  'artists', 'album_artists', 'albums', 'genres', 'composers', 'games', 'platforms', 'parties',
]));

/** Rows a list needs before the strip shows (the desktop rail's rule). */
export const AZ_MIN_ROWS = 40;

/** The letter a name files under: its first letter A–Z, else '#'. */
export function initialOf(name) {
  const c = String(name ?? '').trim().charAt(0).toUpperCase();
  return c >= 'A' && c <= 'Z' ? c : '#';
}

/** Where letter ``ch`` starts in a list whose names file under ``initials``
 *  (one per row): its first row; no row under it — the first row after it
 *  (a letter further down the alphabet), else the last row; '#' with none:
 *  -1 (the desktop rail's rule). */
export function indexForLetter(initials, ch) {
  const n = initials.length;
  if (!n) return -1;
  let i = initials.indexOf(ch);
  if (i >= 0) return i;
  if (ch === '#') return -1;
  i = initials.findIndex((c) => c !== '#' && c > ch);
  return i >= 0 ? i : n - 1;
}

/** The letter under a finger ``y`` px down a strip ``height`` px tall
 *  (clamped to the first and the last). */
export function letterAt(y, height, letters = AZ_LETTERS) {
  if (!(height > 0)) return letters[0];
  const i = Math.floor((Number(y) / height) * letters.length);
  return letters[Math.max(0, Math.min(letters.length - 1, i))];
}

// The folded name of each item, once per item (a list of 30,000 is filtered
// at every key).
const _folded = new WeakMap();

/** The items whose name (``nameOf(item)``) a word of begins with the text
 *  typed (folders.js ``foldedMatcher``: case and accents don't count; a
 *  script without spaces matches anywhere).  Empty text: ``items`` itself. */
export function filterItems(items, nameOf, query) {
  const m = foldedMatcher(query);
  if (!m) return items;
  const out = [];
  for (const it of items) {
    let s = it && typeof it === 'object' ? _folded.get(it) : undefined;
    if (s === undefined) {
      s = foldName(nameOf(it));
      if (it && typeof it === 'object') _folded.set(it, s);
    }
    if (m(s)) out.push(it);
  }
  return out;
}

// A tag's number: an int, an integral float, or "3/12" (the ``track:`` /
// ``disc:`` operators read them alike — store._ordinal).
function _ordinal(v) {
  if (typeof v === 'number') return Number.isInteger(v) && v > 0 ? v : 0;
  const m = /^\s*(\d+)/.exec(String(v ?? ''));
  return m ? parseInt(m[1], 10) : 0;
}

// The total of a "1/2" tag (0 without one).
function _ofTotal(v) {
  const m = /\/\s*(\d+)/.exec(String(v ?? ''));
  return m ? parseInt(m[1], 10) : 0;
}

/** Is this album on several discs (a row on disc 2 or more, or a disc total
 *  above 1 — ``total_discs`` or a "1/2" disc tag)? */
export function isMultiDisc(tracks) {
  for (const t of tracks || []) {
    if (!t) continue;
    if (_ordinal(t.disc_number) > 1 || _ordinal(t.total_discs) > 1 || _ofTotal(t.disc_number) > 1) return true;
  }
  return false;
}

/** The number shown in front of an album's row: "7", or "2-07" on an album
 *  of several discs; '–' for a track without a number. */
export function trackNumberLabel(t, multiDisc = false) {
  const n = _ordinal(t && t.track_number);
  if (!n) return '–';
  const d = _ordinal(t && t.disc_number);
  return multiDisc && d ? `${d}-${String(n).padStart(2, '0')}` : String(n);
}

// [m-album-scope:begin] — the desktop's rule (library.js [album-scope], the
// Album link and "Go to album"); tests/js/m_album_scope.test.mjs runs both
// copies over the same albums.
/** Which tracks a track's album is, when the track has no album artist
 *  (with one, the album artist and the name say it).  ``rows``: every track
 *  tagged with the album's name.  Tracks of the name whose album artist is
 *  someone else stay out (unless in the track's own folder: a partly tagged
 *  album).  The album folder is the track's folder (a disc folder — CD1,
 *  Disc 2 — counts as its parent): a folder of several artists is a
 *  compilation, opened whole; a folder of the track's artist alone — the
 *  artist's tracks of the name in folders of their own (not his track on a
 *  same-named compilation, nor another artist's "Greatest Hits").  Two
 *  artists' tracks with the same disc and track number in one folder: two
 *  albums — the track's artist's alone.  → ``{rows, whole}`` (``whole``: more
 *  than one artist); the rows keep the order they came in. */
const _DISC_DIR_RE = /^(?:cd|dis[ck])[\s._-]*\d+$/i;
export function albumFolderOf(path) {
  const parts = String(path || '').split('/');
  parts.pop();
  if (parts.length > 1 && _DISC_DIR_RE.test(parts[parts.length - 1].trim())) parts.pop();
  return parts.join('/');
}
export function albumOfTrack(t, rows) {
  const fold = (s) => String(s == null ? '' : s).trim().toLowerCase();
  const num = (v) => { const n = parseInt(v, 10); return Number.isFinite(n) && n > 0 ? n : 0; };
  const discOf = (r) => {
    const n = num(r.disc_number);
    if (n) return n;
    const parts = String(r.path || '').split('/');
    const dir = (parts[parts.length - 2] || '').trim();
    return _DISC_DIR_RE.test(dir) ? num(dir.replace(/\D+/g, '')) : 0;
  };
  const me = fold(t.artist);
  const folder = albumFolderOf(t.path);
  const pool = rows.filter((r) => r && (!fold(r.album_artist) || fold(r.album_artist) === me
                                        || albumFolderOf(r.path) === folder));
  if (t.id != null && !pool.some((r) => r.id === t.id)) pool.push(t);
  const artistsIn = new Map();     // album folder → its artists
  for (const r of pool) {
    const f = albumFolderOf(r.path);
    if (!artistsIn.has(f)) artistsIn.set(f, new Set());
    artistsIn.get(f).add(fold(r.artist));
  }
  const several = (f) => artistsIn.get(f).size > 1;
  const mine = pool.filter((r) => fold(r.artist) === me);
  const members = several(folder)
    ? pool.filter((r) => albumFolderOf(r.path) === folder)
    : mine.filter((r) => !several(albumFolderOf(r.path)));
  const seen = new Map();          // "disc/track" → the artist with that number
  for (const r of members) {
    const n = num(r.track_number);
    if (!n) continue;
    const k = `${discOf(r)}/${n}`;
    const a = fold(r.artist);
    if (seen.has(k) && seen.get(k) !== a) return { rows: mine, whole: false };
    seen.set(k, a);
  }
  const whole = new Set(members.map((r) => fold(r.artist))).size > 1;
  return { rows: members, whole };
}
// [m-album-scope:end]
