// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Unsaved changes in Settings' grouped forms (soniqboom/frontend/js/
// settings_forms.js, used by admin.js): a form with unsaved changes is never
// refilled, Discard puts its baseline back, typing a value back clears it,
// and admin.js routes every refill and save of these forms through it.
// Run: node --test tests/js/settings_forms.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const FE = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend');
const { FormGuard, fieldValue, setFieldValue } = await import(resolve(FE, 'js/settings_forms.js'));
const AD = readFileSync(resolve(FE, 'js/admin.js'), 'utf8');
const SSO = readFileSync(resolve(FE, 'js/sso_settings.js'), 'utf8');

const text = (value = '') => ({ type: 'text', value });
const box = (checked = false) => ({ type: 'checkbox', checked, value: 'on' });
const select = (value) => ({ type: 'select-one', value });

test('field values: text, select, checkbox', () => {
  assert.equal(fieldValue(text('a')), 'a');
  assert.equal(fieldValue(select('6581')), '6581');
  assert.equal(fieldValue(box(true)), '1');
  const b = box(true); setFieldValue(b, '0'); assert.equal(b.checked, false);
  const t = text('x'); setFieldValue(t, 'y'); assert.equal(t.value, 'y');
});

test('a changed form is not refilled; a clean one is, and the fill is its baseline', () => {
  const model = select('auto'), force = box(false);
  const g = new FormGuard();
  g.register('sid', { fields: () => [model, force] });
  assert.equal(g.isDirty('sid'), false);
  // the server's values arrive
  assert.equal(g.fill('sid', () => { model.value = '8580'; }), true);
  assert.equal(g.isDirty('sid'), false, 'a fill is not a change');
  // the user picks 6581; a tab switch reloads the settings
  model.value = '6581';
  assert.equal(g.isDirty('sid'), true);
  assert.equal(g.fill('sid', () => { model.value = '8580'; }), false, 'skipped while changed');
  assert.equal(model.value, '6581', 'what was chosen stays');
  // setting it back by hand clears the state
  model.value = '8580';
  assert.equal(g.isDirty('sid'), false);
});

test('Discard puts the baseline back; Save (markClean) makes the values the baseline', () => {
  const path = text(''), radioA = { type: 'radio', checked: true }, radioB = { type: 'radio', checked: false };
  let redrawn = 0;
  const g = new FormGuard();
  g.register('hvsc', { fields: () => [radioA, radioB, path], afterRestore: () => { redrawn++; } });
  g.fill('hvsc', () => { path.value = '/srv/C64Music/DOCUMENTS'; });
  path.value = '/typed'; radioA.checked = false; radioB.checked = true;
  assert.deepEqual(g.dirtyKeys(), ['hvsc']);
  g.restore('hvsc');
  assert.equal(path.value, '/srv/C64Music/DOCUMENTS');
  assert.equal(radioA.checked, true);
  assert.equal(radioB.checked, false);
  assert.equal(redrawn, 1);
  assert.equal(g.anyDirty(), false);
  path.value = '/saved';
  g.markClean('hvsc');
  assert.equal(g.isDirty('hvsc'), false);
  path.value = '/other';
  g.restore('hvsc');
  assert.equal(path.value, '/saved');
});

test('Discard after a skipped refill shows what the server holds now', () => {
  const lib = text('');
  const g = new FormGuard();
  g.register('paths', { fields: () => [lib] });
  g.fill('paths', () => { lib.value = '/usr/lib/old'; });
  lib.value = '/typed';
  assert.equal(g.fill('paths', () => { lib.value = '/usr/lib/new'; }), false, 'skipped while changed');
  assert.equal(g.firstChanged('paths'), lib);
  g.restore('paths');
  assert.equal(lib.value, '/usr/lib/new', 'the skipped fill runs on Discard');
  assert.equal(g.isDirty('paths'), false);
  assert.equal(g.firstChanged('paths'), null);
  // a save drops a fill skipped before it
  lib.value = '/typed2';
  g.fill('paths', () => { lib.value = '/usr/lib/newer'; });
  g.markClean('paths');
  lib.value = '/x';
  g.restore('paths');
  assert.equal(lib.value, '/typed2');
});

