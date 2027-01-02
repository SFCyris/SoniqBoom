// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// A new server's first start (js/first_run.js, UX8 P8): who sees it, step
// 2's chips → the account's View choice, step 3's tune and tab, and the
// wiring around it (the logo and the first-run guide stay away and the page's
// opening still ends — app.js; the stylesheet; the precache; the lists read
// the View choice again — library.js; Home mounts it).  The steps on a page
// are checked in real browsers (the P8 handover's Playwright runs).
// Run: node --test tests/js/first_run.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { resolve, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  ONBOARDED_KEY, FIRST_RUN_KEY, CHIPS, FAMILIES, WORDS, firstRunWanted, onlineSkip, chipPrefs, readState,
  familiesOf, tabFor, startCandidates, pickTune, pickSettled, tuneWords, suggestText,
} from '../../soniqboom/frontend/js/first_run.js';
import { introWanted } from '../../soniqboom/frontend/js/startup_intro.js';

const FE = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend');
const read = (p) => readFileSync(resolve(FE, p), 'utf8');

const SID = { id: 's1', title: 'SX-64 Demo', artist: '<?>', format: 'SID', path: '/m/sid/SX-64_Demo.sid', genre: ['C64'] };
const GT = { id: 'g1', title: 'On a sanction', format: 'GoatTracker', path: '/m/gt/sanction.sng', genre: ['C64'] };
const A2M = { id: 'a1', title: 'Class05', artist: 'Maktone', format: 'AdLib Tracker 2', path: '/m/adlib/CLASS05.A2M' };
const MOD = { id: 'm1', title: 'elev.1', format: 'ProTracker', path: '/m/mod/elev.1.mod', genre: ['Tracker', 'Module', 'Amiga'] };
const NSF = { id: 'n1', title: 'AXEL F', format: 'NSF', path: '/m/gme/axel_f.nsf' };
const MONTY = { id: 'hv1', title: 'Monty on the Run', artist: 'Rob Hubbard', format: 'SID', path: 'hvsc://C64Music/MUSICIANS/H/Hubbard_Rob/Monty_on_the_Run.sid', genre: ['C64'] };

test('keys and words: the guide\u2019s key is app.js\u2019s; three steps; the chips', () => {
  assert.equal(ONBOARDED_KEY, 'sb_onboarded_v1');
  assert.match(read('js/app.js'), /const ONBOARDED_KEY\s+= 'sb_onboarded_v1';/);
  assert.equal(FIRST_RUN_KEY, 'sb_first_run_v1');
  assert.deepEqual(CHIPS.map((c) => c.label), ['C64', 'Amiga', 'Consoles', 'PC and AdLib', 'Just my own music']);
  assert.deepEqual([...FAMILIES], ['c64', 'amiga', 'consoles', 'pc']);
  assert.equal(WORDS.s1.title, 'Where is your music?');
  assert.equal(WORDS.s2.title, 'What do you listen to?');
  assert.equal(WORDS.s3.title, 'Press play.');
  assert.equal(WORDS.stepOf(2), 'Step 2 of 3');
});

test('who sees it: an administrator while ui-config says first_run — whatever this browser saw before', () => {
  const cfg = { first_run: true };
  assert.equal(firstRunWanted({ cfg, isAdmin: true, onboarded: false, state: null }), true);
  assert.equal(firstRunWanted({ cfg, isAdmin: true, onboarded: true, state: 'open' }), true, 'a reload mid-way');
  // (a fresh install at an address this browser knew: the server decides)
  assert.equal(firstRunWanted({ cfg, isAdmin: true, onboarded: true, state: 'done' }), true);
  assert.equal(firstRunWanted({ cfg, isAdmin: true, onboarded: true, state: null }), true, 'the old guide seen here before');
  assert.equal(firstRunWanted({ cfg, isAdmin: false, onboarded: false }), false);
  assert.equal(firstRunWanted({ cfg: { first_run: false }, isAdmin: true, onboarded: false }), false);
  assert.equal(firstRunWanted({ cfg: {}, isAdmin: true, onboarded: false }), false, 'a listener\u2019s ui-config has no first_run');
  assert.equal(firstRunWanted({ cfg: null, isAdmin: true }), false);
  assert.equal(firstRunWanted(), false);
});

