// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Home QA fixes: the scope switch's save rule (view_scope.js scopeSaver,
// both shells), D9's existing-account signal (open_on.js homeNoticeDue with
// the play count), the boot landing not writing sb_last_view, Hide's failed
// save, Home's own import failure, the logo's focus, the precache list.
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { resolve, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { scopeSaver } from '../../soniqboom/frontend/js/view_scope.js';
import { homeNoticeDue, HOME_VIEW } from '../../soniqboom/frontend/js/open_on.js';

const JS = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend/js');
const read = (f) => readFileSync(resolve(JS, f), 'utf8');
const tick = () => new Promise((r) => setTimeout(r, 0));

function saverWith(result = true) {
  const puts = [];
  const sv = scopeSaver((s) => { puts.push(s); return Promise.resolve(typeof result === 'function' ? result(s) : result); });
  return { sv, puts };
}

test('scopeSaver: the first reply names the saved scope; a switch is saved when a read of it lands', async () => {
  const { sv, puts } = saverWith();
  assert.equal(sv.landed(null, 'mine'), null);            // (the boot read: the server's choice)
  assert.equal(sv.saved, 'mine');
  sv.pick('online', { cached: false, shown: 'mine' });
  assert.equal(sv.want, 'online');
  assert.equal(sv.pending, true);
  assert.equal(sv.landed('online', 'online'), 'online');
  await tick();
  assert.deepEqual(puts, ['online']);
  assert.equal(sv.saved, 'online');
  assert.equal(sv.pending, false);
  // (a later re-read of the same scope saves nothing again)
  assert.equal(sv.landed('online', 'online'), null);
  await tick();
  assert.deepEqual(puts, ['online']);
});

test('S1: a re-read that overtakes the switch (a play, a scan, the warming retry, a show) still saves it', async () => {
  const { sv, puts } = saverWith();
  sv.landed(null, 'mine');
  sv.pick('online', { cached: false, shown: 'mine' });
  // (the switch's own read is dropped by the caller: a newer request; the
  // newer read asks for the wanted scope — sv.want — and lands)
  assert.equal(sv.want, 'online');
  sv.landed(sv.want, 'online');
  await tick();
  assert.deepEqual(puts, ['online']);
});

test('S2: back to the saved scope while another loads: nothing pending, nothing saved, the slow reply ignored', async () => {
  const { sv, puts } = saverWith();
  sv.landed(null, 'mine');
  sv.pick('online', { cached: false, shown: 'mine' });
  sv.pick('mine', { cached: true, shown: 'online' });     // (the key pressed again: compared with the wanted scope)
  assert.equal(sv.want, 'mine');
  assert.equal(sv.pending, false);
  // a reply for "online" that the caller failed to drop is not the scope asked for
  assert.equal(sv.landed('online', 'online'), null);
  sv.landed('mine', 'mine');
  await tick();
  assert.deepEqual(puts, []);
  assert.equal(sv.saved, 'mine');
});

test('scopeSaver: a failed read goes back to the scope the switch left (once); none pending → null', () => {
  const { sv } = saverWith();
  sv.landed(null, 'mine');
  assert.equal(sv.failed(), null);                         // (a re-read failed: nothing to undo)
  sv.pick('online', { shown: 'mine' });
  sv.pick('all', { shown: 'online' });                     // (two keys, one unsaved switch)
  assert.equal(sv.failed(), 'mine');
  assert.equal(sv.want, 'mine');
  assert.equal(sv.failed(), null);
});

test('scopeSaver: a failed save is tried again by the next read of that scope; the server overriding the scope', async () => {
  let ok = false;
  const { sv, puts } = saverWith(() => ok);
  sv.landed(null, 'mine');
  sv.pick('all', { shown: 'mine' });
  sv.landed('all', 'all');
  await tick(); await tick();
  assert.equal(sv.saved, 'mine');                          // (refused: not saved)
  ok = true;
  sv.landed('all', 'all');
  await tick(); await tick();
  assert.deepEqual(puts, ['all', 'all']);
  assert.equal(sv.saved, 'all');
  // the server answers another scope (e.g. one kind of source left): no save
  sv.pick('online', { shown: 'all' });
  assert.equal(sv.landed('online', 'all'), null);
  assert.equal(sv.want, 'all');
  assert.equal(sv.pending, false);
  // a put that throws counts as a refusal
  const t = scopeSaver(() => { throw new Error('net'); });
  t.landed(null, 'mine'); t.pick('all', { shown: 'mine' }); t.landed('all', 'all');
  await tick(); await tick();
  assert.equal(t.saved, 'mine');
});

test('both shells use scopeSaver; the switch paints the wanted scope; no PUT before a read lands', () => {
  const D = read('home.js'), M = read('mobile/views/home.js');
  assert.match(D, /const saver = scopeSaver\(\(s\) => putPrefs\(\{ home_scope: s \}\)\);/);
  assert.match(D, /if \(!s \|\| !payload \|\| s === \(saver\.want \|\| payload\.scope\)\) return;/);
  assert.match(D, /saver\.landed\(asked, data && data\.scope\);\n    paint\(\);/);
  assert.match(D, /const asked = saver\.want \|\| page\.scope;/);
  assert.equal((D.match(/putPrefs\(\{ home_scope/g) || []).length, 1);   // (only the saver's)
  assert.match(M, /const saver = scopeSaver\(\(s\) => fetch\('\/api\/me\/prefs'/);
  assert.match(M, /if \(!scope \|\| !payload \|\| scope === scopeNow\(\)\) return;/);
  // (S4: an unread scope keeps the shelves on screen — no rows: [] page)
  assert.doesNotMatch(M, /rows: \[\], empty: \[\]/);
  assert.match(M, /else rowsEl\.setAttribute\('aria-busy', 'true'\);/);
  assert.equal((M.match(/home_scope/g) || []).length, 2);  // (the doc line + the saver's PUT)
  // re-reads ask for the wanted scope, not the painted one
  assert.doesNotMatch(M, /page\?\.scope \|\| null/);
});

test('S3 / D9: an existing account (plays) is told even without a saved view; a new one is not', () => {
  const mk = (o = {}) => { const m = new Map(Object.entries(o)); return { getItem: (k) => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)) }; };
  const albums = { section: 'library', view: 'albums' };
  // new account: no saved view, no plays (or not known yet) → no notice
  assert.equal(homeNoticeDue(null, mk(), { plays: 0 }), false);
  assert.equal(homeNoticeDue(null, mk()), false);
  assert.equal(homeNoticeDue(null, mk(), { plays: undefined }), false);
  // existing account that always landed on All Tracks (nothing saved) → notice
  assert.equal(homeNoticeDue(null, mk(), { plays: 3 }), true);
  assert.equal(homeNoticeDue(HOME_VIEW, mk(), { plays: 3 }), true);
  // a saved non-Home view → notice with or without plays
  assert.equal(homeNoticeDue(albums, mk(), { plays: 0 }), true);
  assert.equal(homeNoticeDue(albums, mk()), true);
  // a choice made, or shown once: never
  assert.equal(homeNoticeDue(null, mk({ sb_open_on: 'home' }), { plays: 9 }), false);
  assert.equal(homeNoticeDue(null, mk({ sb_home_notice: '1' }), { plays: 9 }), false);
  assert.equal(homeNoticeDue(null, mk(), { plays: 'x' }), false);
});

test('S3: the boot landing click writes no sb_last_view; Home asks the notice with the reply\'s plays', () => {
  const A = read('app.js'), D = read('home.js');
  assert.match(A, /if \(!_restoringBootView\) try \{\n\s+localStorage\.setItem\('sb_last_view'/);
  assert.match(D, /try \{ return !!h\(withReply \? payload\.plays : undefined\); \} catch/);
  assert.match(D, /\} else if \(withReply\) noticeAsked = true;/);
});

test('N1: a failed Hide save brings Start here back at once, with a toast', () => {
  const D = read('home.js');
  const at = D.indexOf('function hideStart()');
  const body = D.slice(at, D.indexOf('\n  }\n', at));
  assert.match(body, /putPrefs\(\{ home_start_hidden: true \}\)\.then\(\(ok\) => \{\n\s+if \(ok \|\| !startHidden\) return;/);
  assert.match(body, /startHidden = false;\n\s+hideSeq = -1;\n\s+paint\(\);\n\s+Toast\.error\(/);
});

test('N2: Home\'s import failure has a Try again key; a later load clears the broken state', () => {
  const L = read('library.js');
  assert.match(L, /again\.textContent = 'Try again';/);
  assert.match(L, /again\.addEventListener\('click', \(\) => \{ if \(isInHomeView\(\)\) showHome\(\); \}\);/);
  assert.match(L, /if \(_homeBroken\) \{\n[^\n]*\n\s+_homeBroken = false;/);
});

test('N8: the logo moves the focus to the pane only when used from the keyboard', () => {
  const A = read('app.js');
  assert.match(A, /if \(byKey\) document\.getElementById\('content'\)\?\.focus/);
  assert.match(A, /logo\.addEventListener\('click', \(e\) => goHome\(e\.detail === 0\)\);/);
  assert.match(A, /if \(!e\.repeat\) goHome\(true\);/);
});

test('N6: the precache holds home.js\'s static imports (ti_tabs → sid-wasm-player → vu/vumr)', () => {
  const SW = readFileSync(resolve(JS, '../sw.js'), 'utf8');
  const list = /const SHELL_PRECACHE = (\[[\s\S]*?\]);/.exec(SW)[1];
  // the static import closure of home.js, walked from the files
  const seen = new Set();
  const walk = (f) => {
    if (seen.has(f)) return;
    seen.add(f);
    const src = read(f);
    for (const m of src.matchAll(/^\s*(?:import|export)\s[^;]*?from\s+'(\.[^']+)'/gm)) {
      walk(resolve(dirname(resolve(JS, f)), m[1]).slice(JS.length + 1));
    }
  };
  walk('home.js');
  for (const f of seen) assert.ok(list.includes(`'/assets/js/${f}'`), `${f} not precached`);
  assert.ok(seen.has('vu/vumr.js') && seen.has('sid-wasm-player.js') && seen.has('ti_tabs.js'));
});

test('N12: Modern puts the Start tag on its own line under the subline, off the drawing (Retro restyles the same line)', () => {
  const CSS = readFileSync(resolve(JS, '../css/home-styles.css'), 'utf8');
  const R = readFileSync(resolve(JS, '../css/home-retro.css'), 'utf8');
  assert.match(CSS, /#home-view \.sb-card\[data-k="start"\] \.home-tag:not\(\.is-live\) \{\n\s+left: 12px; right: auto; top: calc\(100% \+ 17px \+ 6\.65em\); bottom: auto;/);
  assert.match(CSS, /#home-view \.sb-card\[data-k="start"\] \.home-vis \{ overflow: visible; \}/);
  assert.match(CSS, /#home-view \.sb-card\[data-k="start"\] \.home-start-text \{ padding-bottom: calc\(12px \+ 1\.3em\) !important; \}/);
  // Retro's own (more specific) rules still set every side and its padding
  assert.match(R, /:root\[data-ui-style="retro"\] #home-view \.sb-card\[data-k="start"\] \.home-tag:not\(\.is-live\) \{\n\s+left: 12px; right: auto; top: calc\(100% \+ 17px \+ 7em\); bottom: auto;/);
  assert.match(R, /\.home-start-text \{ padding-bottom: calc\(12px \+ 1\.16em\) !important; \}/);
});

test('S1 (review): a reply overtaken by a newer read still saves the switch in both shells; phone busy mark cleared', () => {
  const D = read('home.js'), M = read('mobile/views/home.js');
  assert.match(D, /if \(mine !== seq \|\| !isCurrent\(\)\) \{\n[\s\S]{0,200}?byScope\.set\(data\.scope, data\);\n\s+saver\.landed\(asked, data\.scope\);/);
  assert.match(M, /if \(gen !== reqGen\) \{\n[\s\S]{0,200}?saver\.landed\(scope, p\.scope\);/);
  assert.match(M, /const back = saver\.failed\(\);\n\s+rowsEl\.removeAttribute\('aria-busy'\);/);
  assert.match(M, /if \(kept\) \{ payload = \{ \.\.\.kept \}; rowsEl\.removeAttribute\('aria-busy'\); \}/);
});

test('S1 (review): the overtaken read lands first, then the newer one fails — the switch is saved, not undone', async () => {
  const { sv, puts } = saverWith();
  sv.landed(null, 'mine');
  sv.pick('online', { shown: 'mine' });
  sv.landed('online', 'online');           // (read #1: overtaken, not drawn, still told)
  assert.equal(sv.failed(), null);         // (read #2 failed: nothing pending to undo)
  assert.equal(sv.want, 'online');
  await tick();
  assert.deepEqual(puts, ['online']);
});

test('scopeSaver: a server-choice read started before a pick and landing after it neither saves nor clears the pick', () => {
  const { sv } = saverWith();
  sv.landed(null, 'all');
  sv.pick('online', { shown: 'all' });
  sv.landed(null, 'all');                  // (an older re-read without a scope, overtaken)
  assert.equal(sv.pending, true);
  assert.equal(sv.failed(), 'all');        // (the switch's read then fails: back)
});
