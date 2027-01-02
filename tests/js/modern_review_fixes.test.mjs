// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The Modern UI batch's review fixes (Modern only; Retro hi-fi as it was):
// the spectrum in the meter's well with its caption, the wait line in the
// file line's place, Track Info's empty well for another track, the light
// theme's header / sidebar glows, the transport and ⓘ as icons, the idle
// bar's off keys and wording.  The pixels were measured in the browser; this
// pins the wiring.  Run: node --test tests/js/modern_review_fixes.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const read = (p) => readFileSync(resolve(HERE, '../..', p), 'utf8');
const APP = read('soniqboom/frontend/js/app.js');
const CSS = read('soniqboom/frontend/css/app.css');
const HTML = read('soniqboom/frontend/index.html');
const M = ':root:not([data-ui-style="retro"])';
const esc = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

test('the transport and ⓘ carry two legends; ids, titles, labels unchanged', () => {
  for (const [id, title, label, glyph] of [
    ['btn-prev', 'Previous', 'Previous track', '&#9664;&#9664;'],
    ['btn-play', 'Play/Pause', 'Play or pause', '&#9654;'],
    ['btn-next', 'Next', 'Next track', '&#9654;&#9654;'],
    ['btn-locate', 'Scroll to the playing track (G)', 'Locate now playing', '&#9678;'],
    ['btn-track-info', 'Track Info', 'Track info', '&#9432;'],
  ]) {
    const m = HTML.match(new RegExp(`<button id="${id}"[^>]*>(.*?)</button>`));
    assert.ok(m, id);
    assert.ok(m[0].includes(`title="${title}"`) && m[0].includes(`aria-label="${label}"`), id);
    assert.ok(m[1].startsWith(`<span class="key-gl">${glyph}</span><svg class="key-ico"`), id);
    assert.match(m[1], /viewBox="0 0 24 24" aria-hidden="true" focusable="false"/);
  }
  // the Play key's pair is rewritten together; ❚❚'s holds no ▶ (play_watchdog reads &#9654;)
  const k = APP.slice(APP.indexOf('const _PLAY_KEY_HTML = {'), APP.indexOf('};', APP.indexOf('const _PLAY_KEY_HTML = {')));
  const [play, pause] = [/play: '([^']*)'/.exec(k)[1], /pause: '([^']*)'/.exec(k)[1]];
  assert.ok(play.startsWith('<span class="key-gl">&#9654;</span><svg class="key-ico"'));
  assert.ok(pause.startsWith('<span class="key-gl">&#9646;&#9646;</span><svg class="key-ico"'));
  assert.ok(!pause.includes('9654'));
  assert.match(APP, /btnPlay\.innerHTML = on \? _PLAY_KEY_HTML\.pause : _PLAY_KEY_HTML\.play;/);
  assert.match(CSS, new RegExp(esc(`${M} #player-bar .player-controls .key-ico { width: 18px; height: 18px; }`)));
  assert.match(CSS, /:root\[data-ui-style="retro"\] \.key-ico \{ display: none; \}/);
});

