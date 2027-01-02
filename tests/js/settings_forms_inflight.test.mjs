// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// UX6 defect 4 — Settings' grouped forms (settings_forms.js FormGuard, admin.js):
//   (a) a Discard while a save is still under way no longer leaves a stale
//       baseline: the Discard is done when the save answers (saved: the
//       fields as the save left them — the values sent for a field typed in
//       meanwhile; refused: the values from before);
//   (b) an FTP pool card with unsaved changes whose server is listed under
//       another label (a share's host or port changed) hands its edit to the
//       card of the server its shares use now.
// Run: node --test tests/js/settings_forms_inflight.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const FE = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend');
const mod = await import(resolve(FE, 'js/settings_forms.js'));
const { FormGuard } = mod;
const AD = readFileSync(resolve(FE, 'js/admin.js'), 'utf8');

const text = (value = '') => ({ type: 'text', value });
// A save the test answers: ``answer(true|false)``.
function heldSave() {
  let answer;
  const p = new Promise((r) => { answer = r; });
  return { fn: () => p, answer };
}
const settle = () => new Promise((r) => setImmediate(r));

test('(a) Discard during a save that succeeds: the form shows the saved values, clean', async () => {
  const a = text('5');
  const g = new FormGuard();
  assert.equal(typeof g.save, 'function', 'FormGuard has no save()');
  g.register('cache', { fields: () => [a] });             // baseline '5' (the server's)
  a.value = '9';                                          // typed
  assert.equal(g.isDirty('cache'), true);
  const s = heldSave();
  const saving = g.save('cache', s.fn);                   // sends '9'
  g.restore('cache');                                     // Discard while it is under way
  assert.equal(a.value, '9', 'nothing changes before the server answers');
  s.answer(true);                                         // the server took '9'
  assert.equal(await saving, true);
  assert.deepEqual(g.baseline('cache'), ['9'], 'the baseline is what the server holds');
  assert.equal(a.value, '9');
  assert.equal(g.isDirty('cache'), false);
});

test('(a) Discard during a save that fails: back to the values from before', async () => {
  const a = text('5');
  const g = new FormGuard();
  g.register('cache', { fields: () => [a] });
  a.value = '9';
  const s = heldSave();
  const saving = g.save('cache', s.fn);
  g.restore('cache');
  s.answer(false);
  assert.equal(await saving, false);
  assert.equal(a.value, '5');
  assert.deepEqual(g.baseline('cache'), ['5']);
  assert.equal(g.isDirty('cache'), false);
});

test('(a) typed while the save is under way: still unsaved after it (the baseline is what was sent)', async () => {
  const a = text('5');
  const g = new FormGuard();
  g.register('cache', { fields: () => [a] });
  a.value = '9';
  const s = heldSave();
  const saving = g.save('cache', s.fn);
  a.value = '12';                                         // typed on…
  g.noteEdit('cache', a);                                 // (…admin.js _onFormEdit: the 'input' event)
  s.answer(true);
  await saving;
  assert.deepEqual(g.baseline('cache'), ['9']);
  assert.equal(g.isDirty('cache'), true, '12 was never sent');
});

test('(a) a save whose own code marks the form clean (and refills it) still ends on what was sent', async () => {
  const a = text('5');
  const g = new FormGuard();
  g.register('pool', { fields: () => [a] });
  a.value = '9';
  const s = heldSave();
  const saving = g.save('pool', async () => {
    const ok = await s.fn();
    g.markClean('pool');                                  // (as the FTP pool's save does)
    return ok;
  });
  g.restore('pool');                                      // Discard: fields still '9'
  s.answer(true);
  await saving;
  assert.deepEqual(g.baseline('pool'), ['9']);
  assert.equal(g.isDirty('pool'), false);
});

test('(a) a save that empties its secret field ends clean, and Discard never puts the secret back', async () => {
  const tok = text(''), url = text('http://a');
  const g = new FormGuard();
  g.register('tokens', { fields: () => [tok, url] });
  tok.value = 'my-secret-token';
  url.value = 'http://b/';
  const saving = g.save('tokens', async () => {
    tok.value = '';                                       // (as _saveTokens / _saveDiscogs / _saveIgdb do)
    url.value = 'http://b';                               // (the server's answer, normalised: saveWatchtower)
    return true;
  });
  assert.equal(await saving, true);
  assert.equal(g.isDirty('tokens'), false, 'no "Unsaved changes" after a save');
  assert.deepEqual(g.baseline('tokens'), ['', 'http://b']);
  g.restore('tokens');
  assert.equal(tok.value, '', 'Discard: the secret is not written back');
});

test('(a) typed in, then rewritten by the save itself: the save\'s value is the baseline', async () => {
  const tok = text('');
  const g = new FormGuard();
  g.register('igdb', { fields: () => [tok] });
  tok.value = 'secret-1';
  const s = heldSave();
  const saving = g.save('igdb', async () => { const ok = await s.fn(); tok.value = ''; return ok; });
  tok.value = 'secret-12';                                // typed on…
  g.noteEdit('igdb', tok);
  s.answer(true);                                         // …and the save emptied the field after
  await saving;
  assert.deepEqual(g.baseline('igdb'), ['']);
  assert.equal(g.isDirty('igdb'), false);
});

test('(a) a second save while one is under way gets its answer; a Discard meanwhile is kept', async () => {
  const a = text('5');
  const g = new FormGuard();
  g.register('cache', { fields: () => [a] });
  a.value = '9';
  const s = heldSave();
  let calls = 0;
  const first = g.save('cache', () => { calls++; return s.fn(); });
  g.restore('cache');                                     // Discard during the first save
  const second = g.save('cache', () => { calls++; return true; });
  assert.equal(g.isSaving('cache'), true);
  s.answer(false);                                        // refused
  assert.equal(await first, false);
  assert.equal(await second, false, 'the second save is the first one');
  assert.equal(calls, 1);
  assert.equal(a.value, '5', 'the Discard was done');
  assert.equal(g.isSaving('cache'), false);
});

