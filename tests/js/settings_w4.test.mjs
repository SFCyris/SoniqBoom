// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Settings redesign W4: the search (a static manifest of every setting, the
// query, the listbox wiring, "/"), links into Settings from the rest of the
// page (settings_open.js), the Renderers badge lit only for an engine that
// needs attention, and the Retro look's stylesheet.
// Run: node --test tests/js/settings_w4.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const FE = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend');
const read = (p) => readFileSync(resolve(FE, p), 'utf8');
const S = await import(resolve(FE, 'js/settings_search.js'));
const { PAGES, YOU_PAGES } = await import(resolve(FE, 'js/settings_link.js'));
const ST = await import(resolve(FE, 'js/settings_status.js'));
const O = await import(resolve(FE, 'js/settings_open.js'));
const HTML = read('index.html');
const AD = read('js/admin.js');
const CSS = read('css/settings-styles.css');

const TPL = HTML.slice(HTML.indexOf('<template id="admin-panel-tpl">'),
  HTML.indexOf('</template>', HTML.indexOf('<template id="admin-panel-tpl">')));
// Each page's markup: from its pane's id to the next pane (or the template's end).
const PANES = (() => {
  const out = {};
  const re = /class="admin-tab-pane" id="tab-([a-z-]+)"/g;
  const at = [];
  let m;
  while ((m = re.exec(TPL))) at.push([m[1], m.index]);
  at.forEach(([page, i], k) => { out[page] = TPL.slice(i, k + 1 < at.length ? at[k + 1][1] : TPL.length); });
  return out;
})();
// The controls with an id on a page: inputs (not hidden), selects, textareas.
const controlsOf = (src) => [...src.matchAll(/<(input|select|textarea)\b([^>]*)>/g)]
  .map(([, , attrs]) => ({ id: (/\bid="([^"]+)"/.exec(attrs) || [])[1], type: (/\btype="([^"]+)"/.exec(attrs) || [])[1] }))
  .filter((c) => c.id && c.type !== 'hidden');

// ── The manifest ─────────────────────────────────────────────────────────

test('every page of the rail has a pane in the template, and the manifest knows each page', () => {
  for (const [p] of PAGES) {
    assert.ok(PANES[p], `pane tab-${p}`);
    assert.ok(S.PAGE_TITLES[p], `title of ${p}`);
  }
});

test('every control on a Settings page has a manifest entry on that page (a new control without one fails here)', () => {
  const byId = new Map(S.MANIFEST.map((e) => [e.id, e]));
  const missing = [];
  const wrongPage = [];
  let n = 0;
  for (const [page, src] of Object.entries(PANES)) {
    for (const { id } of controlsOf(src)) {
      if (S.NOT_SEARCHED.has(id)) continue;
      n++;
      const e = byId.get(id);
      if (!e) missing.push(`${page}: ${id}`);
      else if (e.page !== page) wrongPage.push(`${id}: ${e.page} ≠ ${page}`);
    }
  }
  assert.ok(n > 100, `walked ${n} controls`);
  assert.deepEqual(missing, [], 'controls without a manifest entry');
  assert.deepEqual(wrongPage, [], 'entries on the wrong page');
});

test('a static entry names an element of its page; a dynamic one a holder on its page', () => {
  const bad = [];
  for (const e of S.MANIFEST) {
    const src = PANES[e.page] || '';
    const id = e.dynamic ? e.within : e.id;
    if (!src.includes(`id="${id}"`)) bad.push(`${e.page}: ${id}`);
    if (e.dynamic && src.includes(`id="${e.id}"`)) bad.push(`${e.id} is static — drop dynamic`);
  }
  assert.deepEqual(bad, []);
});

