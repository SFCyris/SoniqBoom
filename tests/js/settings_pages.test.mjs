// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Settings' pages (soniqboom/frontend/js/settings_link.js, index.html's rail,
// admin.js): the 13 pages in three groups, their addresses
// (#settings/<page>[/<anchor>], read at boot, kept with replaceState, never in
// a library history entry), the rail's keys and semantics, and the split by
// role (an account that is not an admin has the three "You" pages).
// Run: node --test tests/js/settings_pages.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const FE = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend');
const L = await import(resolve(FE, 'js/settings_link.js'));
const read = (p) => readFileSync(resolve(FE, p), 'utf8');
const HTML = read('index.html');
const TPL = HTML.slice(HTML.indexOf('<template id="admin-panel-tpl">'), HTML.indexOf('</template>', HTML.indexOf('<template id="admin-panel-tpl">')));
const AD = read('js/admin.js');
const APP = read('js/app.js');
const LIB = read('js/library.js');

test('13 pages in three groups; You is Playback, Appearance, Account', () => {
  assert.deepEqual(L.PAGES.map(([p]) => p), [
    'playback', 'appearance', 'account', 'music-folders', 'library-options',
    'online-collections', 'metadata', 'renderers', 'services', 'users', 'storage', 'log', 'about']);
  assert.deepEqual([...L.YOU_PAGES], ['playback', 'appearance', 'account']);
});

test('pageOf reads slugs, pane ids and the old tab ids', () => {
  assert.equal(L.pageOf('services'), 'services');
  assert.equal(L.pageOf('tab-library-options'), 'library-options');
  assert.equal(L.pageOf('tab-system'), 'services');
  assert.equal(L.pageOf('tab-library'), 'music-folders');
  assert.equal(L.pageOf('tab-backup'), 'storage');
  assert.equal(L.pageOf('tab-collections'), 'online-collections');
  for (const bad of ['', 'system', 'tab-', 'tab-nope', null, undefined, 3]) assert.equal(L.pageOf(bad), null, String(bad));
  // every old tab names a page that exists
  for (const v of Object.values(L.OLD_TABS)) assert.ok(L.PAGES.some(([p]) => p === v), v);
});

test('a Settings address parses to its page and anchor; anything else is not one', () => {
  assert.deepEqual(L.parseSettingsHash('#settings'), { page: null, anchor: null });
  assert.deepEqual(L.parseSettingsHash('#settings/'), { page: null, anchor: null });
  assert.deepEqual(L.parseSettingsHash('#settings/services'), { page: 'services', anchor: null });
  assert.deepEqual(L.parseSettingsHash('#settings/services/sharing'), { page: 'services', anchor: 'sharing' });
  assert.deepEqual(L.parseSettingsHash('#settings/nope/x'), { page: null, anchor: 'x' });
  // a malformed anchor is dropped, not used as a selector
  assert.deepEqual(L.parseSettingsHash('#settings/users/a"]'), { page: 'users', anchor: null });
  assert.deepEqual(L.parseSettingsHash('#settings/users/%3Cimg%3E'), { page: 'users', anchor: null });
  for (const h of ['', '#', '#settingsx', '#/settings', '#album/3', '#%E0%A4%A', null]) {
    assert.equal(L.parseSettingsHash(h), null, String(h));
    assert.equal(L.isSettingsHash(h), false);
  }
  assert.equal(L.settingsHash('tab-system'), '#settings/services');
  assert.equal(L.settingsHash('log', 'log-levels'), '#settings/log/log-levels');
  assert.equal(L.settingsHash('log', 'bad id'), '#settings/log');
  assert.equal(L.settingsHash('nope'), '#settings');
  assert.equal(L.anchorId('sharing'), 'svc-toggle-sharing');
  assert.equal(L.anchorId('sso-base'), 'sso-base');
});

test('urlWithoutSettings drops a Settings address and keeps any other hash', () => {
  assert.equal(L.urlWithoutSettings({ pathname: '/', search: '?q=1', hash: '#settings/log' }), '/?q=1');
  assert.equal(L.urlWithoutSettings({ pathname: '/x', search: '', hash: '#album/3' }), '/x#album/3');
  assert.equal(L.urlWithoutSettings({ pathname: '/', search: '', hash: '' }), '/');
});

