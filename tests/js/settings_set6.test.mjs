// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Settings, the sixth round: another tab of the browser signing in as someone
// else (auth.js ``[auth-cross-tab]``, run as is with stubs), the Settings
// address when the page already had a hash (settings_link.js; admin.js
// ``_setAddress`` / ``_clearAddress`` run as is), the Retro focus ring
// (settings-styles.css) and the first sentence of each row's help.
//
// Run: node --test tests/js/settings_set6.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const FE = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend');
const read = (f) => readFileSync(resolve(FE, f), 'utf8');
const L = await import(resolve(FE, 'js/settings_link.js'));
const { splitHelp } = await import(resolve(FE, 'js/settings_rows.js'));
const AUTH = read('js/auth.js');
const AD = read('js/admin.js');
const CSS = read('css/settings-styles.css');
const HTML = read('index.html');
const SSO = read('js/sso_settings.js');

const region = (src, name) => {
  const m = src.match(new RegExp(`// \\[${name}:begin\\][^\\n]*\\n([\\s\\S]*?)// \\[${name}:end\\]`));
  if (!m) throw new Error(`${name} region not found`);
  return m[1];
};
const fnBody = (src, head) => {
  const a = src.indexOf(head);
  assert.ok(a >= 0, head);
  let depth = 0;
  for (let i = src.indexOf('{', a + head.length - 1); i < src.length; i++) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}' && --depth === 0) return src.slice(a, i + 1);
  }
  throw new Error(`unbalanced: ${head}`);
};

// ── The address: one hash ───────────────────────────────────────────────────

test('urlWithSettings puts the Settings address in place of the hash; urlWithoutSettings puts it back', () => {
  const at = (hash) => ({ pathname: '/', search: '?q=1', hash });
  assert.equal(L.urlWithSettings('log', null, at('#top')), '/?q=1#settings/log');
  assert.equal(L.urlWithSettings('renderers', 'hvsc', at('')), '/?q=1#settings/renderers/hvsc');
  // the hash it takes the place of, kept across page changes while open
  assert.equal(L.hashBefore(at('#top')), '#top');
  assert.equal(L.hashBefore(at('#settings/log'), '#top'), '#top');
  assert.equal(L.hashBefore(at('#settings/log')), '');
  assert.equal(L.hashBefore(at('')), '');
  // (never a second '#', never a Settings address, never a bare '#')
  assert.equal(L.hashBefore(at('#top#settings/log')), '');
  assert.equal(L.hashBefore(at('#settings/log'), '#settings/storage'), '');
  assert.equal(L.hashBefore(at('#')), '');
  assert.equal(L.urlWithoutSettings(at('#settings/log'), '#top'), '/?q=1#top');
  assert.equal(L.urlWithoutSettings(at('#settings/log')), '/?q=1');
  assert.equal(L.urlWithoutSettings(at('#settings/log'), '#a#b'), '/?q=1');
  // a hash that is not Settings' stays as it is (library.js's pushes)
  assert.equal(L.urlWithoutSettings(at('#album/3'), '#top'), '/?q=1#album/3');
});

function addressHarness(startHash) {
  const loc = { pathname: '/', search: '', hash: startHash };
  const urls = [];
  const history = {
    state: null,
    replaceState(_s, _t, url) {
      urls.push(url);
      const i = url.indexOf('#');
      loc.hash = i < 0 ? '' : url.slice(i);
    },
  };
  const clear = fnBody(AD, 'function _clearAddress() {');
  const src = AD.slice(AD.indexOf('let _hashBefore'), AD.indexOf(clear) + clear.length);
  const api = new Function('location', 'history', 'urlWithSettings', 'urlWithoutSettings', 'hashBefore', 'isSettingsHash', `
    // (the global functions read globalThis.location: this harness's)
    ${src}
    return { set: _setAddress, clear: _clearAddress };
  `)(loc, history,
    (p, a) => L.urlWithSettings(p, a, loc), L.urlWithoutSettings, L.hashBefore, L.isSettingsHash);
  return { ...api, loc, urls };
}

