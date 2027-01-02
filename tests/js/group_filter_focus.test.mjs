// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The group list's filter box and the keyboard (library.js region
// ``[group-filter-keys:begin]``, run as is): the box a list opens with focused
// lets Space (play / pause), / (the search box) and the 1–6 view keys through
// while it is empty (the digits stay text on Years), and Esc leaves it for the list with its text
// kept.  A list opened while the listener types elsewhere (the search box
// emptied goes back to the list) does not take the keyboard
// (``_typingElsewhere``, run as is).  Source checks: the keydown wiring.
// Run: node --test tests/js/group_filter_focus.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const SRC = readFileSync(resolve(HERE, '../../soniqboom/frontend/js/library.js'), 'utf8');
const region = (name) => {
  const m = SRC.match(new RegExp(`// \\[${name}:begin\\][^\\n]*\\n([\\s\\S]*?)// \\[${name}:end\\]`));
  if (!m) throw new Error(`${name} region not found`);
  return m[1];
};
const { groupFilterKeyAction } = new Function(`${region('group-filter-keys')}\nreturn { groupFilterKeyAction };`)();
const key = (k, code, o = {}) => ({ key: k, code, metaKey: false, ctrlKey: false, altKey: false, isComposing: false, ...o });

test('an empty box lets Space and / through', () => {
  assert.equal(groupFilterKeyAction(key(' ', 'Space'), ''), 'pass');
  assert.equal(groupFilterKeyAction(key('/', 'Slash'), ''), 'pass');
  assert.equal(groupFilterKeyAction(key('/', 'Digit7', { shiftKey: true }), ''), 'pass');   // (a German keyboard's /)
});

test('with text in it, Space and / are text', () => {
  assert.equal(groupFilterKeyAction(key(' ', 'Space'), 'rock'), null);
  assert.equal(groupFilterKeyAction(key('/', 'Slash'), 'ac'), null);
});

test('an empty box lets the 1–6 view keys through, except on a list filtered by digits (Years)', () => {
  for (const k of ['1', '2', '3', '4', '5', '6']) {
    assert.equal(groupFilterKeyAction(key(k, `Digit${k}`), ''), 'pass', `${k} on Artists`);
    assert.equal(groupFilterKeyAction(key(k, `Digit${k}`), '', false), 'pass', `${k} on Albums`);
    assert.equal(groupFilterKeyAction(key(k, `Digit${k}`), '', true), null, `${k} on Years`);
  }
});

test('with text in the box digits are text; 7–9, 0, Shift+digit and letters are always text', () => {
  for (const k of ['1', '4', '6']) {
    assert.equal(groupFilterKeyAction(key(k, `Digit${k}`), '19'), null, `${k} after "19"`);
    assert.equal(groupFilterKeyAction(key(k, `Digit${k}`), 'ab'), null, `${k} after "ab"`);
  }
  for (const k of ['7', '8', '9', '0']) assert.equal(groupFilterKeyAction(key(k, `Digit${k}`), ''), null, k);
  assert.equal(groupFilterKeyAction(key('!', 'Digit1', { shiftKey: true }), ''), null, 'Shift+1');
  assert.equal(groupFilterKeyAction(key('1', 'Numpad1'), ''), null, 'numpad 1 (not a view key)');
  for (const k of ['a', 'S', 'p']) {
    for (const v of ['', 'x']) assert.equal(groupFilterKeyAction(key(k, `Key${k.toUpperCase()}`), v), null, `${k} in "${v}"`);
  }
});

test('the box is told which lists are filtered by digits: Years only', () => {
  assert.match(SRC, /_groupFilterDigitsAreText = nameKey === 'year';/);
  // (the empty Genres list shows the bar without renderGroupList: not Years)
  assert.match(SRC, /groupFilterBar\.hidden = false;\n    _groupFilterDigitsAreText = false;\n    if \(groupFilterLabel\) groupFilterLabel\.textContent = '0 Genres';/);
  assert.match(SRC, /const act = groupFilterKeyAction\(e, groupFilterInput\.value, _groupFilterDigitsAreText\);/);
});

test('Esc leaves the box (its text kept), modifiers and an IME composition are left alone', () => {
  assert.equal(groupFilterKeyAction(key('Escape', 'Escape'), 'beat'), 'leave');
  assert.equal(groupFilterKeyAction(key('Escape', 'Escape'), ''), 'leave');
  assert.equal(groupFilterKeyAction(key(' ', 'Space', { metaKey: true }), ''), null);
  assert.equal(groupFilterKeyAction(key(' ', 'Space', { ctrlKey: true }), ''), null);
  assert.equal(groupFilterKeyAction(key('/', 'Slash', { altKey: true }), ''), null);
  assert.equal(groupFilterKeyAction(key(' ', 'Space', { isComposing: true }), ''), null);
});