test("the rail's keys: Up / Down wrap, Home / End go to the ends, other keys do nothing", () => {
  assert.equal(L.railTarget('ArrowDown', 0, 13), 1);
  assert.equal(L.railTarget('ArrowDown', 12, 13), 0);
  assert.equal(L.railTarget('ArrowUp', 0, 13), 12);
  assert.equal(L.railTarget('Home', 7, 13), 0);
  assert.equal(L.railTarget('End', 2, 3), 2);
  assert.equal(L.railTarget('ArrowLeft', 2, 3), null);
  assert.equal(L.railTarget('Enter', 2, 3), null);
  assert.equal(L.railTarget('ArrowDown', 0, 0), null);
  // admin.js walks the rail with it, from the focused entry, and shows the page
  const kd = AD.slice(AD.indexOf("getElementById('settings-rail')?.addEventListener('keydown'"));
  assert.ok(kd.length > 0, 'the rail has a keydown handler');
  const body = kd.slice(0, kd.indexOf('\n});'));
  assert.match(body, /const j = railTarget\(e\.key, i, list\.length\);/);
  assert.match(body, /e\.preventDefault\(\);/);
  assert.match(body, /_showPage\(list\[j\]\.dataset\.page, \{ keys: true \}\)/);
  assert.match(body, /list\[j\]\.focus\(\)/);
});