test('the dynamic ids are the ones the page draws (services, online collections, Sign-in)', () => {
  const dyn = S.MANIFEST.filter((e) => e.dynamic).map((e) => e.id);
  // services: admin.js 'svc-toggle-' + name, the names config.py SERVICE_NAMES lists
  assert.match(AD, /'svc-toggle-' \+ s\.name/);
  const cfg = readFileSync(resolve(FE, '../config.py'), 'utf8');
  const names = /SERVICE_NAMES[^=]*=\s*\(([^)]*)\)/.exec(cfg)[1].match(/"([a-z_]+)"/g).map((x) => x.slice(1, -1));
  for (const n of names) assert.ok(dyn.includes(`svc-toggle-${n}`), `svc-toggle-${n}`);
  // online collections: setting-online-<key>[-opt-<option>]
  assert.match(AD, /const id = `online-\$\{k\}`/);
  assert.match(AD, /id="setting-\$\{id\}-opt-\$\{name\}"/);
  const card = AD.slice(AD.indexOf('function _ocCard('), AD.indexOf('\n}\n', AD.indexOf('function _ocCard(')));
  const cardIds = [...card.matchAll(/id="((?:setting|btn)-[^"]*)"/g)].map((m) => m[1])
    .filter((t) => !t.includes('${name}'));
  assert.ok(cardIds.length >= 4, cardIds.join(' '));
  for (const k of ['hvsc', 'aminet', 'sceneorg']) {
    assert.match(readFileSync(resolve(FE, `../core/online_${k}.py`), 'utf8'), new RegExp(`key = "${k}"`));
    // every control a collection's card draws (its switch, Subsonic, Refresh, interval)
    for (const t of cardIds) {
      const id = t.replace('${id}', `online-${k}`);
      assert.ok(dyn.includes(id), id);
    }
  }
  // Sign-in: every field sso_settings.js draws
  const sso = read('js/sso_settings.js');
  const drawn = [...sso.matchAll(/_(?:field|check|role)\('(sso-[a-z-]+)'/g)].map((m) => m[1]);
  assert.ok(drawn.length >= 15, `${drawn.length} Sign-in fields`);
  for (const id of drawn) assert.ok(dyn.includes(id), id);
  // and nothing dynamic that no one draws
  for (const id of dyn.filter((x) => x.startsWith('sso-'))) assert.ok(drawn.includes(id), `${id} is drawn`);
});

test('ids are unique; roles follow the page (You pages everyone, the rest admin)', () => {
  const ids = S.MANIFEST.map((e) => e.id);
  assert.equal(new Set(ids).size, ids.length);
  for (const e of S.MANIFEST) {
    if (!YOU_PAGES.has(e.page)) assert.deepEqual([...e.roles], ['admin'], e.id);
  }
});

// ── The query ────────────────────────────────────────────────────────────

test('searchSettings: every word must match; label word-starts rank first; empty finds nothing', () => {
  assert.deepEqual(S.searchSettings(''), []);
  assert.deepEqual(S.searchSettings('   '), []);
  const r = S.searchSettings('crossfade');
  assert.equal(r[0].id, 'setting-crossfade');
  // a keyword finds it too ("gapless" is only in its keywords)
  assert.ok(S.searchSettings('gapless').some((e) => e.id === 'setting-crossfade'));
  // two words: both must be somewhere
  assert.ok(S.searchSettings('stream quality').some((e) => e.id === 'setting-stream-quality'));
  assert.deepEqual(S.searchSettings('crossfade zzzz'), []);
  // accents and curly quotes fold: "converting" finds “Converting…”
  assert.ok(S.searchSettings('converting').some((e) => e.id === 'setting-convert-delay'));
  // ranking: a label match before a keyword-only match
  const theme = S.searchSettings('theme');
  assert.equal(theme[0].id, 'setting-theme');
});

test('searchSettings: an account that is not an admin finds the You pages only', () => {
  for (const role of ['edit', 'readonly']) {
    const all = S.searchSettings('e', { role, limit: 1000 });
    assert.ok(all.length > 5);
    for (const e of all) assert.ok(YOU_PAGES.has(e.page), `${role}: ${e.id} on ${e.page}`);
    // the admin-only row on a You page stays an admin's
    assert.ok(!all.some((e) => e.id === 'setting-viz-admin'));
  }
  // share links and channels: accounts that may make them (core/shares.py SHARE_ROLES)
  assert.ok(S.searchSettings('share links', { role: 'edit' }).some((e) => e.id === 'my-shares'));
  assert.ok(!S.searchSettings('share links', { role: 'readonly' }).some((e) => e.id === 'my-shares'));
  assert.ok(!S.searchSettings('channels', { role: 'readonly' }).some((e) => e.id === 'my-channels'));
  assert.ok(S.searchSettings('ffmpeg', { role: 'admin' }).length > 0);
  assert.deepEqual(S.searchSettings('ffmpeg', { role: 'edit' }), []);
  assert.ok(S.searchSettings('live diagrams', { role: 'admin' }).some((e) => e.id === 'setting-viz-admin'));
});

