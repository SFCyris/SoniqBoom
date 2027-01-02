// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// UX5 E12 + D17.
// E12 — the share dialog's "Look of the page": Retro hi-fi first and chosen,
// Modern the other; Create link sends the look chosen (share_dialog.js).
// D17 — the public-service menu entries (share_link.js entryFor /
// publicEntries / serviceEntry): with the service on, admin and edit
// accounts get the entry; off, an admin's entry explains (openServiceOff),
// nobody else gets one; a link needs a linkable playlist, a channel tracks.
// The "turned off" dialog opens Settings › System and the service's switch.
// The playlist's server-sharing button says what it does ("Share with
// users"), the track menu's entry is "Share a link…".
// Run: node --test tests/js/share_look.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import * as nodeModule from 'node:module';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const FE = resolve(HERE, '../../soniqboom/frontend');
const read = (p) => readFileSync(resolve(FE, p), 'utf8');

const HOOKS = typeof nodeModule.registerHooks === 'function';
const skip = HOOKS ? false : 'needs node:module registerHooks (Node 22.15 or later)';
globalThis.__shareCalls = [];
const STUBS = {
  '/share_dialog.js': {
    './utils.js': 'export function trapFocus() { return () => {}; } export function scrollIntoScroller(el) { (globalThis.__scrolledIn ||= []).push(el); return null; }',
    './share_link.js': `export async function copyText() { return true; }
      export function embedCode() { return ''; }
      export async function createShare(body) { globalThis.__shareCalls.push(body);
        return { url: 'http://h/s/x', expires: null, title: 't' }; }`,
  },
  '/share_link.js': {
    './auth.js': 'export const Auth = globalThis.__auth || (globalThis.__auth = { user: null });',
    './utils.js': 'export const Toast = { ok() {}, error() {}, info() {} };',
  },
};
if (HOOKS) nodeModule.registerHooks({
  resolve(specifier, context, next) {
    for (const [parent, map] of Object.entries(STUBS)) {
      if (context.parentURL && context.parentURL.endsWith(parent) && specifier in map) {
        return { url: 'data:text/javascript,' + encodeURIComponent(map[specifier]), shortCircuit: true };
      }
    }
    return next(specifier, context);
  },
});

// ── a small DOM: what the dialogs use ───────────────────────────────────────
class Text {
  constructor(t) { this.data = String(t); this.parentNode = null; }
  get textContent() { return this.data; }
}
class El {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = []; this.parentNode = null; this.attrs = {};
    this.hidden = false; this.disabled = false; this.checked = false; this.selected = false;
    this.listeners = {}; this.style = { cssText: '' }; this.className = ''; this._value = '';
    this.focused = 0;
  }
  setAttribute(k, v) { this.attrs[k] = String(v); if (k === 'id') this.id = String(v); if (k === 'value') this._value = String(v); }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  get value() {
    if (this.tagName === 'SELECT') {
      const o = this.children.find((c) => c.selected) || this.children[0];
      return o ? o._value : '';
    }
    return this._value;
  }
  set value(v) { this._value = String(v); }
  append(...xs) { for (const x of xs) { const n = typeof x === 'string' ? new Text(x) : x; n.parentNode = this; this.children.push(n); } }
  remove() { if (this.parentNode) this.parentNode.children = this.parentNode.children.filter((c) => c !== this); this.parentNode = null; }
  set textContent(t) { this.children = [new Text(t)]; }
  get textContent() { return this.children.map((c) => c.textContent).join(''); }
  addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
  async click() { for (const fn of this.listeners.click || []) await fn({ target: this }); }
  focus() { this.focused++; }
  select() {}
  *walk() { for (const c of this.children) if (c instanceof El) { yield c; yield* c.walk(); } }
  querySelectorAll(sel) {
    if (sel !== 'input[type="radio"]') throw new Error(`unsupported selector ${sel}`);
    return [...this.walk()].filter((e) => e.tagName === 'INPUT' && e.attrs.type === 'radio');
  }
  byText(t) { return [...this.walk()].find((e) => e.tagName === 'BUTTON' && e.textContent === t); }
  get isConnected() { let n = this; while (n.parentNode) n = n.parentNode; return n === body; }
  closest(sel) {
    if (sel !== '[hidden]') throw new Error(`unsupported selector ${sel}`);
    for (let n = this; n; n = n.parentNode) if (n.hidden) return n;
    return null;
  }
  getClientRects() { return this.isConnected && !this.closest('[hidden]') ? [{}] : []; }
  byId(id) { return [...this.walk()].find((e) => e.id === id); }
}
const body = new El('body');
const byId = {};
globalThis.document = {
  body, activeElement: null,
  createElement: (t) => new El(t),
  createTextNode: (t) => new Text(t),
  addEventListener() {}, removeEventListener() {},
  dispatchEvent: (e) => { (globalThis.__events ||= []).push(e); return true; },
  getElementById: (id) => byId[id] || body.byId(id) || null,
  querySelector: () => null,
};

