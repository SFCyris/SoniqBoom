// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * routes.js — the desktop views' addresses, without the DOM (UX8 item 9).
 *
 * Every view the desktop can open again by itself has an address in the
 * page's hash: ``#/<view>[/<segment>…][?<key>=<value>&…]``.  A segment is one
 * ``encodeURIComponent`` value (a folder path is ONE segment: its slashes are
 * encoded), so names with slashes, spaces, accents or "#" read back as they
 * were.  Query values are encoded the same way (a space is ``%20``, never
 * "+").  ``#settings…`` is never a route (settings_link.js owns it), nor is
 * the first-run ``#setup=`` link (auth.js).
 *
 * The routes (``view`` → its ``args``):
 *   home, all, folders, artists, album-artists, albums, genres, years, galaxy   {}
 *   smart         #/smart/<key>                    {key}  (history, most-played, …, duplicates)
 *   scene         #/scene/<tab>[/<name>][?label=]  {tab, name?, label?}
 *   album         #/album/<name>[?aa=][&artist=]   {name, aa?, artist?}
 *   artist        #/artist/<name>                  {name}  (the artist's albums)
 *   album-artist  #/album-artist/<name>            {name}  (the album artist's albums)
 *   artist-tracks / album-artist-tracks  #/…/<name> {name}  ("Go to artist")
 *   name          #/name/<name>                    {name}  (a name's albums, both ways)
 *   composer      #/composer/<name>[?only=]        {name, only?}
 *   genre         #/genre/<name>                   {name}
 *   year          #/year/<y>                       {year}  (an integer)
 *   folders-at    #/folders/<path>[?root=]         {path, root?}  (a level of Folders)
 *   folder        #/folder/<path>[?r=1]            {path, recursive?}
 *   search        #/search?q=                      {q}
 *   stations      #/stations/<sview>               {sview}
 *   track         #/track/<id>[?tune=][&t=]        {id, tune?, t?}  (a track link)
 *
 * ``parseRoute(hash)`` → {view, args} or null (anything unknown or malformed);
 * ``routeHash(view, args)`` → the hash, or null when the args don't make one;
 * ``parseRoute(routeHash(v, a))`` gives back {view: v, args: a} (round trip).
 * Pure: no DOM, no globals (``copyText`` takes its clipboard and document).
 */

/** Views without arguments: ``#/<view>``. */
export const PLAIN_VIEWS = Object.freeze(['home', 'all', 'folders', 'artists', 'album-artists',
  'albums', 'genres', 'years', 'galaxy']);
/** The smart lists of the sidebar (#nav-smart ``data-view``). */
export const SMART_KEYS = Object.freeze(['history', 'most-played', 'recently-added', 'top-rated',
  'unplayed', 'duplicates']);
/** The Scene view's lists (library.js ``_FACETS``). */
export const SCENE_TABS = Object.freeze(['composer', 'game', 'platform', 'party', 'scene_group',
  'chip', 'discover']);
/** The Stations view's lists (stations.js ``show``). */
export const STATION_VIEWS = Object.freeze(['mine', 'favorites', 'scene', 'world']);

// One-name views: ``#/<view>/<name>``.
const NAME_VIEWS = new Set(['artist', 'album-artist', 'artist-tracks', 'album-artist-tracks', 'name',
  'genre']);
const _PLAIN = new Set(PLAIN_VIEWS);
const _SMART = new Set(SMART_KEYS);
const _SCENE = new Set(SCENE_TABS);
const _STATIONS = new Set(STATION_VIEWS);
const MAX_LEN = 4000;            // a longer hash is no route (a pasted page, not an address)

const enc = (s) => encodeURIComponent(String(s));
const _str = (v) => typeof v === 'string' && v.length > 0;
const _int = (v) => {
  const n = typeof v === 'number' ? v : (typeof v === 'string' && /^-?\d{1,6}$/.test(v) ? Number(v) : NaN);
  return Number.isInteger(n) ? n : null;
};

function _query(pairs) {
  const parts = [];
  for (const [k, v] of pairs) {
    if (v === undefined || v === null || v === '' || v === false) continue;
    parts.push(`${k}=${enc(v === true ? '1' : v)}`);
  }
  return parts.length ? `?${parts.join('&')}` : '';
}

/** The hash of ``view`` with ``args`` ('#/…'), or null when they make none
 *  (or one longer than a route may be: ``parseRoute`` would refuse it). */