test('matchRanges marks the words in the label; countText', () => {
  assert.deepEqual(S.matchRanges('Streaming quality', 'qual str'), [[0, 3], [10, 14]]);
  assert.deepEqual(S.matchRanges('Crossfade', 'zz'), []);
  // (an ellipsis stays one character: the words after it are still marked)
  assert.deepEqual(S.matchRanges('“Converting…” notice delay (ms)', 'notice'), [[14, 20]]);
  assert.deepEqual(S.matchRanges('Let shuffle repeat tracks you’ve heard', 'you\'ve'), [[26, 32]]);
  assert.equal(S.countText(0), 'No settings found');
  assert.equal(S.countText(1), '1 setting found');
  assert.equal(S.countText(12), '12 settings found');
});

test('"/" goes to the search only from outside a text field, select or editable', () => {
  const at = (sel) => ({ closest: (q) => (q.split(',').map((s) => s.trim()).some((s) => s === sel || (sel === 'ce' && s.startsWith('[contenteditable'))) ? {} : null) });
  const key = (k, mods = {}) => ({ key: k, ...mods });
  assert.equal(S.slashFocusesSearch(key('/'), null), true);
  assert.equal(S.slashFocusesSearch(key('/'), { closest: () => null }), true);
  assert.equal(S.slashFocusesSearch(key('/'), at('input')), false);
  assert.equal(S.slashFocusesSearch(key('/'), at('textarea')), false);
  assert.equal(S.slashFocusesSearch(key('/'), at('select')), false);
  assert.equal(S.slashFocusesSearch(key('/'), { isContentEditable: true, closest: () => null }), false);
  assert.equal(S.slashFocusesSearch(key('/', { metaKey: true }), null), false);
  assert.equal(S.slashFocusesSearch(key('/', { ctrlKey: true }), null), false);
  assert.equal(S.slashFocusesSearch(key('a'), null), false);
});