test('a list opening does not take the keyboard from another text field', () => {
  const src = SRC.match(/function _typingElsewhere\(mine\) \{[\s\S]*?\n\}/)[0];
  const mk = (active) => new Function('document', `${src}\nreturn _typingElsewhere;`)({ activeElement: active, body: BODY });
  const BODY = { tagName: 'BODY' };
  const filter = { tagName: 'INPUT' };
  assert.equal(mk({ tagName: 'INPUT', id: 'search-input' })(filter), true);
  assert.equal(mk({ tagName: 'TEXTAREA' })(filter), true);
  assert.equal(mk({ tagName: 'DIV', isContentEditable: true })(filter), true);
  assert.equal(mk(filter)(filter), false);
  assert.equal(mk(BODY)(filter), false);
  assert.equal(mk({ tagName: 'BUTTON' })(filter), false);    // (a nav key clicked: the list takes it)
  assert.equal(mk(null)(filter), false);
});

test('the box hands the key on: Esc to the list, Space and / to the page\'s shortcuts', () => {
  const i = SRC.indexOf("groupFilterInput.addEventListener('keydown'");
  assert.ok(i > 0);
  const w = SRC.slice(i, i + 900);
  // Esc: the list takes the focus (an open panel closes on the next Esc, from the list)
  assert.match(w, /e\.preventDefault\(\);[^\n]*\n(?:\s*\/\/[^\n]*\n)*\s*if \(act === 'leave'\) \{ _listWrap\.focus\(\{ preventScroll: true \}\); return; \}/);
  assert.match(w, /e\.stopPropagation\(\);\s*groupFilterInput\.blur\(\);\s*document\.dispatchEvent\(new KeyboardEvent\('keydown', \{ key: e\.key, code: e\.code, bubbles: true, cancelable: true \}\)\);/);
});

// ── Keyboard browsing of a group list (UX6 R5) ──────────────────────────────
test('↓ goes down into the list; Enter with text in the box opens the keyboard row / first match', () => {
  assert.equal(groupFilterKeyAction(key('ArrowDown', 'ArrowDown'), 'ko'), 'down');
  assert.equal(groupFilterKeyAction(key('ArrowDown', 'ArrowDown'), ''), 'down');
  assert.equal(groupFilterKeyAction(key('Enter', 'Enter'), 'ko'), 'open');
  assert.equal(groupFilterKeyAction(key('Enter', 'Enter'), '  '), null, 'blank box: Enter is not an open');
  assert.equal(groupFilterKeyAction(key('Enter', 'Enter'), ''), null);
  assert.equal(groupFilterKeyAction(key('ArrowDown', 'ArrowDown', { shiftKey: true }), 'ko'), null, 'Shift+↓ selects text');
  assert.equal(groupFilterKeyAction(key('ArrowUp', 'ArrowUp'), 'ko'), null, '↑ stays the box\'s');
  assert.equal(groupFilterKeyAction(key('ArrowDown', 'ArrowDown', { metaKey: true }), 'ko'), null);
  assert.equal(groupFilterKeyAction(key('Enter', 'Enter', { isComposing: true }), 'ko'), null, 'IME commit');
});

const { groupCursorStep } = new Function(`${region('group-cursor')}\nreturn { groupCursorStep };`)();

test('J / K step the group cursor one row, clamped to the list; from no row either lands on the first', () => {
  assert.equal(groupCursorStep(-1, 1, 10), 0);
  assert.equal(groupCursorStep(-1, -1, 10), 0);
  assert.equal(groupCursorStep(0, 1, 10), 1);
  assert.equal(groupCursorStep(4, -1, 10), 3);
  assert.equal(groupCursorStep(9, 1, 10), 9);
  assert.equal(groupCursorStep(0, -1, 10), 0);
  assert.equal(groupCursorStep(12, 1, 10), 0, 'a cursor past a list that shrank starts afresh');
  assert.equal(groupCursorStep(3, 1, 0), -1, 'an empty list has no row');
});

test('J / K / Enter reach a group list: navigateTrack / playFocused branch to the cursor; rows paint it', () => {
  const nav = SRC.slice(SRC.indexOf('function navigateTrack('), SRC.indexOf('function navigateTrack(') + 300);
  assert.match(nav, /if \(_groupListKeys\(\)\) \{ _moveGroupCursor\(groupCursorStep\(_groupCursor, delta, _groupRows\.items\.length\)\); return; \}/);
  const play = SRC.slice(SRC.indexOf('function playFocused('), SRC.indexOf('function playFocused(') + 200);
  assert.match(play, /if \(_groupListKeys\(\)\) \{ _openGroupCursor\(\); return; \}/);
  assert.match(SRC, /tr\.classList\.toggle\('kb-focused', i === _groupCursor\);/);
  // (a fresh list starts without a row; one read again in place keeps it on the same item)
  assert.match(SRC, /const keepItem = keepScroll && _groupRows && _groupCursor >= 0 \? _groupRows\.items\[_groupCursor\] : null;/);
  assert.match(SRC, /_groupCursor = keepItem \? items\.indexOf\(keepItem\) : -1;/);
  // (not on a list Galaxy hides)
  assert.match(SRC, /_listWrap\.style\.display !== 'none'/);
  assert.match(SRC, /if \(act === 'down' \|\| act === 'open'\) \{ _groupFilterNav\(act, e\); return; \}/);
});