export function routeHash(view, args = {}) {
  const h = _routeHash(view, args);
  return h && h.length <= MAX_LEN ? h : null;
}
function _routeHash(view, args) {
  const a = args || {};
  if (_PLAIN.has(view)) return `#/${view}`;
  if (view === 'smart') return _SMART.has(a.key) ? `#/smart/${a.key}` : null;
  if (view === 'scene') {
    if (!_SCENE.has(a.tab)) return null;
    if (!_str(a.name)) return `#/scene/${a.tab}`;
    return `#/scene/${a.tab}/${enc(a.name)}${_query([['label', a.label]])}`;
  }
  if (NAME_VIEWS.has(view)) return _str(a.name) ? `#/${view}/${enc(a.name)}` : null;
  if (view === 'album') {
    if (!_str(a.name)) return null;
    return `#/album/${enc(a.name)}${_query([['aa', a.aa], ['artist', a.artist]])}`;
  }
  if (view === 'composer') return _str(a.name) ? `#/composer/${enc(a.name)}${_query([['only', a.only]])}` : null;
  if (view === 'year') { const y = _int(a.year); return y === null ? null : `#/year/${y}`; }
  if (view === 'folders-at') {
    return _str(a.path) ? `#/folders/${enc(a.path)}${_query([['root', a.root]])}` : null;
  }
  if (view === 'folder') {
    return _str(a.path) ? `#/folder/${enc(a.path)}${_query([['r', a.recursive ? '1' : '']])}` : null;
  }
  if (view === 'search') return _str(a.q) && a.q.trim() ? `#/search${_query([['q', a.q]])}` : null;
  if (view === 'stations') return _STATIONS.has(a.sview) ? `#/stations/${a.sview}` : null;
  if (view === 'track') {
    if (!_str(a.id)) return null;
    const tune = _int(a.tune);
    const t = _int(a.t);
    return `#/track/${enc(a.id)}${_query([['tune', tune !== null && tune >= 0 ? String(tune) : ''],
                                          ['t', t !== null && t > 0 ? String(t) : '']])}`;
  }
  return null;
}

function _dec(s) {
  try { return decodeURIComponent(s); } catch (_) { return null; }
}

/** ``hash`` ('#/…', or without its '#') → {view, args}; null for anything else. */
export function parseRoute(hash) {
  if (typeof hash !== 'string' || hash.length > MAX_LEN) return null;
  const h = hash.startsWith('#') ? hash.slice(1) : hash;
  if (!h.startsWith('/')) return null;            // #settings…, #setup=…, #top: not ours
  const qAt = h.indexOf('?');
  const pathPart = qAt >= 0 ? h.slice(1, qAt) : h.slice(1);
  const query = {};
  if (qAt >= 0) {
    for (const kv of h.slice(qAt + 1).split('&')) {
      if (!kv) continue;
      const eq = kv.indexOf('=');
      const k = eq >= 0 ? kv.slice(0, eq) : kv;
      const v = _dec(eq >= 0 ? kv.slice(eq + 1) : '');
      if (v === null) return null;
      query[k] = v;
    }
  }
  const raw = pathPart.split('/');
  if (raw.length && raw[raw.length - 1] === '') raw.pop();     // (a trailing slash)
  const seg = raw.map(_dec);
  if (!seg.length || seg.some((s) => s === null)) return null;
  const [view, a1, a2, ...more] = seg;
  const one = (args) => (seg.length === 2 && _str(a1) ? { view, args } : null);
  if (_PLAIN.has(view)) {
    if (seg.length === 1) return { view, args: {} };
    if (view === 'folders' && seg.length === 2 && _str(a1)) {
      const args = { path: a1 };
      if (_str(query.root)) args.root = query.root;
      return { view: 'folders-at', args };
    }
    return null;
  }
  if (view === 'smart') return seg.length === 2 && _SMART.has(a1) ? { view, args: { key: a1 } } : null;
  if (view === 'scene') {
    if (!_SCENE.has(a1) || more.length) return null;
    if (seg.length === 2) return { view, args: { tab: a1 } };
    if (!_str(a2)) return null;
    const args = { tab: a1, name: a2 };
    if (_str(query.label)) args.label = query.label;
    return { view, args };
  }
  if (NAME_VIEWS.has(view)) return one({ name: a1 });
  if (view === 'album') {
    const args = { name: a1 };
    if (_str(query.aa)) args.aa = query.aa;
    if (_str(query.artist)) args.artist = query.artist;
    return one(args);
  }
  if (view === 'composer') {
    const args = { name: a1 };
    if (_str(query.only)) args.only = query.only;
    return one(args);
  }
  if (view === 'year') {
    const y = seg.length === 2 ? _int(a1) : null;
    return y === null ? null : { view, args: { year: y } };
  }
  if (view === 'folder') {
    const args = { path: a1 };
    if (query.r === '1') args.recursive = true;
    return one(args);
  }
  if (view === 'search') {
    return seg.length === 1 && _str(query.q) && query.q.trim() ? { view, args: { q: query.q } } : null;
  }
  if (view === 'stations') return seg.length === 2 && _STATIONS.has(a1) ? { view, args: { sview: a1 } } : null;
  if (view === 'track') {
    const args = { id: a1 };
    const tune = _int(query.tune);
    if (tune !== null && tune >= 0) args.tune = tune;
    const t = _int(query.t);
    if (t !== null && t > 0) args.t = t;
    return one(args);
  }
  return null;
}

