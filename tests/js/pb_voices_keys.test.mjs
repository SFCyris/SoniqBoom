// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The player bar's VOICES · PIANO / VOICES · PATTERN keys (UX8 P10, review
// item 5, D20): which keys a tune gets, when one is lit, the first tune's
// open-once rule, where the group fits — js/player/voices_keys.js — and the
// app.js wiring (the once-per-browser meter hint is gone).
// Run: node --test tests/js/pb_voices_keys.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { barKeys, engagedKey, openOnceDue, openOnceTab, openOnceText, fitMode, paintKeys, KEY_LABELS,
         DONT_OPEN_LABEL } from '../../soniqboom/frontend/js/player/voices_keys.js';

const HERE = dirname(fileURLToPath(import.meta.url));
const FE = resolve(HERE, '../../soniqboom/frontend');
const APP = readFileSync(resolve(FE, 'js/app.js'), 'utf8');
const HTML = readFileSync(resolve(FE, 'index.html'), 'utf8');
const CSS = readFileSync(resolve(FE, 'css/player-styles.css'), 'utf8');

// The predicates app.js passes (voices/warm.js, ti_tabs.js, home_model.js), as tables.
const PREDS = {
  voices: (t) => ['SID', 'ProTracker', 'VGZ', 'OctaMED'].includes(t.format) && !t.cantMix,
  piano: (t) => t.format === 'SID',
  pattern: (t) => ['ProTracker', 'OctaMED'].includes(t.format),
};
const SID = { id: 's', format: 'SID' };
const MOD = { id: 'm', format: 'ProTracker' };
const VGZ = { id: 'v', format: 'VGZ' };
const MP3 = { id: 'a', format: 'MP3' };

test('keys: VOICES · PIANO for a SID, VOICES · PATTERN for a module, VOICES for a chip tune, none for an MP3', () => {
  assert.deepEqual(barKeys(SID, PREDS), ['voices', 'piano']);
  assert.deepEqual(barKeys(MOD, PREDS), ['voices', 'pattern']);
  assert.deepEqual(barKeys(VGZ, PREDS), ['voices']);
  assert.deepEqual(barKeys(MP3, PREDS), []);
  assert.deepEqual(barKeys(null, PREDS), []);
  assert.deepEqual(barKeys({ ...SID, station: true }, PREDS), [], 'a station: none');
  assert.deepEqual(barKeys({ ...MOD, cantMix: true }, PREDS), [], 'the server can\'t mix it: none (not PATTERN alone)');
  assert.deepEqual(barKeys(SID, {}), [], 'no predicates: none');
});

test('engaged: the key whose view is open on the playing tune', () => {
  const base = { open: true, shownId: 's', trackId: 's' };
  assert.equal(engagedKey({ ...base, tab: 'voices' }), 'voices');
  assert.equal(engagedKey({ ...base, tab: 'piano' }), 'piano');
  assert.equal(engagedKey({ ...base, tab: 'info', patterns: true }), 'pattern');
  assert.equal(engagedKey({ ...base, tab: 'info', patterns: false }), '', 'Info without a pattern grid');
  assert.equal(engagedKey({ ...base, tab: 'lyrics' }), '');
  assert.equal(engagedKey({ ...base, open: false, tab: 'voices' }), '', 'Track Info closed');
  assert.equal(engagedKey({ ...base, shownId: 'other', tab: 'voices' }), '', 'another tune shown');
  assert.equal(engagedKey({ open: true, shownId: null, trackId: null, tab: 'voices' }), '');
});

test('open-once: due while voices_open_self is on and voices_opened is not; Piano for a SID', () => {
  assert.equal(openOnceDue({ voices_open_self: true, voices_opened: false }), true);
  assert.equal(openOnceDue({ voices_open_self: true, voices_opened: true }), false, 'once per account');
  assert.equal(openOnceDue({ voices_open_self: false, voices_opened: false }), false, '"Don\'t open by itself"');
  assert.equal(openOnceDue({}), true, '(defaults: on, not yet opened)');
  assert.equal(openOnceDue(null), false, 'prefs not read: no');
  assert.equal(openOnceTab(SID, PREDS), 'piano');
  assert.equal(openOnceTab(MOD, PREDS), 'voices');
  assert.equal(openOnceText('piano'), 'Opened Piano for this tune');
  assert.equal(openOnceText('voices'), 'Opened Voices for this tune');
  assert.equal(DONT_OPEN_LABEL, 'Don\u2019t open by itself');
});

test('fit: a row where it fits, stacked where that fits, else hidden', () => {
  assert.equal(fitMode(140, 120, 70), 'row');
  assert.equal(fitMode(100, 120, 70), 'stack');
  assert.equal(fitMode(60, 120, 70), 'none');
  assert.equal(fitMode(-20, 120, 70), 'none');
  assert.equal(fitMode(NaN, 120, 70), 'none');
});

