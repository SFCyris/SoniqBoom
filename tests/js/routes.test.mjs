// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The desktop views' addresses (UX8 P9).  routes.js (pure): every route's
// hash ↔ {view, args} round trip, non-ASCII names, slashes in a folder path,
// a Settings / first-run hash is never a route; the track-link helpers and
// the clipboard fallback.  library.js ``[routes:begin]`` run as it is with a
// stubbed history: a view entry pushes its address, the same address
// replaces, Back / Forward reopen the view left there (its place kept), the
// Back key walks the history, Back while Settings is open keeps the view.
// Source checks: every view entry notes its address right after its nav
// token; a track link never opens Track Info or prewarms; the boot route
// beats "Open on"; the phone redirect keeps the hash.
// Run: node --test tests/js/routes.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import {
  routeHash, parseRoute, sameRoute, trackArgs, trackLink, trackLinkIds, clockText, copyText,
  PLAIN_VIEWS, SMART_KEYS, SCENE_TABS, STATION_VIEWS,
} from '../../soniqboom/frontend/js/routes.js';
import { urlWithoutSettings, isSettingsHash } from '../../soniqboom/frontend/js/settings_link.js';

const HERE = dirname(fileURLToPath(import.meta.url));
const FE = resolve(HERE, '../../soniqboom/frontend');
const read = (f) => readFileSync(resolve(FE, f), 'utf8');
const LIB = read('js/library.js');
const APP = read('js/app.js');
const TI = read('js/trackinfo.js');
const INDEX = read('index.html');
const region = (src, name) => {
  const m = src.match(new RegExp(`// \\[${name}:begin\\][^\\n]*\\n([\\s\\S]*?)// \\[${name}:end\\]`));
  if (!m) throw new Error(`${name} region not found`);
  return m[1];
};
const fnSrc = (src, name) => {
  const m = src.match(new RegExp(`(?:async )?function ${name}\\([^)]*\\) \\{\\n[\\s\\S]*?\\n\\}`));
  if (!m) throw new Error(`${name} not found`);
  return m[0];
};

// ── routes.js ────────────────────────────────────────────────────────────────

const ROUND = [
  ...PLAIN_VIEWS.map((v) => [v, {}]),
  ...SMART_KEYS.map((key) => ['smart', { key }]),
  ...SCENE_TABS.map((tab) => ['scene', { tab }]),
  ['scene', { tab: 'game', name: 'Turrican II' }],
  ['scene', { tab: 'chip', name: 'sid-6581', label: 'MOS 6581' }],
  ['scene', { tab: 'party', name: 'Revision 2024' }],
  ['album', { name: 'Greatest Hits' }],
  ['album', { name: 'Greatest Hits', aa: 'Queen' }],
  ['album', { name: 'Greatest Hits', artist: 'DJ 1' }],
  ['artist', { name: 'Chris Hülsbeck' }],
  ['album-artist', { name: 'Various Artists' }],
  ['artist-tracks', { name: 'AC/DC' }],
  ['album-artist-tracks', { name: 'Björk' }],
  ['name', { name: 'Jean-Michel Jarre' }],
  ['composer', { name: 'Hubbard, Rob' }],
  ['composer', { name: 'Hubbard, Rob', only: 'Commodore 64' }],
  ['genre', { name: 'Drum & Bass' }],
  ['year', { year: 1989 }],
  ['folders-at', { path: '/music/Chip/C64' }],
  ['folders-at', { path: '/music/Chip/C64', root: '/music' }],
  ['folder', { path: '/music/A Band/Live #2 (100%)' }],
  ['folder', { path: 'smb://nas/share/日本/曲', recursive: true }],
  ['search', { q: 'hubbard commando' }],
  ['search', { q: 'artist:"Daft Punk" year:1997' }],
  ...STATION_VIEWS.map((sview) => ['stations', { sview }]),
  ['track', { id: 'a1b2c3' }],
  ['track', { id: 'a1b2c3', tune: 3 }],
  ['track', { id: 'a1b2c3', tune: 0, t: 42 }],
  ['track', { id: 'x/y z', t: 3600 }],
];

test('every route: hash → parse gives the same view and args back', () => {
  for (const [view, args] of ROUND) {
    const h = routeHash(view, args);
    assert.ok(h && h.startsWith('#/'), `${view} ${JSON.stringify(args)} → ${h}`);
    assert.deepEqual(parseRoute(h), { view, args }, h);
    assert.ok(sameRoute(h, h));
    // (without its '#', too: location.hash without it)
    assert.deepEqual(parseRoute(h.slice(1)), { view, args });
  }
  assert.equal(new Set(ROUND.map(([v, a]) => routeHash(v, a))).size, ROUND.length, 'no two routes share a hash');
});