test('readState: the steps under way here ({s, p}), or nothing', () => {
  assert.deepEqual(readState('{"s":2,"p":["c64","bogus"]}'), { s: 2, p: ['c64'] });
  assert.deepEqual(readState('{"s":9}'), { s: 1, p: [] });
  assert.deepEqual(readState('open'), { s: 1, p: [] });
  assert.equal(readState('done'), null);
  assert.equal(readState(null), null);
  assert.equal(readState('{bad'), null);
  // (a browser that saw the guide but left the steps under way: they come back)
  assert.equal(firstRunWanted({ cfg: { first_run: true }, isAdmin: true, onboarded: true, state: '{"s":1,"p":[]}' }), true);
});

test('step 1\u2019s Skip names the online collections only when there are some and the server is online', () => {
  assert.equal(onlineSkip({ catalogue_roots: ['hvsc://C64Music'], offline: false }), true);
  assert.equal(onlineSkip({ catalogue_roots: ['hvsc://C64Music'], offline: true }), false);
  assert.equal(onlineSkip({ catalogue_roots: [] }), false);
  assert.equal(onlineSkip(null), false);
});

test('step 2: "Just my own music" alone → mine; anything else (or nothing) → all', () => {
  assert.deepEqual(chipPrefs(['own']), { view_scope: 'mine' });
  assert.deepEqual(chipPrefs(['own', 'c64']), { view_scope: 'all' });
  assert.deepEqual(chipPrefs(['amiga']), { view_scope: 'all' });
  assert.deepEqual(chipPrefs([]), { view_scope: 'all' });
  assert.deepEqual(chipPrefs(null), { view_scope: 'all' });
  assert.deepEqual(familiesOf(['pc', 'c64', 'own']), ['c64', 'pc'], 'FAMILIES order');
  assert.deepEqual(familiesOf(['own']), [...FAMILIES], 'none picked: every family');
});

test('tabFor: Piano for a SID file, Voices for the mixer\u2019s formats, else Info (ti_tabs.js rules)', () => {
  assert.equal(tabFor(SID), 'piano');
  assert.equal(tabFor(A2M), 'voices');
  assert.equal(tabFor(NSF), 'voices');
  assert.equal(tabFor(GT), 'info');
  assert.equal(tabFor(MOD), 'info', 'an Amiga module (uade) has no Voices');
  assert.equal(tabFor(null), 'info');
  assert.equal(tabFor(SID, { pianoOffered: () => false, voicesKind: () => '' }), 'info', 'rules passed in win');
});

