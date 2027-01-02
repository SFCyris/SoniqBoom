// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Home on the desktop page (js/home.js + its integration): the pure helpers,
// and the wiring the page's other files carry (the sidebar entry first and
// active, the logo key, the 0 key, the Open-on setting and its search entry,
// the lazy loader, Stations hiding Home, the stylesheets).  The rendering
// itself is checked in real browsers (the P4 handover's Playwright runs).
// Run: node --test tests/js/home_desktop.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { resolve, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  hueOf, shortFormat, plateWord, chipPrint, openLabel, FINITE, STALE_MS, OFFER_WAIT_MS, stationPrint,
} from '../../soniqboom/frontend/js/home.js';
import { openPlan } from '../../soniqboom/frontend/js/home_model.js';

const FE = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend');
const read = (p) => readFileSync(resolve(FE, p), 'utf8');
const INDEX = read('index.html');
const APP = read('js/app.js');
const LIB = read('js/library.js');
const HOME = read('js/home.js');

test('helpers: hue, format word, plate words', () => {
  assert.equal(hueOf('album:a\u0001b'), hueOf('album:a\u0001b'), 'stable');
  assert.notEqual(hueOf('a'), hueOf('b'));
  for (const s of ['', null, 'x', 'track:12345']) assert.ok(hueOf(s) >= 0 && hueOf(s) < 360);
  assert.equal(shortFormat('SID/PSID'), 'SID');
  assert.equal(shortFormat('ProTracker MOD'), 'ProTracker');
  assert.equal(shortFormat(null), '');
  assert.equal(plateWord('C64 Radio'), 'C64');
  assert.equal(plateWord('Amiga Radio'), 'Amiga');
  assert.equal(plateWord(''), 'Radio');
  assert.equal(chipPrint('chip:sid'), 'SID');
  assert.equal(chipPrint('chip:nes,gb,sms,pce'), 'NES \u00b7 GB \u00b7 SMS');
});

test('menu labels follow openPlan; the finite kinds', () => {
  assert.equal(openLabel(openPlan({ k: 'album', album: 'A' })), 'Open album');
  assert.equal(openLabel(openPlan({ k: 'folder', path: '/x' })), 'Open folder');
  assert.equal(openLabel(openPlan({ k: 'composer', name: 'Hubbard' })), 'Open composer page');
  assert.equal(openLabel(openPlan({ k: 'mix', q: 'chip:sid' })), 'Open the list');
  assert.equal(openLabel(openPlan({ k: 'stream', station: {} })), 'Open Stations');
  assert.equal(openLabel(openPlan({ k: 'tile', open: { view: 'on-this-day', date: '12-21' } })), 'Open On this day');
  assert.equal(openLabel(null), '');
  assert.deepEqual([...FINITE].sort(), ['album', 'folder', 'tile', 'track']);
  assert.equal(STALE_MS, 60000);
  assert.equal(OFFER_WAIT_MS, 400);
});

test('home.js: the first request is homeUrl(today) exactly (the boot prefetch URL)', () => {
  assert.match(HOME, /if \(first \|\| !saver\.want\) return homeUrl\(now\);/);
  assert.match(HOME, /fetch\(url, \{ credentials: 'same-origin' \}\)/, 'a plain GET (the prefetch hands it only to one)');
  // no voices / warm request while drawing Home
  assert.doesNotMatch(HOME, /\/api\/voices|\/warm\b|\/stream\b/);
});