// A DOM just big enough for paintKeys.
function fakeDoc() {
  const mk = (tag) => {
    const classes = new Set(), attrs = {}, listeners = {};
    const el = {
      tagName: tag, children: [], dataset: {}, hidden: false, textContent: '', title: '', type: '',
      get firstChild() { return this.children[0] || null; },
      appendChild(c) { this.children.push(c); return c; },
      removeChild(c) { this.children.splice(this.children.indexOf(c), 1); return c; },
      setAttribute(k, v) { attrs[k] = String(v); }, getAttribute(k) { return attrs[k] ?? null; },
      addEventListener(ev, fn) { (listeners[ev] ||= []).push(fn); },
      click() { (listeners.click || []).forEach((f) => f({})); },
      classList: { toggle: (c, on) => { if (on) classes.add(c); else classes.delete(c); return on; }, contains: (c) => classes.has(c) },
      set className(v) { classes.clear(); String(v).split(/\s+/).filter(Boolean).forEach((c) => classes.add(c)); },
    };
    return el;
  };
  return { createElement: mk, mk };
}

test('paint: one button per key, rebuilt only when the set changes; the engaged one lit; hidden with none', () => {
  const doc = fakeDoc();
  const host = doc.mk('div');
  const clicks = [];
  assert.equal(paintKeys(host, ['voices', 'piano'], '', (k) => clicks.push(k), doc), true);
  assert.equal(host.hidden, false);
  assert.deepEqual(host.children.map((b) => b.textContent), [KEY_LABELS.voices, KEY_LABELS.piano]);
  assert.deepEqual(host.children.map((b) => b.getAttribute('aria-pressed')), ['false', 'false']);
  const first = host.children[0];
  paintKeys(host, ['voices', 'piano'], 'piano', (k) => clicks.push(k), doc);
  assert.equal(host.children[0], first, 'not rebuilt for a lamp change');
  assert.equal(host.children[1].classList.contains('on'), true);
  assert.equal(host.children[1].getAttribute('aria-pressed'), 'true');
  assert.equal(host.children[0].classList.contains('on'), false);
  host.children[1].click();
  assert.deepEqual(clicks, ['piano']);
  paintKeys(host, ['voices', 'pattern'], '', null, doc);
  assert.deepEqual(host.children.map((b) => b.dataset.key), ['voices', 'pattern'], 'another tune: rebuilt');
  assert.equal(paintKeys(host, [], '', null, doc), false);
  assert.equal(host.hidden, true);
  assert.equal(host.children.length, 0);
});

// ── the page's wiring ──────────────────────────────────────────────────────
test('index.html: the group sits in the transport row, hidden until a tune with voices plays', () => {
  assert.match(HTML, /<div class="player-controls">\s*<!--[\s\S]*?-->\s*<div id="pb-voices-keys" class="pb-voices-keys" role="group" aria-label="Views of this tune" hidden><\/div>/);
});

test('app.js: the keys follow the tune, the server\'s word on its voices and Track Info; the meter hint is gone (D20)', () => {
  assert.doesNotMatch(APP, /_maybeVoicesHint|takeVoicesHint|VOICES_HINT_TEXT/);
  assert.match(APP, /const _VK_PREDS = \{ voices: voicesOffered, piano: pianoOffered, pattern: patternOffered \};/);
  assert.match(APP, /Player\.on\('trackchange', \(\) => setTimeout\(_syncVoicesKeys, 0\)\);/);
  assert.match(APP, /window\.addEventListener\('sb:voices-offer', \(\) => \{\n  if \(vuContainer\) syncVoicesButton\(vuContainer, Player\.currentTrack\);\n  _syncVoicesKeys\(\);\n  _maybeOpenVoicesOnce\(\);\n\}\);/);
  assert.match(APP, /for \(const ev of \['trackinfo:open', 'trackinfo:close', 'trackinfo:render', 'trackinfo:tab'\]\)/);
  // a station shows none
  assert.match(APP, /const t = Player\.stationMode \? null : Player\.currentTrack;/);
});

test('app.js: the first tune opens its view once per account, after the server\'s yes, not over Track Info or the first start', () => {
  const i = APP.indexOf('async function _maybeOpenVoicesOnce() {');
  const body = APP.slice(i, APP.indexOf('\n}\n', i));
  assert.match(body, /if \(!Player\.playing \|\| Player\.stationMode \|\| !t \|\| !Auth\.user \|\| !voicesConfirmed\(t\)\) return;/);
  assert.match(body, /fetch\('\/api\/me\/prefs', \{ credentials: 'same-origin', cache: 'no-store' \}\)/);
  assert.match(body, /if \(!openOnceDue\(prefs\)\) \{ _vOnce = 'done'; return; \}/);
  assert.match(body, /_putPrefs\(\{ voices_opened: true \}\);\n\s*if \(tiOpen \|\| \(firstRun && firstRun\.getClientRects\(\)\.length\)\) return;/);
  assert.match(body, /_putPrefs\(\{ voices_open_self: false \}\)/);
});

test('player-styles.css: Retro\'s engaged lamp is the legend\'s amber (dark #ffb12b, light #d27a00)', () => {
  assert.match(CSS, /:root\[data-ui-style="retro"\] #player-bar \.player-controls \.pb-vk\.on::before \{\n  background: var\(--pb-amber\);/);
  assert.match(CSS, /:root\[data-theme="light"\]\[data-ui-style="retro"\] #player-bar \.player-controls \.pb-vk\.on::before \{\n  background: #d27a00;/);
  assert.match(CSS, /#player-bar \.pb-voices-keys\[hidden\],\n#player-bar \.pb-voices-keys\.fit-none \{ display: none; \}/);
});
