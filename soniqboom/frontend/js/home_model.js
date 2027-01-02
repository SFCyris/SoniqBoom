// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Home's model: a ``GET /api/home`` reply (+ a few facts the shell hands in)
// → what both shells draw.  Every word of Home lives here; the server sends
// ids and numbers (contract: PLAN §2.2).  Pure — no DOM, no fetch, no player:
//
//   buildPage(payload, ctx) → { greeting, dateLine, subline, scope, scopeSwitch,
//                               lead, rows, fills, notices, warming }
//   resumeState(facts, now) → the resume card (offer / cued / null)
//   pickStart(item, preds)  → the Start-here candidate a tile plays
//   playPlan(row, i)        → what ▶ on card i queues (PLAN §2.2 "What ▶ queues")
//   openPlan(item)          → the view a card's body opens (or null)
//
// The shells interpret the plans (``do`` / ``view``) with their own player and
// views.  Start-here predicates come from ti_tabs.js (``pianoOffered``,
// ``voicesKind``) — the pure rules; never voices/warm.js, whose read-ahead
// starts a server mix run.
import { scopeLabel, shuffleLabel, scopeQuery, defaultScope, switchShown, SCOPES } from './view_scope.js';
import { TRACKER_FORMAT_NAMES, isPlaceholderArtist } from './utils.js';

/** Re-ask while the server builds its search indexes (``warming: true``). */
export const WARM_RETRY_MS = 5000;
export const WARM_RETRY_MAX = 6;
/** Items per shelf the shells ask for (desktop / phone; the server's default is 12). */
export const SHELF_N = Object.freeze({ desktop: 12, phone: 10 });
/** Start here shows while the account has fewer plays than this (D10). */
export const START_PLAYS_MAX = 20;

/** Wording of the failure state (PLAN §2.5). */
export const ERROR_TEXT = Object.freeze({
  title: 'Home couldn\u2019t be loaded', retry: 'Try again', fallback: 'All Tracks',
});
/** The once-per-browser line for people who had another landing view (D9),
 *  per shell: the setting is under Appearance on the desktop, under Library
 *  on the phone (whose choice is "The last list"). */
export const NEW_HOME_NOTICES = Object.freeze({
  desktop: 'Home is the new start page. Prefer your last view? Settings \u203a Appearance \u203a Open on.',
  phone: 'Home is the new start page. Prefer your last list? Settings \u203a Library \u203a Open on.',
});
export const NEW_HOME_NOTICE = NEW_HOME_NOTICES.desktop;
/** D9's line for ``shell`` ('desktop' / 'phone'). */
export function newHomeNotice(shell = 'desktop') {
  return NEW_HOME_NOTICES[shell] || NEW_HOME_NOTICES.desktop;
}

const fmtN = (n) => (Number(n) || 0).toLocaleString('en-US');
const plural = (n, one, many = `${one}s`) => `${fmtN(n)} ${Number(n) === 1 ? one : many}`;
const clean = (s) => (typeof s === 'string' ? s.trim() : '');
const join = (...parts) => parts.map(clean).filter(Boolean).join(' \u00b7 ');

// ── Greeting ────────────────────────────────────────────────────────────────

/** "Good morning" 05:00–11:59, "Good afternoon" 12:00–17:59, else "Good evening". */
export function greetingWord(date) {
  const h = (date instanceof Date ? date : new Date(date)).getHours();
  if (h >= 5 && h < 12) return 'Good morning';
  if (h >= 12 && h < 18) return 'Good afternoon';
  return 'Good evening';
}

/** The name the greeting uses (``display_name``, else ``username``). */
export function displayName(user) {
  if (!user || typeof user !== 'object') return '';
  return clean(user.display_name) || clean(user.username);
}

/** "Good morning, Ada" (no comma without a name). */
export function greeting(date, user) {
  const name = typeof user === 'string' ? clean(user) : displayName(user);
  const w = greetingWord(date);
  return name ? `${w}, ${name}` : w;
}

/** "Monday 21 December" (English, as every other word of Home). */
export function dateLine(date, locale = 'en-GB') {
  const d = date instanceof Date ? date : new Date(date);
  try {
    return d.toLocaleDateString(locale || 'en-GB', { weekday: 'long', day: 'numeric', month: 'long' })
      .replace(',', '');
  } catch (_) { return d.toDateString(); }
}