test('admin.js: open with #top, walk two pages, close → #top again (one hash throughout)', () => {
  const h = addressHarness('#top');
  h.set('music-folders');
  assert.equal(h.loc.hash, '#settings/music-folders');
  h.set('log');
  h.set('renderers', 'hvsc');
  assert.equal(h.loc.hash, '#settings/renderers/hvsc');
  h.clear();
  assert.equal(h.loc.hash, '#top');
  for (const u of h.urls) assert.equal(u.split('#').length <= 2, true, u);
  // a second open of the same page: #top again, not a stale one
  h.set('log'); h.clear();
  assert.equal(h.loc.hash, '#top');
  // opened from #settings/log (a link): closing leaves no hash
  const d = addressHarness('#settings/log');
  d.set('log'); d.clear();
  assert.equal(d.loc.hash, '');
  assert.match(AD, /history\.replaceState\(history\.state, '', urlWithSettings\(page, anchor\)\)/);
  assert.match(AD, /urlWithoutSettings\(location, restore\)/);
});

// ── auth.js: another tab signs in ──────────────────────────────────────────

function crossTab({ signedIn = true, user = { username: 'anna', role: 'admin' }, card = false } = {}) {
  const env = {
    now: 100000, vis: 'visible', card: { hidden: !card }, fetches: 0, prompts: 0, chips: [], cleared: 0,
    resolved: [], answer: { status: 200, user: { username: 'anna', role: 'admin' } }, stored: [],
    docHandlers: {}, winHandlers: {}, timers: [],
  };
  const STATE = { user, _readyResolve: card ? (u) => env.resolved.push(u.username) : null };
  const document = {
    get visibilityState() { return env.vis; },
    getElementById: (id) => (id === 'auth-overlay'
      ? { classList: { contains: (c) => (c === 'hidden' ? env.card.hidden : false) } } : null),
    addEventListener: (t, fn) => { env.docHandlers[t] = fn; },
  };
  const window = { addEventListener: (t, fn) => { env.winHandlers[t] = fn; } };
  const localStorage = { setItem: (k, v) => env.stored.push([k, v]) };
  let pending = null;
  const fetch = (url) => {
    env.fetches++;
    assert.equal(url, '/api/auth/me');
    const a = env.answer;
    const res = { status: a.status, ok: a.status >= 200 && a.status < 300, json: async () => ({ user: a.user }) };
    if (env.hold) return new Promise((r) => { pending = () => r(res); });
    return Promise.resolve(res);
  };
  const location = { reload: () => { env.reloads = (env.reloads || 0) + 1; } };
  const api = new Function('env', 'STATE', 'document', 'window', 'localStorage', 'fetch', 'Date', 'setTimeout', 'location', `
    let _signedInOnce = ${signedIn}, _reauthInFlight = null, _lastUserKey = null;
    const _promptReauth = () => { env.prompts++; };
    const _syncUserChip = () => { env.chips.push(STATE.user && STATE.user.username); };
    const _clearPassword = () => { env.cleared++; };
    const _hide = () => { env.card.hidden = true; _signedInOnce = true; };
    ${region(AUTH, 'auth-cross-tab')}
    return { check: _crossCheck, signal: _crossSignal, reauth: (v) => { _reauthInFlight = v; },
             signIn: (k) => { _lastUserKey = k; } };
  `)(env, STATE, document, window, localStorage, fetch, { now: () => env.now },
    (fn) => { env.timers.push(fn); }, location);
  const settle = () => new Promise((r) => setImmediate(r));
  const show = async () => { env.vis = 'visible'; env.docHandlers.visibilitychange(); await settle(); await settle(); };
  const hide = () => { env.vis = 'hidden'; env.docHandlers.visibilitychange(); };
  const storage = async (key = 'sb_auth_signal') => { env.winHandlers.storage({ key }); await settle(); await settle(); };
  return { env, STATE, api, show, hide, storage, settle, release: () => pending && pending() };
}

test('coming into view: another account → the user-change path; the same one → nothing', async () => {
  const t = crossTab();
  await t.show();
  assert.equal(t.env.fetches, 1);
  assert.deepEqual(t.env.chips, [], 'the same account: no change');
  t.env.now += 6000;
  t.env.answer = { status: 200, user: { username: 'bert', role: 'edit' } };
  t.hide();
  await t.settle(); await t.settle();
  assert.equal(t.env.fetches, 1, 'going out of view asks nothing');
  await t.show();
  assert.equal(t.env.fetches, 2);
  assert.equal(t.STATE.user.username, 'bert');
  assert.deepEqual(t.env.chips, ['bert'], 'through _syncUserChip (→ _noteUser → sb:user-changed)');
  // the chip path is the one the re-auth card takes
  assert.match(fnBody(AUTH, 'function _syncUserChip() {'), /_noteUser\(STATE\.user\);/);
});

