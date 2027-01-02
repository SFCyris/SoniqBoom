// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Keyboard focus is never dropped to <body>, and the search preview's buttons
// are reachable with Tab:
//  - Settings › Scan Progress: Stop / Pause are busy through aria-disabled (and
//    an early return), not ``disabled`` — disabling the focused button drops
//    focus; when the section hides at scan end with focus inside it, focus goes
//    to the selected Settings tab first (soniqboom/frontend/js/admin.js).
//  - The search preview: Tab from the box goes into the open dropdown ("Only
//    exact matches", the chips) before the ×; Tab from its last button goes on
//    to the ×, Shift+Tab from its first back to the box (js/search.js).
// The browser checks (focus measured in Chromium and WebKit) are in the
// r1-fix-fe handover; these pin the source so the fix cannot quietly regress.
// Run: node --test tests/js/settings_search_focus.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const FE = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend/js');
const src = (f) => readFileSync(resolve(FE, f), 'utf8');
const between = (s, a, b) => { const i = s.indexOf(a); assert.ok(i >= 0, `missing: ${a}`);
  const j = s.indexOf(b, i + a.length); assert.ok(j > i, `missing after ${a}: ${b}`); return s.slice(i, j); };

test('Stop and Pause never set disabled on themselves (focus would drop to <body>)', () => {
  const A = src('admin.js');
  const stop = between(A, "getElementById('btn-scan-stop')?.addEventListener('click'", '\n});');
  const pause = between(A, "getElementById('btn-scan-pause')?.addEventListener('click'", '\n});');
  for (const [name, fn] of [['Stop', stop], ['Pause', pause]]) {
    assert.doesNotMatch(fn, /btn\.disabled\s*=/, `${name} handler sets disabled`);
    assert.match(fn, /if \(_isSoftDisabled\(btn\)\) return;/, `${name}: no busy guard`);
    assert.match(fn, /_softDisable\(btn, true\)/, `${name}: not marked busy`);
  }
  const poll = between(A, 'async function pollScanStatus()', '\n}\n');
  assert.doesNotMatch(poll, /stopBtn\.disabled\s*=/);
  assert.match(poll, /_softDisable\(stopBtn, !!s\.stopping\)/);
  assert.match(A, /function _softDisable\(btn, on\) \{\n\s+if \(on\) btn\.setAttribute\('aria-disabled', 'true'\); else btn\.removeAttribute\('aria-disabled'\);/);
});

test('the scan section hands focus to the selected Settings page in the rail before it hides', () => {
  const poll = between(src('admin.js'), 'async function pollScanStatus()', '\n}\n');
  const done = poll.slice(poll.indexOf('// Scan finished'));
  const give = done.indexOf(`querySelector('#settings-rail .admin-tab[aria-current="page"]')?.focus(`);
  const guard = done.indexOf('section.contains(document.activeElement)');
  const hide = done.indexOf("section.style.display = 'none'");
  assert.ok(guard >= 0 && give > guard, 'no focus hand-off');
  assert.ok(hide > give, 'the section hides before focus moves');
  // Pause alone hides (files still being listed, or Stopping): same hand-off
  const pz = between(poll, "getElementById('btn-scan-pause');", "pauseBtn.textContent");
  assert.ok(pz.indexOf('document.activeElement === pauseBtn') >= 0
            && pz.indexOf('.focus(') < pz.indexOf("pauseBtn.style.display = s.running ? '' : 'none'"));
});

test('Tab from the search box enters the open preview before the ×; out again to the ×', () => {
  const S = src('search.js');
  const key = between(S, "input.addEventListener('keydown', (e) => {", "if (e.key === 'ArrowDown')");
  assert.match(key, /e\.key === 'Tab' && !e\.shiftKey/);
  assert.match(key, /const first = _ddStops\(\)\[0\];\s*if \(first\) \{ e\.preventDefault\(\); first\.focus\(\); \}/);
  const stops = between(S, 'function _ddStops() {', '\n}');
  assert.match(stops, /if \(!_previewVisible \|\| !_previewDropdown\) return \[\];/);
  assert.match(stops, /querySelectorAll\('button:not\(\[disabled\]\)'\)/);
  const dd = between(S, "dd.addEventListener('keydown', (e) => {", 'input.parentElement.appendChild(dd);');
  assert.match(dd, /const to = e\.shiftKey \? input : \(!clear\.hidden \? clear : null\);/);
  // "Only exact matches" re-renders the dropdown: focus goes to the box first
  const exact = between(S, 'dd.insertBefore(buildCorrectedNote(document, fixed, () => {', "'sp-fix'");
  assert.match(exact, /^[^]*?\{\s*input\.focus\(\);/);
  // the dropdown's focusout hides it only if focus did not come back meanwhile
  const fo = between(S, "dd.addEventListener('focusout', (e) => {", '\n  });');
  assert.match(fo, /if \(a === input \|\| dd\.contains\(a\)\) return;/);
  // the ↑/↓ row navigation is still the box's
  assert.match(S, /if \(e\.key === 'ArrowDown'\) \{\s*e\.preventDefault\(\);\s*_navigatePreview\(1\);/);
});
