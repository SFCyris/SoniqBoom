// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The phone's Queue view (js/mobile/views/queue.js) with the REAL virtual list,
// gestures and queue actions, over the REAL queue code (player_queue_harness)
// and a small fake DOM: only the rows around the viewport exist; a queue change
// repaints them keyed by track (a removal builds about one row, a move far away
// none); a track change only moves the .playing mark; tap plays, swipe removes
// with an Undo that restores the order, Clear offers an Undo of its own.
// Run: node --test tests/js/m_queue_view.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import * as nodeModule from 'node:module';
import { makePlayer, rows } from './player_queue_harness.mjs';

const HOOKS = typeof nodeModule.registerHooks === 'function';
const skip = HOOKS ? false : 'needs node:module registerHooks (Node 22.15 or later)';

// ── a DOM small enough for the view, vlist.js and gestures.js ─────────────
const ROW_H = 61, VIEW_H = 600;
class El {
  constructor(tag = 'div') {
    this.tagName = tag.toUpperCase(); this.children = []; this.parentNode = null;
    this.style = {}; this.dataset = {}; this.attrs = {}; this.listeners = {}; this._text = '';
    this.id = ''; this.scrollTop = 0;
    const cls = new Set();
    this._cls = cls;
    this.classList = {
      add: (...c) => c.forEach((x) => cls.add(x)), remove: (...c) => c.forEach((x) => cls.delete(x)),
      contains: (c) => cls.has(c),
      toggle: (c, on) => { const v = on === undefined ? !cls.has(c) : !!on; if (v) cls.add(c); else cls.delete(c); return v; },
    };
  }
  set className(v) { this._cls.clear(); String(v).split(/\s+/).filter(Boolean).forEach((c) => this._cls.add(c)); }
  get className() { return [...this._cls].join(' '); }
  set innerHTML(_) { this.children.forEach((c) => { c.parentNode = null; }); this.children = []; this._tpl = true; }
  set textContent(v) { this._text = String(v); this.children.forEach((c) => { c.parentNode = null; }); this.children = []; }
  get textContent() { return this._text; }
  get firstElementChild() { return this.children[0] || null; }
  get nextSibling() {
    const p = this.parentNode; if (!p) return null;
    return p.children[p.children.indexOf(this) + 1] || null;
  }
  get isConnected() { let x = this; while (x.parentNode) x = x.parentNode; return x === globalThis.document.body; }
  appendChild(c) { return this.insertBefore(c, null); }
  append(...cs) { cs.forEach((c) => this.appendChild(c)); }
  insertBefore(c, ref) {
    if (c.parentNode) c.remove();
    const at = ref ? this.children.indexOf(ref) : -1;
    if (at < 0) this.children.push(c); else this.children.splice(at, 0, c);
    c.parentNode = this;
    return c;
  }
  replaceChildren(...cs) {
    this.children.forEach((c) => { c.parentNode = null; }); this.children = [];
    cs.forEach((c) => this.appendChild(c));
  }
  replaceWith(n) { const p = this.parentNode; if (!p) return; p.insertBefore(n, this); this.remove(); }
  remove() {
    const p = this.parentNode; if (!p) return;
    p.children.splice(p.children.indexOf(this), 1); this.parentNode = null;
  }
  contains(n) { for (let x = n; x; x = x.parentNode) if (x === this) return true; return false; }
  matches(sel) {
    if (sel.startsWith('#')) return this.id === sel.slice(1);
    if (sel.startsWith('.')) return sel.slice(1).split('.').every((c) => this._cls.has(c));
    return this.tagName === sel.toUpperCase();
  }
  closest(sel) { for (let x = this; x; x = x.parentNode) if (x.matches && x.matches(sel)) return x; return null; }
  *walk() { for (const c of this.children) { yield c; yield* c.walk(); } }
  querySelectorAll(sel) {
    if (sel.startsWith(':scope > ')) { const s = sel.slice(9); return this.children.filter((c) => c.matches(s)); }
    const parts = sel.split(',').map((x) => x.trim());
    return [...this.walk()].filter((e) => parts.some((s) => e.matches(s)));
  }
  querySelector(sel) {
    const hit = this.querySelectorAll(sel)[0];
    if (hit || !this._tpl || !/^[#.][\w-]+$/.test(sel)) return hit || null;
    // (the view's own template: its elements, made on first ask)
    const e = new El(); if (sel[0] === '#') e.id = sel.slice(1); else e.className = sel.slice(1);
    this.appendChild(e);
    return e;
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  removeAttribute(k) { delete this.attrs[k]; }
  addEventListener(t, f) { (this.listeners[t] ||= []).push(f); }
  removeEventListener(t, f) { this.listeners[t] = (this.listeners[t] || []).filter((x) => x !== f); }
  dispatchEvent(ev) { (this.listeners[ev.type] || []).forEach((f) => f(ev)); return true; }
  setPointerCapture() {} releasePointerCapture() {}
  getBoundingClientRect() {
    // (a row sits at its index's place: the list scrolled to the top)
    const top = this.__vlIdx !== undefined ? this.__vlIdx * ROW_H : 0;
    return { top, bottom: top + ROW_H, left: 0, width: 390, height: this.classList.contains('m-row') ? ROW_H : 0 };
  }
  get offsetTop() { return 64; }
  get offsetHeight() { return 64; }
  get clientHeight() { return VIEW_H; }
  get clientWidth() { return 390; }
}
// A pointer event bubbling from ``target`` (the window's capture listeners first).
function pointer(type, target, x, y = 10) {
  const ev = { type, target, pointerId: 1, clientX: x, clientY: y, preventDefault() {}, stopPropagation() {} };
  (winListeners[type] || []).forEach((f) => f(ev));
  for (let n = target; n; n = n.parentNode) (n.listeners[type] || []).forEach((f) => f(ev));
}
const winListeners = {};
globalThis.document = { body: new El('body'), activeElement: null, createElement: (t) => new El(t), addEventListener() {} };
globalThis.window = { addEventListener: (t, f) => { (winListeners[t] ||= []).push(f); },
                      removeEventListener: (t, f) => { winListeners[t] = (winListeners[t] || []).filter((x) => x !== f); } };
globalThis.requestAnimationFrame = (f) => setTimeout(f, 0);
globalThis.CustomEvent = class { constructor(type, o = {}) { this.type = type; this.detail = o.detail; } };

// ── the player: the real queue code, its events handed to the view ────────
const p = makePlayer();
const handlers = {};
let seen = 0;
const flush = () => {
  const evs = p.env.events;
  for (; seen < evs.length; seen++) (handlers[evs[seen][0]] || []).forEach((f) => f(evs[seen][1] || {}));
};
const wrap = (fn) => (...a) => { const r = fn(...a); flush(); return r; };
globalThis.__mqPlayer = {
  on: (e, f) => { (handlers[e] ||= []).push(f); },
  get queue() { return p.queue; }, get queueIdx() { return p.queueIdx; },
  get startFailed() { return false; }, get queueSource() { return null; }, get queueOffer() { return null; },
  setQueue: wrap(p.setQueue), playNext: wrap(p.playNext), addToQueue: wrap(p.addToQueue),
  removeFromQueue: wrap(p.removeFromQueue), reinsertInQueue: wrap(p.reinsertInQueue), moveInQueue: wrap(p.moveInQueue),
  snapshotQueue: p.snapshotQueue, restoreQueue: wrap(p.restoreQueue), // (the harness's playTrack stub sends no 'trackchange': the real one does)
  next: (...a) => { const r = wrap(p.next)(...a); (handlers.trackchange || []).forEach((f) => f({})); return r; },
};

// ── the view's _common.js: a row builder that counts, a toast that records ─
globalThis.__mqBuilt = 0;
globalThis.__mqToasts = [];
const STUBS = {
  '../../player.js': 'export const Player = globalThis.__mqPlayer;',
  './_common.js': `
    export function fmtDur(s) { return s ? String(s) : ''; }
    export function buildTrackRow(t, opts = {}) {
      globalThis.__mqBuilt++;
      const row = document.createElement('div'); row.className = 'm-row';
      const c = document.createElement('div'); c.className = 'm-row-content';
      const title = document.createElement('div'); title.className = 'm-row-title'; title.textContent = t.title;
      c.appendChild(title);
      if (opts.trailing) c.appendChild(opts.trailing);
      if (opts.showHandle) { const h = document.createElement('div'); h.className = 'm-row-handle'; c.appendChild(h); }
      row.appendChild(c); row.__artSrc = '/api/art/' + t.id;
      return row;
    }
    export function actionToast(msg, label, fn) { const el = { msg, label, fn }; globalThis.__mqToasts.push(el); return el; }
    actionToast.dismiss = (el) => { el.dismissed = true; };`,
};
if (HOOKS) nodeModule.registerHooks({
  resolve(specifier, context, next) {
    if (context.parentURL && context.parentURL.includes('/mobile/views/queue.js') && specifier in STUBS) {
      return { url: 'data:text/javascript,' + encodeURIComponent(STUBS[specifier]), shortCircuit: true };
    }
    return next(specifier, context);
  },
});

const { mountQueue } = HOOKS ? await import('../../soniqboom/frontend/js/mobile/views/queue.js') : {};
const root = new El('section');
root.classList.add('active');
document.body.appendChild(root);
const listEl = () => root.querySelector('#m-queue-list');
const domRows = () => listEl().children.filter((c) => c.classList.contains('m-row'));
const titleOf = (r) => r.querySelector('.m-row-title').textContent;
// Every row shows the queue entry of its index, and only that one is lit.
function assertConsistent(msg) {
  for (const r of domRows()) {
    const i = r.__vlIdx;
    assert.equal(titleOf(r), p.queue[i].title, `${msg}: row ${i} shows its entry`);
    assert.equal(r.classList.contains('playing'), i === p.queueIdx, `${msg}: row ${i} lit`);
  }
}
const settle = (ms = 5) => new Promise((r) => setTimeout(r, ms));

test('a 2,000-row queue: only the rows around the viewport exist', { skip }, async () => {
  __mqPlayer.setQueue(rows(0, 2000), 0);
  mountQueue(root, { showSheet() {}, toast() {} });
  const n = domRows().length;
  assert.ok(n > 0 && n < 40, `${n} rows in the DOM`);
  assert.equal(listEl().style.counterReset, 'm-q 0');
  assertConsistent('mounted');
  root.scrollTop = 500 * ROW_H;
  await settle(10);                                   // (the rAF-throttled scroll render)
  for (const f of root.listeners.scroll || []) f();
  await settle(10);
  assert.ok(domRows().length < 40);
  assert.ok(domRows().every((r) => r.__vlIdx >= 480 && r.__vlIdx < 530), 'the window followed the scroll');
  assert.match(listEl().style.counterReset, /^m-q 4\d\d$/);
  assertConsistent('scrolled');
  root.scrollTop = 0;
  for (const f of root.listeners.scroll || []) f();
  await settle(10);
});

test('a queue change repaints keyed by track: a removal builds about one row, a far move none', { skip }, () => {
  __mqBuilt = 0;
  const kept = domRows().map((r) => r.querySelector(':scope > .m-row-content'));
  __mqPlayer.removeFromQueue(3);
  assert.ok(__mqBuilt <= 1, `${__mqBuilt} rows built for one removal`);
  assertConsistent('after removal');
  // rows below the removed one now hold the painted content of the row under them
  const now = domRows().map((r) => r.querySelector(':scope > .m-row-content'));
  assert.ok(now.slice(3, -1).every((c) => kept.includes(c)), 'content moved up with its track');
  __mqBuilt = 0;
  __mqPlayer.moveInQueue(p.queue.length - 1, p.queue.length - 2);
  assert.equal(__mqBuilt, 0, 'a move outside the window builds nothing');
  assertConsistent('after far move');
  __mqBuilt = 0;
  __mqPlayer.moveInQueue(5, 1);
  assert.ok(__mqBuilt <= 1, `${__mqBuilt} rows built for a move on screen`);
  assertConsistent('after near move');
});

test('a track change only moves the .playing mark', { skip }, () => {
  __mqBuilt = 0;
  const before = domRows().map((r) => r.querySelector(':scope > .m-row-content'));
  __mqPlayer.next();
  assert.equal(__mqBuilt, 0);
  assert.deepEqual(domRows().map((r) => r.querySelector(':scope > .m-row-content')), before);
  assertConsistent('after Next');
});

test('a track patched in place (a defect, new metadata) is painted again', { skip }, () => {
  const row = domRows()[2];
  const t = p.queue[row.__vlIdx];
  __mqBuilt = 0;
  t.title = 'Renamed';                                  // (as Player.patchTrackFields does)
  (handlers.queuechange || []).forEach((f) => f({}));   // (markGone sends one)
  assert.equal(titleOf(row), 'Renamed');
  assert.equal(__mqBuilt, 1, 'only that row is built again');
  t.duration = 4321;                                    // (an exact length, with the track change)
  __mqBuilt = 0;
  (handlers.trackchange || []).forEach((f) => f({}));
  assert.equal(__mqBuilt, 1);
  assertConsistent('after patches');
});

test('tap plays the row; swipe removes it at once, Undo puts it back in order', { skip }, async () => {
  const row = domRows()[4];
  const idx = row.__vlIdx, title = titleOf(row);
  const content = row.querySelector(':scope > .m-row-content');
  pointer('pointerdown', content, 200); pointer('pointerup', content, 200);
  assert.equal(p.queueIdx, idx, 'tap: that row plays');
  assert.equal(p.current.title, title);
  assertConsistent('after tap');

  const order = p.queue.map((t) => t.id);
  const target = domRows()[6];
  const tIdx = target.__vlIdx;
  const c2 = target.querySelector(':scope > .m-row-content');
  pointer('pointerdown', c2, 300);
  pointer('pointermove', c2, 250);
  pointer('pointermove', c2, 60);
  pointer('pointerup', c2, 60);
  await settle(230);                                  // (the slide-out, then the action)
  assert.equal(p.queue.length, order.length - 1, 'removed at once (no confirm)');
  assert.equal(p.queue.map((t) => t.id).indexOf(order[tIdx]), -1);
  const toast = __mqToasts.at(-1);
  assert.equal(toast.label, 'Undo');
  assert.match(toast.msg, /^Removed /);
  assertConsistent('after swipe');
  toast.fn();
  assert.deepEqual(p.queue.map((t) => t.id), order, 'Undo restores the order');
  assertConsistent('after Undo');
  // A second swipe's offer replaces the first; Clear withdraws it.
  __mqPlayer.removeFromQueue(0);   // (not through the view: no offer)
  const c3 = domRows()[3].querySelector(':scope > .m-row-content');
  pointer('pointerdown', c3, 300); pointer('pointermove', c3, 250); pointer('pointermove', c3, 60); pointer('pointerup', c3, 60);
  await settle(230);
  const c4 = domRows()[3].querySelector(':scope > .m-row-content');
  pointer('pointerdown', c4, 300); pointer('pointermove', c4, 250); pointer('pointermove', c4, 60); pointer('pointerup', c4, 60);
  await settle(230);
  const [r1, r2] = __mqToasts.slice(-2);
  assert.equal(r1.dismissed, true, 'one removal offer at a time');
  assert.notEqual(r2.dismissed, true);
  root.querySelector('#m-queue-clear').dispatchEvent({ type: 'click' });
  assert.equal(r2.dismissed, true, 'Clear withdraws the removal Undo');
  __mqToasts.at(-1).fn();                             // (Clear's Undo: the queue back)
});

test('drag by the handle moves the entry (indexes from the virtual list)', { skip }, () => {
  const order = p.queue.map((t) => t.id);
  const handle = domRows().find((r) => r.__vlIdx === 2).querySelector('.m-row-handle');
  pointer('pointerdown', handle, 370, 2 * ROW_H + 30);
  pointer('pointermove', handle, 370, 5 * ROW_H + 45);     // (the lower half of row 5)
  pointer('pointerup', handle, 370, 5 * ROW_H + 45);
  const want = order.slice();
  want.splice(5, 0, want.splice(2, 1)[0]);
  assert.deepEqual(p.queue.map((t) => t.id), want);
  assertConsistent('after drag');
});

test('Clear empties the queue at once with "Cleared N tracks." · Undo', { skip }, () => {
  const order = p.queue.map((t) => t.id), idx = p.queueIdx;
  root.querySelector('#m-queue-clear').dispatchEvent({ type: 'click' });
  assert.equal(p.queue.length, 0);
  assert.equal(domRows().length, 0);
  assert.equal(root.querySelector('#m-queue-empty').classList.contains('hidden'), false);
  const toast = __mqToasts.at(-1);
  assert.equal(toast.msg, `Cleared ${order.length.toLocaleString()} tracks.`);
  toast.fn();
  assert.deepEqual(p.queue.map((t) => t.id), order);
  assert.equal(p.queueIdx, idx);
  assertConsistent('after Clear Undo');
  // A second Clear, then something queued: that Undo is withdrawn.
  root.querySelector('#m-queue-clear').dispatchEvent({ type: 'click' });
  const t2 = __mqToasts.at(-1);
  __mqPlayer.addToQueue({ id: 'new', title: 'New' });
  assert.equal(t2.dismissed, true);
});