test('(a) a second save while one is under way sends what was typed meanwhile', async () => {
  const a = text('5');
  const g = new FormGuard();
  g.register('cache', { fields: () => [a] });
  a.value = '9';
  const sent = [];
  const s = heldSave();
  const first = g.save('cache', () => { sent.push(a.value); return s.fn(); });
  a.value = '12';                                         // typed on…
  g.noteEdit('cache', a);
  const second = g.save('cache', () => { sent.push(a.value); return true; });   // (the close question's Save)
  s.answer(true);
  assert.equal(await first, true);
  assert.equal(await second, true);
  assert.deepEqual(sent, ['9', '12'], 'the typed value is sent by a save of its own');
  assert.deepEqual(g.baseline('cache'), ['12']);
  assert.equal(g.isDirty('cache'), false);
});

test('(a) a save that throws: no longer saving, the form as it was, the error passed on', async () => {
  const a = text('5');
  const g = new FormGuard();
  g.register('cache', { fields: () => [a] });
  a.value = '9';
  await assert.rejects(g.save('cache', async () => { throw new Error('network'); }), /network/);
  assert.equal(g.isSaving('cache'), false);
  assert.deepEqual(g.baseline('cache'), ['5']);
  assert.equal(g.isDirty('cache'), true);
});

test('(a) a save of a form that was unregistered meanwhile changes nothing', async () => {
  const a = text('5');
  const g = new FormGuard();
  g.register('ftp:x', { fields: () => [a] });
  a.value = '9';
  const s = heldSave();
  const saving = g.save('ftp:x', s.fn);
  g.unregister('ftp:x');
  s.answer(true);
  assert.equal(await saving, true);
  assert.equal(g.has('ftp:x'), false);
});

test('admin.js saves every grouped form through FormGuard.save', () => {
  const i = AD.indexOf('async function _saveForm(key) {');
  assert.ok(i > 0);
  const body = AD.slice(i, AD.indexOf('\n}\n', i));
  assert.match(body, /_forms\.save\(key, \(\) => spec\.save\(\)\)/);
  assert.doesNotMatch(body, /markClean/);
  // typing and choosing are noted for a save under way
  const j = AD.indexOf('function _onFormEdit(e) {');
  assert.match(AD.slice(j, AD.indexOf('\n}\n', j)), /_forms\.noteEdit\(key, t\)/);
});

// ── (b) FTP pool cards ───────────────────────────────────────────────────────
test('(b) the server a renamed card goes to: the one its shares use now', () => {
  const { movedPoolLabel } = mod;
  assert.equal(typeof movedPoolLabel, 'function', 'settings_forms.js has no movedPoolLabel');
  const servers = [
    { label: '10.0.0.9:21', shares: [{ share_id: 'nas' }, { share_id: 'mods' }] },
    { label: 'ftp.example:2121', shares: [{ share_id: 'other' }] },
  ];
  assert.equal(movedPoolLabel(['nas', 'mods'], servers), '10.0.0.9:21');
  assert.equal(movedPoolLabel(['mods'], servers), '10.0.0.9:21', 'one of its shares is enough');
  assert.equal(movedPoolLabel(['gone'], servers), null, 'its shares were removed');
  assert.equal(movedPoolLabel([], servers), null);
  assert.equal(movedPoolLabel(['nas', 'other'], servers), null, 'its shares went to two servers');
  assert.equal(movedPoolLabel(['nas'], servers, new Set(['10.0.0.9:21'])), null,
               'that card has unsaved changes of its own');
});

test('(b) values / setValues: the edit lands on the new card as unsaved changes over its baseline', () => {
  const g = new FormGuard();
  const oldScan = text('4'), oldStream = text('2');
  g.register('ftp:a:21', { fields: () => [oldScan, oldStream] });
  oldScan.value = '8';
  const vals = g.values('ftp:a:21');
  assert.deepEqual(vals, ['8', '2']);
  const newScan = text('4'), newStream = text('3');       // the server's numbers for the new label
  g.register('ftp:b:21', { fields: () => [newScan, newStream] });
  g.unregister('ftp:a:21');
  g.setValues('ftp:b:21', vals);
  assert.equal(newScan.value, '8');
  assert.equal(newStream.value, '2');
  assert.equal(g.isDirty('ftp:b:21'), true);
  g.restore('ftp:b:21');                                  // Discard: the new server's numbers
  assert.deepEqual([newScan.value, newStream.value], ['4', '3']);
  g.setValues('ftp:b:21', ['1']);                         // (another shape: ignored)
  assert.equal(newScan.value, '4');
});

test('(b) admin.js moves a renamed card\'s edit (loadFtpPools)', () => {
  const i = AD.indexOf('async function loadFtpPools() {');
  const body = AD.slice(i, AD.indexOf('\n}\n', i));
  assert.match(body, /movedPoolLabel\(ids, servers, dirtyLabels\)/);
  assert.match(body, /_forms\.values\(key\)/);
  assert.match(body, /_forms\.setValues\(key, vals\)/);
  // the values are read before the old card's form is unregistered
  assert.ok(body.indexOf('_forms.values(key)') < body.lastIndexOf('_forms.unregister(key)'));
  assert.match(AD, /card\.dataset\.shareIds = JSON\.stringify/);
});