/** Do two hashes name the same route?  (An unparsable one equals nothing.) */
export function sameRoute(a, b) {
  const ra = parseRoute(a);
  const rb = parseRoute(b);
  return !!ra && !!rb && routeHash(ra.view, ra.args) === routeHash(rb.view, rb.args);
}

/** A track's link args: a tune id ``<file>~<n>`` is the file plus ``tune``;
 *  ``sec`` (the place it plays at, when it is the playing one) → ``t``. */
export function trackArgs(track, sec = null) {
  const raw = track && typeof track.id === 'string' ? track.id : '';
  if (!raw) return null;
  const at = raw.lastIndexOf('~');
  const args = {};
  if (at > 0 && /^\d+$/.test(raw.slice(at + 1))) {
    args.id = raw.slice(0, at);
    args.tune = Number(raw.slice(at + 1));
  } else {
    args.id = raw;
    if (Number.isInteger(track.subsong) && track.subsong >= 0 && (track.subsongs || 0) > 1) args.tune = track.subsong;
  }
  const t = Math.floor(Number(sec));
  if (Number.isFinite(t) && t > 0) args.t = t;
  return args;
}

/** The full address of a track link on this server: ``origin/#/track/…``. */
export function trackLink(origin, track, sec = null) {
  const args = trackArgs(track, sec);
  const h = args && routeHash('track', args);
  return h ? `${String(origin || '').replace(/\/+$/, '')}/${h}` : null;
}

/** The ids a track link may name in a list: the tune id, then the file id. */
export function trackLinkIds(args) {
  if (!args || !_str(args.id)) return [];
  return Number.isInteger(args.tune) ? [`${args.id}~${args.tune}`, args.id] : [args.id];
}

/** "1:05" / "1:02:03" for ``sec`` seconds (a "Play from" notice). */
export function clockText(sec) {
  const s = Math.max(0, Math.floor(Number(sec) || 0));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  const two = (n) => String(n).padStart(2, '0');
  return h ? `${h}:${two(m)}:${two(r)}` : `${m}:${two(r)}`;
}

/** Copy ``text``: the async clipboard where the page may use it, else a
 *  hidden text field and ``execCommand('copy')`` (a page on a LAN address
 *  over http has no ``navigator.clipboard``; the focus is put back after).
 *  → Promise<boolean>. */
export async function copyText(text, { clipboard = null, doc = null } = {}) {
  if (clipboard && typeof clipboard.writeText === 'function') {
    try { await clipboard.writeText(text); return true; } catch (_) { /* the fallback below */ }
  }
  if (!doc || typeof doc.createElement !== 'function') return false;
  let ta = null;
  const had = doc.activeElement || null;   // (the focus goes back where it was: a dialog's key)
  try {
    ta = doc.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.top = '-1000px';
    ta.style.opacity = '0';
    doc.body.appendChild(ta);
    ta.select();
    return !!doc.execCommand('copy');
  } catch (_) {
    return false;
  } finally {
    try { ta?.remove(); } catch (_) { /* gone */ }
    try { if (had && had !== doc.body && typeof had.focus === 'function') had.focus({ preventScroll: true }); } catch (_) { /* gone */ }
  }
}
