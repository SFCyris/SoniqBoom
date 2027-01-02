// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Queue feedback (UX6 R4): what a queue action says (library.js region
// ``[queue-toast:begin]``, run as is) and that every queue action of the list
// says it; the queue key's count (app.js ``[queue-badge:begin]``, run as is:
// tracks up next, paged lists by their known total, at most "99+"); when the
// queue / playlists panel docks beside the list (app.js ``[panel-dock:begin]``);
// Esc closes the open panel (source checks of the global key handler).
// Run: node --test tests/js/queue_feedback.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const FE = resolve(HERE, '../../soniqboom/frontend');
const LIB = readFileSync(resolve(FE, 'js/library.js'), 'utf8');
const APP = readFileSync(resolve(FE, 'js/app.js'), 'utf8');
const CSS = readFileSync(resolve(FE, 'css/app.css'), 'utf8');
const RETRO = readFileSync(resolve(FE, 'css/player-styles.css'), 'utf8');
const region = (src, name) => {
  const m = src.match(new RegExp(`// \\[${name}:begin\\][^\\n]*\\n([\\s\\S]*?)// \\[${name}:end\\]`));
  if (!m) throw new Error(`${name} region not found`);
  return m[1];
};
const { queuedToastText } = new Function(`${region(LIB, 'queue-toast')}\nreturn { queuedToastText };`)();
const { queueBadge } = new Function(`${region(APP, 'queue-badge')}\nreturn { queueBadge };`)();
const { dockFits, dockPanelWidth, DOCK_MIN_LIST, DOCK_PANEL_MIN, DOCK_PANEL_OPEN } = new Function(`${region(APP, 'panel-dock')}\nreturn { dockFits, dockPanelWidth, DOCK_MIN_LIST, DOCK_PANEL_MIN, DOCK_PANEL_OPEN };`)();

test('toast text: one track by its title, several by their count, Play next vs the end of the queue', () => {
  assert.equal(queuedToastText(1, 'end', 'Axel F'), 'Added “Axel F” to the queue.');
  assert.equal(queuedToastText(1, 'next', 'Axel F'), '“Axel F” plays next.');
  assert.equal(queuedToastText(3, 'end', 'ignored'), 'Added 3 tracks to the queue.');
  assert.equal(queuedToastText(3, 'next'), '3 tracks play next.');
  assert.equal(queuedToastText(1, 'end', ''), 'Added 1 track to the queue.');
  assert.equal(queuedToastText(1, 'next', '   '), '1 track plays next.');
  const long = 'x'.repeat(80);
  assert.equal(queuedToastText(1, 'end', long), `Added “${'x'.repeat(59)}…” to the queue.`);
});

test('every queue action of the list gives the toast: Play next, Add to queue, the selection bar, A', () => {
  const after = (anchor, len = 260) => { const i = LIB.indexOf(anchor); assert.ok(i > 0, anchor); return LIB.slice(i, i + len); };
  assert.match(after("addItem('Play next'"), /_queuedToast\(targets, 'next'\);/);
  assert.match(after("addItem('Add to queue'"), /_queuedToast\(targets, 'end'\);/);
  assert.match(after("getElementById('sel-queue').addEventListener('click'", 360), /_queuedToast\(picked, 'end'\);/);
  assert.match(after('function addFocusedToQueue()'), /Player\.addToQueue\(t\); _queuedToast\(\[t\], 'end'\);/);
});

const T = (id, o = {}) => ({ id, duration: 100, ...o });

test('badge: the tracks after the playing one, passed-by rows not counted; none → no badge', () => {
  const q = [T('a'), T('b'), T('c', { bad: 1 }), T('d')];
  const skips = (t) => !!t.bad;
  assert.deepEqual(queueBadge(q, 0, null, skips), { text: '2', label: 'Queue: 2 tracks up next' });
  assert.deepEqual(queueBadge(q, 2, null, skips), { text: '1', label: 'Queue: 1 track up next' });
  assert.deepEqual(queueBadge(q, 3, null, skips), { text: '', label: 'Queue' });
  assert.deepEqual(queueBadge([], -1, null), { text: '', label: 'Queue' });
  // nothing started yet (queueIdx -1): the whole queue is up next
  assert.equal(queueBadge(q, -1, null).text, '4');
});

test('badge: at most "99+" — the label carries the exact number', () => {
  const q = Array.from({ length: 150 }, (_, i) => T(`t${i}`));
  assert.deepEqual(queueBadge(q, 0, null), { text: '99+', label: 'Queue: 149 tracks up next' });
  assert.equal(queueBadge(q.slice(0, 100), 0, null).text, '99');
  assert.equal(queueBadge(q.slice(0, 101), 0, null).text, '99+');
});

