// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// UX6 wave-1 seam fixes around the restart (soniqboom/frontend/js/):
//   * admin.js _resolveUnsaved: before a restart (or a sign-out) a Settings
//     save already under way is waited for — the restart request never goes
//     out before it answered — so a Discard really discards: the fields and
//     the server end on the same values (saved: the saved ones, nothing to
//     ask; refused: the dialog, Discard puts back the values from before);
//   * restart.js: the overlay owns the keyboard while it is up (no key reaches
//     the page behind it; Escape presses Close once the restart failed), and
//     a faded-out track is opened again only when it is still the one parked;
//   * admin.js Escape leaves Settings open behind the restart overlay.
// Run: node --test tests/js/restart_seam.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const FE = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend');
const { FormGuard } = await import(resolve(FE, 'js/settings_forms.js'));
const AD = readFileSync(resolve(FE, 'js/admin.js'), 'utf8');
const RS = readFileSync(resolve(FE, 'js/restart.js'), 'utf8');

const settle = (n = 5) => new Promise((r) => {
  let i = 0;
  const step = () => (++i >= n ? r() : setImmediate(step));
  setImmediate(step);
});

// ── _resolveUnsaved, the real code from admin.js against a real FormGuard ────

function unsavedHarness({ answer = 'alt', waitMs = null } = {}) {
  let src = AD.slice(AD.indexOf('// Before Settings closes, the server restarts'),
    AD.indexOf("// (auth.js's sign-out"));
  assert.ok(src.includes('function _resolveUnsaved('), '_resolveUnsaved not found');
  if (waitMs != null) src = src.replace(/const _LEAVE_SAVE_WAIT_MS = \d+;/, `const _LEAVE_SAVE_WAIT_MS = ${waitMs};`);
  const asked = [];
  const toasts = [];
  const _forms = new FormGuard();
  const stubs = {
    _forms,
    Toast: { info: (m) => toasts.push(['info', m]), error: (m) => toasts.push(['error', m]) },
    _isOpen: true,
    _showForm: () => {},
    styledChoice: async (msg) => { asked.push(msg); return answer; },
    _saveForm: (k) => _forms.save(k, () => _forms.spec(k).save()),
  };
  const names = Object.keys(stubs);
  const fn = new Function(...names, `${src}\nreturn _resolveUnsaved;`)(...names.map((k) => stubs[k]));
  return { resolveUnsaved: fn, forms: _forms, asked, toasts };
}

const text = (value = '') => ({ type: 'text', value });
function heldSave() {
  let answer;
  const p = new Promise((r) => { answer = r; });
  return { fn: () => p, answer };
}

test('restart with a save under way: no restart before it answers; saved → nothing to ask', async () => {
  const h = unsavedHarness();
  const a = text('3000');
  h.forms.register('cache', { label: 'Remote cache size', fields: () => [a] });
  a.value = '3600';                                       // typed, then Save pressed
  const s = heldSave();
  const saving = h.forms.save('cache', s.fn);
  let go = null;
  h.resolveUnsaved('restart').then((v) => { go = v; });
  await settle(10);
  assert.equal(go, null, 'the restart went out while the save was still under way');
  s.answer(true);                                         // the server took 3600
  await saving;
  await settle(10);
  assert.equal(go, true);
  assert.deepEqual(h.asked, [], 'nothing was unsaved any more');
  assert.equal(a.value, '3600');
  assert.equal(h.forms.isDirty('cache'), false);
});

test('restart with a save under way that is refused: the dialog, then Discard puts back the server value', async () => {
  const h = unsavedHarness({ answer: 'alt' });
  const a = text('3000');
  h.forms.register('cache', { label: 'Remote cache size', fields: () => [a] });
  a.value = '3600';
  const s = heldSave();
  h.forms.save('cache', s.fn);
  let go = null;
  h.resolveUnsaved('restart').then((v) => { go = v; });
  await settle(10);
  assert.equal(go, null);
  assert.deepEqual(h.asked, [], 'asked before the save answered');
  s.answer(false);                                        // refused (the server kept 3000)
  await settle(10);
  assert.equal(h.asked.length, 1);
  assert.match(h.asked[0], /Remote cache size[\s\S]*before the restart/);
  assert.equal(go, true);
  assert.equal(a.value, '3000', 'Discard: the value from before, as the server holds');
  assert.equal(h.forms.isDirty('cache'), false);
});