test('a folder path is one segment; non-ASCII, spaces, "#", "%", "?" and "&" read back', () => {
  const h = routeHash('folder', { path: '/m/Ä Ö/a#b?c&d=e%f' });
  assert.equal(h.split('/').length, 3, h);          // '#', 'folder', the path
  assert.ok(!h.includes(' ') && !/[ÄÖ]/.test(h));
  assert.equal(parseRoute(h).args.path, '/m/Ä Ö/a#b?c&d=e%f');
  // a query value: a space is %20 and "+" is a plus
  const s = routeHash('search', { q: 'a+b c' });
  assert.equal(s, '#/search?q=a%2Bb%20c');
  assert.equal(parseRoute(s).args.q, 'a+b c');
  assert.equal(parseRoute('#/search?q=a+b').args.q, 'a+b');
  // a trailing slash: the same route
  assert.deepEqual(parseRoute('#/albums/'), { view: 'albums', args: {} });
});

test('Settings, the first-run link and anything malformed: no route', () => {
  for (const h of ['', '#', '#settings', '#settings/library', '#settings/you/account#x', '#setup=ABCD-1234',
                   '#top', 'albums', '#/', '#/nope', '#/albums/x', '#/smart/nope', '#/scene/nope',
                   '#/scene/game/a/b', '#/album', '#/album/', '#/year/19x9', '#/year', '#/stations/nope',
                   '#/folder/%E0%A4%A', '#/search', '#/search?q=%20', '#/track', '#/artist/a/b',
                   `#/search?q=${'x'.repeat(4000)}`, null, undefined, 42]) {
    assert.equal(parseRoute(h), null, String(h).slice(0, 60));
  }
  assert.ok(isSettingsHash('#settings/library'));
  assert.equal(isSettingsHash(routeHash('albums')), false, 'a route is never a Settings address');
  // args that make no address
  assert.equal(routeHash('album', {}), null);
  assert.equal(routeHash('year', { year: 'x' }), null);
  assert.equal(routeHash('smart', { key: 'nope' }), null);
  assert.equal(routeHash('search', { q: '   ' }), null);
  assert.equal(routeHash('nope', {}), null);
  // a bad tune / t is dropped, never written
  assert.equal(routeHash('track', { id: 'a', tune: -1, t: 0 }), '#/track/a');
  assert.deepEqual(parseRoute('#/track/a?tune=x&t=-5'), { view: 'track', args: { id: 'a' } });
});

test('track links: a tune id splits into file + tune, t only when playing past 0', () => {
  assert.deepEqual(trackArgs({ id: 'abc~2' }), { id: 'abc', tune: 2 });
  assert.deepEqual(trackArgs({ id: 'abc~2' }, 42.9), { id: 'abc', tune: 2, t: 42 });
  assert.deepEqual(trackArgs({ id: 'abc', subsong: 4, subsongs: 9 }), { id: 'abc', tune: 4 });
  assert.deepEqual(trackArgs({ id: 'abc', subsong: 0, subsongs: 1 }), { id: 'abc' });
  assert.deepEqual(trackArgs({ id: 'abc' }, 0), { id: 'abc' });
  assert.deepEqual(trackArgs({ id: 'a~b' }), { id: 'a~b' });
  assert.equal(trackArgs({}), null);
  assert.equal(trackLink('http://h:8080/', { id: 'abc~2' }, 61), 'http://h:8080/#/track/abc?tune=2&t=61');
  assert.equal(trackLink('http://h', { id: 'abc' }), 'http://h/#/track/abc');
  assert.equal(trackLink('http://h', null), null);
  assert.deepEqual(trackLinkIds({ id: 'abc', tune: 2 }), ['abc~2', 'abc']);
  assert.deepEqual(trackLinkIds({ id: 'abc' }), ['abc']);
  assert.deepEqual(trackLinkIds(null), []);
  assert.equal(clockText(42), '0:42');
  assert.equal(clockText(65.7), '1:05');
  assert.equal(clockText(3723), '1:02:03');
  assert.equal(clockText(-3), '0:00');
});

test('copyText: the async clipboard, else a hidden field and execCommand', async () => {
  const wrote = [];
  assert.equal(await copyText('L', { clipboard: { writeText: async (t) => { wrote.push(t); } } }), true);
  assert.deepEqual(wrote, ['L']);
  // no clipboard (http on a LAN address), or it refused: the fallback
  const made = [];
  const doc = {
    body: { appendChild: (el) => made.push(el) },
    createElement: () => ({ value: '', style: {}, setAttribute() {}, select() { this.selected = true; },
                            remove() { this.removed = true; } }),
    execCommand: (c) => c === 'copy',
  };
  assert.equal(await copyText('M', { clipboard: { writeText: async () => { throw new Error('denied'); } }, doc }), true);
  assert.equal(made[0].value, 'M');
  assert.ok(made[0].selected && made[0].removed, 'selected, then taken away');
  assert.equal(await copyText('N', { doc: { ...doc, execCommand: () => false } }), false);
  assert.equal(await copyText('N', {}), false);
});

