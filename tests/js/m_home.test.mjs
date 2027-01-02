// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The phone's Home (js/mobile/views/home.js): its pure parts (the region
// [m-home-pure] run as is, over the real home_model.js), and the wiring in
// the Library (the Home chip, the landing, the title, the levels Home opens,
// Back), in app.js (the queue offer's surface, the title hook), in Settings
// (Open on) and in radio.js (a station started from Home).
// Run: node --test tests/js/m_home.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import * as model from '../../soniqboom/frontend/js/home_model.js';
import { landing, readOpenOn } from '../../soniqboom/frontend/js/open_on.js';
import { peekWidth } from '../../soniqboom/frontend/js/shelf.js';

const HERE = dirname(fileURLToPath(import.meta.url));
const read = (rel) => readFileSync(resolve(HERE, '../../soniqboom/frontend/', rel), 'utf8');
const HOME = read('js/mobile/views/home.js');
const LIB = read('js/mobile/views/library.js');
const APP = read('js/mobile/app.js');
const SET = read('js/mobile/views/settings.js');
const RADIO = read('js/mobile/views/radio.js');
const HTML = read('mobile.html');
const CSS = read('css/mobile-home.css');

const region = (src, name) => {
  const m = src.match(new RegExp(`// \\[${name}:begin\\][^\\n]*\\n([\\s\\S]*?)// \\[${name}:end\\]`));
  if (!m) throw new Error(`${name} region not found`);
  return m[1];
};
const pure = new Function('openPlan', 'mixTitle',
  `${region(HOME, 'm-home-pure').replace(/^export /gm, '')}
   return { SCOPE_SHORT, STALE_MS, LONG_PRESS_MS, PRESS_SLOP, REREAD_MS, isStale, mixArt, stationArt, tapAction,
            openTarget, moreTarget, resumeFacts, historyIds };`)(model.openPlan, model.mixTitle);

test('the switch keys are short, their names the full scope labels', () => {
  assert.deepEqual({ ...pure.SCOPE_SHORT }, { mine: 'My music', online: 'Online', all: 'All' });
  // (the visible word leads each key's name: "All (Everything), 813 tunes")
  assert.match(HOME, /b\.setAttribute\('aria-label', `\$\{short\}\$\{full && full !== short \? ` \(\$\{full\}\)` : ''\}, \$\{countNoun\(k\.count, 'tune'\)\}`\);/);
  assert.match(HOME, /setAttribute\('role', 'radio'\)/);
});

test('a page is read again when shown after 60 s, or after a play / rating / preference', () => {
  const now = 1_000_000;
  assert.equal(pure.STALE_MS, 60000);
  assert.equal(pure.isStale(0, false, now), true);                 // never read
  assert.equal(pure.isStale(now - 59_999, false, now), false);
  assert.equal(pure.isStale(now - 60_001, false, now), true);
  assert.equal(pure.isStale(now - 1000, true, now), true);          // dirty
  assert.equal(pure.REREAD_MS, 600);                                 // as the Library's catalogue re-read
});

test('a card\'s tap: albums, folders and composers open; the rest play', () => {
  const page = model.buildPage({
    scope: 'all', scopes: { mine: 3, online: 0, all: 3 },
    rows: [{ id: 'added_mine', items: [
      { k: 'album', album: 'A', artist: 'X', count: 2, track_id: 't1' },
      { k: 'folder', path: '/m/F', name: 'F', count: 3, track_id: 't2' },
      { k: 'composer', name: 'Rob Hubbard', count: 9, track_id: 't3' },
      { k: 'track', track: { id: 't4', title: 'T' } },
    ] }, { id: 'radio', items: [
      { k: 'stream', station: { sid: 'scene:x', name: 'X Radio', tags: 'chip' } },
      { k: 'mix', key: 'chip:sid', q: 'format:sid', total: 5 },
    ] }],
  }, { shell: 'phone', now: new Date(2026, 11, 21, 9), user: { username: 'u' } });
  const kinds = Object.fromEntries(page.rows.flatMap((r) => r.items).map((v) => [v.k, pure.tapAction(v)]));
  assert.deepEqual(kinds, { album: 'open', folder: 'open', composer: 'open', track: 'play', stream: 'play', mix: 'play' });
});