test('typed again during the save: after it lands, Discard goes back to the value saved', async () => {
  const h = unsavedHarness({ answer: 'alt' });
  const a = text('3000');
  h.forms.register('cache', { label: 'Remote cache size', fields: () => [a] });
  a.value = '3600';
  const s = heldSave();
  h.forms.save('cache', s.fn);                            // sends 3600
  a.value = '3700';
  h.forms.noteEdit('cache', a);                           // typed while it is under way
  let go = null;
  h.resolveUnsaved('restart').then((v) => { go = v; });
  await settle(10);
  assert.equal(go, null);
  s.answer(true);
  await settle(10);
  assert.equal(h.asked.length, 1, '3700 is still unsaved');
  assert.equal(go, true);
  assert.equal(a.value, '3600', 'Discard: the value the server holds now');
  assert.equal(h.forms.isDirty('cache'), false);
});

test('a save that does not answer in time: no restart (a toast says why), no question', async () => {
  const h = unsavedHarness({ answer: 'alt', waitMs: 150 });
  const a = text('3000');
  h.forms.register('cache', { label: 'Remote cache size', fields: () => [a] });
  a.value = '3600';
  const s = heldSave();
  h.forms.save('cache', s.fn);
  const t0 = Date.now();
  assert.equal(await h.resolveUnsaved('restart'), false);
  assert.ok(Date.now() - t0 >= 140);
  assert.deepEqual(h.asked, []);
  assert.equal(h.toasts.at(-1)[0], 'error');
  assert.match(h.toasts.at(-1)[1], /still under way/);
  s.answer(true);                                         // (it lands later: the form as it left it)
  await settle(10);
  assert.equal(a.value, '3600');
  assert.equal(h.forms.isDirty('cache'), false);
});

test('a save that outlasts the wait, then refused: asked next time, Discard puts both forms back', async () => {
  const h = unsavedHarness({ answer: 'alt', waitMs: 150 });
  const a = text('1');
  const b = text('5');
  h.forms.register('a', { label: 'A', fields: () => [a] });
  h.forms.register('b', { label: 'B', fields: () => [b] });
  b.value = '6';                                          // B: unsaved, no save
  a.value = '2';
  const s = heldSave();
  h.forms.save('a', s.fn);                                // A: a save that hangs
  // (the first wait runs out: no restart, nothing asked)
  assert.equal(await h.resolveUnsaved('restart'), false);
  assert.deepEqual(h.asked, []);
  s.answer(false);
  await settle(10);
  // the save refused: both forms unsaved now — asked, Discard: both back, restart goes
  assert.equal(await h.resolveUnsaved('restart'), true);
  assert.equal(h.asked.length, 1);
  assert.deepEqual([a.value, b.value], ['1', '5']);
});

test('a wait past a moment says so', async () => {
  const h = unsavedHarness();
  const a = text('1');
  h.forms.register('f', { label: 'F', fields: () => [a] });
  a.value = '2';
  const s = heldSave();
  h.forms.save('f', s.fn);
  const p = h.resolveUnsaved('restart');
  await new Promise((r) => setTimeout(r, 500));
  assert.deepEqual(h.toasts.map((t) => t[0]), ['info']);
  s.answer(true);
  assert.equal(await p, true);
});

test('a second restart asked for during the wait is not done twice', async () => {
  const h = unsavedHarness();
  const a = text('1');
  h.forms.register('f', { label: 'F', fields: () => [a] });
  a.value = '2';
  const s = heldSave();
  h.forms.save('f', s.fn);
  const first = h.resolveUnsaved('restart');
  await settle(3);
  assert.equal(await h.resolveUnsaved('restart'), false);
  s.answer(true);
  assert.equal(await first, true);
});

test('closing Settings is unchanged: no wait, the question as before', async () => {
  const h = unsavedHarness({ answer: 'cancel' });
  const a = text('1');
  h.forms.register('f', { label: 'F', fields: () => [a] });
  a.value = '2';
  h.forms.save('f', heldSave().fn);
  assert.equal(await h.resolveUnsaved('close'), false);
  assert.equal(h.asked.length, 1);
});