test('badge: a paged list counts its unread rows by its known total; unknown total → "N+" / "99+"', () => {
  const q = Array.from({ length: 50 }, (_, i) => T(`t${i}`));
  // ordered: 50 of 5,000 read, playing the 1st → 49 loaded + 4,950 unread
  const ord = { hasMore: true, mode: 'ordered', total: 5000, ordNext: 50, shufNext: 0 };
  assert.deepEqual(queueBadge(q, 0, ord), { text: '99+', label: 'Queue: 4,999 tracks up next' });
  // shuffled: the shuffled offset is the one read so far
  const shuf = { hasMore: true, mode: 'shuffled', total: 60, ordNext: 0, shufNext: 50 };
  assert.deepEqual(queueBadge(q, 9, shuf), { text: '50', label: 'Queue: 50 tracks up next' });
  // total unknown (detected by a short page)
  const unk = { hasMore: true, mode: 'ordered', total: null, ordNext: 50 };
  assert.deepEqual(queueBadge(q.slice(0, 10), 0, unk), { text: '9+', label: 'Queue: more than 9 tracks up next' });
  assert.equal(queueBadge(q, 0, unk).text, '49+');
  assert.equal(queueBadge(Array.from({ length: 120 }, (_, i) => T(`u${i}`)), 0, unk).text, '99+');
  assert.deepEqual(queueBadge([T('a')], 0, unk), { text: '+', label: 'Queue: more tracks to come' });
  // a source with nothing more to read adds nothing
  assert.equal(queueBadge(q, 0, { ...ord, hasMore: false }).text, '49');
});

test('dock: only when the list keeps DOCK_MIN_LIST px beside the panel', () => {
  assert.equal(DOCK_MIN_LIST, 900);
  assert.equal(dockFits(1920, 224, 460), true);     // 1236 px for the list
  assert.equal(dockFits(1440, 224, 460), false);    // 756
  assert.equal(dockFits(1280, 224, 460), false);
  assert.equal(dockFits(1440, 224, 320), false);    // 896 — just short
  assert.equal(dockFits(1600, 224, 460), true);     // 916
  assert.equal(dockFits(1920, 224, 0), false);      // (no panel open)
  assert.equal(dockFits(1920, 0, 460), true);
});

// D31: opening a playlist in the docked panel (320 → 480 px wide) used to flip
// it to floating at 1,445–1,604 px (the list fell under DOCK_MIN_LIST).  The
// open playlist now takes only the room the list leaves: it stays docked.
test('dock: an open playlist in the docked panel takes the room left (320–480 px), so it stays docked', () => {
  assert.equal(DOCK_PANEL_MIN, 320);
  assert.equal(DOCK_PANEL_OPEN, 480);
  const L = 224;                                            // the sidebar's width
  for (const [w, want] of [[1460, 336], [1540, 416], [1620, 480], [1920, 480], [1444, 320]]) {
    assert.equal(dockFits(w, L, 320), true, `${w}: the playlists list docks`);
    assert.equal(dockFits(w, L, 480), w >= 1604, `${w}: a 480 px playlist (the old width) ${w >= 1604 ? 'docks' : 'would float'}`);
    const pw = dockPanelWidth(w, L);
    assert.equal(pw, want, `${w}`);
    assert.equal(dockFits(w, L, pw), true, `${w}: the open playlist stays docked`);
    assert.ok(w - L - pw >= DOCK_MIN_LIST);
  }
  assert.equal(dockFits(1440, L, 320), false, '1,440: the list itself floats — no clamp');
});

test('dock wiring: an open playlist is clamped only while the panel docks at its narrow width', () => {
  const i = APP.indexOf('function _syncPanelDock() {');
  const body = APP.slice(i, APP.indexOf('\n}\n', i));
  assert.match(body, /const clamp = open === _playlistPnl && _playlistPnl\.classList\.contains\('plx-open'\)\n\s*&& dockFits\(window\.innerWidth, left, DOCK_PANEL_MIN\);/);
  assert.match(body, /const w = clamp \? `\$\{dockPanelWidth\(window\.innerWidth, left\)\}px` : '';/);
  // (measured after the clamp: the docked decision sees the clamped width)
  assert.ok(body.indexOf('_playlistPnl.style.width = w') < body.indexOf('const panelW = open ? open.offsetWidth : 0;'));
});