/** The listener's month-day for ``?date=`` ("12-21"). */
export function monthDay(date) {
  const d = date instanceof Date ? date : new Date(date);
  return `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}

/** The first request's URL — exactly what the boot prefetch asks for (no
 *  ``scope``, no ``n``: the server's defaults) unless the shell passes them. */
export function homeUrl(date, opts = {}) {
  const p = new URLSearchParams();
  if (opts.scope) p.set('scope', opts.scope);
  p.set('date', monthDay(date));
  if (opts.n) p.set('n', String(opts.n));
  return `/api/home?${p}`;
}

/** "87,883 tunes · 25 added this week" (D12). */
export function subline(payload) {
  const p = payload || {};
  const scope = p.scope || 'all';
  const n = p.scopes ? p.scopes[scope] : null;
  const parts = [];
  if (n != null) parts.push(plural(n, 'tune'));
  if (Number(p.added_week) > 0) parts.push(`${fmtN(p.added_week)} added this week`);
  return parts.join(' \u00b7 ');
}

// ── Rows ────────────────────────────────────────────────────────────────────

const TITLES = {
  continue:    { desktop: 'Continue where you left off', phone: 'Recent' },
  start:       { desktop: 'Start here', phone: 'Start here' },
  radio:       { desktop: 'Radio', phone: 'Radio' },
  rediscover:  { desktop: 'Rediscover', phone: 'Rediscover' },
  added_mine:  { desktop: 'Recently added to your folders', phone: 'Added to your folders' },
  new_online:  { desktop: 'New in the online collections', phone: 'New online' },
  most_played: { desktop: 'Most played', phone: 'Most played' },
  top_rated:   { desktop: 'Top rated', phone: 'Top rated' },
};
const HINTS = {
  start: 'what SoniqBoom does \u2014 one click each',
  radio: 'keeps playing until you stop it',
  rediscover: 'changes every day',
};
/** The row ids this model draws, in the contract's order. */
export const ROW_IDS = Object.freeze(Object.keys(TITLES));

/** A row's heading for ``shell`` ('desktop' / 'phone'); null for an unknown id. */
export function rowTitle(id, shell = 'desktop') {
  const t = TITLES[id];
  return t ? (t[shell] || t.desktop) : null;
}

// Rows named after a view carry the view's name (PLAN §1.2), search-backed
// ones say "See all".
const SMART_NAMES = { history: 'History', 'most-played': 'Most Played', 'top-rated': 'Top Rated',
                      'recently-added': 'Recently Added', unplayed: 'Unplayed' };
/** A row's ``more`` → its link ({label, ...more}) or null. */
export function moreLink(more) {
  if (!more || typeof more !== 'object' || !more.view) return null;
  let label = null;
  if (more.view === 'smart') label = SMART_NAMES[more.key] || null;
  else if (more.view === 'stations') label = 'Stations';
  else if (more.view === 'search') label = typeof more.q === 'string' ? 'See all' : null;
  return label ? { label, ...more } : null;
}

/** "Modland this week · 989 tunes" from ``new_online``'s ``hint``. */
export function onlineHint(hint) {
  if (!hint || !clean(hint.collection) || !(Number(hint.count) > 0)) return '';
  const d = Number(hint.days) || 7;
  const when = d === 7 ? 'this week' : d === 1 ? 'today' : `in ${d} days`;
  return `${clean(hint.collection)} ${when} \u00b7 ${plural(hint.count, 'tune')}`;
}

// What fills a row that is missing for lack of data (PLAN §2.5).
const FILLS = {
  continue: 'Continue fills with what you play.',
  rediscover: 'Rediscover brings back favourites you haven\u2019t heard for six months.',
};
/** The quiet lines under the last row, from the reply's ``empty``. */
export function fillLines(empty, drawn = []) {
  const set = new Set(Array.isArray(empty) ? empty : []);
  for (const id of drawn) set.delete(id);     // (a resume card can draw Continue)
  const out = [];
  if (set.has('continue')) out.push(FILLS.continue);
  if (set.has('most_played') && set.has('top_rated')) out.push('Most played and Top rated fill as you listen and rate.');
  else if (set.has('most_played')) out.push('Most played fills as you listen.');
  else if (set.has('top_rated')) out.push('Top rated fills as you rate tunes.');
  if (set.has('rediscover')) out.push(FILLS.rediscover);
  return out;
}

// ── Items ───────────────────────────────────────────────────────────────────

const COLLECTIONS = { hvsc: 'HVSC', modland: 'Modland', aminet: 'Aminet', sceneorg: 'scene.org' };
/** A collection key's name ("modland" → "Modland"). */
export function collectionName(key) {
  return COLLECTIONS[key] || clean(key);
}

// The platform stations (D2): the chip set a ``mix`` stands for → its name.
const CONSOLE_CHIPS = new Set(['spc700', '2a03', 'gameboy', 'huc6280', 'ym2612', 'sn76489', 'nes', 'snes']);
/** A ``mix`` key's station name ("chip:sid" → "C64 Radio").  The keys are
 *  core/home.py ``MIX_GROUPS``; an unknown one is plain "Radio". */
export function mixTitle(key) {
  const chips = String(key || '').replace(/^chip:/, '').split(',').map(s => s.trim().toLowerCase()).filter(Boolean);
  if (chips.length === 1 && chips[0] === 'sid') return 'C64 Radio';
  if (chips.length === 1 && chips[0] === 'paula') return 'Amiga Radio';
  if (chips.length && chips.every(c => CONSOLE_CHIPS.has(c))) return 'Console Radio';
  if (chips.length === 1 && /^(opl|opl2|opl3|adlib)$/.test(chips[0])) return 'AdLib Radio';
  if (chips.length === 1 && chips[0] === 'ym2149') return 'Atari ST Radio';
  if (chips.length === 1 && chips[0] === 'ay') return 'ZX Spectrum Radio';
  if (chips.length === 1 && chips[0] === 'pokey') return 'Atari 8-bit Radio';
  return 'Radio';
}

function trackTitle(t) {
  if (!t) return '';
  if (clean(t.title)) return clean(t.title);
  const p = clean(t.path);
  return p ? p.split('/').pop() : '';
}
// (a placeholder — "<?>", "Unknown" … utils.js PLACEHOLDER_ARTISTS — names
// nobody: the next field, else no name at all)
const named = (s) => (isPlaceholderArtist(s) ? '' : clean(s));
const trackWho = (t) => (t ? named(t.artist) || named(t.composer) || named(t.album_artist) : '');
const stars = (r) => '\u2605'.repeat(Math.max(0, Math.min(5, Math.round(Number(r) || 0))));

function noteText(note) {
  if (!note || typeof note !== 'object') return '';
  if (Number(note.plays) > 0) return plural(note.plays, 'play');
  if (Number(note.rating) > 0) return stars(note.rating);
  return '';
}

/** "21 December" from "12-21". */
export function dayName(md, locale = 'en-GB') {
  const m = /^(\d{2})-(\d{2})$/.exec(String(md || ''));
  if (!m) return '';
  const d = new Date(2000, Number(m[1]) - 1, Number(m[2]));
  try { return d.toLocaleDateString(locale, { day: 'numeric', month: 'long' }); } catch (_) { return md; }
}

const fmtMain = (t) => String((t && t.format) || '').split('/')[0].trim();
/** The Follow-the-pattern rule: a tracker module (the Info tab leads with its
 *  pattern grid). */
export function patternOffered(t) {
  return !!t && !t.station && (TRACKER_FORMAT_NAMES.has(String(t.format || '')) || TRACKER_FORMAT_NAMES.has(fmtMain(t)));
}
// Trackers of the Amiga (the phone's tile says "An Amiga module" for these).
const AMIGA_TRACKERS = new Set(['ProTracker', 'OctaMED', 'SoundFX', 'Oktalyzer', 'AHX', 'HivelyTracker',
                                'DigiBooster Pro', 'Face The Music']);

/** What a ``start`` tile plays: the first candidate its rule accepts —
 *  ``piano`` needs ``preds.pianoOffered``, ``voices`` ``preds.voicesOffered``
 *  (or ``preds.voicesKind``, ti_tabs.js's rule, as is), ``pattern``
 *  ``preds.patternOffered`` (default: this file's ``patternOffered``).  The
 *  shells pass ti_tabs.js's ``pianoOffered`` and ``voicesKind``; a missing
 *  rule draws no tile (it would promise a tab it can't check).  Other ids
 *  need no candidate: they return their station / query, or null without. */
export function pickStart(item, preds = {}) {
  if (!item || item.k !== 'start') return null;
  const voices = preds.voicesOffered || preds.voicesKind;
  const pred = { piano: preds.pianoOffered, voices, pattern: preds.patternOffered || patternOffered }[item.id];
  if (item.id in { piano: 1, voices: 1, pattern: 1 }) {
    if (typeof pred !== 'function') return null;
    const list = Array.isArray(item.candidates) ? item.candidates : [];
    for (const t of list) {
      let ok = false;
      try { ok = !!pred(t); } catch (_) { ok = false; }
      if (ok) return { track: t };
    }
    return null;
  }
  if (item.id === 'scene_radio') return item.station ? { station: item.station } : null;
  if (item.id === 'winners' || item.id === 'own') {
    // (a non-empty query only: an empty one would shuffle everything)
    return (typeof item.q === 'string' && item.q.trim() && Number(item.total) > 0) ? { q: item.q, total: Number(item.total) } : null;
  }
  if (item.id === 'add_music') return {};
  return null;
}

// A start tile's words.  Desktop names Track Info's tabs; the phone has no
// Track Info, so its tiles open Now Playing and say only that (D5).
// The named classics a server may offer (core/home.py CLASSICS, decision D15):
// their tile names the tune alone ("Monty on the Run on a piano roll").
const CLASSIC_TITLES = new Set(['monty on the run', 'commando', 'wizball', 'the last ninja', 'last ninja',
                                'space debris', 'stardust memories', 'second reality', 'doskpop']);
function startWords(id, pick, shell) {
  const t = pick.track;
  const title = t ? trackTitle(t) : '';
  const by = t ? (CLASSIC_TITLES.has(title.toLowerCase()) || !trackWho(t) ? title : `${title} by ${trackWho(t)}`) : '';
  const phone = shell === 'phone';
  switch (id) {
    case 'piano':
      return phone ? { title: 'Hear a SID, voice by voice', sub: `${by} \u2014 Now Playing shows each voice.`, tag: 'SID' }
        : { title: 'Watch a SID play', sub: `${by} on a piano roll, note by note.`, tag: 'PIANO' };
    case 'voices':
      return phone ? null
        : { title: 'Solo a voice', sub: `${by}: mute a voice, hear another alone.`, tag: 'VOICES' };
    case 'pattern':
      return phone ? { title: AMIGA_TRACKERS.has(fmtMain(t)) ? 'An Amiga module' : 'A tracker module',
                       sub: `${by} \u2014 Now Playing shows it on its medium.`, tag: 'MODULE' }
        : { title: 'Follow the pattern', sub: `${by}, row by row, like the tracker.`, tag: 'PATTERN' };
    case 'scene_radio':
      return { title: 'Scene radio, live', sub: `${clean(pick.station.name) || 'A scene station'} \u2014 remixes and chip, now.`, tag: 'LIVE' };
    case 'winners':
      return { title: 'Shuffle the compo winners', sub: `${plural(pick.total, 'tune')} that won a demoparty.`, tag: '' };
    case 'own':
      return { title: 'Your own music', sub: `Shuffle the ${plural(pick.total, 'tune')} in your folders.`, tag: '' };
    case 'add_music':
      return { title: 'Add your music', sub: 'Point SoniqBoom at a folder of your own.', tag: '' };
    default: return null;
  }
}

const TILE_WORDS = {
  on_this_day: (it) => ({ kicker: 'On this day', title: dayName(it.date) || 'Today',
                          sub: `${plural(it.total, 'tune')} released at parties on this date` }),
  winners_unplayed: (it) => ({ kicker: 'Compo winners', title: 'You haven\u2019t played',
                               sub: join(plural(it.total, 'tune'), names(it.names)) }),
  forgotten: (it) => ({ kicker: 'Forgotten favourites', title: 'Not heard for six months',
                        sub: `${plural(it.total, 'tune')} you rated or replayed` }),
  more_by: (it) => ({ kicker: 'More by composers you play', title: names(it.names, false) || 'Composers you play',
                      sub: `${plural(it.total, 'tune')} you haven\u2019t played` }),
};
function names(list, dots = true) {
  const a = (Array.isArray(list) ? list : []).map(named).filter(Boolean).slice(0, 3);
  if (!a.length) return '';
  return a.join(', ') + (dots ? ' \u2026' : '');
}

// The radio row's own stations (core/home.py ``stations``: core/radio
// ``station_list``'s Library Radio and Deep cuts), played through the page's
// radio session (radio_session.js — ``/api/smart/station``).
const STATION_TITLES = { library: 'Library Radio', deep: 'Deep cuts' };
/** A ``radio`` item's station title ("Library Radio" / "Deep cuts"). */
export function stationTitle(item) {
  return (item && clean(item.label)) || STATION_TITLES[item && item.kind] || 'Radio';
}
/** What ▶ on a ``radio`` item starts: radio_session.js ``start``'s desc. */
export function stationDesc(item) {
  if (!item || !STATION_TITLES[item.kind]) return null;
  return { kind: item.kind, key: clean(item.key) || item.kind, scope: clean(item.scope),
           label: stationTitle(item) };
}

/** One card's drawing: {k, key, title, sub, kicker, badge, live, note,
 *  coverId, trackId, main ('play' / 'open'), label (the main control's
 *  accessible name), draggable (track / album / folder), item}; rowView adds
 *  ``index`` (the item's index in the reply's row — what playPlan takes).
 *  null for a card that can't be drawn. */
export function itemView(item, ctx = {}) {
  if (!item || typeof item !== 'object') return null;
  const shell = ctx.shell || 'desktop';
  switch (item.k) {
    case 'track': {
      const t = item.track;
      if (!t || t.id == null) return null;
      const title = trackTitle(t);
      const badge = item.badge ? collectionName(item.badge) : '';
      const sub = join(trackWho(t), clean(t.format));
      const note = noteText(item.note);
      return { k: 'track', key: `track:${t.id}`, title, sub, badge, note, coverId: t.id, trackId: t.id, draggable: true,
               main: 'play', label: `${[title, trackWho(t), clean(t.format), badge].filter(Boolean).join(', ')} \u2014 play`, item };
    }
    case 'album': {
      const title = clean(item.album);
      if (!title) return null;
      const who = named(item.album_artist) || named(item.artist);
      const sub = join(who, plural(item.count, 'track'), clean(item.format));
      return { k: 'album', key: `album:${who}\u0001${title}`, title, sub, coverId: item.track_id ?? null, trackId: null, draggable: true,
               main: 'open', label: `${title}${who ? `, album by ${who}` : ', album'}, ${plural(item.count, 'track')} \u2014 open`, item };
    }
    case 'folder': {
      const title = clean(item.name) || clean(item.path).split('/').filter(Boolean).pop() || '';
      if (!clean(item.path)) return null;
      return { k: 'folder', key: `folder:${item.path}`, title, sub: join('Folder', plural(item.count, 'tune')),
               coverId: item.track_id ?? null, trackId: null, main: 'open', draggable: true,
               label: `${title}, folder, ${plural(item.count, 'tune')} \u2014 open`, item };
    }
    case 'composer': {
      const title = named(item.name);           // (a placeholder names no composer: no card)
      if (!title) return null;
      return { k: 'composer', key: `composer:${title}`, title, sub: join('Composer', plural(item.count, 'tune')),
               coverId: item.track_id ?? null, trackId: null, main: 'open',
               label: `${title}, composer, ${plural(item.count, 'tune')} \u2014 open`, item };
    }
    case 'mix': {
      if (typeof item.q !== 'string' || !(Number(item.total) > 0)) return null;
      const title = mixTitle(item.key);
      return { k: 'mix', key: `mix:${item.key}`, title, sub: `${plural(item.total, 'tune')}, shuffled`,
               kicker: names(item.names), coverId: null, trackId: null, main: 'play',
               label: `${title}, ${plural(item.total, 'tune')}, shuffled \u2014 play`, item };
    }
    case 'radio': {
      if (!STATION_TITLES[item.kind] || !(Number(item.total) > 0)) return null;
      const title = stationTitle(item);
      const sub = item.kind === 'deep' ? `${plural(item.total, 'tune')} you haven\u2019t played`
        : `${plural(item.total, 'tune')}, never-ending`;
      return { k: 'radio', key: `radio:${item.kind}`, title, sub, kicker: names(item.names),
               coverId: null, trackId: null, main: 'play',
               label: `${title}, radio, ${sub} \u2014 play`, item };
    }
    case 'stream': {
      const s = item.station;
      if (!s || !clean(s.name)) return null;
      const title = clean(s.name);
      const tag = clean(clean(s.tags).split(',')[0]);
      return { k: 'stream', key: `stream:${s.sid || title}`, title, sub: join(tag && tag[0].toUpperCase() + tag.slice(1), 'live'),
               badge: 'LIVE', live: true, coverId: null, trackId: null, main: 'play',
               label: `${title}, internet radio, live \u2014 play`, item };
    }
    case 'tile': {
      const w = TILE_WORDS[item.id];
      const pl = item.play;
      if (!w || !(Number(item.total) > 0) || !pl || !((Array.isArray(pl.ids) && pl.ids.length)
          || (typeof pl.q === 'string' && pl.q.trim()))) return null;
      const words = w(item);
      return { k: 'tile', key: `tile:${item.id}`, ...words, tileId: item.id, coverId: null, trackId: null, main: 'play',
               label: `${words.kicker}, ${words.title}, ${words.sub} \u2014 play`, item };
    }
    case 'start': {
      if (item.id === 'add_music' && !ctx.isAdmin) return null;
      const pick = pickStart(item, ctx.preds || {});
      if (!pick) return null;
      const words = startWords(item.id, pick, shell);
      if (!words) return null;
      return { k: 'start', key: `start:${item.id}`, ...words, startId: item.id, pick,
               coverId: null, trackId: pick.track ? pick.track.id : null, main: 'play',
               label: `${words.title}: ${words.sub}`, item };
    }
    default: return null;   // a kind this version doesn't know
  }
}

// ── Plans ───────────────────────────────────────────────────────────────────

const SHUFFLE_URL = '/api/tracks/shuffled';
/** A seeded-shuffle source of query ``q`` (or of filter ``params``). */
export function shuffleSource(q, total = null, label = '', params = null) {
  const p = params || (q ? { q } : {});
  return { ordered: null, shuffle: { url: SHUFFLE_URL, params: p },
           total: Number(total) > 0 ? Number(total) : null, label };
}

/** What ▶ on card ``i`` of ``row`` queues (``row`` = a reply row, raw items).
 *  ``do``: queue {tracks, index} · source {src, offset} · album {album,
 *  artist, album_artist} · folder {path} · shuffle {src} · ids {ids} · station
 *  {station} · radio {radio: radio_session.js start's desc} · start {start,
 *  tab, track | station | src} · none. */
export function playPlan(row, i, ctx = {}) {
  // (a card view: its ``index`` is the reply's — the shelf's own position
  // differs when the resume card leads or an item was skipped)
  if (i && typeof i === 'object') i = Number.isInteger(i.index) ? i.index : -1;
  const items = row && Array.isArray(row.items) ? row.items : [];
  const it = items[i];
  if (!it) return { do: 'none' };
  switch (it.k) {
    case 'track': {
      const q = row.more && row.more.view === 'search' && typeof row.more.q === 'string' ? row.more.q : null;
      if (row.id === 'new_online' && q) {
        // plays on past the shelf, in the row's own order, as the list would
        return { do: 'source', offset: i, explicit: true,
                 src: { ordered: { url: '/api/tracks', params: { q, sort: 'added', order: 'desc' } },
                        shuffle: { url: SHUFFLE_URL, params: { q } }, total: null,
                        label: rowTitle(row.id, ctx.shell) || '' } };
      }
      // rankings and history: the shelf is the whole list, like a playlist
      const tracks = [];
      let index = 0;
      items.forEach((x, j) => {
        if (x && x.k === 'track' && x.track) { if (j === i) index = tracks.length; tracks.push(x.track); }
      });
      return { do: 'queue', tracks, index };
    }
    case 'album':
      return { do: 'album', album: it.album, artist: it.artist || '', album_artist: it.album_artist || '' };
    case 'folder':
      return { do: 'folder', path: it.path };
    case 'composer':
      return { do: 'shuffle', src: shuffleSource('', it.count, clean(it.name), { composer: it.name }) };
    case 'mix':
      return { do: 'shuffle', src: shuffleSource(it.q, it.total, mixTitle(it.key)) };
    case 'stream':
      return { do: 'station', station: it.station };
    case 'radio': {
      const desc = stationDesc(it);
      return desc ? { do: 'radio', radio: desc } : { do: 'none' };
    }
    case 'tile': {
      const p = it.play || {};
      const label = (TILE_WORDS[it.id] ? TILE_WORDS[it.id](it).kicker : '');
      if (Array.isArray(p.ids)) return { do: 'ids', ids: p.ids.slice(0, 200), label };
      if (typeof p.q === 'string' && p.q.trim()) return { do: 'shuffle', src: shuffleSource(p.q, it.total, label) };
      return { do: 'none' };
    }
    case 'start': {
      if (it.id === 'add_music') return { do: 'start', start: 'add_music' };
      const pick = pickStart(it, ctx.preds || {});
      if (!pick) return { do: 'none' };
      if (pick.track) {
        const tab = it.id === 'piano' ? 'piano' : it.id === 'voices' ? 'voices' : 'info';
        return { do: 'start', start: it.id, tab: ctx.shell === 'phone' ? 'now-playing' : tab, track: pick.track };
      }
      if (pick.station) return { do: 'start', start: it.id, station: pick.station };
      return { do: 'start', start: it.id, src: shuffleSource(pick.q, pick.total, startWords(it.id, pick, ctx.shell)?.title || '') };
    }
    default: return { do: 'none' };
  }
}

/** The view a card's body opens: {view: album | folder | composer | search |
 *  stations | smart | …} or null (track cards: Track Info is the menu's). */
export function openPlan(item) {
  if (!item) return null;
  switch (item.k) {
    case 'album': return { view: 'album', album: item.album, artist: item.artist || '', album_artist: item.album_artist || '' };
    case 'folder': return { view: 'folder', path: item.path };
    case 'composer': return { view: 'composer', name: item.name };
    case 'mix': return typeof item.q === 'string' ? { view: 'search', q: item.q } : null;
    case 'stream': return { view: 'stations', tab: 'scene' };
    case 'radio': return { view: 'stations', tab: 'mine' };
    case 'tile': return item.open && typeof item.open === 'object' ? { ...item.open } : null;
    default: return null;
  }
}

// ── Resume card ─────────────────────────────────────────────────────────────

const toMs = (t) => {
  const n = Number(t);
  if (!(n > 0)) return null;
  return n < 1e11 ? n * 1000 : n;   // the queue offer's ``changed`` is in seconds
};
/** "just now" / "14 min ago" / "3 h ago" / "yesterday" / "4 days ago". */
export function agoText(at, now = Date.now()) {
  const ms = toMs(at);
  if (ms == null) return '';
  const s = Math.max(0, (toMs(now) - ms) / 1000);
  if (s < 60) return 'just now';
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  const d = Math.floor(s / 86400);
  return d === 1 ? 'yesterday' : `${d} days ago`;
}
/** "2:41" / "1:02:03". */
export function clock(sec) {
  const s = Math.max(0, Math.floor(Number(sec) || 0));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  return h ? `${h}:${String(m).padStart(2, '0')}:${String(r).padStart(2, '0')}` : `${m}:${String(r).padStart(2, '0')}`;
}

/** The resume card from what the player knows (PLAN §3.2):
 *    facts.offer       — ``Player.queueOfferInfo`` ({who, changed, count,
 *                        index, position, currentId}) or null
 *    facts.offerTrack  — the offered queue's current entry (a meta/batch row)
 *    facts.cuedTrack, facts.cuedSec, facts.cuedSavedAt, facts.cuedCount,
 *    facts.cuedIndex   — a queue cued in this browser
 *  → null, or {state: 'offer' | 'cued', kicker, title, sub, trackId, coverId
 *    (= trackId: the cover is the track's), position,
 *    duration, progress (0–1, null without a duration), timeText, leftText,
 *    valueText, moreText, action: 'resume-offer' | 'play-pause'}. */
export function resumeState(facts, now = Date.now()) {
  const f = facts || {};
  let state, t, pos, kicker, count, index;
  if (f.offer && typeof f.offer === 'object' && (f.offerTrack || f.offer.currentId != null)) {
    state = 'offer';
    t = f.offerTrack || null;
    pos = Number(f.offer.position) || 0;
    const ago = agoText(f.offer.changed, now);
    kicker = join(`Paused on ${clean(f.offer.who) || 'another device'}`, ago);
    count = Number(f.offer.count) || 0;
    index = Number(f.offer.index) || 0;
  } else if (f.cuedTrack && typeof f.cuedTrack === 'object') {
    state = 'cued';
    t = f.cuedTrack;
    pos = Number(f.cuedSec) || 0;
    kicker = join('Paused here', agoText(f.cuedSavedAt, now));
    count = Number(f.cuedCount) || 0;
    index = Number(f.cuedIndex) || 0;
  } else {
    return null;
  }
  const dur = t && Number(t.duration) > 0 ? Number(t.duration) : null;
  // (a place at the tune's end, or within its last two seconds, resumes from
  // the top: the player's rule, so the card shows where Resume starts)
  if (dur && pos >= dur - 2) pos = 0;
  const p = dur ? Math.min(pos, dur) : pos;
  const more = Math.max(0, count - index - 1);
  const trackId = t ? (t.id ?? null) : (f.offer ? f.offer.currentId ?? null : null);
  return {
    state, kicker,
    title: t ? trackTitle(t) : 'Your queue',
    sub: t ? join(trackWho(t), clean(t.format)) : '',
    trackId,
    coverId: trackId,
    position: p, duration: dur,
    progress: dur ? p / dur : null,
    timeText: clock(p),
    leftText: dur ? `${clock(dur - p)} left` : '',
    valueText: dur ? `${clock(p)} of ${clock(dur)}` : clock(p),
    moreText: more ? `Queue \u00b7 ${fmtN(more)} more` : '',
    action: state === 'offer' ? 'resume-offer' : 'play-pause',
  };
}

// ── The page ────────────────────────────────────────────────────────────────

/** A reply row → {id, title, hint, more, hide, seeAll, items: [views], row}
 *  or null when nothing in it can be drawn. */
export function rowView(row, ctx = {}) {
  if (!row || !TITLES[row.id]) return null;
  const shell = ctx.shell || 'desktop';
  if (row.id === 'start' && ctx.startHidden) return null;
  const raw = Array.isArray(row.items) ? row.items : [];
  const items = [];
  raw.forEach((it, i) => {
    const v = itemView(it, ctx);
    if (v) { v.index = i; items.push(v); }
  });
  if (row.id === 'continue' && ctx.resume) {
    items.unshift({ k: 'resume', key: 'resume', ...ctx.resume, main: 'play',
                    label: `Resume ${ctx.resume.title} \u2014 ${ctx.resume.kicker}`, index: -1 });
  }
  if (!items.length) return null;
  const more = moreLink(row.more);
  let hint = HINTS[row.id] || '';
  if (row.id === 'new_online') hint = onlineHint(row.hint);
  return {
    id: row.id, title: rowTitle(row.id, shell), hint, more,
    hide: row.id === 'start',
    // a "See all" card ends a shelf whose view holds more than it shows
    // (the server's ``has_more``: it reads one card past n — core/home.py N_ROWS)
    seeAll: !!more && row.has_more === true,
    items, row,
  };
}

/** Everything the page draws, in display order.
 *  ctx: {shell, now (Date), user, isAdmin, resume (resumeState()), preds,
 *        startHidden, n, locale}. */
export function buildPage(payload, ctx = {}) {
  const p = payload && typeof payload === 'object' ? payload : {};
  const shell = ctx.shell || 'desktop';
  const now = ctx.now instanceof Date ? ctx.now : new Date(ctx.now || Date.now());
  const scopes = p.scopes && typeof p.scopes === 'object' ? p.scopes : {};
  const shown = switchShown(scopes);
  const scope = shown ? defaultScope(p.scope, scopes) : 'all';
  const rows = [];
  let sawContinue = false;
  for (const r of Array.isArray(p.rows) ? p.rows : []) {
    if (r && r.id === 'continue') sawContinue = true;
    const v = rowView(r, ctx);
    if (v) rows.push(v);
  }
  // A resume card with no Continue row in the reply still leads the page.
  if (!sawContinue && ctx.resume) {
    const v = rowView({ id: 'continue', items: [] }, ctx);
    if (v) rows.unshift(v);
  }
  const total = Number(scopes[scope]) || 0;
  const lead = [];
  if (total > 0) {
    lead.push({ id: 'shuffle', label: shuffleLabel(scope),
                src: shuffleSource(scopeQuery(scope), total, shuffleLabel(scope)) });
  }
  if (shell === 'desktop') lead.push({ id: 'search', label: 'Search', key: '/' });
  const notices = [];
  const startTile = rows.some(r => r.id === 'start' && r.items.some(v => v.startId === 'add_music'));
  let offline = false;
  for (const n of Array.isArray(p.notices) ? p.notices : []) {
    if (n && n.id === 'folders_offline') {
      // (music folders are added, every one is offline and their tunes are
      // hidden: not "Add your music" — core/home.py music_notices)
      offline = true;
      notices.push({ id: 'folders_offline', ...FOLDERS_OFFLINE, admin: !!(ctx.isAdmin && n.admin) });
      continue;
    }
    if (!n || n.id !== 'add_music') continue;
    // (once: a Start-here "Add your music" tile already says it)
    if (ctx.isAdmin && !startTile) {
      notices.push({ id: 'add_music', title: 'Add your music',
                     text: 'Point SoniqBoom at your music folders in Settings \u203a Music folders.', admin: true });
    }
  }
  if (!ctx.isAdmin && !offline && !(Number(scopes.all) > 0)) {
    notices.push({ id: 'no_music', title: 'No music yet', text: 'Ask the administrator to add a music folder.' });
  }
  return {
    greeting: greeting(now, ctx.user),
    dateLine: dateLine(now, ctx.locale),
    subline: subline({ ...p, scope }),
    scope,
    scopeSwitch: {
      shown,
      keys: SCOPES.map(s => ({ scope: s, label: scopeLabel(s), count: Number(scopes[s]) || 0, checked: s === scope })),
    },
    lead, rows,
    fills: fillLines(p.empty, rows.map(r => r.id)),
    notices,
    warming: !!p.warming,
    // the desktop's "SoniqBoom on your phone" card (D29: until Hide — the
    // reply's ``phone_card``) and an administrator's "Set up again" (the
    // first start, first_run.js)
    phoneCard: shell === 'desktop' && p.phone_card === true,
    setupAgain: shell === 'desktop' && !!ctx.isAdmin ? SETUP_AGAIN : null,
  };
}

/** The notice of music folders that are all offline (their tunes hidden). */
export const FOLDERS_OFFLINE = Object.freeze({
  title: 'Your music folders are offline',
  text: 'Their tunes are kept and show again as soon as the drive or share is back.',
});
/** The phone card's heading and its Hide key (desktop Home, D29). */
export const PHONE_CARD = Object.freeze({ title: 'SoniqBoom on your phone', hide: 'Hide', hideLabel: 'Hide the phone card' });
/** The administrator's way back into the first start (Home's footer). */
export const SETUP_AGAIN = Object.freeze({ label: 'Set up again', text: 'Music folder, what you listen to, a first tune.' });