test('urlWithoutSettings: the view under Settings comes back from the entry (sbRoute), else the hash before', () => {
  const loc = (hash) => ({ pathname: '/', search: '', hash });
  assert.equal(urlWithoutSettings(loc('#settings/library'), '#/albums', { sbRoute: '#/album/X' }), '/#/album/X');
  assert.equal(urlWithoutSettings(loc('#settings/library'), '#/albums', {}), '/#/albums');
  assert.equal(urlWithoutSettings(loc('#settings/library'), '', null), '/');
  assert.equal(urlWithoutSettings(loc('#settings/library'), '', { sbRoute: '#settings/x' }), '/');
  assert.equal(urlWithoutSettings(loc('#/genres'), '', { sbRoute: '#/album/X' }), '/#/genres');
});

// ── library.js: the history ──────────────────────────────────────────────────

// The [routes:begin] region with a stubbed page: ``history`` keeps entries
// {state, url}; ``back()`` / ``forward()`` move and fire popstate (as a
// browser does, after the call); views are recorded, not drawn.
function page({ settingsOpen = false, before = [] } = {}) {
  const env = { opened: [], scopes: [], putBack: [], picks: 0, settingsOpen, rp: null, stationsHidden: true, legacyBack: 0 };
  // (``before``: entries the tab had before this page — an older build's)
  const entries = [...before.map((e) => ({ ...e })), { state: null, url: '/' }];
  let at = entries.length - 1;
  const location = {
    pathname: '/', search: '',
    get hash() { const u = entries[at].url; const i = u.indexOf('#'); return i >= 0 ? u.slice(i) : ''; },
  };
  const history = {
    get state() { return entries[at].state; },
    pushState(state, _t, url) { entries.splice(at + 1); entries.push({ state: structuredClone(state), url }); at++; },
    replaceState(state, _t, url) { entries[at] = { state: structuredClone(state), url: url ?? entries[at].url }; },
  };
  let onPop = null;
  const go = (n) => { at += n; onPop({ state: entries[at].state }); };
  history.back = () => go(-1);
  history.forward = () => go(1);
  const make = new Function('env', 'history', 'location', 'parseRoute', 'routeHash', 'isSettingsHash', 'urlWithoutSettings', `
    const window = { __sbSettingsOpen: () => env.settingsOpen };
    class CustomEvent { constructor(t) { this.type = t; } }
    const document = {
      getElementById: (id) => (id === 'stations-view' ? { hidden: env.stationsHidden } : null),
      dispatchEvent: (e) => { if (e.type === 'sb:library-pick') env.picks++; },
      querySelector: () => null, querySelectorAll: () => [],
    };
    const browseHdr = { hidden: false };
    const browseBack = { onclick: () => { env.legacyBack++; } };
    const _viewReturnPoint = () => env.rp && { ...env.rp };
    const _putBack = (rp) => { env.putBack.push(rp); return rp.open(); };
    const _clickAndDraw = () => undefined;
    const _viewLoading = () => !!env.loading;
    const view = (name) => (...a) => { env.opened.push([name, ...a]); env.scopes.push(_drillScopeNext); return name; };
    const showHome = view('home'), showAll = view('all'), showFolders = view('folders'), showArtists = view('artists'),
          showAlbumArtists = view('album-artists'), showAlbums = view('albums'), showGenres = view('genres'),
          showYears = view('years'), showGalaxy = view('galaxy'), showSmart = view('smart'),
          showDuplicates = view('duplicates'), showFacet = view('facet'), showComposer = view('composer'),
          _showChipTracks = view('chip'), showFacetTracks = view('facet-tracks'), showAlbumTracks = view('album'),
          showArtistTracks = view('artist-tracks'), showAlbumArtistTracks = view('album-artist-tracks'),
          showNameAlbums = view('name'), showGenreTracks = view('genre'), showYearTracks = view('year'),
          showFolder = view('folder'), _openTrackLink = view('track');
    ${region(LIB, 'routes')}
    ${fnSrc(LIB, '_legacyBrowseBack')}
    return { _noteRoute, _routeBackKey, _onRoutePop, _onRouteHide, _routeAs, openRoute, _routeLeft, _placeOf, _drillIn,
             _routeNow, _routeRestore, _placeFrom,
             shown: () => _routeShown, seq: () => _routeSeq, drill: () => _drillScopeNext };
  `);
  // (the region calls urlWithoutSettings() bare: the page's location and state)
  const uws = (l = location, rest = '', st = history.state) => urlWithoutSettings(l, rest, st);
  const r = make(env, history, location, parseRoute, routeHash, isSettingsHash, uws);
  onPop = r._onRoutePop;
  return { r, env, entries, at: () => at, history, location };
}

