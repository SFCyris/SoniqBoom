// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// UX5 E5 — the desktop Play key (app.js), the REAL code against stubs:
//   * no timer: a start slower than 400 ms is no failure (there used to be a
//     400 ms watchdog that turned the key back and said "Playback failed"
//     while the track went on to play);
//   * a track still starting (Player.isStarting) shows ❚❚ with .is-starting
//     and "Starting…"; a press then changes nothing on the key;
//   * a real failure ('startfailed') of a start the listener asked for, or of
//     a resume, turns the key back and says "Playback failed" — a dealt track
//     that fails (it moves on by itself) does not.
// Run: node --test tests/js/play_watchdog.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const APP = readFileSync(resolve(HERE, '../../soniqboom/frontend/js/app.js'), 'utf8');
const KEY = (() => {
  const a = APP.indexOf('// The Play key says what the player is doing');
  const b = APP.indexOf('// In radio mode ◄◄/►► surf the current station list', a);
  assert.ok(a > 0 && b > a, 'Play key block not found in app.js');
  return APP.slice(a, b);
})();
const STATE_LINE = "Player.on('statechange', ({ playing }) => _paintPlayKey(playing));";

function classList() {
  const set = new Set();
  return { add: (c) => set.add(c), remove: (c) => set.delete(c), contains: (c) => set.has(c),
           toggle: (c, on) => { if (on === undefined ? !set.has(c) : on) set.add(c); else set.delete(c); } };
}

function harness() {
  const timers = [];
  const on = {};
  const pills = [];
  const attrs = {};
  const btnPlay = {
    innerHTML: '&#9654;', title: 'Play', dataset: {}, classList: classList(),
    setAttribute: (k, v) => { attrs[k] = v; }, removeAttribute: (k) => { delete attrs[k]; },
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    _click: null, addEventListener: (ev, fn) => { if (ev === 'click') btnPlay._click = fn; },
  };
  const titleEl = { insertAdjacentElement: (_, el) => pills.push(el) };
  const document = {
    getElementById: (id) => (id === 'player-title' ? titleEl : (id === 'play-error' ? (pills[0] || null) : null)),
    createElement: () => ({ style: {}, remove() { pills.splice(pills.indexOf(this), 1); } }),
  };
  const Player = {
    isStarting: false, playing: false, explicitPick: true, audio: { src: '' },
    calls: 0,
    playPause() { Player.calls++; return Promise.resolve(); },
    on: (ev, fn) => { (on[ev] ||= []).push(fn); },
  };
  const env = {
    btnPlay, document, Player,
    setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; },
    clearTimeout: () => {},
    requestAnimationFrame: (fn) => fn(),
  };
  const names = Object.keys(env);
  new Function(...names, `${KEY}\n${STATE_LINE}`)(...names.map((k) => env[k]));
  const emit = (ev, d) => (on[ev] || []).forEach((fn) => fn(d));
  const runTimers = () => { const t = timers.splice(0); t.forEach((x) => x.fn()); };
  const glyph = () => (/9654/.test(btnPlay.innerHTML) ? '▶' : '❚❚');
  return { btnPlay, Player, emit, runTimers, pills, glyph, attrs, timers };
}

test('a click on ▶ whose start takes longer than 400 ms: no "Playback failed", the key stays ❚❚', async () => {
  const h = harness();
  h.btnPlay._click();
  assert.equal(h.glyph(), '❚❚', 'turned at once');
  // the player starts the track: statechange{playing:false} while starting
  h.Player.isStarting = true;
  h.emit('statechange', { playing: false });
  await new Promise((r) => setImmediate(r));
  h.runTimers();                                // anything armed at the click (it used to be a 400 ms timer)
  assert.equal(h.pills.length, 0, 'no "Playback failed"');
  assert.equal(h.glyph(), '❚❚');
  assert.ok(h.btnPlay.classList.contains('is-starting'));
  assert.equal(h.btnPlay.title, 'Starting…');
  assert.equal(h.attrs['aria-busy'], 'true');
  assert.equal(h.attrs['aria-label'], 'Starting…');
  // …then it plays
  h.Player.isStarting = false;
  h.Player.playing = true;
  h.emit('startingchange', { starting: false });
  h.emit('statechange', { playing: true });
  assert.equal(h.glyph(), '❚❚');
  assert.ok(!h.btnPlay.classList.contains('is-starting'));
  assert.equal(h.btnPlay.title, 'Pause');
  assert.equal(h.attrs['aria-busy'], undefined);
  assert.equal(h.attrs['aria-label'], 'Pause');
});

test('a press while starting goes to the player (which leaves the start alone) and does not repaint ▶', async () => {
  const h = harness();
  h.Player.isStarting = true;
  h.emit('startingchange', { starting: true });
  h.btnPlay._click();
  await new Promise((r) => setImmediate(r));
  assert.equal(h.Player.calls, 1);
  assert.equal(h.glyph(), '❚❚');
  assert.ok(h.btnPlay.classList.contains('is-starting'));
});

test('a start that ends with no statechange (the element\'s own "playing") still drops "starting"', () => {
  const h = harness();
  h.Player.isStarting = true;
  h.Player.audio.src = '/api/stream/x';
  h.emit('startingchange', { starting: true });
  assert.ok(h.btnPlay.classList.contains('is-starting'));
  h.Player.isStarting = false;
  h.Player.playing = true;
  h.emit('startingchange', { starting: false });
  assert.ok(!h.btnPlay.classList.contains('is-starting'));
  assert.equal(h.btnPlay.title, 'Pause');
  assert.equal(h.attrs['aria-busy'], undefined);
});

test('a press with nothing to play leaves no ❚❚ behind', async () => {
  const h = harness();
  h.btnPlay._click();
  assert.equal(h.glyph(), '❚❚');
  await new Promise((r) => setImmediate(r));
  assert.equal(h.glyph(), '▶', 'the truth after playPause: not playing, not starting');
});

test('a real failure turns the key back and says so — for a pick or a resume, not a dealt track', () => {
  const h = harness();
  h.Player.isStarting = true;
  h.emit('startingchange', { starting: true });
  h.Player.isStarting = false;
  h.emit('startfailed', { track: {} });
  assert.equal(h.glyph(), '▶');
  assert.equal(h.pills.length, 1);
  assert.equal(h.pills[0].textContent, 'Playback failed');

  const d = harness();
  d.Player.explicitPick = false;               // dealt: it moves on by itself, with its own toast
  d.emit('startfailed', { track: {} });
  assert.equal(d.pills.length, 0);
  d.emit('startfailed', { track: {}, resume: true });
  assert.equal(d.pills.length, 1);
});