const dialogMod = HOOKS ? await import(resolve(FE, 'js/share_dialog.js')) : null;
const linkMod = HOOKS ? await import(resolve(FE, 'js/share_link.js')) : null;

test('the dialog offers Retro hi-fi (chosen) and Modern; Create link sends the look', { skip }, async () => {
  assert.deepEqual(dialogMod.LOOKS, [['retro', 'Retro hi-fi'], ['modern', 'Modern']]);
  globalThis.__shareCalls.length = 0;
  let close = dialogMod.openShareDialog(['trk1'], { title: 'A' });
  let dlg = body.byId('share-dialog');
  const radios = dlg.querySelectorAll('input[type="radio"]');
  assert.deepEqual(radios.map((r) => r.value), ['retro', 'modern']);
  assert.deepEqual(radios.map((r) => r.checked), [true, false]);
  assert.deepEqual(radios.map((r) => r.parentNode.textContent), ['Retro hi-fi', 'Modern']);
  assert.ok(radios.every((r) => r.attrs.name === radios[0].attrs.name), 'one group');
  const group = radios[0].parentNode.parentNode.parentNode;
  assert.equal(group.attrs.role, 'radiogroup');
  assert.equal(body.byId(group.attrs['aria-labelledby']).textContent, 'Look of the page');
  await dlg.byText('Create link').click();
  assert.equal(globalThis.__shareCalls.length, 1);
  assert.equal(globalThis.__shareCalls[0].look, 'retro');
  assert.deepEqual(globalThis.__shareCalls[0].items, ['trk1']);
  close();
  // Modern chosen
  close = dialogMod.openShareDialog([], { title: 'PL', playlistId: 'pl1' });
  dlg = body.byId('share-dialog');
  const [r0, r1] = dlg.querySelectorAll('input[type="radio"]');
  r0.checked = false; r1.checked = true;
  await dlg.byText('Create link').click();
  assert.equal(globalThis.__shareCalls[1].look, 'modern');
  assert.equal(globalThis.__shareCalls[1].playlist_id, 'pl1');
  close();
  assert.equal(body.byId('share-dialog'), undefined);
});

test('chosenLook: the checked radio, else the default', { skip }, () => {
  const g = new El('div');
  const mk = (v, on) => { const r = new El('input'); r.setAttribute('type', 'radio'); r.setAttribute('value', v); r.checked = on; g.append(r); };
  assert.equal(dialogMod.chosenLook(g), 'retro');
  mk('retro', false); mk('modern', false);
  assert.equal(dialogMod.chosenLook(g), 'retro');
  g.children[1].checked = true;
  assert.equal(dialogMod.chosenLook(g), 'modern');
  g.children[1].setAttribute('value', 'neon');
  assert.equal(dialogMod.chosenLook(g), 'retro');
  assert.equal(dialogMod.chosenLook(null), 'retro');
});

test('entryFor: on → admin / edit use it; off → an admin is told, nobody else sees it', { skip }, () => {
  const { entryFor } = linkMod;
  assert.equal(entryFor('admin', true), 'use');
  assert.equal(entryFor('edit', true), 'use');
  assert.equal(entryFor('readonly', true), null);
  assert.equal(entryFor(null, true), null);
  assert.equal(entryFor('admin', false), 'explain');
  assert.equal(entryFor('edit', false), null);
  assert.equal(entryFor('readonly', false), null);
  assert.equal(entryFor(undefined, false), null);
});

test('publicEntries: the playlist menu (link: linkable; channel: tracks)', { skip }, () => {
  const { publicEntries } = linkMod;
  const base = { role: 'admin', sharing: true, channels: true, linkable: true, tracks: true };
  assert.deepEqual(publicEntries(base), [['share', 'use'], ['channel', 'use']]);
  assert.deepEqual(publicEntries({ ...base, sharing: false, channels: false }), [['share', 'explain'], ['channel', 'explain']]);
  assert.deepEqual(publicEntries({ ...base, role: 'edit', sharing: false, channels: false }), []);
  assert.deepEqual(publicEntries({ ...base, role: 'edit', sharing: false }), [['channel', 'use']]);
  assert.deepEqual(publicEntries({ ...base, role: 'readonly' }), []);
  // a smart playlist: no link (explained or not), a channel yes
  assert.deepEqual(publicEntries({ ...base, linkable: false }), [['channel', 'use']]);
  assert.deepEqual(publicEntries({ ...base, linkable: false, sharing: false }), [['channel', 'use']]);
  // an empty playlist: neither
  assert.deepEqual(publicEntries({ ...base, linkable: false, tracks: false, sharing: false, channels: false }), []);
});