test('pickTune: own files of a picked family first, Piano/Voices before Info, then the others, classics, Start here', () => {
  const hints = { c64: { own: true, tracks: [GT, SID] }, amiga: { own: true, tracks: [MOD] },
                  pc: { own: true, tracks: [A2M] } };
  let p = pickTune({ picked: ['c64'], hints });
  assert.deepEqual([p.track.id, p.tab, p.family, p.own], ['s1', 'piano', 'c64', true], 'the SID file, not the older GoatTracker song');
  p = pickTune({ picked: ['c64'], hints: { c64: { own: true, tracks: [GT] }, pc: { own: true, tracks: [A2M] } } });
  assert.deepEqual([p.track.id, p.tab], ['g1', 'info'], 'a picked family\u2019s tune before another family\u2019s with a tab');
  p = pickTune({ picked: ['consoles'], hints });
  assert.deepEqual([p.track.id, p.family, p.tab], ['s1', 'c64', 'piano'], 'no own tune of the pick: an own tune with a tab');
  p = pickTune({ picked: ['amiga'], hints: { c64: { own: false, tracks: [MONTY] }, amiga: { own: true, tracks: [MOD] } } });
  assert.equal(p.track.id, 'm1', 'own before a classic');
  p = pickTune({ picked: ['c64'], hints: { c64: { own: false, tracks: [MONTY] }, amiga: { own: true, tracks: [MOD] } } });
  assert.equal(p.track.id, 'hv1', 'the picked family\u2019s classic before another family\u2019s own tune');
  p = pickTune({ picked: ['c64'], hints: { c64: { own: false, tracks: [MONTY] } } });
  assert.deepEqual([p.track.id, p.tab, p.own], ['hv1', 'piano', false], 'no own file: the classic');
  p = pickTune({ picked: ['own'], hints: { c64: { own: false, tracks: [MONTY] } }, start: [SID] });
  assert.equal(p, null, '"Just my own music": no classic, no Start-here tune');
  p = pickTune({ picked: [], hints: null, start: [GT, A2M] });
  assert.deepEqual([p.track.id, p.family], ['a1', null], 'Start here last, a tab first');
  assert.equal(pickTune({}), null);
  // (rows without an id are skipped)
  assert.equal(pickTune({ picked: ['c64'], hints: { c64: { own: true, tracks: [{ title: 'x' }] } } }), null);
});

test('pickTune strict (a scan running): only an own tune of a picked family with Piano or Voices', () => {
  const hints = { c64: { own: true, tracks: [GT] }, pc: { own: true, tracks: [A2M] } };
  assert.equal(pickTune({ picked: ['c64'], hints, strict: true }), null, 'not the GoatTracker song, not AdLib: wait');
  assert.equal(pickTune({ picked: ['c64'], hints: { c64: { own: false, tracks: [MONTY] } }, strict: true }), null, 'not a classic yet');
  const p = pickTune({ picked: ['c64'], hints: { c64: { own: true, tracks: [GT, SID] } }, strict: true });
  assert.deepEqual([p.track.id, p.tab], ['s1', 'piano']);
  assert.equal(pickTune({ picked: [], hints, strict: true }).track.id, 'a1', 'none picked: any family’s');
  assert.equal(pickTune({ picked: ['c64'], hints }).track.id, 'g1', 'the wait over: the picked family’s tune');
});

test('pickSettled: a picked family\u2019s tune with a tab is final; anything else is read again while scanning', () => {
  assert.equal(pickSettled({ family: 'c64', tab: 'piano' }, ['c64']), true);
  assert.equal(pickSettled({ family: 'c64', tab: 'info' }, ['c64']), false);
  assert.equal(pickSettled({ family: 'pc', tab: 'voices' }, ['c64']), false);
  assert.equal(pickSettled({ family: 'pc', tab: 'voices' }, ['own']), true, 'none picked: every family');
  assert.equal(pickSettled({ family: null, tab: 'piano' }, []), false, 'a Start-here tune');
  assert.equal(pickSettled(null, []), false);
});

test('startCandidates / tuneWords', () => {
  const payload = { rows: [{ id: 'start', items: [
    { k: 'start', id: 'voices', candidates: [A2M] }, { k: 'start', id: 'piano', candidates: [SID, MONTY] },
    { k: 'start', id: 'add_music' }] }] };
  assert.deepEqual(startCandidates(payload).map((t) => t.id), ['s1', 'hv1', 'a1'], 'piano, voices, pattern');
  assert.deepEqual(startCandidates({}), []);
  assert.deepEqual(tuneWords({ track: SID, tab: 'piano' }),
    { title: 'SX-64 Demo', by: '', line: WORDS.s3.piano }, '"<?>" names nobody');
  assert.equal(tuneWords({ track: A2M, tab: 'voices' }).by, 'Maktone');
  assert.equal(tuneWords({ track: { path: '/m/x/Song.mod' }, tab: 'info' }).title, 'Song.mod');
  assert.equal(tuneWords(null), null);
});