test('the rail: a labelled <nav>, a heading per group over a list of page buttons, one per pane', () => {
  assert.match(TPL, /<nav class="settings-rail" id="settings-rail" aria-label="Settings pages">/);
  assert.doesNotMatch(TPL, /role="tab(list|panel)?"/);
  assert.doesNotMatch(TPL, /aria-selected/);
  const groups = [...TPL.matchAll(/<div class="settings-rail-group([^"]*)"([^>]*) data-group="(\w+)">\s*<h2 class="settings-rail-label" id="(settings-group-\w+)">([^<]+)<\/h2>\s*<ul class="settings-rail-list" aria-labelledby="([\w-]+)">/g)];
  assert.deepEqual(groups.map((g) => [g[3], g[5]]), [['you', 'You'], ['library', 'Library'], ['server', 'Server']]);
  for (const g of groups) assert.equal(g[4], g[6], 'the list is labelled by its heading');
  // the admin groups are hidden until admin.js knows the role
  assert.equal(groups[0][1], '');
  for (const g of groups.slice(1)) { assert.match(g[1], /settings-admin-only/); assert.match(g[2], /\bhidden\b/); }
  const buttons = [...TPL.matchAll(/<li><button type="button" class="admin-tab" id="settings-tab-([\w-]+)" data-tab="tab-([\w-]+)" data-page="([\w-]+)" tabindex="-1">/g)];
  assert.deepEqual(buttons.map((b) => b[3]), L.PAGES.map(([p]) => p));
  for (const b of buttons) assert.ok(b[1] === b[3] && b[2] === b[3]);
  for (const [p] of L.PAGES) {
    assert.match(TPL, new RegExp(`<div class="admin-tab-pane" id="tab-${p}" role="region" aria-labelledby="tab-${p}-title">`), p);
    assert.match(TPL, new RegExp(`<h2 class="settings-page-title" id="tab-${p}-title">`), p);
  }
  // the selected page: aria-current="page" and the rail's one Tab stop
  const show = AD.slice(AD.indexOf('function _showPage('), AD.indexOf('function _setAddress('));
  assert.match(show, /t\.setAttribute\('aria-current', 'page'\); else t\.removeAttribute\('aria-current'\);/);
  assert.match(show, /t\.tabIndex = on \? 0 : -1;/);
  // the picker below 760 px of dialog width
  assert.match(TPL, /<label for="settings-page-picker">Page<\/label>\s*<select id="settings-page-picker"><\/select>/);
  const css = read('css/app.css');
  assert.match(css, /#admin-panel \{[^}]*container: settings \/ inline-size;/);
  assert.match(css, /@container settings \(max-width: 759px\) \{[\s\S]*?\.settings-picker \{ display: (flex|block|grid);/);
});

test('one dialog for every role: the admin pages leave the page for any other account', () => {
  assert.doesNotMatch(AD, /_openDevicePrefs/);
  assert.doesNotMatch(read('js/app.js'), /_openDevicePrefs|Preferences/);
  const role = AD.slice(AD.indexOf('function _applyRole() {'), AD.indexOf('function _buildPicker() {'));
  assert.match(role, /el\.hidden = !admin;/);
  // (taken out and kept: an admin signing in later gets them back — settings_set5.test.mjs)
  assert.match(role, /if \(YOU_PAGES\.has\(page\)\) continue;\s*take\(_paneEl\(page\)\);\s*take\(_railButton\(page\)\?\.closest\('li'\)\);/);
  assert.match(role, /take\(document\.getElementById\('setting-viz-admin-row'\)\);/);
  // asking for an admin page: Account instead, said so
  const res = AD.slice(AD.indexOf('function _resolveTarget('), AD.indexOf('function _navigate('));
  assert.match(res, /if \(p && !_isAdminUser\(\) && !YOU_PAGES\.has\(p\)\) return \{ page: 'account', anchor: null, denied: true \};/);
  assert.match(AD, /if \(!_isAdminUser\(\) && !YOU_PAGES\.has\(page\)\) page = 'account';/);
  // the You pages are free of admin-only markup but the diagrams row
  for (const p of ['playback', 'appearance', 'account']) {
    const start = TPL.indexOf(`id="tab-${p}"`);
    const pane = TPL.slice(start, TPL.indexOf('<!-- Page:', start));
    const adminOnly = [...pane.matchAll(/settings-admin-only[^>]*id="([\w-]+)"|id="([\w-]+)"[^>]*settings-admin-only/g)].map((m) => m[1] || m[2]);
    assert.deepEqual(adminOnly, p === 'appearance' ? ['setting-viz-admin-row'] : [], p);
  }
});

test("Account: no password to change when the account doesn't have one here", () => {
  const admin = { username: 'a', role: 'admin', auth_source: null };
  const user = { username: 'u', role: 'edit', auth_source: null };
  assert.equal(L.accountPasswordNote(admin), null);
  assert.equal(L.accountPasswordNote(user), null);
  assert.equal(L.accountPasswordNote(admin, { passwordHidden: true }), null);
  assert.match(L.accountPasswordNote(user, { passwordHidden: true }), /accounts other than administrators sign in with the sign-in provider/);
  assert.match(L.accountPasswordNote({ ...admin, auth_source: 'oidc' }), /OpenID Connect/);
  assert.match(L.accountPasswordNote({ ...user, auth_source: 'proxy' }), /sign-in proxy/);
  assert.equal(L.accountPasswordNote(null), null);
  const paint = AD.slice(AD.indexOf('function _paintAccount('));
  assert.match(paint.slice(0, 1500), /accountPasswordNote\(u, \{ passwordHidden: Auth\.passwordHidden \}\)/);
  assert.match(paint.slice(0, 1500), /subsonic === false/);
});

test('opening Settings: one event, the old targets mapped, every caller on a page', () => {
  assert.match(APP, /document\.addEventListener\('sb:open-settings', \(e\) => \{/);
  assert.match(APP, /const _bootSettingsLink = parseSettingsHash\(location\.hash\);/);
  // (read once: Settings never follows the address afterwards)
  for (const src of [AD, APP]) {
    assert.doesNotMatch(src, /addEventListener\('hashchange'/);
  }
  // (Back while open closes Settings — never opens it: settings_set5.test.mjs)
  assert.equal((AD.match(/addEventListener\('popstate'/g) || []).length, 1);
  assert.doesNotMatch(AD, /history\.pushState/);
  // the welcome's Add music, the empty library and the scan indicator → Music folders
  assert.equal((APP.match(/A(?:dmin)?\.open\(\{ page: 'music-folders' \}\)/g) || []).length, 3);
  assert.doesNotMatch(APP, /admin-tab\[data-tab=/);
  // other modules: the event, never the gear or a tab
  const share = read('js/share_dialog.js');
  assert.match(share, /new CustomEvent\('sb:open-settings', \{\s*detail: \{ page: 'services', anchor: `svc-toggle-\$\{service\}` \} \}\)/);
  for (const f of ['js/share_dialog.js', 'js/channels.js', 'js/sso_settings.js', 'js/library.js', 'js/player.js']) {
    assert.doesNotMatch(read(f), /data-tab="tab-system"|getElementById\('btn-admin'\)\?\.click|\.admin-tab\[/, f);
  }
  // old in-page links: data-tab-target / data-page-target both go to a page
  assert.match(AD, /closest\('\[data-page-target\], \[data-tab-target\]'\)/);
});

test('the address: replaceState only, dropped on close, never in a library history entry', () => {
  assert.match(AD, /history\.replaceState\(history\.state, '', urlWithSettings\(page, anchor\)\)/);
  const closeNow = AD.slice(AD.indexOf('function _closeNow('), AD.indexOf('function _closeNow(') + 1500);
  assert.match(closeNow, /_clearAddress\(\);/);
  const pushes = [...LIB.matchAll(/history\.pushState\(([^;]*)\);/g)].map((m) => m[1]);
  assert.ok(pushes.length >= 2, 'library.js pushes its browse entries');
  for (const p of pushes) assert.match(p, /urlWithoutSettings\(\)/, p);
});

test('no Settings path names a tab that is gone', () => {
  const files = ['index.html', 'js/admin.js', 'js/app.js', 'js/library.js', 'js/health.js', 'js/player.js',
    'js/share_dialog.js', 'js/channels.js', 'js/sso_settings.js', 'js/update_notice.js',
    'js/viz/galaxy.js', 'js/vu/vumr.js', 'js/mobile/views/_common.js'];
  const stale = /Settings (?:›|→|&rarr;|\\u2192|\\u203a) (?:System|Collections|Library\b(?! options))|gear (?:→|\\u2192) (?:Preferences|Renderers|System)|My Account|Preferences dialog/;
  for (const f of files) {
    const lines = read(f).split('\n').filter((l) => stale.test(l));
    assert.deepEqual(lines, [], f);
  }
});

test('a non-admin has no admin forms: nothing reads as unsaved when Settings closes', () => {
  const role = AD.slice(AD.indexOf('function _applyRole() {'), AD.indexOf('function _buildPicker() {'));
  assert.match(role, /for \(const \[key, f\] of \[\.\.\._forms\.forms\.entries\(\)\]\) \{\s*const p = pageOf\(f\.spec && f\.spec\.tab\);\s*if \(!p \|\| !YOU_PAGES\.has\(p\)\) _forms\.unregister\(key\);/);
  // every grouped form names a page; only Account's scrobble tokens are on a You page
  const specs = AD.slice(AD.indexOf('const _FORM_SPECS = {'), AD.indexOf('for (const [key, spec] of Object.entries(_FORM_SPECS))'));
  const tabs = [...specs.matchAll(/^  ([\w]+): \{ label: '[^']+', tab: '(tab-[a-z-]+)'/gm)].map((m) => [m[1], L.pageOf(m[2])]);
  assert.ok(tabs.length >= 7, JSON.stringify(tabs));
  for (const [k, p] of tabs) assert.ok(p, k);
  assert.deepEqual(tabs.filter(([, p]) => L.YOU_PAGES.has(p)).map(([k]) => k), ['tokens']);
});

test('the template has no comment text left loose on a page', () => {
  const noComments = TPL.replace(/<!--[\s\S]*?-->/g, '');
  assert.equal(noComments.indexOf('-->'), -1, noComments.slice(Math.max(0, noComments.indexOf('-->') - 200), noComments.indexOf('-->') + 3));
  assert.equal(noComments.indexOf('<!--'), -1);
});

test('Account: a proxy / OIDC account an administrator gave a password can change it (UX6 defect 1)', () => {
  const sso = (src, local) => ({ username: 'c', role: 'edit', auth_source: src, local_password: local });
  for (const src of ['proxy', 'oidc']) {
    assert.equal(L.accountPasswordNote(sso(src, true)), null, `${src} with a password: the change is offered`);
    assert.ok(L.accountPasswordNote(sso(src, false)), `${src} without one: the note`);
    assert.ok(L.accountPasswordNote(sso(src, undefined)), `${src}, an older answer: the note`);
    assert.equal(L.ssoOnlyAccount(sso(src, true)), false);
    assert.equal(L.ssoOnlyAccount(sso(src, false)), true);
  }
  // "administrators only" still wins for a non-admin with a password
  assert.match(L.accountPasswordNote(sso('oidc', true), { passwordHidden: true }),
               /accounts other than administrators/);
  assert.equal(L.ssoOnlyAccount({ username: 'p', role: 'edit', auth_source: null }), false);
  // the API-key / app-password gate asks for the password unless the account has none
  const gate = AD.slice(AD.indexOf('const gate = {'), AD.indexOf('_pwGates.add(gate);'));
  assert.match(gate, /if \(ssoOnlyAccount\(Auth\.user\)\) \{/);
  assert.doesNotMatch(gate, /\['oidc', 'proxy'\]\.includes/);
});