test('state changes are reported once per flip, and a form re-drawn keeps its baseline', () => {
  const seen = [];
  const g = new FormGuard({ onState: (k, d) => seen.push([k, d]) });
  let fields = [text('A'), text('B')];
  g.register('sso', { fields: () => fields }, { baseline: false });
  fields[0].value = 'typed';
  assert.equal(g.isDirty('sso'), false, 'no baseline before the first drawing');
  g.markClean('sso');                                  // the first drawing
  fields[1].value = 'X';
  g.check('sso'); g.check('sso');
  assert.deepEqual(seen, [['sso', true]]);
  fields = [text('typed'), text('X')];                 // drawn again with the same values
  assert.equal(g.isDirty('sso'), true, 'still differs from the baseline');
  fields[1].value = 'B';
  assert.equal(g.isDirty('sso'), false);
  assert.deepEqual(seen, [['sso', true], ['sso', false]]);
  g.unregister('sso');
  assert.equal(g.has('sso'), false);
});

test('two forms: one changed, the other still refilled', () => {
  const a = text('1'), b = text('2');
  const g = new FormGuard();
  g.register('convcache', { fields: () => [a] });
  g.register('paths', { fields: () => [b] });
  a.value = '512';
  assert.equal(g.fill('convcache', () => { a.value = '4096'; }), false);
  assert.equal(g.fill('paths', () => { b.value = '/usr/bin/uade123'; }), true);
  assert.equal(a.value, '512');
  assert.equal(b.value, '/usr/bin/uade123');
  assert.deepEqual(g.dirtyKeys(), ['convcache']);
});

// ── admin.js wiring ──────────────────────────────────────────────────────────

test('loadSettings fills the grouped forms only through the guard', () => {
  const ls = AD.slice(AD.indexOf('async function loadSettings() {'), AD.indexOf('async function loadAbout()'));
  for (const key of ['convcache', 'sid', 'render', 'midi', 'paths']) {
    assert.match(ls, new RegExp(`_forms\\.fill\\('${key}'`), key);
  }
  // no bare refill of a guarded field outside its fill
  const outside = ls.replace(/_forms\.fill\('[a-z]+', \(\) => \{[\s\S]*?\n {4}\}\);/g, '')
    .replace(/_forms\.fill\('render', \(\) => _fillRenderOptions\(r\)\);/, '');
  for (const id of ['setting-sid-model', 'setting-midi-synth', 'setting-mt32-rom-dir', 'setting-conv-cache-mb', 'setting-path-']) {
    assert.ok(!outside.includes(id), `${id} refilled outside the guard`);
  }
  assert.ok(!/_fillRenderOptions\(r\)/.test(outside), 'render options refilled outside the guard');
});

