// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// channels.js mountChannelsList — the admins' list (Settings › System ›
// Channels): Stop shows while a channel plays, asks again on the button
// itself (a click within the guard does nothing, the second click POSTs
// /stop), and hides once the channel rests; ``keep`` shows the list with
// no channels ("No channels yet."); the user's own list has no Stop.
// Run: node --test tests/js/channels_list.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import * as nodeModule from 'node:module';

const HOOKS = typeof nodeModule.registerHooks === 'function';
const skip = HOOKS ? false : 'needs node:module registerHooks (Node 22.15 or later)';
const STUBS = {
  './utils.js': 'export function trapFocus() { return () => {}; } export function scrollIntoScroller() { return null; }',
  './share_link.js': 'export async function copyText() { return true; }',
};
if (HOOKS) nodeModule.registerHooks({
  resolve(specifier, context, next) {
    if (context.parentURL && context.parentURL.includes('/channels.js') && specifier in STUBS) {
      return { url: 'data:text/javascript,' + encodeURIComponent(STUBS[specifier]), shortCircuit: true };
    }
    return next(specifier, context);
  },
});

// ── a small DOM: what mountChannelsList uses ────────────────────────────────

function parseCompound(s) {
  const out = { tag: null, classes: [], attrs: [] };
  const re = /([a-zA-Z][\w-]*)|\.([\w-]+)|\[([\w-]+)(?:="([^"]*)")?\]/g;
  let m;
  while ((m = re.exec(s))) {
    if (m[1]) out.tag = m[1].toUpperCase();
    else if (m[2]) out.classes.push(m[2]);
    else out.attrs.push([m[3], m[4]]);
  }
  return out;
}
function matchesCompound(el, c) {
  if (!(el instanceof El)) return false;
  if (c.tag && el.tagName !== c.tag) return false;
  for (const k of c.classes) if (!el.classList.contains(k)) return false;
  for (const [a, v] of c.attrs) {
    const got = el.getAttribute(a);
    if (got == null || (v !== undefined && got !== v)) return false;
  }
  return true;
}
function matches(el, sel) {
  return sel.split(',').some((one) => {
    const parts = one.trim().split(/\s+/).map(parseCompound);
    if (!matchesCompound(el, parts[parts.length - 1])) return false;
    let cur = el.parentNode, i = parts.length - 2;
    while (i >= 0 && cur) {
      if (matchesCompound(cur, parts[i])) i--;
      cur = cur.parentNode;
    }
    return i < 0;
  });
}

class Text {
  constructor(t) { this.data = String(t); this.parentNode = null; }
  get textContent() { return this.data; }
}