test('a view entry pushes its address; the first and a same address replace; keep mode leaves it', () => {
  const { r, entries, at, location } = page();
  r._noteRoute('home');                               // the boot view: in place of the page's entry
  assert.equal(entries.length, 1);
  assert.deepEqual(entries[0].state, { sbRoute: '#/home', sbKey: '', sbIdx: 0, sbNav: '', sbScope: '' });
  r._noteRoute('albums');
  r._noteRoute('album', { name: 'X', aa: 'Y' });
  assert.equal(entries.length, 3);
  assert.equal(location.hash, '#/album/X?aa=Y');
  assert.equal(entries[2].state.sbIdx, 2);
  r._noteRoute('album', { name: 'X', aa: 'Y' });      // opened again (a reload of it): no new entry
  assert.equal(entries.length, 3);
  const seq = r.seq();
  r._routeAs('keep', () => r._noteRoute('folder', { path: '/m' }));
  assert.equal(location.hash, '#/album/X?aa=Y', 'keep: the address stays');
  assert.equal(r.seq(), seq, 'nor the "listener went elsewhere" token: a view in place of the entry\'s is no new place');
  r._routeAs('replace', () => r._noteRoute('genres'));
  assert.equal(entries.length, 3);
  assert.equal(location.hash, '#/genres');
  // a view with no address: its key tells it from itself
  r._noteRoute(null, {}, 'compo\0A\0B');
  r._noteRoute(null, {}, 'compo\0A\0B');
  assert.equal(entries.length, 4);
  assert.equal(at(), 3);
  assert.equal(location.hash, '', 'no address');
});

test('Back / Forward reopen the view left there, as it was; after a reload, from the route and its kept place', () => {
  const { r, env, entries, history, location } = page();
  r._noteRoute('home');
  env.rp = { top: 10, open: () => 'reopen-home', key: 'k1' };
  r._noteRoute('albums');
  env.rp = { top: 480, gridTop: 1200, filterQ: 'ab', open: () => 'reopen-albums', key: 'k2' };
  r._noteRoute('album', { name: 'X' });
  assert.deepEqual(entries[1].state.sbPlace, { top: 480, gridTop: 1200, filterQ: 'ab', place: null });
  env.rp = { top: 5, open: () => 'reopen-album', key: 'k3' };
  history.back();
  assert.equal(location.hash, '#/albums');
  assert.equal(env.putBack.at(-1).top, 480);
  assert.equal(env.putBack.at(-1).open(), 'reopen-albums', 'the in-page return point, not a fresh open');
  assert.equal(env.picks, 1, 'the Stations view is told to go');
  history.forward();
  assert.equal(location.hash, '#/album/X');
  assert.equal(env.putBack.at(-1).open(), 'reopen-album');
  // after a reload the in-page points are gone: the route opens, the kept place goes with it
  r._routeLeft.clear();
  history.back();
  const rp = env.putBack.at(-1);
  assert.equal(rp.top, 480);
  assert.equal(rp.filterQ, 'ab');
  rp.open();
  assert.deepEqual(env.opened.at(-1), ['albums']);
  // a new view from the middle: the forward entries go
  r._noteRoute('genres');
  assert.equal(entries.length, 3);
  assert.equal(entries[2].url, '/#/genres');
});

test('the Back key walks the history while an entry of ours is before; else the view\'s own Back', () => {
  const { r, env, history, location } = page();
  let own = 0;
  const key = r._routeBackKey(() => { own++; });
  assert.equal(r._routeBackKey(key), key, 'wrapped once');
  r._noteRoute('artist', { name: 'A' });       // opened at its address: nothing before
  key();
  assert.equal(own, 1);
  r._noteRoute('artist-tracks', { name: 'A' });
  env.rp = { top: 0, open: () => 'x', key: 'k' };
  key();
  assert.equal(own, 1);
  assert.equal(location.hash, '#/artist/A', 'history.back()');
  // Settings open over the view: the view's own Back (admin.js owns the history then)
  history.forward();
  env.settingsOpen = true;
  key();
  assert.equal(own, 2);
});