test('every grouped form is registered with a save, a tab and a bar', () => {
  const specs = AD.slice(AD.indexOf('const _FORM_SPECS = {'), AD.indexOf('// Save a form through its own save'));
  for (const key of ['hvsc', 'sid', 'render', 'midi', 'paths', 'convcache', 'tokens', 'sso']) {
    assert.match(specs, new RegExp(`\\n  ${key}: \\{ label: '[^']+', tab: 'tab-[a-z]+'`), key);
  }
  assert.match(AD, /_forms\.register\(formKey, \{\s*label: `FTP pool/, 'FTP pool cards');
  // each form's own Save button saves through the guard (its baseline moves on)
  for (const [btn, key] of [['btn-save-sidfid', 'sid'], ['btn-save-render-options', 'render'],
    ['btn-save-midi-synths', 'midi'], ['btn-save-renderer-paths', 'paths'], ['btn-save-hvsc', 'hvsc'],
    ['btn-conv-cache-apply', 'convcache']]) {
    assert.match(AD, new RegExp(`getElementById\\('${btn}'\\)\\?\\.addEventListener\\('click', \\(\\) => _saveForm\\('${key}'\\)\\)`), btn);
  }
});

test('the HVSC status poll and the Users tab do not redraw a changed form', () => {
  const hv = AD.slice(AD.indexOf('async function loadHvscStatus() {'), AD.indexOf('_hvscShowSource(_hvscRadioDirty'));
  assert.match(hv, /_forms\.fill\('hvsc', \(\) => \{[\s\S]*pathEl\.value =/);
  const lu = AD.slice(AD.indexOf('async function loadUsers() {'), AD.indexOf("const host = document.getElementById('all-shares')"));
  assert.match(lu, /if \(!_forms\.isDirty\('sso'\)\) \{[\s\S]*loadSsoSettings\(/);
  assert.match(lu, /onRender: \(\) => \{[^}]*_forms\.markClean\('sso'\);/);
  assert.match(SSO, /try \{ _onRender\?\.\(\); \}/);
  // (Sign-in sends the public address only while its field is there)
  assert.match(SSO, /if \(_host\.querySelector\('#sso-base'\) && _val\('sso-base'\) !== \(_doc\.public_base_url \|\| ''\)\) \{\s*body\.public_base_url = _val\('sso-base'\);/);
  assert.doesNotMatch(SSO, /public_base_url: _val\('sso-base'\)/);
  // FTP pools keep a changed card
  const fp = AD.slice(AD.indexOf('async function loadFtpPools() {'), AD.indexOf('// ── Remote Freshness section'));
  assert.match(fp, /if \(key && _forms\.isDirty\(key\)\) keep\.set\(key, card\)/);
});

test('closing, restarting, upgrading and signing out ask about unsaved forms; leaving the page too', () => {
  const cl = AD.slice(AD.indexOf('function close() {'), AD.indexOf('function _closeNow() {'));
  assert.match(cl, /if \(_forms\.anyDirty\(\)\) \{\s*_resolveUnsaved\('close'\)/);
  // (Restart SoniqBoom: after its own confirm said yes)
  const rs = AD.slice(AD.indexOf("getElementById('btn-restart-app')?.addEventListener"));
  assert.match(rs.slice(0, 700), /if \(!ok\) return;[\s\S]{0,120}if \(!\(await _resolveUnsaved\('restart'\)\)\) return;/);
  assert.match(AD, /btn\.addEventListener\('click', async \(\) => \{\s*if \(!\(await _resolveUnsaved\('restart'\)\)\) return;/, 'Restart now');
  assert.match(AD, /window\.__sbSettingsLeave = \(action\) => _resolveUnsaved\(action\)/);
  assert.match(AD, /addEventListener\('beforeunload', \(e\) => \{\s*if \(!_forms\.anyDirty\(\)\) return;\s*e\.preventDefault\(\);/);
  const ru = AD.slice(AD.indexOf('function _resolveUnsaved('), AD.indexOf('window.__sbSettingsLeave'));
  assert.match(ru, /okLabel: 'Save', altLabel: 'Discard', cancelLabel: 'Keep editing'/);
  const AU = readFileSync(resolve(FE, 'js/auth.js'), 'utf8');
  assert.match(AU.slice(AU.indexOf('async function logout()')), /^async function logout\(\) \{[\s\S]{0,300}leave\('sign-out'\)/);
  const UN = readFileSync(resolve(FE, 'js/update_notice.js'), 'utf8');
  for (const fn of ['_upgrade', '_watchtower']) {
    const body = UN.slice(UN.indexOf(`async function ${fn}()`), UN.indexOf('\n}\n', UN.indexOf(`async function ${fn}()`)));
    assert.match(body, /if \(!ok\) return;[\s\S]{0,160}__sbSettingsLeave\('restart'\)\)\) return;/, fn);
  }
});