test('what a card opens in the Library', () => {
  assert.deepEqual(pure.openTarget({ k: 'album', album: 'A', artist: 'X', album_artist: '', track_id: 't1', count: 4 }),
                   { view: 'album', album: 'A', artist: 'X', album_artist: '', track_id: 't1', count: 4 });
  assert.deepEqual(pure.openTarget({ k: 'folder', path: '/m/F', name: 'F', count: 3 }),
                   { view: 'folder', path: '/m/F', name: 'F', count: 3 });
  assert.deepEqual(pure.openTarget({ k: 'composer', name: 'Rob Hubbard', count: 9 }),
                   { view: 'composer', name: 'Rob Hubbard', count: 9 });
  // a track, a station, a mix: nothing to open (they play)
  assert.equal(pure.openTarget({ k: 'track', track: { id: 'x' } }), null);
  assert.equal(pure.openTarget({ k: 'stream', station: { name: 'S' } }), null);
  assert.equal(pure.openTarget({ k: 'mix', key: 'chip:sid', q: 'format:sid' }), null);
});

test('a row\'s link: a search list (newest first for the added rows), a ranking, the Radio tab', () => {
  assert.deepEqual(pure.moreTarget({ view: 'search', q: 'source:local,share added:<7d' }),
                   { kind: 'search', q: 'source:local,share added:<7d', sort: { sort: 'added', order: 'desc' } });
  assert.deepEqual(pure.moreTarget({ view: 'search', q: 'composer:hubbard' }),
                   { kind: 'search', q: 'composer:hubbard', sort: null });
  for (const key of ['history', 'most-played', 'top-rated']) {
    assert.deepEqual(pure.moreTarget({ view: 'smart', key }), { kind: 'smart', key });
  }
  assert.equal(pure.moreTarget({ view: 'smart', key: 'unplayed' }), null);
  assert.deepEqual(pure.moreTarget({ view: 'stations', tab: 'scene' }), { kind: 'tab', view: 'radio' });
  assert.equal(pure.moreTarget({ view: 'search', q: '  ' }), null);
  assert.equal(pure.moreTarget(null), null);
});

test('the resume card reads the Player: an offer (with its entry once read), else the cued queue', () => {
  const offer = { who: 'Phone B', changed: 1, count: 5, index: 2, position: 60.7, currentId: 'a' };
  const P = { queueOfferInfo: offer, cuedTrack: null, queue: [], queueIdx: 0 };
  let f = pure.resumeFacts(P, null);
  assert.equal(f.offer, offer);
  assert.equal(f.offerTrack, null);
  // (a row of another entry is not this offer's)
  assert.equal(pure.resumeFacts(P, { id: 'b', title: 'B' }).offerTrack, null);
  f = pure.resumeFacts(P, { id: 'a', title: 'Long Tone 3' });
  assert.equal(f.offerTrack.title, 'Long Tone 3');
  const st = model.resumeState(f, 2000);
  assert.equal(st.state, 'offer');
  assert.equal(st.action, 'resume-offer');

  const cued = { id: 'c', title: 'Cued', duration: 200 };
  f = pure.resumeFacts({ queueOfferInfo: null, cuedTrack: cued, cuedSec: 30, cuedSavedAt: 5, queue: [cued, {}, {}], queueIdx: 0 });
  assert.deepEqual({ ...f, cuedTrack: f.cuedTrack.id },
                   { offer: null, offerTrack: null, cuedTrack: 'c', cuedSec: 30, cuedSavedAt: 5, cuedCount: 3, cuedIndex: 0 });
  assert.equal(model.resumeState(f, 10).action, 'play-pause');
  // nothing cued, no offer: no card
  assert.equal(model.resumeState(pure.resumeFacts({ queueOfferInfo: null, cuedTrack: null }), 10), null);
});