test('the spectrum: Pulse colours in Modern, mirrored, Retro keeps its hue bars; its caption in the well', () => {
  assert.match(CSS, new RegExp(esc(`${M} .vu-meters[data-source="fft"] .vu-bar {`) + '[^}]*background: var\\(--vu-body\\);'));
  assert.match(CSS, new RegExp(esc(`${M} .vu-meters[data-source="fft"] .vu-col {`) + '[^}]*justify-content: center;'));
  assert.match(CSS, /hsla\(var\(--vu-hue, 30\), 80%, 55%, 0\.85\)/, 'the shared (Retro) bar keeps its colours');
  // the caption: in the well in Modern, under the seek row in Retro (its old inline style)
  const f = APP.slice(APP.indexOf('function _mountFallbackLabel()'), APP.indexOf('function _removeFallbackLabel()'));
  assert.match(f, /const inWell = getUiStyle\(\) !== 'retro' && !!vuContainer && !vuContainer\.hidden\s*&& vuContainer\.dataset\.source === 'fft';/);
  assert.match(f, /host\.prepend\(label\)/);
  assert.match(f, /'position:absolute;top:100%;left:0;right:0;'/);
  // a rebuild (the move into Track Info) keeps it; a look switch moves it
  assert.match(APP, /if \(!useVUMR && _vuFallbackLabel\) _mountFallbackLabel\(\);/);
  assert.match(APP, /if \(_vuFallbackLabel\) _mountFallbackLabel\(\);\n\s*_syncTiVuSlot\(/);
  assert.match(CSS, new RegExp(esc(`${M} .vu-meters > .vu-fallback-label {`) + '[^}]*-webkit-line-clamp: 2;[^}]*font-size: 11px;'));
});

test('a wait line takes the file line\'s place: same height, the meter keeps its place', () => {
  assert.match(CSS, new RegExp(esc(`${M} #player-bar .player-meta:has(> :is(.converting-badge, .buffering-badge):not([hidden])) > .meta-path-crumb { display: none; }`)));
  // 2 + 13 px — the crumb's margin-top and line
  assert.match(CSS, new RegExp(esc(`${M} #player-bar .player-meta > :is(.converting-badge, .buffering-badge) {`) + '\\s*height: 13px;\\s*margin-top: 2px;\\s*line-height: 13px;'));
  assert.match(CSS, /\.meta-path-crumb \{[^}]*margin-top: 2px;/);
  assert.ok(!/meter's 48 px well/.test(CSS), 'the stale 48 px comment is gone');
});

test('Track Info on another track: an empty well of the meter\'s size', () => {
  assert.match(APP, /_syncTiVuSlot\(!!modalOpen && !modalShowsPlaying && !retro && !vuContainer\.hidden && _vuChannelCount > 0\);/);
  const well = /#ti-panel \.ti-left > \.vu-meters\.in-modal \{[^}]*height: (\d+)px;/.exec(CSS)[1];
  const slot = new RegExp(esc(`${M} #ti-panel .ti-left > .vu-meters-slot:not([hidden]) {`) + '[^}]*height: (\\d+)px;').exec(CSS)[1];
  assert.equal(slot, well);
  assert.match(CSS, /\.vu-meters-slot \{ display: none; \}/, 'Retro never shows it');
});

test('light theme: the header and sidebar glows wash, not darken; the idle bar', () => {
  assert.match(CSS, /:root\[data-theme="light"\]:not\(\[data-ui-style="retro"\]\) :is\(#header-glow, #sidebar-glow\) \{ filter: blur\(50px\) saturate\(140%\); \}/);
  assert.match(HTML, /<span class="player-idle-sub">Pick a track to play it<\/span>/);
  assert.match(CSS, new RegExp(esc(`${M} #player-bar.is-idle :is(#btn-download, #btn-eq, #btn-lyrics) { opacity: 0.35; }`)));
});

test('review follow-ups: two wait lines show one, the ≤600 px empty well matches the meter, no stale well', () => {
  assert.match(CSS, /\.converting-badge:not\(\[hidden\]\) ~ \.buffering-badge \{ display: none; \}/);
  assert.match(CSS, /\.player-meta > \.meta-path-crumb \{ line-height: 13px; \}/);
  // (the ≤600 px height must win over the base rule's :not([hidden]))
  assert.match(CSS, /\.ti-left > \.vu-meters-slot:not\(\[hidden\]\) \{ order: 3; height: 56px; \}/);
  assert.ok((APP.match(/_syncTiVuSlot\(false\)/g) || []).length >= 4, 'every meter-stops-for-good path drops the empty well');
  // Modern with no well up: the caption is kept unseen, never Retro's line under the seek bar
  assert.match(APP, /label\.style\.cssText = 'display:none'/);
});