test('index.html: Home is the first Library entry and the one marked active', () => {
  const nav = /<ul id="nav-library"[^>]*>([\s\S]*?)<\/ul>/.exec(INDEX);
  assert.ok(nav, '#nav-library');
  const lis = [...nav[1].matchAll(/<li\b([^>]*)>([^<]*)<\/li>/g)];
  assert.equal(lis[0][2].trim(), 'Home');
  assert.match(lis[0][1], /data-view="home"/);
  assert.match(lis[0][1], /class="active"/);
  assert.match(lis[0][1], /aria-current="page"/);
  assert.match(lis[0][1], /tabindex="0"/);
  assert.match(lis[0][1], /role="button"/);
  const actives = lis.filter((m) => /class="[^"]*\bactive\b/.test(m[1]) || /aria-current/.test(m[1]));
  assert.equal(actives.length, 1, 'only Home is active');
  assert.match(INDEX, /<section id="home-view" class="home-view" role="region" aria-label="Home" tabindex="-1" hidden><\/section>/);
  // the logo is a key
  assert.match(INDEX, /<div class="logo" role="button" tabindex="0" aria-label="SoniqBoom — Home"/);   // (label in name)
  // the shortcuts sheet
  assert.match(INDEX, /<kbd>0<\/kbd><span>Home<\/span>/);
  // stylesheets: shelf, Modern, Retro (in that order, after the app's)
  const a = INDEX.indexOf('css/shelf.css'), b = INDEX.indexOf('css/home-styles.css'), c = INDEX.indexOf('css/home-retro.css');
  assert.ok(INDEX.indexOf('css/app.css') < a && a < b && b < c);
});