test('serviceEntry follows the signed-in account', { skip }, () => {
  globalThis.__auth.user = { role: 'admin' };
  assert.equal(linkMod.serviceEntry(false), 'explain');
  globalThis.__auth.user = { role: 'edit' };
  assert.equal(linkMod.serviceEntry(false), null);
  assert.equal(linkMod.serviceEntry(true), 'use');
  globalThis.__auth.user = null;
  assert.equal(linkMod.serviceEntry(true), null);
});

test('the "turned off" dialog says what the service does and opens its switch', { skip }, async () => {
  for (const svc of ['sharing', 'channels']) {
    const close = dialogMod.openServiceOffDialog(svc);
    const dlg = body.byId('service-off-dialog');
    assert.ok(dlg, svc);
    assert.equal(dlg.children[0].attrs.role, 'dialog');
    assert.equal(dlg.children[0].attrs['aria-modal'], 'true');
    assert.equal(body.byId('svc-off-title').textContent, dialogMod.SERVICE_OFF[svc].title);
    assert.match(body.byId('svc-off-text').textContent, /Settings › Services/);
    assert.doesNotMatch(body.byId('svc-off-text').textContent, /System/);
    const go = dlg.byText('Open Services settings');
    assert.ok(go && go.focused === 1, 'the button has the focus');
    // Settings opens on its Services page at the service's switch: one
    // sb:open-settings event (app.js opens Settings; admin.js finds the switch)
    globalThis.__events = [];
    await go.click();
    assert.equal(body.byId('service-off-dialog'), undefined, 'the dialog closed');
    const evs = globalThis.__events.filter((e) => e.type === 'sb:open-settings');
    assert.equal(evs.length, 1);
    assert.deepEqual(evs[0].detail, { page: 'services', anchor: `svc-toggle-${svc}` });
    close();          // (closed already: a no-op)
  }
  assert.equal(dialogMod.openServiceOffDialog('nothing'), null);
});

test('a dialog opened from a menu gives the focus back to returnFocus (the item is hidden)', { skip }, async () => {
  for (const open of [
    (o) => dialogMod.openShareDialog(['t1'], o), (o) => dialogMod.openServiceOffDialog('sharing', o),
  ]) {
    const menu = new El('div'); const item = new El('button'); menu.append(item); body.append(menu);
    const more = new El('button'); body.append(more);
    globalThis.document.activeElement = item;
    menu.hidden = true;                      // (the menu closed as the dialog opened)
    open({ returnFocus: more });
    const dlg = body.byId('share-dialog') || body.byId('service-off-dialog');
    await (dlg.byText('Cancel') || dlg.byText('Close')).click();
    assert.equal(more.focused, 1, 'back on the menu button');
    assert.equal(item.focused, 0);
    // the opener still shown: it gets the focus, not returnFocus
    menu.hidden = false;
    globalThis.document.activeElement = item;
    open({ returnFocus: more });
    const dlg2 = body.byId('share-dialog') || body.byId('service-off-dialog');
    await (dlg2.byText('Cancel') || dlg2.byText('Close')).click();
    assert.equal(item.focused, 1);
    assert.equal(more.focused, 1);
    menu.remove(); more.remove();
  }
  globalThis.document.activeElement = null;
});

test('labels: the playlist button shares with users, the track menu makes a link', () => {
  const pl = read('js/playlist.js');
  assert.match(pl, /btnShare\.textContent = summary\.shared \? 'Shared with users ✓' : 'Share with users';/);
  assert.match(pl, /btnShare\.setAttribute\('aria-pressed'/);
  assert.match(pl, /publicEntries\(\{ role, sharing: sharingOn\(\), channels: /);
  assert.ok(!/'Share'\s*;/.test(pl) && !/'Shared ✓'/.test(pl), 'the old labels are gone');
  const html = read('index.html');
  assert.match(html, /<button id="btn-playlist-share" class="pl-share-btn" hidden\s+title="Offer this playlist to this server’s other accounts[^"]*">Share with users<\/button>/);
  const lib = read('js/library.js');
  assert.match(lib, /const shareE = serviceEntry\(sharingOn\(\)\);/);
  assert.equal((lib.match(/addItem\('Share a link…'/g) || []).length, 2);
  assert.ok(!lib.includes("addItem('Share…'"));
  // (both dialogs from the track menu give the focus back to the row)
  assert.match(lib, /openShareDialog\(targets\.map\(shareItems\)\.filter\(Boolean\), \{ title: multi \? '' : \(t\.title \|\| ''\), \.\.\.rowBack\(\) \}\)/);
  assert.match(lib, /openServiceOff\('sharing', rowBack\(\)\)/);
  assert.equal((pl.match(/openServiceOff\('(sharing|channels)', back\)/g) || []).length, 2);
});