test('the search field is a combobox over a listbox with a polite count; results use aria-activedescendant', () => {
  const rail = HTML.slice(HTML.indexOf('id="settings-rail"'), HTML.indexOf('</nav>', HTML.indexOf('id="settings-rail"')));
  assert.match(rail, /<input[^>]*id="settings-search"[^>]*role="combobox"/);
  assert.match(rail, /aria-controls="settings-search-results"/);
  assert.match(rail, /aria-keyshortcuts="\/"/);
  assert.match(rail, /<label for="settings-search" class="sr-only">Search settings<\/label>/);
  assert.match(TPL, /id="settings-search-count" role="status" aria-live="polite"/);
  assert.match(TPL, /<ul class="settings-search-results" id="settings-search-results" role="listbox"/);
  assert.match(AD, /setAttribute\('aria-activedescendant'/);
  assert.match(AD, /role', 'option'|role = 'option'|setAttribute\('role', 'option'\)/);
  // a result opens its page, waits for the control (folds opened) and focuses it
  assert.match(AD, /_goAnchor\(e\.id, \{ fallback: e\.within \|\| e\.id, flash: true \}\)/);
  assert.match(AD, /_openFolds\(el\)/);
  // "/" while Settings is open; never from a typing target (slashFocusesSearch)
  assert.match(AD, /slashFocusesSearch\(e, document\.activeElement\)/);
});

// ── Links into Settings ──────────────────────────────────────────────────

class FakeEl {
  constructor(tag) { this.tagName = tag.toUpperCase(); this.attrs = {}; this.children = []; this.className = ''; this._text = ''; this.classList = { add: (c) => { this.className = `${this.className} ${c}`.trim(); } }; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  set textContent(t) { this._text = String(t); this.children = []; }
  get textContent() { return this._text + this.children.map((c) => (typeof c === 'string' ? c : c.textContent)).join(''); }
  append(...xs) { this.children.push(...xs); }
  insertBefore(n, ref) { const i = this.children.indexOf(ref); this.children.splice(i < 0 ? this.children.length : i, 0, n); }
  querySelector(sel) { return sel === 'button' ? this.children.find((c) => c.tagName === 'BUTTON') || null : null; }
  set type(v) { this.attrs.type = v; }
}
globalThis.document = { createElement: (t) => new FakeEl(t) };

test('settingsLink: a button that names its page and anchor; plain words for a page the account can’t open', () => {
  const a = O.settingsLink('Settings › Music folders', 'music-folders', null, { isAdmin: true });
  assert.equal(a.tagName, 'BUTTON');
  assert.equal(a.className, 'settings-link');
  assert.equal(a.getAttribute('data-settings-page'), 'music-folders');
  assert.equal(a.textContent, 'Settings › Music folders');
  // an old name resolves to its page
  assert.equal(O.settingsLink('x', 'tab-backup', null, { isAdmin: true }).getAttribute('data-settings-page'), 'storage');
  const b = O.settingsLink('Settings › Account', 'account', 'my-shares', { isAdmin: false });
  assert.equal(b.tagName, 'BUTTON');
  assert.equal(b.getAttribute('data-settings-anchor'), 'my-shares');
  const c = O.settingsLink('Settings › Music folders', 'music-folders', null, { isAdmin: false });
  assert.equal(c.tagName, 'SPAN');
  assert.equal(c.textContent, 'Settings › Music folders');
  assert.equal(O.canOpenSettings('nowhere', true), false);
});

test('a page without Settings (the phone page) draws plain words and offers no toast link', () => {
  globalThis.window = { __sbAuth: { isAdmin: true } };
  try {
    assert.equal(O.hasSettings(), false);
    assert.equal(O.isAdminNow(), false);
    assert.equal(O.settingsLink('Settings › Account', 'account', null, { isAdmin: true }).tagName, 'SPAN');
    assert.equal(O.addSettingsLinkToToast(new FakeEl('div'), 'Open About', 'about', null, { isAdmin: true }), null);
    window.__sbSettingsHost = true;
    assert.equal(O.isAdminNow(), true);
    assert.equal(O.settingsLink('Settings › Account', 'account', null, { isAdmin: true }).tagName, 'BUTTON');
  } finally { delete globalThis.window; }
  assert.match(read('js/app.js'), /window\.__sbSettingsHost = true;/);
  assert.match(read('js/player.js'), /window\.__sbSettingsHost/);
});

test('fillWithSettingsLinks keeps the words readable around the link', () => {
  const p = O.fillWithSettingsLinks(new FakeEl('p'), ['Open ', { text: 'Settings › Music folders', page: 'music-folders' }, ' to add one.'], { isAdmin: true });
  assert.equal(p.textContent, 'Open Settings › Music folders to add one.');
  assert.equal(p.children[1].tagName, 'BUTTON');
  const q = O.fillWithSettingsLinks(new FakeEl('p'), ['Open ', { text: 'Settings › Music folders', page: 'music-folders' }, ' to add one.'], { isAdmin: false });
  assert.equal(q.textContent, 'Open Settings › Music folders to add one.');
  assert.equal(q.children[1].tagName, 'SPAN');
});

test('addSettingsLinkToToast puts the link before the toast’s buttons, for an account that can open the page', () => {
  const t = new FakeEl('div');
  const btn = new FakeEl('button');
  t.append(new FakeEl('span'), btn);
  const a = O.addSettingsLinkToToast(t, 'Open About', 'about', null, { isAdmin: true });
  assert.equal(t.children.indexOf(a), 1);
  assert.match(a.className, /sb-toast-settings-link/);
  assert.equal(O.addSettingsLinkToToast(new FakeEl('div'), 'Open About', 'about', null, { isAdmin: false }), null);
});

test('the page’s written Settings paths are links (or marked to become one); server text stays plain', () => {
  // the markup: spans app.js turns into links for an account that may open them
  const spans = [...HTML.matchAll(/<span class="settings-path" data-settings-page="([a-z-]+)">Settings › [^<]+<\/span>/g)];
  assert.ok(spans.length >= 4, `${spans.length} settings paths`);
  for (const [, p] of spans) assert.ok(PAGES.some(([x]) => x === p), p);
  assert.match(read('js/app.js'), /upgradeSettingsPaths\(document, !!Auth\.isAdmin\)/);
  // no written arrow path left in the page's text (comments aside)
  const noComments = HTML.replace(/<!--[\s\S]*?-->/g, '');
  assert.doesNotMatch(noComments, /Settings &rarr;/);
  // the modules' toasts and hints
  const lib = read('js/library.js');
  assert.match(lib, /\{ text: 'Settings › Music folders', page: 'music-folders' \}/);
  assert.match(lib, /openSettings\('metadata', 'md-demozoo-refresh'\)/);
  assert.match(lib, /openSettings\('library-options', 'setting-dedup-folders'\)/);
  assert.doesNotMatch(lib.replace(/\/\*[\s\S]*?\*\//g, '').replace(/\/\/.*$/gm, ''), /Settings →/);
  assert.match(read('js/health.js'), /openSettings\('library-options', 'setting-skip-short-tunes'\)/);
  assert.match(read('js/player.js'), /detail: \{ page: 'renderers' \}/);
  assert.match(read('js/update_notice.js'), /addSettingsLinkToToast\(el, 'Open About', 'about'\)/);
  // (the lists' own headings — their boxes may be hidden while empty)
  assert.match(read('js/share_dialog.js'), /page: 'account', anchor: 'my-shares-title'/);
  assert.match(read('js/channels.js'), /page: 'account', anchor: 'my-channels-title'/);
  assert.match(read('js/share_dialog.js'), /if \(host\.id\) head\.id = `\$\{host\.id\}-title`;/);
  assert.match(read('js/channels.js'), /if \(host\.id\) head\.id = `\$\{host\.id\}-title`;/);
  assert.match(read('js/sso_settings.js'), /data-settings-page="account" data-settings-anchor="my-api-keys"/);
  // each anchor a link names is an element of that page (or a manifest id)
  const ids = new Set(S.MANIFEST.map((e) => e.id));
  for (const [page, anchor] of [['library-options', 'setting-dedup-folders'], ['library-options', 'setting-skip-short-tunes'],
    ['library-options', 'setting-unplayable-tracks'], ['metadata', 'md-demozoo-refresh'], ['account', 'my-shares'],
    ['account', 'my-channels'], ['account', 'my-api-keys'], ['users', 'sso-base'], ['online-collections', 'setting-online-hvsc']]) {
    assert.ok(PANES[page].includes(`id="${anchor}"`) || ids.has(anchor), `${page} › ${anchor}`);
    const e = S.MANIFEST.find((x) => x.id === anchor);
    if (e) assert.equal(e.page, page, anchor);
  }
});

// ── The Renderers badge ──────────────────────────────────────────────────

test('Renderers: a missing optional engine is no problem; a configured one that is missing, a failing one, a bundled one or ffmpeg missing is', () => {
  const ok = (p) => ({ installed: true, runs: true, path: p || '/bin/x' });
  const data = Object.fromEntries(ST.RENDERER_NAMES.map((n) => [n, ok()]));
  data.ffmpeg = { installed: true, runs: true, fully_capable: true };
  // optional and not found (no configured path: path "")
  data.gme = { installed: false, path: '' };
  data.sc68 = { installed: false, path: null };
  assert.deepEqual(ST.rendererProblems(data), []);
  assert.deepEqual(ST.rendererMissing(data).sort(), ['gme', 'sc68']);
  assert.equal(ST.rendererSummary(24, 0, 2), '24 engines: 22 ready, 2 not installed.');
  // a configured path that finds nothing
  data.sc68 = { installed: false, path: '/opt/sc68/bin/sc68' };
  let p = ST.rendererProblems(data);
  assert.deepEqual(p.map(([n]) => n), ['sc68']);
  assert.match(p[0][1], /configured path/);
  // fails to run
  data.sc68 = { installed: true, runs: false, path: '/opt/sc68/bin/sc68' };
  assert.match(ST.rendererProblems(data)[0][1], /fails to run/);
  // a bundled engine (built on first use) missing: a problem
  data.sc68 = ok();
  data.ym2wav = { installed: false, path: '(builds on first use — NO C compiler found)' };
  assert.deepEqual(ST.rendererProblems(data).map(([n]) => n), ['ym2wav']);
  assert.ok(ST.REQUIRED_RENDERERS.has('ffmpeg'));
  data.ym2wav = ok();
  data.ffmpeg = { installed: false, path: '' };
  assert.deepEqual(ST.rendererProblems(data).map(([n]) => n), ['ffmpeg']);
  assert.equal(ST.rendererSummary(24, 1, 1), '24 engines: 22 ready, 1 needs attention, 1 not installed.');
});

test('the badge lights for problems only, the summary counts the missing ones', () => {
  const fn = AD.slice(AD.indexOf('function _paintRendererSummary'), AD.indexOf('\n}\n', AD.indexOf('function _paintRendererSummary')));
  assert.match(fn, /rendererMissing\(/);
  assert.match(fn, /rendererSummary\(names\.length, problems\.length, missing\.length\)/);
  assert.doesNotMatch(fn, /_setRailBadge\([^)]*missing/);
});

// ── Retro look ───────────────────────────────────────────────────────────

// A selector list's top-level parts (commas inside :is() / :not() stay).
function splitTop(sel) {
  const out = [];
  let depth = 0, cur = '';
  for (const ch of sel) {
    if (ch === '(') depth++;
    else if (ch === ')') depth--;
    if (ch === ',' && depth === 0) { out.push(cur); cur = ''; } else cur += ch;
  }
  out.push(cur);
  return out;
}

test('settings-styles.css is linked after frame-styles.css; the Retro rules are scoped to the Retro look', () => {
  const fr = HTML.indexOf('/assets/css/frame-styles.css');
  const ss = HTML.indexOf('/assets/css/settings-styles.css?v=');
  assert.ok(fr > 0 && ss > fr);
  // every rule that restyles the dialog's surfaces is under the Retro root
  const retro = CSS.slice(CSS.indexOf('*/', CSS.indexOf('Retro hi-fi\n   ═')) + 2);
  const sels = [...retro.replace(/\/\*[\s\S]*?\*\//g, '').matchAll(/(^|\})\s*([^{}@]+)\{/g)].map((m) => m[2].trim())
    .filter((s) => s && !/^(from|to|\d)/.test(s));
  for (const s of sels) {
    for (const part of splitTop(s)) assert.match(part.trim(), /^:root(\[data-theme="(light|dark)"\])?\[data-ui-style="retro"\]/, part);
  }
  // the lamp legend: amber / green / red; light theme rings, no glow
  assert.match(CSS, /--sx-lamp-red/);
  assert.match(CSS, /0 0 0 1px rgba\(0, ?0, ?0, ?0?\.45\)/);
  // the restart lamp carries a printed legend
  assert.match(CSS, /content: "Restart pending"/);
});

test('no emoji left in Settings’ section headings', () => {
  const heads = [...TPL.matchAll(/<h[2-4][^>]*>([\s\S]*?)<\/h[2-4]>/g)].map((m) => m[1].replace(/<button[\s\S]*?<\/button>/g, ''));
  const emoji = /&#1[2-9]\d{3};|&#[2-9]\d{4};|[\u{1F300}-\u{1FAFF}\u{2600}-\u{27BF}]/u;
  const bad = heads.filter((h) => emoji.test(h));
  assert.deepEqual(bad, []);
  assert.doesNotMatch(AD.slice(AD.indexOf('function _ocCard'), AD.indexOf('function _ocCard') + 2500), /<h3>&#127760;/);
});
