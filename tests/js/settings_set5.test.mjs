// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Settings, the fifth round: another account signing in on the same page,
// where a link lands (and what it focuses), Back while Settings is open, the
// help text that must not hide a warning, the search's names, and the
// narrow-window CSS.  auth.js ``[auth-user-change]`` / ``[auth-replay]`` and
// admin.js ``[settings-landing]`` run as is with stubs; the rest reads the
// source.
//
// Run: node --test tests/js/settings_set5.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend');
const read = (f) => readFileSync(resolve(ROOT, f), 'utf8');
const AUTH = read('js/auth.js');
const AD = read('js/admin.js');
const region = (src, name) => {
  const m = src.match(new RegExp(`// \\[${name}:begin\\][^\\n]*\\n([\\s\\S]*?)// \\[${name}:end\\]`));
  if (!m) throw new Error(`${name} region not found`);
  return m[1];
};
const fnBody = (src, head) => {
  const a = src.indexOf(head);
  assert.ok(a >= 0, head);
  let depth = 0;
  // (the body's brace: after the parameters, which may hold a { … } of their own)
  const open = head.trimEnd().endsWith('{') ? a + head.trimEnd().length - 1 : src.indexOf(') {', a) + 2;
  for (let i = open; i < src.length; i++) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}' && --depth === 0) return src.slice(a, i + 1);
  }
  throw new Error(`unbalanced: ${head}`);
};

// ── auth.js: another account signing in ─────────────────────────────────────

function userChange() {
  const events = [];
  const document = { dispatchEvent: (e) => { events.push(e); return true; } };
  class CustomEvent { constructor(type, init) { this.type = type; this.detail = init && init.detail; } }
  const api = new Function('document', 'CustomEvent', 'console', `
    ${region(AUTH, 'auth-user-change')}
    return { note: _noteUser, key: () => _lastUserKey };
  `)(document, CustomEvent, console);
  return { ...api, events };
}