class El {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.attrs = {};
    this.hidden = false;
    this.disabled = false;
    this.listeners = {};
    this.style = { cssText: '', color: '', display: '' };
    const self = this;
    this.dataset = new Proxy({}, {
      get(_t, k) { return self.attrs[`data-${String(k).replace(/[A-Z]/g, (x) => '-' + x.toLowerCase())}`]; },
      set(_t, k, v) { self.attrs[`data-${String(k).replace(/[A-Z]/g, (x) => '-' + x.toLowerCase())}`] = String(v); return true; },
    });
    this.classList = {
      contains: (c) => this.className.split(/\s+/).includes(c),
      add: (c) => { if (!this.classList.contains(c)) this.className = `${this.className} ${c}`.trim(); },
    };
  }
  get className() { return this.attrs.class || ''; }
  set className(v) { this.attrs.class = String(v); }
  setAttribute(k, v) { if (k === 'hidden') this.hidden = true; else this.attrs[k] = String(v); }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  append(...kids) {
    for (const k of kids) {
      const n = typeof k === 'string' ? new Text(k) : k;
      if (n.parentNode) n.parentNode.children = n.parentNode.children.filter((x) => x !== n);
      n.parentNode = this;
      this.children.push(n);
    }
  }
  replaceChildren(...kids) {
    for (const k of this.children) k.parentNode = null;
    this.children = [];
    this.append(...kids);
  }
  get textContent() { return this.children.map((c) => c.textContent).join(''); }
  set textContent(v) { this.replaceChildren(); if (v !== '') this.append(new Text(v)); }
  get isConnected() {
    let n = this;
    while (n.parentNode) n = n.parentNode;
    return n === doc.body;
  }
  get offsetParent() { return this.isConnected && !this.hidden ? doc.body : null; }
  *walk() {
    for (const c of this.children) {
      if (c instanceof El) { yield c; yield* c.walk(); }
    }
  }
  querySelectorAll(sel) { return [...this.walk()].filter((e) => matches(e, sel)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  closest(sel) {
    for (let n = this; n instanceof El; n = n.parentNode) if (matches(n, sel)) return n;
    return null;
  }
  contains(o) { for (let n = o; n; n = n.parentNode) if (n === this) return true; return false; }
  addEventListener(t, fn) { (this.listeners[t] ||= []).push(fn); }
  click() { if (!this.disabled) for (const fn of this.listeners.click || []) fn({ type: 'click' }); }
  focus() { doc.activeElement = this; }
  scrollIntoView() {}
}

const docListeners = {};
const doc = {
  body: new El('body'),
  activeElement: null,
  visibilityState: 'visible',
  createElement: (t) => new El(t),
  createTextNode: (t) => new Text(t),
  addEventListener(t, fn) { (docListeners[t] ||= []).push(fn); },
  removeEventListener(t, fn) { docListeners[t] = (docListeners[t] || []).filter((f) => f !== fn); },
  dispatchEvent(e) { for (const fn of docListeners[e.type] || []) fn(e); },
};
globalThis.document = doc;
globalThis.window = globalThis;
globalThis.CSS = { escape: (s) => String(s).replace(/"/g, '\\"') };
globalThis.CustomEvent = class { constructor(type) { this.type = type; } };
// (the poll and the arm's time-out: never fire by themselves here)
globalThis.setInterval = () => 0;
globalThis.setTimeout = () => 0;
globalThis.clearTimeout = () => {};
let NOW = 1_000_000;
Date.now = () => NOW;

const SRC = new URL('../../soniqboom/frontend/js/channels.js', import.meta.url).href;
const { mountChannelsList, sinceLabel } = await import(SRC);

function chan(id, extra = {}) {
  return { id, name: `Chan ${id}`, codec: 'mp3', bitrate: 192, owner: 'ed',
           playlist: { id: 'p', name: 'Road Trip', smart: false },
           url: `http://h/channels/t${id}/stream.mp3`, m3u: 'x.m3u', pls: 'x.pls',
           paused: null, running: false, listeners: 0, now_playing: null, since: null, ...extra };
}

function server(state) {
  const calls = [];
  globalThis.fetch = async (url, opts = {}) => {
    calls.push(`${opts.method || 'GET'} ${url}`);
    // (a browser drops the focus of a button disabled while it acts)
    if (opts.method && doc.activeElement && doc.activeElement.disabled) doc.activeElement = doc.body;
    let body;
    if ((opts.method || 'GET') === 'GET') {
      body = { channels: state.channels, can_create: true, enabled: state.enabled !== false, limits: {} };
    } else {
      const m = /\/api\/channels\/([^/]+)\/stop$/.exec(url);
      const c = m && state.channels.find((x) => x.id === decodeURIComponent(m[1]));
      const was = !!(c && c.running);
      if (c) Object.assign(c, { running: false, listeners: 0, now_playing: null, since: null });
      body = c ? { ...c, stopped: was } : {};
    }
    return { ok: true, status: 200, headers: { get: () => 'application/json' }, json: async () => body };
  };
  return calls;
}

const settle = () => new Promise((r) => setImmediate(r));
async function mount(opts) {
  const host = new El('div');
  doc.body.replaceChildren(host);
  const refresh = mountChannelsList(host, opts);
  await refresh();
  await settle();
  return { host, refresh };
}
const rowOf = (host, id) => host.querySelector(`.channel-row[data-channel="${id}"]`);
const stopOf = (host, id) => rowOf(host, id).querySelector('.channel-stop');
// (an armable button holds both labels; the one shown is the visible one)
const shown = (b) => [b.querySelector('.arm-label'), b.querySelector('.arm-question')]
  .filter((s) => s.style.visibility !== 'hidden').map((s) => s.textContent).join('|');

test('Stop shows only while a channel plays, asks again, then POSTs /stop', { skip }, async () => {
  const state = { channels: [chan('a', { running: true, listeners: 2, now_playing: 'Art - Song', since: 1_700_000_000 }),
                              chan('b')] };
  const calls = server(state);
  const { host, refresh } = await mount({ all: true, keep: true, pollMs: 5000 });
  const sp = stopOf(host, 'a');
  assert.equal(sp.hidden, false);
  assert.equal(stopOf(host, 'b').hidden, true);                 // resting: no Stop
  assert.match(rowOf(host, 'a').querySelector('.channel-status').textContent,
               /on air: Art - Song · 2 listeners · since /);
  sp.click();                                                    // arms
  assert.equal(shown(sp), 'Confirm stop');
  assert.equal(sp.getAttribute('aria-label'), 'Confirm stop — Chan ' + sp.closest('.channel-row').dataset.channel);
  assert.match(rowOf(host, 'a').querySelector('.channel-msg').textContent, /listeners are cut/);
  NOW += 200;
  sp.click();                                                    // within the guard: nothing
  assert.equal(calls.filter((c) => c.startsWith('POST')).length, 0);
  NOW += 600;
  sp.focus();
  sp.click();                                                    // acts
  await settle(); await settle(); await settle();
  assert.deepEqual(calls.filter((c) => c.startsWith('POST')), ['POST /api/channels/a/stop']);
  assert.equal(shown(sp), 'Stop');
  assert.equal(sp.getAttribute('aria-label'), 'Stop — Chan ' + sp.closest('.channel-row').dataset.channel);
  assert.equal(stopOf(host, 'a').hidden, true);                  // resting now
  assert.match(rowOf(host, 'a').querySelector('.channel-status').textContent, /resting/);
  assert.equal(rowOf(host, 'a').querySelector('.channel-msg').textContent,
               '“Chan a” is stopped. It starts again when someone tunes in.');   // (the question is gone)
  assert.equal(stopOf(host, 'a'), sp);                           // updated in place, not rebuilt
  assert.equal(doc.activeElement.dataset.act, 'Revoke URL');    // (focus moves on to the next button)
  assert.ok(rowOf(host, 'a').contains(doc.activeElement));
  // a later rebuild (another channel listed) leaves the focus where the admin put it
  const elsewhere = new El('input');
  doc.body.append(elsewhere);
  elsewhere.focus();
  state.channels.push(chan('z'));
  await refresh();
  assert.ok(rowOf(host, 'z'));
  assert.equal(doc.activeElement, elsewhere);
});

test('a Stop of a channel that had already stopped says so', { skip }, async () => {
  const state = { channels: [chan('s', { running: true, listeners: 1 })] };
  server(state);
  const { host } = await mount({ all: true, keep: true });
  const sp = stopOf(host, 's');
  state.channels[0].running = false;           // (it stopped by itself meanwhile; the list hasn't looked yet)
  sp.click(); NOW += 600; sp.click();
  await settle(); await settle(); await settle();
  assert.equal(rowOf(host, 's').querySelector('.channel-msg').textContent, '“Chan s” isn’t playing.');
});

test('a channel that starts playing gets its Stop on the next look, in place', { skip }, async () => {
  const state = { channels: [chan('c')] };
  server(state);
  const { host, refresh } = await mount({ all: true, keep: true });
  const sp = stopOf(host, 'c');
  assert.equal(sp.hidden, true);
  Object.assign(state.channels[0], { running: true, listeners: 1, now_playing: 'X - Y', since: 1_700_000_000 });
  await refresh();
  assert.equal(stopOf(host, 'c'), sp);
  assert.equal(sp.hidden, false);
});

test('an armed Stop of a channel that stopped by itself is disarmed', { skip }, async () => {
  const state = { channels: [chan('d', { running: true, listeners: 1 })] };
  const calls = server(state);
  const { host, refresh } = await mount({ all: true, keep: true });
  const sp = stopOf(host, 'd');
  sp.click();
  assert.equal(shown(sp), 'Confirm stop');
  assert.equal(sp.getAttribute('aria-label'), 'Confirm stop — Chan ' + sp.closest('.channel-row').dataset.channel);
  Object.assign(state.channels[0], { running: false, listeners: 0 });
  await refresh();
  assert.equal(sp.hidden, true);
  assert.equal(shown(sp), 'Stop');
  assert.equal(sp.getAttribute('aria-label'), 'Stop — Chan ' + sp.closest('.channel-row').dataset.channel);
  NOW += 1000;
  sp.click();                                                    // (re-arms; never POSTs at once)
  assert.equal(calls.filter((c) => c.startsWith('POST')).length, 0);
});

test('keep: the admins\' list shows with no channels; the own list has no Stop', { skip }, async () => {
  server({ channels: [], enabled: false });
  let { host } = await mount({ all: true, keep: true });
  assert.equal(host.hidden, false);
  assert.ok(host.querySelectorAll('div').some((d) => d.textContent === 'No channels yet.' && !d.hidden));
  ({ host } = await mount({ all: true }));
  assert.equal(host.hidden, true);                               // (without keep: hidden)
  server({ channels: [chan('e', { running: true, listeners: 1 })] });
  ({ host } = await mount({}));
  assert.equal(rowOf(host, 'e').querySelector('.channel-stop'), null);
});

test('sinceLabel: the time today, the date before', () => {
  const t = new Date(2026, 11, 11, 14, 5).getTime();
  assert.match(sinceLabel(t / 1000, t + 3600e3), /^since \d{1,2}[:.]\d{2}/);
  assert.match(sinceLabel(t / 1000, t + 3 * 86400e3), /^since .*Dec.*, /);
  assert.equal(sinceLabel(null), '');
});