test('coming into view is throttled; a signal from another tab is not', async () => {
  const t = crossTab();
  await t.show();
  t.env.now += 1000;
  await t.show();
  assert.equal(t.env.fetches, 1, 'within 5 s: not asked again');
  t.env.answer = { status: 200, user: { username: 'bert', role: 'edit' } };
  await t.storage();
  assert.equal(t.env.fetches, 2, 'another tab signed in: asked at once');
  assert.equal(t.STATE.user.username, 'bert');
  await t.storage('sb_theme');
  assert.equal(t.env.fetches, 2, 'other keys: nothing');
  // a signal while hidden: asked when it shows, throttle or not
  t.hide();
  await t.storage();
  assert.equal(t.env.fetches, 2, 'hidden: not asked yet');
  t.env.now += 100;
  await t.show();
  assert.equal(t.env.fetches, 3);
});

test('a signal while a check is on its way is asked again when it answers', async () => {
  const t = crossTab();
  t.env.hold = true;
  t.env.docHandlers.visibilitychange();
  await t.settle();
  assert.equal(t.env.fetches, 1);
  await t.storage();
  assert.equal(t.env.fetches, 1, 'one request at a time');
  t.env.hold = false;
  t.release();
  await t.settle(); await t.settle();
  assert.equal(t.env.timers.length, 1, 'asked again after');
  t.env.timers[0]();
  await t.settle();
  assert.equal(t.env.fetches, 2);
});

test('401 → the sign-in card (as for any request); the card up and a session there → it closes', async () => {
  const t = crossTab();
  t.env.answer = { status: 401 };
  await t.show();
  assert.equal(t.env.prompts, 1);
  assert.deepEqual(t.env.chips, []);
  // the card is up (here: a re-auth); the other tab signs in
  const c = crossTab({ card: true, user: null });
  c.env.answer = { status: 401 };
  await c.storage();
  assert.equal(c.env.prompts, 0, 'the card stays for a 401');
  assert.equal(c.env.card.hidden, false);
  c.env.answer = { status: 200, user: { username: 'bert', role: 'edit' } };
  await c.storage();
  assert.equal(c.env.card.hidden, true);
  assert.equal(c.STATE.user.username, 'bert');
  assert.deepEqual(c.env.resolved, ['bert'], 'what waited for the card goes on');
  assert.equal(c.env.cleared, 1, 'a password typed into the card is dropped');
});

test('nothing is asked before the first sign-in, nor while a re-auth runs, nor on 503', async () => {
  const t = crossTab({ signedIn: false, user: null });
  await t.show();
  await t.storage();
  assert.equal(t.env.fetches, 0);
  const r = crossTab();
  r.api.reauth(Promise.resolve());
  r.env.answer = { status: 401 };
  await r.show();
  assert.equal(r.env.prompts, 0, 'a re-auth on its way: no second card');
  const s = crossTab();
  s.env.answer = { status: 503 };
  await s.show();
  assert.equal(s.env.prompts, 0);
  assert.deepEqual(s.env.chips, []);
});

test('this tab tells the others after a sign-in, a start-up sign-in and a sign-out; no polling', () => {
  const t = crossTab();
  t.api.signal();
  assert.equal(t.env.stored.length, 1);
  assert.equal(t.env.stored[0][0], 'sb_auth_signal');
  const submit = fnBody(AUTH, 'async function _handleSubmit(e) {');
  assert.match(submit, /_hide\(\);\s*_crossSignal\(\);/);
  assert.match(fnBody(AUTH, 'async function boot() {'), /_signedInOnce = true;\s*_crossSignal\(\);/);
  assert.match(fnBody(AUTH, 'async function logout() {'), /_syncUserChip\(\);\s*_crossSignal\(\);/);
  assert.doesNotMatch(region(AUTH, 'auth-cross-tab'), /setInterval/);
});

// ── The Retro focus ring ────────────────────────────────────────────────────