test('index.html: the Open on setting (Home / The last view)', () => {
  const m = /<select id="setting-open-on">([\s\S]*?)<\/select>/.exec(INDEX);
  assert.ok(m);
  assert.deepEqual([...m[1].matchAll(/<option value="([^"]+)">([^<]+)</g)].map((x) => [x[1], x[2]]),
    [['home', 'Home'], ['last', 'The last view']]);
  assert.match(INDEX, /<label for="setting-open-on">Open on<\/label>/);
  const admin = read('js/admin.js');
  assert.match(admin, /'setting-open-on':\s+\{ local: \(el\) => writeOpenOn\(el\.value\)/);
  assert.match(admin, /openOnEl\.value\s+= readOpenOn\(\)/);
  assert.match(read('js/settings_search.js'), /\['setting-open-on', 'Look', 'Open on', 'home start page landing last view startup'\]/);
});

test('app.js: views.home, the 0 key, the landing, the offer surface, the logo', () => {
  assert.match(APP, /home:\s+\(\) => Library\.showHome\(\),/);
  assert.match(APP, /const viewKeys = \{ 'Digit0': 'home', 'Digit1': 'all',/);
  // a number key goes through its entry as a click: sb_last_view follows (Open on: The last view)
  const keys = APP.slice(APP.indexOf("const viewKeys = {"), APP.indexOf("// ── Startup: fetch UI config"));
  assert.match(keys, /if \(li\) \{\n\s+li\.click\(\);\n\s+if \(view === 'home'\) document\.getElementById\('content'\)\?\.focus/);
  assert.match(keys, /if \(li\) \{ li\.click\(\); return; \}\s+\/\/ \(as a click: sb_last_view follows\)/);
  assert.match(APP, /localStorage\.setItem\('sb_last_view', JSON\.stringify\(\{/);   // (what a click writes)
  assert.match(APP, /import \{ readOpenOn, landing, homeNoticeDue \} from '\.\/open_on\.js';/);
  assert.match(APP, /_homeNotice = \(plays\) => homeNoticeDue\(saved, undefined, \{ plays \}\);/);
  assert.match(APP, /const target = landing\(readOpenOn\(\), saved, \{ known: \(v\) => !!navLi\(v\) \}\);/);
  assert.match(APP, /Player\.setOfferSurface\?\.\(\(\) => !!Library\.homeTakesOffer\?\.\(\)\);/);
  // a folder's own Back: All Tracks (Home is the first entry now)
  assert.match(LIB, /document\.querySelector\('#nav-library li\[data-view="all"\]'\)\?\.click\(\);\n  \}\)\);/);
  assert.doesNotMatch(LIB, /querySelectorAll\('#nav-library li'\)\[0\]/);
  assert.match(APP, /document\.querySelector\('#header \.logo'\)/);
  assert.match(APP, /_NP_ART_VIEWS = new Set\(\[[^\]]*'home-view'/);
  assert.match(APP, /new CustomEvent\('sb:scan-progress', \{ detail: msg \}\)/);
});

test('library.js: the view entry keeps the nav-token rule; every list view leaves Home', () => {
  const m = /async function showHome\(\{ restore = false, focusKey = null \} = \{\}\) \{([\s\S]*?)\n\}\n/.exec(LIB);
  assert.ok(m, 'showHome');
  const body = m[1];
  assert.match(body, /^\s*const _gen = \+\+_browseNavGen;/, 'the token is taken first');
  // after each await that can resolve after a newer view was picked: the
  // token check before anything is drawn (the last await is Home's own
  // show(), which draws only while Home is on screen: ``current``)
  const parts = body.split(/\bawait\b/).slice(1);
  assert.ok(parts.length >= 2);
  for (const part of parts.slice(0, -1)) {
    assert.match(part.split('\n').slice(0, 3).join('\n'), /if \(_gen !== _browseNavGen\) return;/, 'a token check right after the await');
  }
  assert.match(parts[parts.length - 1], /current: \(\) => isInHomeView\(\)/);
  // (before the reload guard: a list picked while Home re-reads takes the pane)
  const sk = LIB.slice(LIB.indexOf('function _showSkeletonRows'));
  assert.ok(sk.indexOf('_leaveHome();') < sk.indexOf('if (_reloadingView) return;'));
  for (const fn of ['function _showSkeletonRows', 'function renderTracks', 'function renderGroupList', 'async function showGalaxy']) {
    const at = LIB.indexOf(fn);
    assert.ok(at > 0, fn);
    assert.ok(LIB.slice(at, at + 1000).includes('_leaveHome();'), `${fn} leaves Home`);
  }
  assert.match(LIB, /if \(isInHomeView\(\)\) return \(\) => showHome\(\{ restore: true \}\);/, 'Back to Home');
  assert.match(read('js/lazy_panels.js'), /export const loadHome = lazyModule\('\.\/home\.js'/);
  assert.match(read('js/stations.js'), /const hv = \$\('home-view'\); if \(hv\) hv\.hidden = true;/);
});

test('css: home-retro.css exists and loads after the Modern sheet; the hidden rule', () => {
  const retro = read('css/home-retro.css');
  assert.match(retro, /Retro hi-fi/);
  assert.match(read('css/shelf.css'), /#home-view\[hidden\]/);
  const css = read('css/home-styles.css');
  for (const hook of ['.home-greeting', '.home-scope-key', '.home-resume', '.home-vis', '.home-plate', '.home-tile', '.home-error', '.home-skel']) {
    assert.ok(css.includes(hook), hook);
  }
});

test('P8: station plates, the phone card, "Set up again", the offline-folders key, the first start', () => {
  assert.equal(stationPrint({ scope: 'all', total: 808 }), 'EVERYTHING \u00b7 808 TUNES');
  assert.equal(stationPrint({ scope: 'mine', total: 1234 }), 'MY MUSIC \u00b7 1,234 TUNES');
  assert.equal(stationPrint({ total: 3 }), '3 TUNES');
  assert.equal(plateWord('Library Radio'), 'Library');
  assert.match(HOME, /case 'mix': case 'stream': case 'radio': return renderPlate\(v, card\);/);
  assert.match(HOME, /if \(v\.k === 'radio'\) art\.dataset\.radio = /);
  assert.match(HOME, /case 'radio': startRadio\(plan\.radio\); break;/);
  assert.match(HOME, /rs\.start\(\{ \.\.\.desc, origin: 'user' \}\)/);
  // the phone card: phone_card.js, Hide saved (optimistic, put back on a failed save)
  assert.match(HOME, /renderPhoneCard\(card, \{/);
  assert.match(HOME, /putPrefs\(\{ phone_card_hidden: true \}\)\.then\(\(ok\) => \{\n\s+if \(ok \|\| !phoneHidden\) return;\n\s+phoneHidden = false;/);
  assert.match(HOME, /if \(\(n\.id === 'add_music' \|\| n\.id === 'folders_offline'\) && n\.admin\) \{/);
  assert.match(HOME, /const firstRun = mountFirstRun\(frEl, \{/);
  // (the steps are mounted before the first paint reads firstRun.isOpen)
  assert.ok(HOME.indexOf('const firstRun = mountFirstRun(') < HOME.indexOf('const fr = firstRun.isOpen;'));
  const CSS = read('css/home-styles.css');
  for (const k of ['library', 'deep']) assert.match(CSS, new RegExp(`\\.home-plate\\[data-radio="${k}"\\]`));
  assert.match(CSS, /#home-view \.is-first-run \{ display: none !important; \}/);
});