test('the phone never hands the resume card to the Continue row (it stands above the lead key)', () => {
  assert.doesNotMatch(HOME, /buildPage\([^)]*resume:/);
  assert.match(HOME, /buildPage\(payload, \{ shell: 'phone'/);
});

test('History read whole: distinct ids, newest first', () => {
  assert.deepEqual(pure.historyIds([{ track_id: 'a' }, { track_id: 'b' }, { track_id: 'a' }, {}, null, { track_id: 'c' }]),
                   ['a', 'b', 'c']);
  assert.deepEqual(pure.historyIds([{ track_id: 'a' }, { track_id: 'b' }], 1), ['a']);
});

test('a platform station: its word and chips, a tone per family', () => {
  const m = pure.mixArt('chip:paula');
  assert.equal(m.tone, 'amiga');
  assert.equal(m.big, 'Amiga');
  assert.equal(m.small, 'PAULA');
  assert.equal(pure.mixArt('chip:sid').tone, 'c64');
  assert.equal(pure.mixArt('chip:zz').tone, 'other');
});

test('long press: 500 ms, cancelled by a move over 8 px; one sheet even with contextmenu', () => {
  assert.equal(pure.LONG_PRESS_MS, 500);
  assert.equal(pure.PRESS_SLOP, 8);
  assert.match(HOME, /if \(env\.sheetOpen && env\.sheetOpen\(\)\) return;/);
  assert.match(HOME, /onMenu: \(view\) => menu\(v\.id, view\)/);
  // (no drag on the phone)
  assert.doesNotMatch(HOME, /dragRows/);
});

test('Start here on the phone: no tile names a Piano roll, a Solo or a Pattern view', () => {
  const PREDS = { pianoOffered: () => true, voicesKind: () => 'sid' };
  const sid = { id: 's', title: 'SX-64 Demo', format: 'SID', path: '/m/x.sid', artist: '' };
  const mod = { id: 'm', title: 'elev.1', format: 'ProTracker', path: '/m/x.mod', artist: '' };
  const page = model.buildPage({ scope: 'all', scopes: { mine: 3, online: 0, all: 3 }, rows: [{ id: 'start', items: [
    { k: 'start', id: 'piano', candidates: [sid] }, { k: 'start', id: 'voices', candidates: [sid] },
    { k: 'start', id: 'pattern', candidates: [mod] },
    { k: 'start', id: 'scene_radio', station: { sid: 'scene:n', name: 'Nectarine', streams: [{ url: 'http://x' }] } },
    { k: 'start', id: 'own', q: 'source:local,share', total: 813 },
  ] }] }, { shell: 'phone', preds: PREDS, isAdmin: true });
  const row = page.rows.find((r) => r.id === 'start');
  assert.ok(row && row.items.length >= 3);
  for (const v of row.items) {
    for (const w of [v.title, v.sub, v.label, v.tag]) assert.doesNotMatch(String(w || ''), /Piano|Solo|Pattern/);
  }
  // each tile's ▶ opens Now Playing (D5)
  for (const v of row.items) {
    const plan = model.playPlan(row.row, v, { shell: 'phone', preds: PREDS });
    assert.equal(plan.do, 'start', v.startId);
    if (plan.track) assert.equal(plan.tab, 'now-playing');
  }
  assert.match(HOME, /Player\.setQueue\(\[plan\.track\], 0, \{ oneOff: true \}\);[^\n]*\s*env\.navigate\('nowplaying'\);/);
});

test('the Library: Home is the first chip, the landing follows Open on (one rule for the Library and app.js)', () => {
  const chips = [...LIB.matchAll(/data-g="([a-z_]+)"/g)].map((m) => m[1]);
  assert.equal(chips[0], 'home');
  // no chip is lit by the markup: the landing lights one
  assert.doesNotMatch(LIB.slice(LIB.indexOf('id="lib-groups"'), LIB.indexOf('id="lib-gfilter"')), /m-group-chip active/);
  const { LIB_CHIPS, libraryLanding, libraryKept } = new Function('landing', 'readOpenOn',
    `${region(LIB, 'm-landing').replace(/^export /gm, '')}\nreturn { LIB_CHIPS, libraryLanding, libraryKept };`)(landing, readOpenOn);
  // the chip list is the markup's
  assert.deepEqual([...LIB_CHIPS], chips);
  const store = (o) => ({ getItem: (k) => (k in o ? o[k] : null) });
  assert.equal(libraryLanding(store({})), 'home');                                     // the default
  assert.equal(libraryLanding(store({ sb_m_lib_chip: 'albums' })), 'home');            // Open on: Home
  assert.equal(libraryLanding(store({ sb_open_on: 'last', sb_m_lib_chip: 'albums' })), 'albums');
  assert.equal(libraryLanding(store({ sb_open_on: 'last', sb_m_lib_chip: 'home' })), 'home');
  assert.equal(libraryLanding(store({ sb_open_on: 'last', sb_m_lib_chip: 'gone' })), 'home');
  assert.equal(libraryLanding(store({ sb_open_on: 'last' })), 'home');
  // before the chip was kept, only Folders was
  assert.equal(libraryLanding(store({ sb_open_on: 'last', sb_m_folders: '{"open":true}' })), 'folders');
  assert.equal(libraryLanding(store({ sb_open_on: 'last', sb_m_lib_chip: 'gone', sb_m_folders: '{"open":true}' })), 'folders');
  assert.equal(libraryLanding(store({ sb_open_on: 'last', sb_m_folders: 'not json' })), 'home');
  assert.equal(libraryLanding({ getItem() { throw new Error('off'); } }), 'home');
  assert.equal(libraryLanding(null), 'home');
  // the chip kept (D9's notice asks it), whatever Open on says
  assert.equal(libraryKept(store({ sb_m_lib_chip: 'albums' })), 'albums');
  assert.equal(libraryKept(store({ sb_m_lib_chip: 'gone', sb_m_folders: '{"open":true}' })), 'folders');
  assert.equal(libraryKept(store({})), null);
  // the Library and app.js ask the same function
  assert.match(LIB, /group = libraryLanding\(store\);/);
  assert.match(APP, /return libraryLanding\(store\) === 'home';/);
});

test('the Library: the top bar says HOME over Home, its own name elsewhere', () => {
  const r = LIB.slice(LIB.indexOf('function render({ restore = null } = {}) {'), LIB.indexOf("if (group === 'folders') {\n      crumbBar"));
  assert.match(r, /const atHome = group === 'home' && !crumb;/);
  assert.match(r, /ctx\.setTitle\?\.\(atHome \? 'Home' : null\);/);
  assert.match(r, /homeView\(\)\.show\(\{ restore: \(restore && restore\.home\) \|\| homeStay \}\);\s*return;/);
  const va = LIB.slice(LIB.indexOf("root.addEventListener('viewactive'"), LIB.indexOf("root.addEventListener('viewreselect'"));
  assert.match(va, /ctx\.setTitle\?\.\(atHome \? 'Home' : null\);/);
  // app.js: the hook writes the top bar only while the view is the current one
  assert.match(APP, /setTitle: \(t\) => \{ if \(_current === viewName\) topbarTitle\.textContent = t \|\| v\.title; \}/);
});

test('the Library: what Home opens is a level under Home, its Back is Home as it was', () => {
  const o = LIB.slice(LIB.indexOf('function openFromHome(t) {'), LIB.indexOf('function openGroup(item) {'));
  assert.match(o, /groupSnap = crumb \|\| !home \? null : \{ group: 'home', home: home\.state\(\) \};/);
  assert.match(o, /of: \{ id: String\(t\.track_id\), album: name, artist: ar \}/);
  assert.match(o, /extraField: 'album_artist', extraValue: aa/);
  assert.match(o, /field: 'composer', value: String\(t\.name\)/);
  assert.match(o, /field: 'q', value: String\(t\.q\), url: '\/api\/tracks', sort: t\.sort \|\| null/);
  assert.match(o, /whole: t\.load/);
  // up(): the snap of the same group is the restore (Home's state goes in)
  assert.match(LIB, /const snap = groupSnap && groupSnap\.group === group \? groupSnap : null;/);
  // a list read whole: no pages, its rows are the queue
  assert.match(LIB, /if \(crumb && crumb\.whole\) \{ loadWhole\(\); return; \}/);
  assert.match(LIB, /if \(crumb && crumb\.whole\) \{ Player\.setQueue\(tracks, startIdx\); return; \}/);
  assert.match(LIB, /if \(crumb && crumb\.whole\) \{ playWhole\(shuffle\); return; \}/);
  // the list's own order (the added rows: newest first)
  assert.match(LIB, /return crumb && crumb\.sort \? \{ \.\.\.base, \.\.\.crumb\.sort \} : base;/);
  // the Library key again: Home from its top
  assert.match(LIB, /if \(crumb && group === 'home'\) \{ crumb = null; groupSnap = null; render\(\); return; \}/);
  assert.match(LIB, /if \(group === 'home' && home\) \{ home\.reselect\(\); return; \}/);
});

test('app.js: Home is the queue offer\'s place while it shows (and is predicted before the Library mounts)', () => {
  assert.match(APP, /Player\.setOfferSurface\?\.\(\(\) => _homeOnScreen\(\)\);/);
  const fn = APP.slice(APP.indexOf('function _homeOnScreen() {'), APP.indexOf('Player.setOfferSurface?.('));
  assert.match(fn, /if \(\(_current \|\| initialView\(\)\) !== 'library'\) return false;/);
  assert.match(fn, /if \(_libHome !== null\) return _libHome;/);
  assert.match(APP, /setHomeShown: \(on\) => \{ if \(viewName === 'library'\) _libHome = !!on; \}/);
  // registered before the page waits for the sign-in (Player polls it itself)
  assert.ok(APP.indexOf('Player.setOfferSurface?.(') < APP.indexOf('await _bootReachable()'));
  // Home follows the offer as it changes
  for (const ev of ['queueoffer', 'cue', 'queuechange', 'trackchange']) assert.match(HOME, new RegExp(`Player\\.on\\('${ev}'`));
});

test('Settings: Open on — Home / The last list, the shared sb_open_on setting', () => {
  assert.match(SET, /import \{ readOpenOn, writeOpenOn \} from '\.\.\/\.\.\/open_on\.js';/);
  assert.match(SET, /<select id="set-open-on"[\s\S]*?<option value="home">Home<\/option>\s*<option value="last">The last list<\/option>/);
  assert.match(SET, /openOn\.value = readOpenOn\(\);/);
  assert.match(SET, /openOn\.value = writeOpenOn\(openOn\.value\);/);
});

test('radio.js: one tuning-in for the Radio view and Home', () => {
  assert.match(RADIO, /export async function startStation\(st, toast = _toast\) \{/);
  assert.match(RADIO, /async function playStation\(st\) \{\s*await startStation\(st, ctx\.toast\);\s*highlightPlaying\(\);\s*\}/);
  // the re-tune on a meters change and on resume: once, module-wide
  assert.equal(RADIO.match(/MobileRadio\.onResume = /g).length, 1);
  assert.equal(RADIO.match(/addEventListener\('sb:viz-settings'/g).length, 1);
  assert.doesNotMatch(RADIO.slice(RADIO.indexOf('export async function startStation'), RADIO.indexOf('export function mountRadio')),
                      /ctx\.|highlightPlaying/);
  assert.match(HOME, /case 'station': await startStation\(plan\.station, env\.toast\); return;/);
});

test('mobile.html loads the shelves and the phone Home styles after mobile.css', () => {
  const at = (s) => HTML.indexOf(s);
  assert.ok(at('/assets/css/mobile.css') > 0);
  assert.ok(at('/assets/css/shelf.css') > at('/assets/css/mobile.css'));
  assert.ok(at('/assets/css/mobile-home.css') > at('/assets/css/shelf.css'));
});

test('the phone palette only: no colour token of the desktop in mobile-home.css', () => {
  assert.doesNotMatch(CSS, /var\(--(?!hx-|sb-)[a-z]/);
  assert.match(CSS, /background: var\(--hx-card\);/);
  assert.match(CSS, /border-left: 3px solid var\(--hx-margin\);/);
});

test('card sizes: the last card in view is cut ≥ 24 px and shows ≥ 24 px at phone and tablet widths', () => {
  // (the shelf's own width: the view less the 3 px margin rule)
  const ending = (W, pad, w, gap) => {
    const avail = W - pad; const k = Math.floor(avail / (w + gap)); const r = avail - k * (w + gap);
    return r > w ? { show: 0, cut: 0 } : { show: r, cut: w - r };
  };
  for (const [cw, label] of [[128, 'cards'], [212, 'start'], [216, 'rediscover']]) {
    for (const W of [320, 372, 390, 393, 414, 427, 765, 817, 1021, 1177]) {
      const w = peekWidth(W, cw, 12, 11, { count: 10 });
      const e = ending(W, 11, w, 12);
      assert.ok(Math.min(e.show, e.cut) >= 24, `${label} at ${W}: ${w} → show ${e.show} cut ${e.cut}`);
    }
  }
  assert.match(CSS, /--sb-card-w: 128px;/);
  assert.match(CSS, /\.sb-row\[data-row="continue"\] \{ --sb-card-w: 98px; \}/);
});

test('D9 on the phone: the Library asks homeNoticeDue at the landing; Home draws the phone line once, with a 44 px ×', () => {
  // read before the landing (nothing has kept a chip yet), with the kept chip
  const at = LIB.indexOf('const kept = libraryKept(store);\n      homeNotice = (plays) => homeNoticeDue(kept, store, { plays });');
  assert.ok(at > 0 && at < LIB.indexOf('group = libraryLanding(store);'));
  assert.match(LIB, /newHomeNotice: homeNotice,/);
  // (asked once, with the first reply's play count: an existing account
  // without a kept chip is told too)
  assert.match(HOME, /let newNotice = typeof env\.newHomeNotice === 'function' \? 'ask' : !!env\.newHomeNotice;/);
  assert.match(HOME, /newNotice = !!env\.newHomeNotice\(payload && payload\.plays\);/);
  assert.match(HOME, /if \(newNotice === true\) \{ markHomeNoticeShown\(\); newNotice = 'shown'; \}/);
  assert.match(HOME, /all\.unshift\(\{ id: 'new_home', text: newHomeNotice\('phone'\), dismiss: true \}\);/);
  assert.match(CSS, /\.m-home-notice-close \{[^}]*min-width: 44px; min-height: 44px;/);
});

test('R7: a folder card opens its folder in Folders; Back at that level comes to Home', () => {
  // Home hands the folder (with the flat list as the fallback)
  assert.match(HOME, /env\.open\(\{ \.\.\.t, key: view\.key,\s+whole: \{ view: 'whole', label, load: \(live\) => folderRows\(t\.path, live\)/);
  assert.match(LIB, /if \(t\.view === 'folder'\) \{ openHomeFolder\(t\); return; \}/);
  const f = LIB.slice(LIB.indexOf('async function openHomeFolder(t) {'), LIB.indexOf('function openGroup(item) {'));
  assert.match(f, /const at = levelsTo\(t\.path, roots \|\| \[\]\);/);
  assert.match(f, /if \(!at\.length\) \{ if \(t\.whole\) openFromHome\(t\.whole\); return; \}/);
  assert.match(f, /const snap = \{ group: 'home', home: home\.state\(\) \};/);
  assert.match(f, /chooseChip\('folders', \{ remember: false \}\);/);
  assert.match(f, /homeFolder = \{ depth: fStack\.length, snap, prev \};/);
  assert.match(f, /render\(\{ restore: top \? null : hf\.snap \}\);/);
  // Back (system or on-screen: both up()) at the depth Home opened → Home
  assert.match(LIB, /if \(homeFolder && fStack\.length <= homeFolder\.depth\) \{ homeFromFolder\(\); return true; \}/);
  assert.match(LIB, /if \(homeFolder && n < homeFolder\.depth\) homeFolder = null;/);
  assert.match(LIB, /if \(inFolder\(\)\) \{ if \(homeFolder\) homeFromFolder\(\{ top: true \}\); else goToDepth\(0\); return; \}/);
  // another chip forgets it
  assert.match(LIB, /group = g;\n    crumb = null;\n    homeFolder = null;/);
});

test('P8: the radio row\u2019s own stations — art, ▶ through the page\u2019s radio session, the tones', () => {
  assert.deepEqual(pure.stationArt({ kind: 'library', total: 1234 }), { big: 'Library', small: '1,234 TUNES', tone: 'library' });
  assert.deepEqual(pure.stationArt({ kind: 'deep', total: 28 }), { big: 'Deep cuts', small: '28 TUNES', tone: 'deep' });
  assert.match(HOME, /import \{ initRadioSession \} from '\.\.\/\.\.\/radio_session\.js';/);
  assert.match(HOME, /case 'mix': case 'stream': case 'radio': return renderStation\(view, card\);/);
  assert.match(HOME, /case 'radio': \{[\s\S]{0,200}initRadioSession\(\{ player: Player \}\)\.start\(\{ \.\.\.plan\.radio, origin: 'user' \}\)/);
  for (const tone of ['library', 'deep']) assert.match(CSS, new RegExp(`\\[data-tone="${tone}"\\]`));
});