test('the logo stays away on a first start; the guide too, and the page\u2019s opening still ends', () => {
  const win = { matchMedia: () => ({ matches: false }) };
  assert.equal(introWanted({ display_startup_logo: true }, win), true);
  assert.equal(introWanted({ display_startup_logo: true, first_run: true }, win), false);
  const APP = read('js/app.js');
  const maybe = APP.slice(APP.indexOf('function _maybeShowFirstRunWelcome(cfg = null) {'));
  const body = maybe.slice(0, maybe.indexOf('\n}\n'));
  // (the resume-offer gate: _bootGuideDone() must run on this path too)
  assert.match(body, /^function _maybeShowFirstRunWelcome\(cfg = null\) \{\n[^\n]*\n[^\n]*\n\s*if \(cfg && cfg\.first_run === true\) \{ _bootGuideDone\(\); _homeForFirstRun\(\); return; \}/);
  assert.match(APP, /if \(_bootSettingsLink \|\| !introWanted\(cfg, window\)\) \{ _maybeShowFirstRunWelcome\(cfg\); return; \}/);
});

test('wiring: Home mounts it, the stylesheet is linked after Home\u2019s, the precache holds it, the lists re-read the View choice', () => {
  const HOME = read('js/home.js');
  assert.match(HOME, /import \{ mountFirstRun, firstRunWanted, readState, ONBOARDED_KEY, FIRST_RUN_KEY \} from '\.\/first_run\.js';/);
  // (steps left under way after step 1 resume only while the account hasn't finished them)
  assert.match(HOME, /if \(prefs && prefs\.first_run_done === false\) firstRun\.open\(\{ resume \}\);/);
  assert.match(HOME, /firstRun\.open\(\{ again: true \}\)/, '"Set up again"');
  assert.match(HOME, /window\?\.__sbConfigP/, 'the boot\u2019s ui-config answer');
  const INDEX = read('index.html');
  const at = (s) => INDEX.indexOf(s);
  assert.ok(at('/assets/css/first-run.css?v=1') > at('/assets/css/home-retro.css'), 'after the Retro sheet');
  const SW = read('sw.js');
  for (const f of ['first_run.js', 'phone_card.js', 'qr.js', 'subsonic_clients.js', 'radio_session.js']) {
    assert.ok(SW.includes(`'/assets/js/${f}'`), `${f} precached`);
  }
  assert.ok(SW.includes("'/assets/css/first-run.css'"));
  assert.match(read('js/library.js'), /document\.addEventListener\('sb:view-scope-saved', \(\) => \{ ViewScope\.reset\(\); \}\);/);
  const FR = read('js/first_run.js');
  assert.match(FR, /new CustomEvent\('sb:view-scope-saved'/);
  // ▶ plays in the click's own call stack (no await before setQueue)
  const play = FR.slice(FR.indexOf('function playIt() {'));
  assert.match(play.slice(0, play.indexOf('\n  }\n')), /^function playIt\(\) \{\n\s+if \(!pick \|\| !deps\.Player\) return;\n\s+deps\.Player\.setQueue\(\[pick\.track\], 0, \{ oneOff: true \}\);/);
});

test('step 1\u2019s offer: a container\u2019s /music as before, a Windows install\u2019s Music folder', () => {
  assert.equal(suggestText('/music'), 'Your music is mounted at /music in this container.');
  assert.equal(suggestText('/music', ''), 'Your music is mounted at /music in this container.');
  assert.equal(suggestText('/music', 'container'), 'Your music is mounted at /music in this container.');
  assert.equal(suggestText('/mnt/c/Users/Ana/Music', 'windows'),
    'Your Windows Music folder: /mnt/c/Users/Ana/Music');
  assert.equal(WORDS.s1.suggestKey('/mnt/c/Users/Ana/Music'), 'Add /mnt/c/Users/Ana/Music');
  const src = read('js/first_run.js');
  assert.match(src, /suggestText\(dirs\.suggest, dirs\.kind\)/);
  assert.match(src, /kind: j && typeof j\.suggest_kind === 'string' \? j\.suggest_kind : '',/);
});