// ── restart.js: the overlay's keys ──────────────────────────────────────────

const keysSrc = RS.match(/\/\/ \[restart-keys:begin\][^\n]*\n([\s\S]*?)\/\/ \[restart-keys:end\]/);
const guard = keysSrc ? new Function(`${keysSrc[1]}\nreturn _overlayKeyGuard;`)() : null;

function fakeOverlay({ visible = true, failed = false, action = false } = {}) {
  const clicks = [];
  const focused = [];
  const btn = action ? { click: () => clicks.push('close'), focus: () => focused.push('action') } : null;
  const card = { focus: () => focused.push('card') };
  const cls = new Set([...(visible ? ['visible'] : []), ...(failed ? ['is-failed'] : [])]);
  return {
    classList: { contains: (c) => cls.has(c) },
    querySelector: (sel) => (sel.includes('restart-action') ? btn : sel.includes('restart-card') ? card : null),
    clicks, focused, btn,
  };
}
function key(k, extra = {}) {
  const ev = { key: k, target: extra.target ?? null, metaKey: !!extra.metaKey, ctrlKey: false, altKey: false,
               stopped: false, prevented: false };
  ev.stopImmediatePropagation = () => { ev.stopped = true; };
  ev.preventDefault = () => { ev.prevented = true; };
  return ev;
}

test('the overlay up: no key reaches the page behind it (Space, Escape, arrows, letters)', () => {
  assert.ok(guard, 'restart-keys region not found in restart.js');
  const ov = fakeOverlay();
  for (const k of [' ', 'Escape', 'ArrowRight', 'ArrowDown', 'Enter', 'n', 'm', 's', '2']) {
    const e = key(k);
    assert.equal(guard(e, ov), true, k);
    assert.equal(e.stopped, true, `${k} reached the page`);
  }
  for (const k of [' ', 'Escape', 'ArrowDown', 'Enter']) {
    const e = key(k);
    guard(e, ov);
    assert.equal(e.prevented, true, `${k}'s default (scroll / activate) behind the overlay`);
  }
  assert.deepEqual(ov.clicks, [], 'Escape closes nothing while it restarts');
});

test('the overlay hidden: keys pass', () => {
  const e = key(' ');
  assert.equal(guard(e, fakeOverlay({ visible: false })), false);
  assert.equal(e.stopped, false);
  assert.equal(guard(key(' '), null), false);
});

test('Tab stays in the card; Enter / Space on its button press it; Escape presses Close once failed', () => {
  const ov = fakeOverlay({ action: true });
  const t = key('Tab');
  guard(t, ov);
  assert.equal(t.prevented, true);
  assert.deepEqual(ov.focused, ['action']);
  const en = key('Enter', { target: ov.btn });
  guard(en, ov);
  assert.equal(en.stopped, true);
  assert.equal(en.prevented, false, "the button's own Enter");
  const esc = key('Escape');
  guard(esc, ov);
  assert.deepEqual(ov.clicks, [], 'Reload is not pressed by Escape');
  const failed = fakeOverlay({ failed: true, action: true });
  guard(key('Escape'), failed);
  assert.deepEqual(failed.clicks, ['close']);
});

test('a dialog above the overlay (the sign-in card) keeps its keys', () => {
  const ov = fakeOverlay();
  ov.contains = () => false;
  const input = { closest: (sel) => (sel.includes('#auth-overlay') ? {} : null) };
  for (const k of ['Backspace', 'Enter', ' ', 'ArrowLeft', 'Tab', 'a']) {
    const e = key(k, { target: input });
    assert.equal(guard(e, ov), false, k);
    assert.equal(e.stopped || e.prevented, false, k);
  }
  const behind = { closest: () => null };
  const e = key(' ', { target: behind });
  assert.equal(guard(e, ov), true);
  assert.equal(e.stopped, true);
});

test('browser keys (⌘R) keep their default', () => {
  const e = key('r', { metaKey: true });
  guard(e, fakeOverlay());
  assert.equal(e.stopped, true);
  assert.equal(e.prevented, false);
});