test('dock wiring: the panels\' state, a resize, a panel / sidebar width change; CSS narrows #content', () => {
  assert.match(APP, /function _syncPanelButtons\(\) \{[\s\S]*?_syncPanelDock\(\);\n\}/);
  assert.match(APP, /window\.addEventListener\('resize', _syncPanelDock, \{ passive: true \}\);/);
  assert.match(APP, /for \(const el of \[_queuePanel, _playlistPnl, document\.getElementById\('sidebar'\)\]\) if \(el\) ro\.observe\(el\);/);
  assert.match(APP, /document\.body\.classList\.toggle\('panel-docked', dock\);/);
  assert.match(CSS, /body\.panel-docked #content \{ margin-right: var\(--dock-w, 0px\); \}/);
  assert.match(CSS, /body\.panel-docked :is\(#queue-panel, #playlist-panel\) \{ top: var\(--header-h\); box-shadow: none; \}/);
});

test('badge wiring: painted on queue / track changes, drawn by ::after in both looks', () => {
  assert.match(APP, /Player\.on\('queuechange', _queueBadgeSoon\);/);
  assert.match(APP, /Player\.on\('trackchange', _queueBadgeSoon\);/);
  assert.match(APP, /if \(b\.text\) _btnQueue\.dataset\.count = b\.text; else delete _btnQueue\.dataset\.count;/);
  assert.match(CSS, /#btn-queue\[data-count\]::after \{\n  content: attr\(data-count\);/);
  assert.match(RETRO, /:root\[data-ui-style="retro"\] #player-bar #btn-queue\[data-count\]::after \{\n  content: attr\(data-count\);/);
});

test('Esc closes the open queue / playlists panel — after a menu, dialog, drawer or Track Info took it', () => {
  const i = APP.indexOf("if (e.code === 'Escape') {");
  assert.ok(i > 0);
  const esc = APP.slice(i, i + 1600);
  assert.match(esc, /if \(!e\.defaultPrevented && !_escTakenElsewhere && !document\.body\.classList\.contains\('ti-open'\)\)/);
  assert.match(esc, /\[\[_queuePanel, Queue, _btnQueue\], \[_playlistPnl, Playlist, _btnPlaylist\]\]/);
  assert.match(esc, /mod\.close\(\);\n\s*if \(inside && btn\) btn\.focus\(\{ preventScroll: true \}\);/);
  // (the Esc-owner scan runs first, in the capture phase, before any handler closes its owner)
  assert.match(APP, /window\.addEventListener\('keydown', \(e\) => \{\n  if \(e\.key === 'Escape'\) _escTakenElsewhere = _escOwnerShown\(\);\n\}, true\);/);
});

test('badge: a cued entry (nothing loaded — "End of this track" stopped, Play starts it) counts', () => {
  const q = [T('a'), T('b'), T('c')];
  // A, B, C playing B, stopped at B's end: C cued (queueIdx 2) — "1", not none
  assert.deepEqual(queueBadge(q, 2, null, () => false, true), { text: '1', label: 'Queue: 1 track up next' });
  assert.deepEqual(queueBadge(q, 2, null, () => false, false), { text: '', label: 'Queue' });
  assert.equal(queueBadge(q, 0, null, () => false, true).text, '3');   // (Repeat-All: the first cued)
  assert.equal(queueBadge(q, -1, null, () => false, true).text, '3');
  assert.equal(queueBadge(q, 1, null, (t) => t.id === 'b', true).text, '1', 'a passed-by entry still not counted');
});

test('badge: repainted when an entry is cued or playback stops (app.js)', () => {
  const at = APP.indexOf('function _paintQueueBadge()');
  assert.ok(at > 0);
  assert.match(APP.slice(at, at + 600), /!!Player\.cuedTrack\)/);
  assert.match(APP, /Player\.on\('cue', _queueBadgeSoon\);/);
});

test('Retro hi-fi 601–1279 px: "More like this" folds into the bar ⋯ (which keeps the sleep timer in view)', () => {
  const HTML = readFileSync(resolve(FE, 'index.html'), 'utf8');
  const menu = HTML.slice(HTML.indexOf('<div id="bar-more-menu"'), HTML.indexOf('<div id="bar-more-menu"') + 3000);
  assert.match(menu, /data-press="btn-similar"[^>]*>.*More like this<\/button>/);
  assert.match(CSS, /@media \(min-width: 601px\) and \(max-width: 1279px\) \{\s*:root\[data-ui-style="retro"\] #player-bar #btn-similar \{ display: none; \}/);
});