test('Retro Settings: an off-white / dark ring 2 px off the control, not the blue, not a lamp colour', () => {
  const tok = (theme) => {
    const sel = theme === 'light'
      ? ':root[data-theme="light"][data-ui-style="retro"] #admin-panel {'
      : ':root[data-ui-style="retro"] #admin-panel {\n  --sx-print';
    const block = CSS.slice(CSS.indexOf(sel), CSS.indexOf('}', CSS.indexOf(sel)));
    const v = (n) => (block.match(new RegExp(`${n}:\\s*(#[0-9a-f]{6})`, 'i')) || [])[1];
    return { focus: v('--sx-focus'), lamps: ['--sx-lamp-amber', '--sx-lamp-green', '--sx-lamp-red'].map(v) };
  };
  const dark = tok('dark');
  const light = tok('light');
  assert.equal(dark.focus.toLowerCase(), '#f4f1e8');
  assert.equal(light.focus.toLowerCase(), '#17191c');
  for (const t of [dark, light]) {
    for (const lamp of t.lamps) assert.ok(lamp && lamp.toLowerCase() !== t.focus.toLowerCase());
    assert.notEqual(t.focus.toLowerCase(), '#6bc8f0');
  }
  const ring = /:root\[data-ui-style="retro"\] #admin-panel :focus-visible,\s*:root\[data-ui-style="retro"\] #admin-panel \.settings-landing:focus \{\s*outline: 2px solid var\(--sx-focus\) !important;\s*outline-offset: 2px !important;\s*\}/;
  assert.match(CSS, ring);
  assert.match(CSS, /:root\[data-ui-style="retro"\] #admin-panel \.service-toggle input:focus-visible \+ \.slider \{ outline: 2px solid var\(--sx-focus\); outline-offset: 2px; \}/);
  // Modern keeps the app's ring: no --sx-focus outside the Retro scope
  for (const line of CSS.split('\n').filter((l) => /--sx-focus\)/.test(l) && /[{,]\s*$|\{/.test(l))) {
    assert.match(line, /data-ui-style="retro"/, line);
  }
  assert.doesNotMatch(CSS, /--state-focus/, 'the blue is no longer set inside Retro Settings');
});

// ── Help: the first sentence says what the setting does ─────────────────────

const _unent = (s) => s.replace(/&amp;/g, '&').replace(/&ldquo;/g, '“').replace(/&rdquo;/g, '”')
  .replace(/&rsquo;/g, '’').replace(/&mdash;/g, '—').replace(/&hellip;/g, '…').replace(/&quot;/g, '"')
  .replace(/<[^>]+>/g, '');
const HELPS = [
  ...[...HTML.matchAll(/<p class="setting-desc"[^>]*>([\s\S]*?)<\/p>/g)].map((m) => _unent(m[1])),
  ...[...SSO.matchAll(/tip: '([^']+)'/g)].map((m) => m[1]),
  ...[...SSO.matchAll(/_check\('[^']+', '[^']+', [^,]+, '([^']+)'\)/g)].map((m) => m[1]),
  ...[...AD.matchAll(/<p class="setting-desc">([^<]+)<\/p>/g)].map((m) => _unent(m[1])),
];

test('no help starts with a default, a value legend or a bare pointer', () => {
  assert.ok(HELPS.length >= 70, `${HELPS.length} help texts`);
  const bad = /^(?:Dark is the default|Default \d|Default:|Find under|One line per|Off: |Off by default|Use [\w.]+'s|For a proxy|Off hides|On: |\d|SoundFont:|Auto follows|Bars:|Lower uses|A tune's number|Tracks that don’t play|When a drive or share|The audio tracks of|Scan-pipeline|Decode )/;
  const firsts = HELPS.map((h) => splitHelp(h).first);
  assert.deepEqual(firsts.filter((f) => bad.test(f)), []);
});

test('the warnings stay before "More": account takeover, a Docker gateway, a whole catalogue downloaded', () => {
  const first = (re) => {
    const h = HELPS.find((x) => re.test(x));
    assert.ok(h, String(re));
    return splitHelp(h).first;
  };
  const link = first(/same user name/);
  assert.match(link, /^At the first sign-in, links the account with the same user name to the provider/);
  assert.match(link, /take over a matching account/);
  assert.match(first(/Docker gateway/), /never a Docker gateway/);
  assert.match(first(/download all of it from Modland/), /would download all of it from Modland/);
  assert.match(first(/syncs or caches a whole library for offline use would download all of it\./), /download all of it\.$/);
});

// ── Modern rail: group headings read as headings ────────────────────────────

test('Modern rail headings: dimmer, smaller, lighter, spaced, ≥ 4.5:1 on the rail; Retro untouched', () => {
  const APP = read('css/app.css');
  const rule = (sel) => {
    const i = APP.indexOf(`${sel} {`);
    assert.ok(i >= 0, sel);
    return APP.slice(i, APP.indexOf('}', i));
  };
  const lab = rule(':root:not([data-ui-style="retro"]) .settings-rail-label');
  const ent = rule('.settings-rail .admin-tab');
  const px = (b, p) => Number((b.match(new RegExp(`${p}:\\s*([\\d.]+)px`)) || [])[1]);
  // (2 px smaller at least: Modern's 11 px floor — css/app.css --fs-* — against a 13 px entry)
  assert.ok(px(lab, 'font-size') <= px(ent, 'font-size') - 2 && px(lab, 'font-size') >= 11, 'smaller than an entry');
  assert.match(lab, /font-weight: 400;/);
  assert.match(ent, /font-weight: 500;/);
  assert.match(lab, /letter-spacing: 0\.1\d?em;/);
  const hex = (b) => b.match(/color: (#[0-9a-f]{6});/i)[1];
  const L = (h) => {
    const c = [1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16) / 255)
      .map((v) => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
  };
  const ratio = (a, b) => { const [x, y] = [L(a), L(b)].sort((m, n) => n - m); return (x + 0.05) / (y + 0.05); };
  const dark = hex(lab);
  const light = hex(rule(':root[data-theme="light"]:not([data-ui-style="retro"]) .settings-rail-label'));
  // (the rails' backgrounds as measured: #0e1016 dark, #f2f3f5 light; the entries' --text1)
  assert.ok(ratio(dark, '#0e1016') >= 4.5 && ratio(dark, '#0e1016') < ratio('#a8adb6', '#0e1016'), 'dark: readable, dimmer than an entry');
  assert.ok(ratio(light, '#f2f3f5') >= 4.5 && ratio(light, '#f2f3f5') < ratio('#3a4050', '#f2f3f5'), 'light: readable, dimmer than an entry');
  const grp = rule(':root:not([data-ui-style="retro"]) .settings-rail-group + .settings-rail-group');
  assert.match(grp, /margin-top: 12px;/);
  assert.match(grp, /border-top: 1px solid var\(--border-bright\);/);
  // the compact window keeps both (and its own margins)
  const compact = APP.slice(APP.indexOf('@media (max-height: 720px) {'), APP.indexOf('@container settings (max-width: 759px)'));
  assert.match(compact, /:root:not\(\[data-ui-style="retro"\]\) \.settings-rail-label \{ margin-top: 3px; margin-bottom: 2px; \}/);
  assert.match(compact, /:root:not\(\[data-ui-style="retro"\]\) \.settings-rail-group \+ \.settings-rail-group \{ margin-top: 3px; padding-top: 2px; \}/);
  // Retro: its own heading rule, and none of the Modern ones reach it
  assert.match(CSS, /:root\[data-ui-style="retro"\] #admin-panel \.settings-rail-label \{/);
  for (const m of APP.matchAll(/^[^\n{]*\.settings-rail-(?:label|group)[^\n{]*\{/gm)) {
    if (/^\s*\.settings-rail-label \{/.test(m[0]) || /^\s*\.settings-rail-group \{/.test(m[0])) continue;
    if (/@media|@container/.test(m[0])) continue;
    assert.ok(!/data-ui-style="retro"\]\)?\s/.test(m[0]) || /:not\(\[data-ui-style="retro"\]\)/.test(m[0]), m[0]);
  }
});

test('an answer to a question asked before this tab changed is dropped; a page that never started loads again', async () => {
  // this tab signs in itself while the question is on its way: a late 401 brings no card back
  const t = crossTab();
  t.env.hold = true;
  t.env.answer = { status: 401 };
  t.env.docHandlers.visibilitychange();
  await t.settle();
  t.api.signIn('anna\u0000admin');
  t.release();
  await t.settle(); await t.settle();
  assert.equal(t.env.prompts, 0);
  // the card came up meanwhile (a session ended here): a late 200 doesn't close it
  const c = crossTab();
  c.env.hold = true;
  c.env.answer = { status: 200, user: { username: 'bert', role: 'edit' } };
  c.env.docHandlers.visibilitychange();
  await c.settle();
  c.env.card.hidden = false;
  c.release();
  await c.settle(); await c.settle();
  assert.equal(c.env.card.hidden, false);
  assert.deepEqual(c.env.chips, []);
  // the start-up card (nobody signed in on this page yet): another tab's sign-in reloads it
  const b = crossTab({ signedIn: false, user: null, card: true });
  b.env.answer = { status: 200, user: { username: 'bert', role: 'edit' } };
  await b.storage();
  assert.equal(b.env.reloads, 1);
  assert.deepEqual(b.env.resolved, [], 'not resolved without its start-up');
});