test('Back while Settings is open: the view stays, its entry goes back on top with no Settings address', () => {
  const { r, env, entries, history, location } = page();
  r._noteRoute('home');
  r._noteRoute('albums');
  history.replaceState(history.state, '', '/#settings/library');   // Settings opened (admin.js)
  env.settingsOpen = true;
  const opened = env.putBack.length;
  history.back();
  assert.equal(env.putBack.length, opened, 'no view opens');
  assert.equal(location.hash, '#/albums', 'the view\'s entry is on top again');
  assert.ok(!entries.some((e) => isSettingsHash(e.url.slice(e.url.indexOf('#')))), JSON.stringify(entries));
  assert.equal(r.shown().hash, '#/albums');
});

test('a view opened while Settings is open: the entry left gets its own address back', () => {
  const { r, env, entries, history, location } = page();
  r._noteRoute('home');
  r._noteRoute('albums');
  history.replaceState(history.state, '', '/#settings/library');
  env.settingsOpen = true;
  r._noteRoute('folder', { path: '/m/A' });
  assert.equal(entries[1].url, '/#/albums');
  assert.equal(location.hash, '#settings/library', 'Settings keeps its address on screen while open');
  assert.equal(history.state.sbRoute, '#/folder/%2Fm%2FA', 'and the view\'s comes back from sbRoute on close');
  assert.equal(urlWithoutSettings(location, '', history.state), '/#/folder/%2Fm%2FA');
});

test('entries not ours: an older build\'s {sbBrowse} goes up a level; a bare #top is left alone', () => {
  const { r, env, entries, history } = page({ before: [{ state: { sbBrowse: true }, url: '/' }] });
  r._noteRoute('home');                                 // the page's own entry (index 1)
  assert.equal(entries.length, 2);
  history.back();                                       // onto the older build's entry
  assert.equal(env.legacyBack, 1, 'up one level (the view\'s own Back)');
  assert.deepEqual(entries.at(-1).state, { sbBrowse: true }, 'armed again');
  const n = env.putBack.length;
  r._onRoutePop({ state: null });                       // (an in-page #top link's entry: no route)
  assert.equal(env.putBack.length, n);
});

test('a typed address becomes an entry of its own and opens its view', () => {
  const { r, env, entries, at, history } = page();
  r._noteRoute('home');
  history.pushState(null, '', '/#/genre/Rock');   // typed into the bar: an entry with no state
  r._onRoutePop({ state: null });
  assert.equal(entries[at()].state.sbIdx, 1);
  assert.equal(r.shown().hash, '#/genre/Rock');
  env.putBack.at(-1).open();
  assert.deepEqual(env.opened.at(-1), ['genre', 'Rock']);
});

test('openRoute: every route opens its view (replace mode)', () => {
  const { r, env } = page();
  const want = {
    'album': ['album', null, 'Q', 'X', null], 'composer': ['composer', 'H', null, 'C64'],
    'folder': ['folder', '/m/A', true], 'year': ['year', 1989], 'track': ['track', { id: 'a', tune: 1 }],
  };
  r.openRoute({ view: 'album', args: { name: 'X', aa: 'Q' } });
  assert.deepEqual(env.opened.at(-1), want.album);
  r.openRoute({ view: 'composer', args: { name: 'H', only: 'C64' } });
  assert.deepEqual(env.opened.at(-1), want.composer);
  r.openRoute({ view: 'folder', args: { path: '/m/A', recursive: true } });
  assert.deepEqual(env.opened.at(-1), want.folder);
  r.openRoute({ view: 'year', args: { year: 1989 } });
  assert.deepEqual(env.opened.at(-1), want.year);
  r.openRoute({ view: 'track', args: { id: 'a', tune: 1 } });
  assert.deepEqual(env.opened.at(-1), want.track);
});

// ── Source checks ────────────────────────────────────────────────────────────