test('the guard is installed on the window, capture phase, when the overlay is made', () => {
  const ens = RS.slice(RS.indexOf('function _ensureOverlay()'), RS.indexOf('function _setSubtitle('));
  assert.match(ens, /window\.addEventListener\('keydown', \(e\) => \{ _overlayKeyGuard\(e, el\); \}, true\)/);
});

// ── restart.js: the faded-out track after the restart ───────────────────────

const coreSrc = RS.match(/\/\/ \[restart-core:begin\][^\n]*\n([\s\S]*?)\/\/ \[restart-core:end\]/);
const fadedResume = coreSrc && coreSrc[1].includes('function _fadedResume(')
  ? new Function(`${coreSrc[1]}\nreturn _fadedResume;`)() : null;

test('faded resume: the same track still parked is opened again; anything else keeps its state', () => {
  assert.ok(fadedResume, '_fadedResume not found in restart-core');
  const before = { trackId: 't1', src: 'http://x/api/stream/t1?q=1' };
  assert.equal(fadedResume(before, { trackId: 't1', src: before.src, paused: true }), 'reopen');
  // Next / a media key during the outage: another track is current
  assert.equal(fadedResume(before, { trackId: 't2', src: 'http://x/api/stream/t2', paused: true }), 'volume');
  // the queue cleared (the start abandoned, its src removed)
  assert.equal(fadedResume(before, { trackId: null, src: '', paused: true }), 'volume');
  assert.equal(fadedResume(before, { trackId: 't1', src: '', paused: true }), 'volume');
  // the player opened it again itself (its own restart wait), or it plays
  assert.equal(fadedResume(before, { trackId: 't1', src: before.src + '&_r=2', paused: true }), 'volume');
  assert.equal(fadedResume(before, { trackId: 't1', src: before.src, paused: false }), 'volume');
  assert.equal(fadedResume({ trackId: 't1', src: null }, { trackId: 't1', src: '', paused: true }), 'volume');
  // stopped during the outage (the sleep timer, "End of this track"): stays stopped
  assert.equal(fadedResume(before, { trackId: 't1', src: before.src, paused: true, stopped: true }), 'volume');
});

test('the faded branch re-assigns src only on "reopen"; otherwise only the volume goes back', () => {
  const flow = RS.slice(RS.indexOf('export async function runRestartFlow('));
  const reopen = flow.indexOf("=== 'reopen'");
  const assign = flow.indexOf('audio.src = resumeSrc');
  assert.ok(reopen > 0 && assign > reopen, 'src re-assigned outside the reopen branch');
  assert.match(flow, /\} else if \(faded\) \{[\s\S]{0,300}audio\.volume = _volumeBack\(savedVolume, 0, audio\.volume\);/);
  assert.match(flow, /resumeTrack = Player\.currentTrackId/);
});

// ── admin.js: Escape behind the restart overlay ─────────────────────────────

function escHarness({ restartVisible }) {
  const src = AD.slice(AD.indexOf('// Escape closes the admin overlay too'), AD.indexOf("overlay.addEventListener('click'"));
  let handler = null;
  const calls = [];
  const hidden = (h) => ({ classList: { contains: (c) => (c === 'hidden' ? h : false) } });
  const restart = { classList: { contains: (c) => c === 'visible' && restartVisible } };
  const document = {
    addEventListener: (t, fn) => { if (t === 'keydown') handler = fn; },
    getElementById: (id) => (id === 'restart-overlay' ? restart : null),
  };
  const stubs = {
    document, confirmDialog: hidden(true), _pwDialog: hidden(true), overlay: hidden(false),
    _isOpen: true, close: () => calls.push('close'), _closeConfirmDialog: () => calls.push('confirm'),
  };
  const names = Object.keys(stubs);
  new Function(...names, src)(...names.map((k) => stubs[k]));
  assert.ok(handler);
  return { press: (k) => handler({ key: k }), calls };
}

test('Escape leaves Settings open behind the restart overlay; without it Escape closes Settings', () => {
  const up = escHarness({ restartVisible: true });
  up.press('Escape');
  assert.deepEqual(up.calls, []);
  const none = escHarness({ restartVisible: false });
  none.press('Escape');
  assert.deepEqual(none.calls, ['close']);
});