test('sb:user-changed: only when another account (or role) signs in, never at the first sign-in', () => {
  const u = userChange();
  u.note({ username: 'anna', role: 'admin' });                 // the boot's sign-in
  u.note(null);                                                // a session that ended
  u.note({ username: 'anna', role: 'admin' });                 // the same account again
  assert.equal(u.events.length, 0);
  u.note({ username: 'bert', role: 'edit' });                  // the re-auth card: another account
  assert.deepEqual(u.events.map((e) => [e.type, e.detail.user.username]), [['sb:user-changed', 'bert']]);
  u.note({ username: 'bert', role: 'admin' });                 // promoted meanwhile: drawn anew too
  assert.equal(u.events.length, 2);
  // every place that sets the signed-in user goes through the chip, which notes it
  assert.match(fnBody(AUTH, 'function _syncUserChip() {'), /^function _syncUserChip\(\) \{\n  _noteUser\(STATE\.user\);/);
});

function interceptor({ signIn, switchWhileSent = null }) {
  const sent = [];
  const replies = [{ status: 401 }, { status: 200 }];
  let key = 'anna\u0000admin';
  let prompts = 0;
  const window = { fetch: async (input) => {
    sent.push(input);
    if (switchWhileSent && sent.length === 1) key = switchWhileSent;   // (signed in meanwhile)
    return replies.shift() || { status: 200 };
  } };
  window.fetch.bind = () => window.fetch;
  const env = {
    window,
    _isAuthRoute: () => false,
    _promptReauth: async () => { prompts++; key = signIn; },
  };
  new Function('env', `
    let { window, _isAuthRoute, _promptReauth } = env;
    const _keyNow = env.key;
    ${region(AUTH, 'auth-replay').replace(/_lastUserKey/g, 'env.key()')}
  `)({ ...env, key: () => key });
  return { fetch: window.fetch, sent, prompts: () => prompts };
}

test('a request a session ended under is sent again only for the same account', async () => {
  const same = interceptor({ signIn: 'anna\u0000admin' });
  assert.equal((await same.fetch('/api/admin/stats')).status, 200, 'the same account: sent again');
  assert.equal(same.sent.length, 2);
  const other = interceptor({ signIn: 'bert\u0000edit' });
  const r = await other.fetch('/api/admin/settings', { method: 'PUT' });
  assert.equal(r.status, 401, 'another account: the caller gets the 401');
  assert.equal(other.sent.length, 1, 'never sent as the new account');
  // a request still on its way when another account signs in: its 401 is the
  // old session's — no sign-in card, not sent again
  const late = interceptor({ signIn: 'carl\u0000admin', switchWhileSent: 'bert\u0000edit' });
  const r2 = await late.fetch('/api/admin/settings', { method: 'PUT' });
  assert.equal(r2.status, 401);
  assert.equal(late.prompts(), 0, 'no card over the new session');
  assert.equal(late.sent.length, 1);
});

// ── admin.js: Settings drawn for the old account ────────────────────────────

test('another account signing in closes Settings, drops what was typed, and draws the pages anew', () => {
  assert.match(AD, /document\.addEventListener\('sb:user-changed', \(\) => _resetForUser\(\)\);/);
  const reset = fnBody(AD, 'function _resetForUser() {');
  // (an unsaved edit belongs to the old account: put back, never saved)
  assert.match(reset, /_dropSystemRowEdits\(\);/);
  assert.match(reset, /if \(_isOpen\) \{\s*_closeNow\(\);/);
  assert.doesNotMatch(reset, /_saveForm|_flushSystemRows|\bclose\(\)/, 'no save, no close() (which saves typed rows)');
  assert.match(reset, /_page = null;/);
  // the account's own lists are read again for the new account, open or not
  for (const re of [/'sb:shares-changed'/, /'sb:channels-changed'/, /_apiKeyRefreshers\.forEach/, /_clearRevealedSecrets\(\)/]) {
    assert.match(reset, re);
  }
  assert.match(reset, /for \(const key of _forms\.dirtyKeys\(\)\) _forms\.restore\(key\);/);
  assert.match(reset, /getElementById\('users-new-form'\)\?\.reset\(\);/);
  assert.match(reset, /_closePasswordDialog\(null\)/);
  assert.match(reset, /_stopLogAutoRefresh\(\);/);
  // Account says who is signed in each time it shows (not once, at load)
  const paint = fnBody(AD, 'function _paintAccount() {');
  assert.match(paint, /getElementById\('my-account-info'\)/);
  assert.match(paint, /getElementById\('subsonic-username'\)[\s\S]*?usr\.textContent = u\.username;/);
  assert.match(AD, /account: \(\) => \{[\s\S]{0,200}'sb:shares-changed'[\s\S]{0,120}'sb:channels-changed'/);
  // open() checks too (a change it did not hear about)
  const open = fnBody(AD, 'async function open(opts) {');
  assert.match(open, /if \(_drawnFor && _drawnFor !== _userKey\(Auth\.user\)\) _resetForUser\(\);\s*_drawnFor = _userKey\(Auth\.user\);/);
  // a typed system row goes back to the saved value
  const drop = fnBody(AD, 'function _dropSystemRowEdits() {');
  assert.match(drop, /el\.checked = el\.dataset\.saved === 'true'; else el\.value = el\.dataset\.saved;/);
});

test('the admin pages a non-admin did not get come back, in place, for an admin', () => {
  const role = fnBody(AD, 'function _applyRole() {');
  assert.match(role, /_pruned\.push\(\[el, el\.parentNode, el\.nextSibling\]\);\s*el\.remove\(\);/);
  assert.match(role, /\} else if \(admin && _rolePruned\) \{\s*_rolePruned = false;\s*while \(_pruned\.length\) \{\s*const \[el, parent, next\] = _pruned\.pop\(\);\s*parent\.insertBefore\(el, next && next\.parentNode === parent \? next : null\);/);
  assert.match(role, /if \(!_forms\.has\(k\)\) _forms\.register\(k, spec, \{ baseline: k !== 'sso' \}\);/);

  // the put-back order: taken in order, put back last-first → the original order
  const parent = { kids: [] };
  const mk = (n) => ({ n, parentNode: null, get nextSibling() { const i = parent.kids.indexOf(this); return parent.kids[i + 1] || null; },
    remove() { parent.kids.splice(parent.kids.indexOf(this), 1); this.parentNode = null; } });
  const nodes = ['a', 'b', 'c', 'd', 'e'].map(mk);
  for (const x of nodes) { parent.kids.push(x); x.parentNode = parent; }
  parent.insertBefore = (el, next) => {
    const i = next ? parent.kids.indexOf(next) : parent.kids.length;
    parent.kids.splice(i, 0, el); el.parentNode = parent;
  };
  const pruned = [];
  for (const x of [nodes[1], nodes[2], nodes[4]]) { pruned.push([x, x.parentNode, x.nextSibling]); x.remove(); }
  assert.deepEqual(parent.kids.map((x) => x.n), ['a', 'd']);
  while (pruned.length) {
    const [el, p, next] = pruned.pop();
    p.insertBefore(el, next && next.parentNode === p ? next : null);
  }
  assert.deepEqual(parent.kids.map((x) => x.n), ['a', 'b', 'c', 'd', 'e']);
});

test('_applyRole run as is: a non-admin, then an admin — the admin rail groups come back shown', () => {
  // a stub page: one parent holding the You pane, an admin rail group (hidden in
  // the HTML until an admin opens), an admin pane and its rail item, the diagrams row
  const P = { kids: [] };
  const node = (name, { adminOnly = false, group = false, hidden = false } = {}) => ({
    name, adminOnly, group, hidden, parentNode: null,
    get nextSibling() { const i = P.kids.indexOf(this); return i < 0 ? null : P.kids[i + 1] || null; },
    remove() { P.kids.splice(P.kids.indexOf(this), 1); this.parentNode = null; },
    closest() { return this.li || null; },
  });
  P.insertBefore = (el, next) => {
    const i = next ? P.kids.indexOf(next) : P.kids.length;
    P.kids.splice(i < 0 ? P.kids.length : i, 0, el); el.parentNode = P;
  };
  const you = node('tab-playback');
  const group = node('group-server', { adminOnly: true, group: true, hidden: true });
  const li = node('li-log');
  const btn = node('btn-log'); btn.li = li;
  const pane = node('tab-log');
  const viz = node('setting-viz-admin-row', { adminOnly: true, hidden: true });
  for (const n of [you, group, li, pane, viz]) P.insertBefore(n, null);
  const attached = () => P.kids;
  const document = {
    querySelectorAll: (sel) => sel.includes('settings-rail-group') ? attached().filter((n) => n.group)
      : sel.includes('settings-admin-only') ? attached().filter((n) => n.adminOnly) : [],
    getElementById: (id) => attached().find((n) => n.name === id) || null,
  };
  let admin = false;
  const forms = { forms: new Map([['sid', { spec: { tab: 'tab-renderers' } }]]), unregister(k) { this.forms.delete(k); },
    has(k) { return this.forms.has(k); }, register(k, spec) { this.forms.set(k, { spec }); } };
  const apply = new Function('env', `
    const { document, _forms, _FORM_SPECS, PAGES, YOU_PAGES, pageOf } = env;
    const _isAdminUser = () => env.admin();
    const _paneEl = (p) => (p === 'log' ? env.pane : null);
    const _railButton = (p) => (p === 'log' ? env.btn : null);
    const _buildPicker = () => {};
    let _rolePruned = false;
    const _pruned = [];
    ${fnBody(AD, 'function _applyRole() {')}
    return _applyRole;
  `)({ document, _forms: forms, _FORM_SPECS: { sid: { tab: 'tab-renderers' } }, PAGES: [['playback', 'you'], ['log', 'server']],
    YOU_PAGES: new Set(['playback']), pageOf: (t) => t && t.replace(/^tab-/, ''), admin: () => admin, pane, btn });
  apply();                                         // a non-admin opens
  assert.deepEqual(P.kids.map((n) => n.name), ['tab-playback']);
  assert.equal(forms.has('sid'), false);
  admin = true;
  apply();                                         // an admin signs in on the card and opens
  assert.deepEqual(P.kids.map((n) => n.name), ['tab-playback', 'group-server', 'li-log', 'tab-log', 'setting-viz-admin-row']);
  assert.equal(group.hidden, false, 'the admin rail group shows at the first open');
  assert.equal(viz.hidden, false);
  assert.equal(forms.has('sid'), true);
});

// ── admin.js: where a link lands ─────────────────────────────────────────────

// A tiny element: enough selector matching for _landingFocus's selectors.
class El {
  constructor(tag, attrs = {}, kids = [], { shown = true } = {}) {
    this.tagName = tag.toUpperCase();
    this.attrs = { ...attrs };
    this.kids = kids;
    for (const k of kids) k.parent = this;
    this._shown = shown;
    this.classList = { add: (c) => { this.attrs.class = `${this.attrs.class || ''} ${c}`.trim(); } };
    this.disabled = !!attrs.disabled;
    this.origin = attrs.origin || null;
  }
  get offsetParent() { return this._shown ? {} : null; }
  closest(sel) { for (let e = this; e; e = e.parent) if (e.matches(sel)) return e; return null; }
  contains(o) { for (let e = o; e; e = e.parent) if (e === this) return true; return false; }
  getClientRects() { return this._shown ? [{}] : []; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  _one(sel) {
    sel = sel.trim();
    let m;
    const nots = [];
    sel = sel.replace(/:not\(([^()]*)\)/g, (_, x) => { nots.push(x); return ''; });
    for (const n of nots) if (this._one(n)) return false;
    if ((m = /^([a-z0-9]*)((?:\[[^\]]+\]|\.[\w-]+)*)$/i.exec(sel)) === null) throw new Error(`selector ${sel}`);
    if (m[1] && m[1].toUpperCase() !== this.tagName) return false;
    for (const part of m[2].match(/\[[^\]]+\]|\.[\w-]+/g) || []) {
      if (part.startsWith('.')) { if (!(this.attrs.class || '').split(/\s+/).includes(part.slice(1))) return false; continue; }
      const [, k, v] = /^\[([\w-]+)(?:="([^"]*)")?\]$/.exec(part);
      if (!(k in this.attrs)) return false;
      if (v !== undefined && this.attrs[k] !== v) return false;
    }
    return true;
  }
  matches(sel) {
    const parts = [];
    let depth = 0, cur = '';
    for (const ch of sel) {
      if (ch === '(') depth++;
      if (ch === ')') depth--;
      if (ch === ',' && !depth) { parts.push(cur); cur = ''; } else cur += ch;
    }
    parts.push(cur);
    return parts.some((p) => this._one(p));
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  querySelectorAll(sel) {
    const out = [];
    const walk = (e) => { for (const k of e.kids) { if (k.matches(sel)) out.push(k); walk(k); } };
    walk(this);
    return out;
  }
}
let _lf = null;
const landingFocus = (el) => (_lf ||= new Function('location', `
  ${region(AD, 'settings-landing')}
  return _landingFocus;
`)({ origin: 'http://sb.test' }))(el);

test('a section anchor lands on its first setting — never "More" or a link out — else its heading', () => {
  // Services › Cast: its heading, a help's More, then the setting
  const more = new El('button', { class: 'setting-more' });
  const field = new El('input', { id: 'cast-link-max', type: 'number' });
  const cast = new El('div', { id: 'cast-settings-section', class: 'admin-section' },
    [new El('h3'), new El('p', {}, [more]), new El('input', { type: 'hidden' }), field]);
  assert.equal(landingFocus(cast), field);
  // Renderers › HVSC: an external link before the first choice
  const ext = new El('a', { href: 'https://www.hvsc.de/', origin: 'https://www.hvsc.de' });
  const radio = new El('input', { type: 'radio', id: 'hvsc-source-local' });
  assert.equal(landingFocus(new El('div', {}, [new El('h3', {}, [ext]), radio])), radio);
  // a hidden or disabled control is skipped
  const off = new El('select', { disabled: true });
  const hidden = new El('input', {}, [], { shown: false });
  const ok = new El('button', { id: 'go' });
  assert.equal(landingFocus(new El('div', {}, [off, hidden, ok])), ok);
  // no setting at all: its heading, made focusable and marked to show the focus
  const h = new El('h3');
  const box = new El('div', {}, [h, new El('p', {}, [new El('button', { class: 'setting-more' })])]);
  assert.equal(landingFocus(box), h);
  assert.equal(h.getAttribute('tabindex'), '-1');
  assert.match(h.getAttribute('class'), /settings-landing/);
  // a control or a heading named itself is focused as is
  assert.equal(landingFocus(field), field);
  const listHead = new El('div', { role: 'heading', id: 'my-shares-title' });
  assert.equal(landingFocus(listHead), listHead);
  assert.equal(listHead.getAttribute('tabindex'), '-1');
  // a Settings link in a help text is not a setting (Sign-in's "Settings › Account")
  const link = new El('button', { class: 'settings-link' });
  const base = new El('input', { id: 'sso-base' });
  assert.equal(landingFocus(new El('div', {}, [new El('p', {}, [link]), base])), base);
  // a list's row actions are not the section's setting (Services › Channels: its heading)
  const chH = new El('h3');
  const copy = new El('button', { class: 'chan-copy' });
  const channels = new El('div', { id: 'system-channels-section', tabindex: '-1' },
    [chH, new El('div', { role: 'list' }, [new El('div', { role: 'listitem' }, [copy])])]);
  assert.equal(landingFocus(channels), chH);
  // a fold: its summary, drawn or not (the same landing cold and warm)
  const sum = new El('summary');
  assert.equal(landingFocus(new El('details', { id: 'sso-section' }, [sum])), sum);
  assert.equal(landingFocus(new El('details', { id: 'sso-section' }, [sum, new El('input', { id: 'sso-base' })])), sum);
});

test('a tall section scrolls to its start, and the focused control is kept on screen', () => {
  const scroll = fnBody(AD, 'function _scrollToLanding(row, focusEl) {');
  assert.match(scroll, /const tall = !!body && row\.getBoundingClientRect\(\)\.height > body\.clientHeight \* 0\.8;/);
  assert.match(scroll, /scrollIntoScroller\(row, \{ block: tall \? 'start' : 'center' \}\);/);
  assert.match(scroll, /if \(focusEl && focusEl !== row\) scrollIntoScroller\(focusEl, \{ block: 'nearest' \}\);/);
  const go = fnBody(AD, 'function _goAnchor(anchor');
  assert.match(go, /const focusEl = _landingFocus\(el\);\s*_scrollToLanding\(row, focusEl\);/);
  assert.doesNotMatch(go, /scrollIntoScroller\(row, \{ block: 'center' \}\)/);
  // (kept in view while the page grows: the focused control too)
  const keep = fnBody(AD, 'function _keepInView(');
  assert.match(keep, /if \(\(!tall && \(r\.top < b\.top \|\| r\.bottom > b\.bottom\)\) \|\| f\.top < b\.top \|\| f\.bottom > b\.bottom\) _scrollToLanding\(row, focusEl\);/);
  assert.match(keep, /adminPanel\?\.addEventListener\('keydown', stop, \{ once: true \}\);/);
});

test('an anchor hidden while empty lands on its page heading; a section shown only in some setups says why', () => {
  const go = fnBody(AD, 'function _goAnchor(anchor');
  assert.match(go, /const fb = fallback \? document\.getElementById\(fallback\)\s*: \(el && mine \? el\.closest\('\.admin-tab-pane'\)\?\.querySelector\('\.settings-page-title'\) : null\);/);
  assert.match(go, /el\.closest\('\[data-hidden-why\]'\) : null;\s*if \(box && box\.dataset\.none === '1'\) Toast\.info\?\.\(box\.dataset\.hiddenWhy\);/);
  assert.equal((AD.match(/section\.dataset\.none = /g) || []).length, 2, 'FTP pools and auto-refresh say when they read none');
  const html = read('index.html');
  assert.match(html, /id="admin-ftp-pool-section" style="display:none"\s*data-hidden-why="[^"]+"/);
  assert.match(html, /id="admin-freshness-section" style="display:none"\s*data-hidden-why="[^"]+"/);
  // the dialogs' links name the lists' headings
  assert.match(read('js/share_dialog.js'), /anchor: 'my-shares-title'/);
  assert.match(read('js/channels.js'), /anchor: 'my-channels-title'/);
  // the focus shows on a heading a link landed on
  assert.match(read('css/settings-styles.css'), /#admin-panel \.settings-landing:focus \{\s*outline: 2px solid var\(--accent\);/);
});

// ── Back ─────────────────────────────────────────────────────────────────────

test('Back while Settings is open closes it through close() (the unsaved question) and never opens it', () => {
  const at = AD.indexOf("window.addEventListener('popstate', () => {");
  assert.ok(at > 0);
  const body = fnBody(AD.slice(at), "window.addEventListener('popstate', () => {");
  assert.match(body, /if \(!_isOpen\) return;/);
  assert.match(body, /close\(\);\s*if \(_isOpen\) _setAddress\(_page\);/);
  assert.doesNotMatch(body, /\bopen\(|_showPage|_navigate|_closeNow/);
  // library.js's Back keeps its view while Settings is open over it
  const lib = read('js/library.js');
  assert.match(lib, /history\.pushState\(\{ sbBrowse: true \}, '', urlWithoutSettings\(\)\); \} catch \(_\) \{\}\s*\/\/ [^\n]*\n\s*if \(window\.__sbSettingsOpen\?\.\(\)\) return;\s*fn\(\);/);
  assert.match(AD, /window\.__sbSettingsOpen = \(\) => _isOpen;/);
});

// ── Words ────────────────────────────────────────────────────────────────────

test('the sign-in help shows its account-takeover warning before "More"', async () => {
  const { splitHelp } = await import('../../soniqboom/frontend/js/settings_rows.js');
  const src = read('js/sso_settings.js');
  const m = /_check\('sso-o-linkname', [^,]+, o\.link_by_username, '([^']+)'\)/.exec(src);
  assert.ok(m);
  const { first } = splitHelp(m[1]);
  assert.match(first, /take over a matching account/);
  assert.match(m[1], /Off by default\./);
  // the trusted proxies: never a Docker gateway (anyone could sign in as anyone) — before "More" too
  const t = /_field\('sso-p-trusted', [^{]+\{[^}]*tip: '([^']+)' \}\)/.exec(src);
  assert.ok(t);
  assert.match(splitHelp(t[1]).first, /never a Docker gateway/);
});

test('the search names the sections as their headings read; Accounts lands on its heading', async () => {
  const { MANIFEST } = await import('../../soniqboom/frontend/js/settings_search.js');
  const fresh = MANIFEST.find((e) => e.id === 'admin-freshness-section');
  assert.equal(fresh.label, 'Auto-refresh (remote shares)');
  const html = read('index.html');
  assert.match(html, /<h3>Auto-refresh \(remote shares\)<\/h3>/);
  assert.match(html, /<h3>FTP connection pools<\/h3>/);
  assert.ok(MANIFEST.some((e) => e.id === 'users-list-title' && e.page === 'users'));
  assert.ok(!MANIFEST.some((e) => e.id === 'users-list'), 'not the list: its first control is a role');
  assert.match(html, /<h3 id="users-list-title">Accounts<\/h3>/);
});

test('sentence-case headings, "›" in Settings paths, no Settings path inside a link', () => {
  const html = read('index.html');
  const tpl = html.slice(html.indexOf('id="admin-panel-tpl"'), html.indexOf('</template>', html.indexOf('id="admin-panel-tpl"')));
  const heads = [...tpl.matchAll(/<h[2-4][^>]*>([^<]+)/g)].map((m) => m[1].trim()).filter(Boolean);
  // (two capitals in a row of words: a Title Case heading; names and acronyms aside)
  const title = heads.filter((h) => /\b[A-Z][a-z]+ [A-Z][a-z]+/.test(h)
    && !/^(HVSC SID|Song database|Subsonic \/ OpenSubsonic|Scene (groups|origin)|SID duration|MIDI synths|IGDB|Cast)/.test(h));
  assert.deepEqual(title, []);
  assert.doesNotMatch(html.replace(/<!--[\s\S]*?-->/g, ''), /Renderers &rarr;|Settings &rarr;/);
  // the HVSC card is a link: its Settings path sits in the paragraph above it
  const card = html.slice(html.indexOf('href="https://www.hvsc.de/"\n'), html.indexOf('</a>', html.indexOf('href="https://www.hvsc.de/"\n')));
  assert.doesNotMatch(card, /Settings/);
  assert.match(html, /<span class="settings-path" data-settings-page="renderers" data-settings-anchor="hvsc">Settings › Renderers › HVSC SID database<\/span>/);
  assert.match(read('js/app.js'), /const _BADGE_TITLE = 'Open Settings › Music folders';/);
});

// ── Narrow windows (WCAG 1.4.10) ─────────────────────────────────────────────

test('the add-folder row wraps; renderer names wrap; a drop-down is not sideways overflow', () => {
  const css = read('css/app.css');
  assert.match(css, /\.admin-add-row \{\s*display: flex;\s*flex-wrap: wrap;/);
  assert.match(css, /\.admin-add-row > input \{ flex: 1 1 160px; min-width: 0; \}/);
  const name = /\.renderer-name \{([^}]*)\}/.exec(css)[1];
  assert.match(name, /white-space: normal;/);
  assert.doesNotMatch(name, /overflow: hidden|nowrap/);
  assert.match(read('css/settings-styles.css'), /#admin-panel select:not\(\[multiple\]\):not\(\[size\]\) \{ overflow: hidden; \}/);
});

test('the service worker precaches the Settings modules the page imports at once', () => {
  const sw = read('sw.js');
  const list = /const SHELL_PRECACHE = (\[[\s\S]*?\]);/.exec(sw)[1];
  assert.match(list, /'\/assets\/js\/settings_link\.js'/);
  assert.match(list, /'\/assets\/js\/settings_open\.js'/);
  // (settings_search.js: only admin.js, loaded on first use, imports it)
  assert.doesNotMatch(list, /settings_search\.js/);
});