test('every view entry notes its address right after its nav token, before any await', () => {
  const names = [];
  for (const m of LIB.matchAll(/\n(?:export )?(?:async )?function (\w+)\([^)]*\)[^{]*\{/g)) {
    const start = m.index + m[0].length;
    const body = LIB.slice(start, LIB.indexOf('\n}\n', start));
    const i = body.indexOf('_noteRoute(');
    if (i < 0 || m[1] === '_noteRoute') continue;
    // (an address rewritten in place — a composer's platform key: no view entry)
    if (/_routeAs\('replace', \(\) => _noteRoute\(/.test(body) && !body.includes('++_browseNavGen')) continue;
    names.push(m[1]);
    const g = body.indexOf('++_browseNavGen');
    assert.ok(g >= 0 && g < i, `${m[1]}: the nav token first`);
    const a = body.indexOf('await ');
    assert.ok(a < 0 || a > i, `${m[1]}: the address before any await`);
  }
  for (const v of ['showHome', 'showAll', 'showArtists', 'showAlbumArtists', 'showAlbums', 'showNameAlbums',
                   'showAlbumTracks', 'showArtistTracks', 'showAlbumArtistTracks', 'showGenres', 'showGenreTracks',
                   'showYears', 'showYearTracks', 'showFacet', 'showFacetTracks', 'showComposer', 'showFolders',
                   'showFolder', 'showSmart', 'showDuplicates', 'showSearch', 'showGalaxy', '_openTrackLink']) {
    assert.ok(names.includes(v), v);
  }
  // the old back-trap's pushes and the setBrowseHeader push are gone (only the legacy entry's re-arm)
  assert.equal([...LIB.matchAll(/pushState\(\{ sbBrowse: true \}/g)].length, 1);
  assert.match(fnSrc(LIB, 'setBrowseHeader'), /browseBack\.onclick = hasBack \? _routeBackKey\(backFn\) : null;/);
  assert.doesNotMatch(fnSrc(LIB, 'setBrowseHeader'), /pushState/);
});

test('a track link: index data only — never Track Info, never a prewarm, the album opens whole', () => {
  const body = fnSrc(LIB, '_openTrackLink');
  assert.match(body, /API\(`\/tracks\/\$\{encodeURIComponent\(args\.id\)\}`\)/);
  assert.doesNotMatch(body, /TrackInfo|prewarm|\/stream|\/extended|Player\.(play|setQueue)/);
  assert.match(body, /_routeAs\('keep', \(\) => _drillIn\('all', \(\) => \{/);
  // Play only from the notice
  assert.match(body, /Toast\?\.action\?\.\(/);
  assert.match(fnSrc(LIB, '_playLinked'), /Player\.seek\(/);
});

test('the boot: a route in the address beats "Open on"; the phone redirect keeps the hash', () => {
  assert.match(APP, /import \{ parseRoute \} from '\.\/routes\.js';/);
  assert.match(APP, /const _bootRoute = \(\(\) => \{\s*try \{\s*return parseRoute\(location\.hash\)\s*\|\| \(parseSettingsHash\(location\.hash\) && history\.state \? parseRoute\(history\.state\.sbRoute \|\| ''\) : null\);/);
  const boot = APP.slice(APP.indexOf('const target = landing('), APP.indexOf('const target = landing(') + 1200);
  assert.match(boot, /if \(_bootRoute\) \{[\s\S]*?_bootRestoreView = true;[\s\S]*?Library\.openRoute\(_bootRoute\)[\s\S]*?\} else if \(target && target\.view/);
  assert.match(INDEX, /location\.replace\('\/m' \+ location\.hash\);/);
  // the stations lists have addresses; sb:start-radio is heard
  assert.match(APP, /function _openStationsView\(sview\) \{\s*Library\.noteRoute\('stations', \{ sview \}\);/);
  assert.match(APP, /window\.addEventListener\('sb:start-radio', async \(e\) => \{/);
  // Track Info's Copy link: no request of its own
  const ti = TI.slice(TI.indexOf("btnCopyLink?.addEventListener('click'"), TI.indexOf("btnShare?.addEventListener('click'"));
  assert.match(ti, /trackLink\(location\.origin, t, Player\.currentTrackId === t\.id \? Player\.currentTime : null\)/);
  assert.doesNotMatch(ti, /fetch\(|API\(/);
});

// ── QA round (P9): the fixes, each with the case that showed it ─────────────

test('routeHash: no hash longer than parseRoute takes (a deep non-ASCII folder: no address)', () => {
  const deep = '/m/' + '日本語のフォルダ/'.repeat(60);
  assert.equal(routeHash('folder', { path: deep }), null);
  const ok = routeHash('folder', { path: '/m/日本' });
  assert.ok(ok && parseRoute(ok));
});

test('Stations left by a sidebar click (hidden before the next view\'s entry): Back opens Stations again', () => {
  const { r, env, entries, history } = page();
  r._noteRoute('albums');
  env.rp = { top: 0, open: () => 'albums-again', key: 'k' };
  r._noteRoute('stations', { sview: 'favorites' });
  env.stationsHidden = true;                       // (stations.js hid it on the click's capture)
  r._noteRoute('genres');
  const rp = r._routeLeft.get(1);
  assert.ok(rp && rp.stations, JSON.stringify(rp));
  history.back();
  assert.equal(entries[1].state.sbRoute, '#/stations/favorites');
  assert.equal(env.picks, 0, 'no sb:library-pick: the Stations view is what opens');
});

test('a view still loading leaves no return point (Back opens it from its address)', () => {
  const { r, env, history } = page();
  r._noteRoute('home');
  r._noteRoute('album', { name: 'Slow' });
  env.loading = true;                              // (its rows not here yet)
  env.rp = { top: 0, open: () => 'empty-snapshot', key: null };
  r._noteRoute('genres');
  assert.equal(r._routeLeft.has(1), false);
  env.loading = false;
  history.back();
  env.putBack.at(-1).open();
  assert.deepEqual(env.opened.at(-1), ['album', null, null, 'Slow', null]);
});

test('a Back moves the "listener went elsewhere" token (a track link still drawing stops)', () => {
  const { r, history, env } = page();
  r._noteRoute('home');
  r._noteRoute('albums');
  env.rp = { top: 0, open: () => 'x', key: 'k' };
  const seq = r.seq();
  history.back();
  assert.ok(r.seq() > seq);
});

test('the skip link\'s #content entry is adopted: the numbering holds, no return point is lost', () => {
  const { r, env, entries, history, at, location } = page();
  r._noteRoute('home');
  env.rp = { top: 7, open: () => 'home-again', key: 'k' };
  r._noteRoute('albums');
  env.rp = { top: 9, open: () => 'albums-again', key: 'k2' };
  history.pushState(null, '', '/#content');        // (an in-page link: the browser's own entry)
  r._onRoutePop({ state: null });
  assert.equal(entries[at()].state.sbIdx, 2, 'the entry gets the next number');
  assert.equal(entries[at()].state.sbRoute, '#/albums');
  assert.equal(location.hash, '#/albums', 'and the view\'s address: a reload there opens it');
  assert.ok(r._routeLeft.has(1), 'Back to the view\'s own entry puts it back as it is');
  r._noteRoute('genres');
  assert.ok(r._routeLeft.has(0), 'Home\'s return point is still there');
  assert.equal(entries[at()].state.sbIdx, 3);
});

test('an entry keeps a small place: a selection of thousands of rows is not written to the history', () => {
  const { r } = page();
  const big = r._placeOf({ top: 5, place: { sel: Array.from({ length: 5000 }, (_, i) => i), focus: 3 } });
  assert.deepEqual(big.place.sel, []);
  assert.equal(big.place.focus, 3);
  const small = r._placeOf({ top: 5, place: { sel: [1, 2], focus: 1 } });
  assert.deepEqual(small.place.sel, [1, 2]);
});

test('_drillIn: the scope holds for the synchronous start only, then the one before', () => {
  const { r } = page();
  let seen = 'unset';
  r._drillIn('all', () => { seen = r.drill(); r._drillIn(null, () => {}); assert.equal(r.drill(), 'all'); });
  assert.equal(seen, 'all');
  assert.equal(r.drill(), null);
  assert.throws(() => r._drillIn('all', () => { throw new Error('x'); }));
  assert.equal(r.drill(), null, 'reset after a throw');
});

test('no share user name / password in an address, the history or a station\'s query', () => {
  const m = LIB.match(/const _hasUserinfo = \(p\) => (\/.*\/i)\.test\(String\(p \|\| ''\)\);/);
  assert.ok(m, '_hasUserinfo');
  const has = (p) => new Function(`return ${m[1]};`)().test(p);
  assert.equal(has('ftp://user:pa55@nas/music/A'), true);
  assert.equal(has('smb://bob@10.0.0.2/share'), true);
  assert.equal(has('ftp://nas.local/music/a@b'), false, 'an @ in the path is no user name');
  assert.equal(has('/music/a@b/c'), false);
  // the folder views: such a path gets a key, never an address; the Radio key isn't offered
  const folders = fnSrc(LIB, 'showFolders');
  assert.match(folders, /if \(_hasUserinfo\(path\) \|\| _hasUserinfo\(root\)\) _noteRoute\(null, \{\}, `folders\\0\$\{_pathKey\(path\)\}`\);/);
  assert.match(fnSrc(LIB, 'showFolder'), /if \(_hasUserinfo\(path\)\) _noteRoute\(null, \{\}, `folder\\0\$\{_pathKey\(path\)\}/);
  assert.match(fnSrc(LIB, '_showHeaderRadio'), /_hasUserinfo\(/);
  assert.match(fnSrc(LIB, '_showHeaderRadio'), /String\(q\)\.length > _RADIO_Q_MAX/);
});

test('background re-reads keep their entry as it is: a scan\'s reload, a View change, a Retry run in keep mode', () => {
  assert.match(LIB, /try \{ await _routeAs\('keep', \(\) => r\.fn\(\)\); \}/);
  assert.match(LIB, /function _reenterForScope\(\) \{ _routeAs\('keep', _reenterForScopeIn\); \}/);
  assert.match(LIB, /btn\.addEventListener\('click', \(\) => \{ emptyEl\.hidden = true; _routeAs\('keep', retry\); \}\);/);
});

// ── QA round 2 (P9) ─────────────────────────────────────────────────────────

test('a view opened whole keeps that in its entry: Back to it after a reload opens it whole again', () => {
  const { r, env, entries, history } = page();
  r._noteRoute('home');
  r._drillIn('all', () => r._noteRoute('album', { name: 'Older', aa: 'Ada' }));
  assert.equal(entries[1].state.sbScope, 'all');
  r._noteRoute('genres');
  assert.equal(entries[2].state.sbScope, '');
  r._routeLeft.clear();                            // (a reload: no return points of this page)
  history.back();
  env.putBack.at(-1).open();
  assert.deepEqual(env.opened.at(-1), ['album', null, 'Ada', 'Older', null]);
  assert.equal(env.scopes.at(-1), 'all');
  history.forward();
  env.putBack.at(-1).open();
  assert.equal(env.scopes.at(-1), null, 'a View-following entry follows the View');
});

test('a search that does not land gives its entry back to the view still on screen', () => {
  const { r, entries, location, at } = page();
  r._noteRoute('home');
  r._noteRoute('albums');
  const before = r._routeNow();
  r._noteRoute('search', { q: 'hubbard' });
  assert.equal(location.hash, '#/search?q=hubbard');
  const n = entries.length;
  r._routeRestore(before);
  assert.equal(location.hash, '#/albums');
  assert.equal(entries.length, n, 'no new entry');
  assert.equal(entries[at()].state.sbRoute, '#/albums');
  assert.equal(r.shown().hash, '#/albums');
  // the three ways a search doesn't land, in the source
  assert.match(fnSrc(LIB, 'showSearch'), /_restorePreSearchFlags\(prev\);\s*_routeRestore\(prev\.route\);/);
  assert.match(fnSrc(LIB, 'leaveSearch'), /_restorePreSearchFlags\(pending\.prev\);\s*_routeRestore\(pending\.prev\.route\);/);
  assert.match(fnSrc(LIB, 'leaveSearch'), /_routeRestore\(back\.sbRoute\);/);
  assert.ok(fnSrc(LIB, 'showSearch').indexOf('prev.route = _routeNow()') < fnSrc(LIB, 'showSearch').indexOf("_noteRoute('search'"));
});

test('an entry\'s place from the history is used only in its own shape', () => {
  const { r } = page();
  assert.equal(r._placeFrom({ top: 3, place: { sel: 'x' } }).place, null);
  assert.equal(r._placeFrom({ top: 3, place: { sel: [[1, 'a']], focus: 'oops' } }).place, null);
  assert.equal(r._placeFrom({ top: 3, place: { sel: [['1', 'a']] } }).place, null);
  const ok = r._placeFrom({ top: 3, place: { sel: [[1, 'a']], focus: [1, 'a'], last: null } });
  assert.deepEqual(ok.place.sel, [[1, 'a']]);
  assert.equal(ok.top, 3);
});

test('a search entry reopened after a reload gets no place (its rows come later than the open)', () => {
  const { r, env, history } = page();
  r._noteRoute('home');
  env.rp = { top: 400, open: () => 'home', key: 'k' };
  r._noteRoute('search', { q: 'x' });
  r._noteRoute('genres');
  r._routeLeft.clear();
  history.back();
  const pb = env.putBack.at(-1);
  assert.equal(pb.top, 0);
  assert.equal(pb.place, null);
});

test('drills opened from where the View does not narrow open whole (sources)', () => {
  // showNameAlbums' redirects keep the entry (no Back trap) and carry the scope
  const na = fnSrc(LIB, 'showNameAlbums');
  assert.match(na, /_routeAs\('keep', \(\) => _drillIn\(forced, \(\) => showArtistTracks\(name, up\)\)\)/);
  assert.match(na, /_routeAs\('keep', \(\) => _drillIn\(forced, \(\) => _openNoAlbum\(albums\[0\], up\)\)\)/);
  assert.match(na, /renderGroupList\(albums, 'album', 'count', 'Tracks', \(item\) => _drillIn\(forced, \(\) => \{/);
  const al = fnSrc(LIB, 'showAlbums');
  assert.match(al, /const forced = _drillScopeNext;/);
  assert.match(al, /const scope = forced \|\| await ViewScope\.ready\(\);/);
  assert.ok(al.indexOf('const forced = _drillScopeNext;') < al.indexOf('await '), 'read before the first await');
  assert.match(APP, /Library\.drillWhole\(\(\) => \{\s*if \(type === 'album_artist'\) Library\.showNameAlbums\(name\);/);
  assert.match(LIB, /_drillIn\('all', \(\) => showFacetTracks\('game', top\.name/);
  assert.match(fnSrc(LIB, '_rowScope'), /_smartViewKey === 'recently-added'/);
  // the composer key rewrites only the composer's own entry
  assert.match(LIB, /const on = parseRoute\(_routeShown\.hash\);\s*if \(on && on\.view === 'composer' && !_searchLoading\(\)\) \{/);
});
