// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The first start on a new server (UX8 P8, decisions D4–D6): three skippable
// steps drawn inside Home (#home-view, js/home.js), instead of the startup
// logo and the first-run guide.
//
//   1  Where is your music?   a folder path (Browse…, the container's /music
//                             offer — GET /api/admin/dirs ``suggest``) →
//                             POST /api/admin/dirs; "A network share" opens
//                             Settings › Music folders; "Skip — explore the
//                             online collections" (when there are some)
//   2  What do you listen to? C64 · Amiga · Consoles · PC and AdLib · Just my
//                             own music → the account's ``view_scope``
//                             (``mine`` for "Just my own music" alone, else
//                             ``all``) and step 3's tune family
//   3  Press play.            one tune (GET /api/home/first-run: the first
//                             own file the scan added of a picked family,
//                             else that family's named classic of a
//                             collection's index; else another family's;
//                             else a Start-here candidate) — it plays and
//                             Track Info opens on Piano or Voices (pref
//                             ``voices_opened``); then the phone card and Done
//
// While the scan step 1 started runs, step 3 waits up to WAIT_MS for an own
// tune of what was picked (``pickTune`` strict), asking again at most every
// 5 s; then it offers whatever there is.
//
// Who sees it (``firstRunWanted``): an administrator while the server has no
// music folder of its own and the account hasn't finished or skipped it
// (ui-config ``first_run`` — main.py), whatever this browser saw before (a
// browser that has seen the old guide, ``sb_onboarded_v1``, on another
// install at the same address gets it too).  Showing it marks the guide seen,
// so the guide stays away (app.js ``_maybeShowFirstRunWelcome`` also skips it
// for a ``first_run`` answer — and still ends the page's opening, the
// resume-offer gate).  The step under way and the chips picked are kept in
// ``sb_first_run_v1`` (``{"s": 2, "p": ["c64"]}``; "done" once ended): a
// reload resumes there while the account's ``first_run_done`` is false
// (home.js — ui-config ``first_run`` is false by then: a folder is added).
// Done or a Skip on any step → ``first_run_done``.  Home's "Set up again"
// (administrators) opens it again any time, from step 1 (which then lists
// the folders already added and has Next).
//
// The pure parts (exported) are tests/js/first_run.test.mjs's; the look is
// css/first-run.css (Modern, and Retro hi-fi under [data-ui-style="retro"]).
import { openSettings } from './settings_open.js';
import { phoneTarget, renderPhoneCard } from './phone_card.js';
import { pianoOffered, voicesKind } from './ti_tabs.js';
import { VIEW_PREF } from './view_scope.js';
import { isPlaceholderArtist } from './utils.js';

export const ONBOARDED_KEY = 'sb_onboarded_v1';     // the first-run guide was seen (app.js)
export const FIRST_RUN_KEY = 'sb_first_run_v1';     // the steps under way ({s, p}), or 'done'
export const STEPS = 3;
export const WAIT_MS = 20000;     // step 3's wait for an own tune of what was picked, while scanning
export const ASK_GAP_MS = 5000;   // its re-reads meanwhile, at most this often

/** Step 2's chips: a tune family each, and "Just my own music". */
export const CHIPS = Object.freeze([
  Object.freeze({ id: 'c64', label: 'C64' }),
  Object.freeze({ id: 'amiga', label: 'Amiga' }),
  Object.freeze({ id: 'consoles', label: 'Consoles' }),
  Object.freeze({ id: 'pc', label: 'PC and AdLib' }),
  Object.freeze({ id: 'own', label: 'Just my own music' }),
]);
/** The tune families, in the order step 3 tries them (core/home.py FIRST_RUN_FAMILIES). */
export const FAMILIES = Object.freeze(['c64', 'amiga', 'consoles', 'pc']);

/** Every word of the three steps. */
export const WORDS = Object.freeze({
  region: 'First start',
  stepOf: (n) => `Step ${n} of ${STEPS}`,
  s1: { title: 'Where is your music?',
        sub: 'SoniqBoom plays the music in a folder on this server. Type its path or browse to it.',
        path: '/path/to/music', pathLabel: 'Folder path on the server', browse: 'Browse\u2026',
        add: 'Add folder', adding: 'Adding\u2026', suggest: (p) => `Your music is mounted at ${p} in this container.`,
        suggestWindows: (p) => `Your Windows Music folder: ${p}`,
        suggestKey: (p) => `Add ${p}`, share: 'A network share (SMB, FTP, WebDAV\u2026)',
        skipOnline: 'Skip \u2014 explore the online collections', skip: 'Skip for now',
        up: '\u2191 Up', use: 'Use this folder', closeBrowse: 'Close the folder browser',
        noFolders: 'No folders in here.', added: (p) => `Added ${p}. It is being scanned now.`,
        have: 'Already added:', next: 'Next' },
  s2: { title: 'What do you listen to?',
        sub: 'Pick any. SoniqBoom finds you a first tune to try \u2014 the lists show everything unless you pick only your own music.',
        next: 'Next', skip: 'Skip' },
  s3: { title: 'Press play.',
        piano: 'It plays, and Track Info shows it on a piano roll, note by note.',
        voices: 'It plays, and Track Info shows its voices: mute one, hear another alone.',
        info: 'It plays, and Track Info shows what it is.',
        play: 'Play', playing: 'Playing',
        none: 'No tune to try yet \u2014 your folder is still being scanned, or holds none of these.',
        scanning: 'Your folder is still being scanned: a tune of what you picked may show here in a moment.',
        looking: 'Looking for a tune of what you picked \u2014 your folder is still being scanned\u2026',
        noneOwn: 'No tune of your own yet \u2014 your folder is still being scanned.',
        again: 'Look again', done: 'Done', skip: 'Skip',
        phone: 'On your phone too' },
  failed: 'Couldn\u2019t save that \u2014 try again.',
});

/** Step 1's line for the server's offer (GET /api/admin/dirs → ``suggest``,
 *  ``suggest_kind``): a container's music folder, or (``windows``: a server
 *  the Windows installer manages) the Windows user's Music folder. */
export function suggestText(path, kind) {
  return kind === 'windows' ? WORDS.s1.suggestWindows(path) : WORDS.s1.suggest(path);
}

const lsGet = (k) => { try { return globalThis.localStorage?.getItem(k) ?? null; } catch (_) { return null; } };
const lsSet = (k, v) => { try { globalThis.localStorage?.setItem(k, v); } catch (_) { /* storage blocked */ } };

/** ``sb_first_run_v1`` read: ``{s: step, p: [chips]}`` while the steps are
 *  under way here, else null ("done", nothing, anything else). */
export function readState(v) {
  if (typeof v !== 'string' || !v.startsWith('{')) return v === 'open' ? { s: 1, p: [] } : null;
  try {
    const o = JSON.parse(v);
    const s = [1, 2, 3].includes(o && o.s) ? o.s : 1;
    const known = new Set(CHIPS.map((c) => c.id));
    const p = Array.isArray(o && o.p) ? o.p.filter((x) => known.has(x)) : [];
    return { s, p };
  } catch (_) { return null; }
}

/** Does this page open on the first start?  ``cfg``: ui-config (null: not
 *  known — no): the server's ``first_run`` alone decides, for an
 *  administrator — the old guide's key (``onboarded``) and this browser's
 *  ``sb_first_run_v1`` (``state``) do not hold it back (a fresh install at
 *  an address this browser knew).  (Steps under way here after step 1 —
 *  ui-config ``first_run`` false by then — are home.js's resume: it asks
 *  the account's ``first_run_done`` first.) */
export function firstRunWanted({ cfg, isAdmin } = {}) {
  return !!cfg && cfg.first_run === true && !!isAdmin;
}

/** Step 1's Skip leads to the online collections (there are some and the
 *  server is not in offline mode). */
export function onlineSkip(cfg) {
  return !!cfg && !cfg.offline && Array.isArray(cfg.catalogue_roots) && cfg.catalogue_roots.length > 0;
}

/** Step 2's chips → the prefs saved: ``view_scope`` "mine" for "Just my own
 *  music" alone, else "all" (D5; nothing picked: "all"). */
export function chipPrefs(picked) {
  const set = new Set(Array.isArray(picked) ? picked : []);
  const onlyOwn = set.has('own') && FAMILIES.every((f) => !set.has(f));
  return { [VIEW_PREF]: onlyOwn ? 'mine' : 'all' };
}

/** The families picked, in FAMILIES order (none picked: every one). */
export function familiesOf(picked) {
  const set = new Set(Array.isArray(picked) ? picked : []);
  const got = FAMILIES.filter((f) => set.has(f));
  return got.length ? got : [...FAMILIES];
}

/** The Track Info tab a tune opens on: Piano for a C64 SID tune, Voices for
 *  one the mixer plays, else Info (``preds``: ti_tabs.js's rules). */
export function tabFor(track, preds = {}) {
  const piano = preds.pianoOffered || pianoOffered;
  const voices = preds.voicesKind || voicesKind;
  try { if (piano(track)) return 'piano'; } catch (_) { /* no rule */ }
  try { if (voices(track)) return 'voices'; } catch (_) { /* no rule */ }
  return 'info';
}

/** The Start-here candidates of a Home reply (piano, voices, pattern tiles'
 *  tunes, in that order). */
export function startCandidates(payload) {
  const rows = payload && Array.isArray(payload.rows) ? payload.rows : [];
  const row = rows.find((r) => r && r.id === 'start');
  const out = [];
  for (const id of ['piano', 'voices', 'pattern']) {
    const it = row && Array.isArray(row.items) ? row.items.find((x) => x && x.k === 'start' && x.id === id) : null;
    for (const t of (it && Array.isArray(it.candidates) ? it.candidates : [])) if (t && t.id != null) out.push(t);
  }
  return out;
}

/** Step 3's tune: ``{track, tab, family, own}`` or null.  ``hints``: GET
 *  /api/home/first-run's ``families`` ({family: {own, tracks}}).  In this
 *  order: own files of the picked families, the picked families' classics
 *  (not when only "Just my own music" was picked), then the same of the
 *  other families, then the Start-here candidates (not for "Just my own
 *  music" alone).  Within each: a tune with a Piano or Voices tab before one
 *  without (nothing picked: every family is picked).
 *  ``strict`` (a scan still running, step 3 just shown): only an own tune
 *  of a picked family with Piano or Voices — else null, and step 3 waits
 *  for the scan a little (``mountFirstRun``). */
export function pickTune({ picked = [], hints = null, start = [], preds = {}, strict = false } = {}) {
  const set = new Set(Array.isArray(picked) ? picked : []);
  const onlyOwn = set.has('own') && FAMILIES.every((f) => !set.has(f));
  const fams = familiesOf(picked);
  const rest = FAMILIES.filter((f) => !fams.includes(f));
  const h = hints && typeof hints === 'object' ? hints : {};
  const listOf = (f, own) => {
    const e = h[f];
    if (!e || !Array.isArray(e.tracks) || !!e.own !== own) return [];
    return e.tracks.filter((t) => t && t.id != null).map((track) => ({ track, family: f, own }));
  };
  if (strict) {
    for (const c of fams.flatMap((f) => listOf(f, true))) {
      const tab = tabFor(c.track, preds);
      if (tab !== 'info') return { ...c, tab };
    }
    return null;
  }
  const tiers = [];
  for (const group of [fams, rest]) {
    tiers.push(group.flatMap((f) => listOf(f, true)));
    if (!onlyOwn) tiers.push(group.flatMap((f) => listOf(f, false)));
  }
  if (!onlyOwn) {
    tiers.push((Array.isArray(start) ? start : []).filter((t) => t && t.id != null)
      .map((track) => ({ track, family: null, own: false })));
  }
  for (const tier of tiers) {
    let first = null;
    for (const c of tier) {
      const tab = tabFor(c.track, preds);
      if (tab !== 'info') return { ...c, tab };
      if (!first) first = { ...c, tab };
    }
    if (first) return first;
  }
  return null;
}

const clean = (s) => (typeof s === 'string' ? s.trim() : '');
/** Is ``pick`` all step 3 can hope for — a tune of a picked family (every
 *  family when none was picked) that opens on Piano or Voices?  While the
 *  scan runs, a lesser one is read again (``mountFirstRun``). */
export function pickSettled(pick, picked) {
  if (!pick || !pick.family || pick.tab === 'info') return false;
  return familiesOf(picked).includes(pick.family);
}

/** Step 3's card words: {title, by, line}. */
export function tuneWords(pick) {
  if (!pick || !pick.track) return null;
  const t = pick.track;
  const title = clean(t.title) || clean(String(t.path || '').split('/').pop()) || 'A tune';
  const who = (x) => (isPlaceholderArtist(x) ? '' : clean(x));
  const by = who(t.artist) || who(t.composer);
  return { title, by, line: WORDS.s3[pick.tab] || WORDS.s3.info };
}

// ── the steps on the page ───────────────────────────────────────────────────

const _el = (tag, cls, text) => {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
};
const _btn = (cls, text, label) => {
  const b = _el('button', cls, text);
  b.type = 'button';
  if (label) b.setAttribute('aria-label', label);
  return b;
};
// (an error answer's words: FastAPI's ``detail`` when it is a sentence)
async function _detail(r) {
  try {
    const d = (await r.json()).detail;
    return typeof d === 'string' ? d : '';
  } catch (_) { return ''; }
}
let _ids = 0;

/** Draw the steps into ``host`` (Home's own slot; hidden while closed).
 *  deps: { Player, cfg() → ui-config or null, payload() → the Home reply
 *  drawn (its Start-here candidates), openTab(tab), putPrefs(patch) →
 *  Promise<bool>, toast?, onChange(open) — Home repaints, preds?,
 *  fetchImpl? }.  → { open({again, resume}), close(), isOpen, step, picked,
 *  update(), el }. */
export function mountFirstRun(host, deps = {}) {
  const doFetch = deps.fetchImpl || ((...a) => fetch(...a));
  const cfg = () => (typeof deps.cfg === 'function' ? deps.cfg() : null) || {};
  const payload = () => (typeof deps.payload === 'function' ? deps.payload() : null) || {};
  const toast = deps.toast || globalThis.window?.Toast || null;
  const uid = ++_ids;
  let isOpen = false;
  let step = 1;
  let picked = [];
  let pick = null;              // step 3's tune (kept once played)
  let played = false;
  let hints = null;             // GET /api/home/first-run ``families`` (null: not read yet)
  let tunesGen = 0;
  let dirs = null;              // GET /api/admin/dirs: {suggest, own: [paths]}
  let dirsGen = 0;
  let browseGen = 0;
  let scanning = false;         // a scan runs (sb:scan-progress — app.js)
  let step3At = 0;              // when step 3 was shown (its wait for the scan)
  let lastAsk = 0;              // step 3's last read while waiting
  let waitTimer = 0;
  let sig3 = null;              // what step 3 shows now (drawn again only on a change)
  let phoneNode = null;         // the phone card (made once per opening)
  let dirsBox = null;           // step 1's "suggestion / already added" slot

  host.textContent = '';
  host.hidden = true;
  host.classList.add('first-run');
  host.setAttribute('role', 'region');
  host.setAttribute('aria-label', WORDS.region);

  const lamps = _el('div', 'first-run-lamps');
  lamps.setAttribute('aria-hidden', 'true');
  for (let i = 1; i <= STEPS; i++) lamps.appendChild(_el('i', 'first-run-lamp'));
  const head = _el('div', 'first-run-head');
  const kicker = _el('p', 'first-run-step');
  const title = _el('h2', 'first-run-title');
  title.tabIndex = -1;
  const sub = _el('p', 'first-run-sub');
  head.append(kicker, title, sub);
  const body = _el('div', 'first-run-body');
  const msg = _el('p', 'first-run-msg');
  msg.setAttribute('role', 'status');
  msg.setAttribute('aria-live', 'polite');
  const foot = _el('div', 'first-run-foot');
  host.append(lamps, head, body, msg, foot);

  function say(text, kind = '') {
    msg.textContent = text || '';
    msg.dataset.kind = kind;
  }
  function changed() { try { deps.onChange?.(isOpen); } catch (_) { /* Home's own */ } }
  function save() { lsSet(FIRST_RUN_KEY, JSON.stringify({ s: step, p: picked })); }
  function put(patch) {
    if (typeof deps.putPrefs === 'function') return Promise.resolve(deps.putPrefs(patch)).catch(() => false);
    return doFetch('/api/me/prefs', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' }, credentials: 'same-origin',
      body: JSON.stringify(patch),
    }).then((r) => !!(r && r.ok)).catch(() => false);
  }

  function finish(reason) {
    lsSet(FIRST_RUN_KEY, 'done');
    lsSet(ONBOARDED_KEY, '1');
    put({ first_run_done: true }).then((ok) => { if (!ok) toast?.error?.(WORDS.failed); });
    host.dataset.ended = reason;
    ctl.close();
  }

  function go(n) {
    step = n;
    save();
    if (n === 3) {
      step3At = Date.now();
      pick = null;
      played = false;
      hints = null;
      clearTimeout(waitTimer);
      // (the wait's end: whatever there is then)
      waitTimer = setTimeout(() => refresh3(), WAIT_MS + 50);
      loadTunes();
    }
    paint();
    title.focus({ preventScroll: true });
  }

  function paint() {
    kicker.textContent = WORDS.stepOf(step);
    [...lamps.children].forEach((l, i) => {
      l.classList.toggle('is-on', i + 1 === step);
      l.classList.toggle('is-done', i + 1 < step);
    });
    host.dataset.step = String(step);
    sig3 = null;
    dirsBox = null;
    body.textContent = '';
    foot.textContent = '';
    if (step === 1) paintStep1();
    else if (step === 2) paintStep2();
    else paintStep3(true);
  }

  // ── step 1 ──
  function paintStep1() {
    const w = WORDS.s1;
    title.textContent = w.title;
    sub.textContent = w.sub;
    dirsBox = _el('div', 'first-run-dirs');
    const row = _el('div', 'first-run-row');
    const input = _el('input', 'first-run-path');
    input.type = 'text';
    input.placeholder = w.path;
    input.setAttribute('aria-label', w.pathLabel);
    input.autocapitalize = 'off';
    input.spellcheck = false;
    input.setAttribute('autocorrect', 'off');
    const box = _el('div', 'first-run-browse');
    box.id = `first-run-browse-${uid}`;
    box.hidden = true;
    const browse = _btn('first-run-key', w.browse);
    browse.dataset.act = 'browse';
    browse.setAttribute('aria-expanded', 'false');
    browse.setAttribute('aria-controls', box.id);
    const add = _btn('first-run-key first-run-key-lead', w.add);
    add.dataset.act = 'add';
    row.append(input, browse, add);
    const share = _btn('first-run-link', w.share);
    share.dataset.act = 'share';
    body.append(dirsBox, row, box, share);
    add.addEventListener('click', () => addFolder(input.value.trim(), add));
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); addFolder(input.value.trim(), add); }
    });
    browse.addEventListener('click', () => {
      if (!box.hidden) { box.hidden = true; browseGen++; browse.setAttribute('aria-expanded', 'false'); return; }
      browseTo(box, input, input.value.trim(), browse);
    });
    share.addEventListener('click', openShares);
    const skip = _btn('first-run-key first-run-skip', onlineSkip(cfg()) ? w.skipOnline : w.skip);
    skip.dataset.act = 'skip';
    skip.addEventListener('click', () => finish('skip-1'));
    foot.append(skip);
    fillDirs();
    if (dirs == null) loadDirs();
  }
  // (filled in place when the answer lands: typing in the path field and
  // the focus are kept)
  function fillDirs() {
    if (!dirsBox || !dirs) return;
    const w = WORDS.s1;
    dirsBox.textContent = '';
    if (dirs.suggest && !dirs.own.includes(dirs.suggest)) {
      const sug = _el('div', 'first-run-suggest');
      sug.appendChild(_el('span', 'first-run-suggest-text', suggestText(dirs.suggest, dirs.kind)));
      const k = _btn('first-run-key first-run-key-lead', w.suggestKey(dirs.suggest));
      k.dataset.act = 'suggest';
      k.addEventListener('click', () => addFolder(dirs.suggest, k));
      sug.appendChild(k);
      dirsBox.appendChild(sug);
    }
    if (dirs.own.length) {
      const have = _el('div', 'first-run-suggest first-run-have');
      have.appendChild(_el('span', 'first-run-suggest-text', `${w.have} ${dirs.own.join(', ')}`));
      const k = _btn('first-run-key first-run-key-lead', w.next);
      k.dataset.act = 'next';
      k.addEventListener('click', () => go(2));
      have.appendChild(k);
      dirsBox.appendChild(have);
    }
  }
  function loadDirs() {
    const gen = ++dirsGen;
    doFetch('/api/admin/dirs', { credentials: 'same-origin' })
      .then((r) => (r && r.ok ? r.json() : null))
      .then((j) => {
        if (gen !== dirsGen) return;
        const list = j && Array.isArray(j.dirs) ? j.dirs : [];
        dirs = {
          suggest: j && typeof j.suggest === 'string' ? j.suggest : '',
          kind: j && typeof j.suggest_kind === 'string' ? j.suggest_kind : '',
          own: list.filter((d) => d && !d.catalogue && typeof d.path === 'string' && d.path).map((d) => d.path),
        };
        fillDirs();
      }).catch(() => { if (gen === dirsGen) { dirs = { suggest: '', own: [] }; fillDirs(); } });
  }
  async function browseTo(box, input, path, key) {
    const gen = ++browseGen;
    box.hidden = false;
    key?.setAttribute('aria-expanded', 'true');
    box.setAttribute('aria-busy', 'true');
    let data = null, err = '';
    try {
      const r = await doFetch(`/api/admin/dirs/browse?path=${encodeURIComponent(path || '')}`, { credentials: 'same-origin' });
      if (r && r.ok) data = await r.json();
      else err = (r && await _detail(r)) || `HTTP ${r ? r.status : '?'}`;
    } catch (_) { err = 'Network error.'; }
    if (gen !== browseGen) return;
    box.removeAttribute('aria-busy');
    box.textContent = '';
    if (!data) {
      // (a typed path that isn't a folder: the server's own start, saying why)
      if (path) { await browseTo(box, input, '', key); say(err, 'err'); return; }
      box.appendChild(_el('p', 'first-run-browse-note', err));
      return;
    }
    const bar = _el('div', 'first-run-browse-head');
    const up = _btn('first-run-key', WORDS.s1.up);
    up.disabled = !data.parent;
    up.addEventListener('click', () => data.parent && browseTo(box, input, data.parent, key));
    const where = _el('code', 'first-run-browse-path', data.path);
    const use = _btn('first-run-key first-run-key-lead', WORDS.s1.use);
    use.dataset.act = 'use';
    use.addEventListener('click', () => {
      input.value = data.path;
      box.hidden = true;
      browseGen++;
      key?.setAttribute('aria-expanded', 'false');
      input.focus();
    });
    const close = _btn('first-run-key', '\u00d7', WORDS.s1.closeBrowse);
    close.addEventListener('click', () => { box.hidden = true; browseGen++; key?.setAttribute('aria-expanded', 'false'); key?.focus(); });
    bar.append(up, where, use, close);
    const list = _el('div', 'first-run-browse-list');
    list.setAttribute('role', 'group');
    list.setAttribute('aria-label', 'Folders');
    for (const d of Array.isArray(data.dirs) ? data.dirs : []) {
      const b = _btn('first-run-browse-item', `${d.link ? '\u21aa ' : '\ud83d\udcc1 '}${d.name}`);
      b.title = d.path;
      b.addEventListener('click', () => browseTo(box, input, d.path, key)
        .then(() => box.querySelector('.first-run-browse-item, .first-run-key')?.focus()));
      list.appendChild(b);
    }
    if (!list.children.length) list.appendChild(_el('p', 'first-run-browse-note', WORDS.s1.noFolders));
    box.append(bar, list);
  }
  async function addFolder(path, key) {
    if (!path || (key && key.disabled)) return;
    if (key) { key.disabled = true; key.dataset.label = key.textContent; key.textContent = WORDS.s1.adding; }
    say('');
    let ok = false, err = '';
    try {
      // (no ``scan_zips``: the server's own setting stays as it is)
      const r = await doFetch('/api/admin/dirs', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, credentials: 'same-origin',
        body: JSON.stringify({ path }),
      });
      ok = !!(r && r.ok);
      if (!ok) err = (r && await _detail(r)) || `Couldn\u2019t add it (HTTP ${r ? r.status : '?'}).`;
    } catch (_) { err = 'Network error.'; }
    if (key && key.isConnected) { key.disabled = false; key.textContent = key.dataset.label || WORDS.s1.add; }
    if (!ok) { say(err, 'err'); return; }
    if (!isOpen || step !== 1) return;
    try { document.dispatchEvent(new CustomEvent('soniqboom:dirs-changed')); } catch (_) { /* no DOM */ }
    scanning = true;              // (adding a folder starts its scan — api/admin.py)
    go(2);
    say(WORDS.s1.added(path), 'ok');
  }
  function openShares() {
    openSettings('music-folders');
    // (the Music folders page's "Network Share" tab — admin.js wires it)
    let tries = 0;
    const t = setInterval(() => {
      const tab = document.querySelector('.admin-source-toggle .source-tab[data-source="network"]');
      if ((tab && tab.offsetParent) || ++tries > 30) {
        clearInterval(t);
        if (tab && tab.offsetParent) tab.click();
      }
    }, 100);
  }

  // ── step 2 ──
  function paintStep2() {
    const w = WORDS.s2;
    title.textContent = w.title;
    sub.textContent = w.sub;
    const chips = _el('div', 'first-run-chips');
    chips.setAttribute('role', 'group');
    chips.setAttribute('aria-label', w.title);
    for (const c of CHIPS) {
      const b = _btn('first-run-chip', c.label);
      b.dataset.chip = c.id;
      b.setAttribute('aria-pressed', picked.includes(c.id) ? 'true' : 'false');
      b.addEventListener('click', () => {
        picked = picked.includes(c.id) ? picked.filter((x) => x !== c.id) : [...picked, c.id];
        b.setAttribute('aria-pressed', picked.includes(c.id) ? 'true' : 'false');
        save();
      });
      chips.appendChild(b);
    }
    body.append(chips);
    const skip = _btn('first-run-key first-run-skip', w.skip);
    skip.dataset.act = 'skip';
    skip.addEventListener('click', () => finish('skip-2'));
    const next = _btn('first-run-key first-run-key-lead', w.next);
    next.dataset.act = 'next';
    next.addEventListener('click', async () => {
      next.disabled = true;
      const prefs = chipPrefs(picked);
      const ok = await put(prefs);
      next.disabled = false;
      if (!isOpen || step !== 2) return;
      if (!ok) toast?.error?.(WORDS.failed);
      // (the lists' View switch reads the account's choice again — library.js)
      else try { document.dispatchEvent(new CustomEvent('sb:view-scope-saved', { detail: { scope: prefs[VIEW_PREF] } })); } catch (_) { /* no DOM */ }
      go(3);
      say('');
    });
    foot.append(skip, next);
  }

  // ── step 3 ──
  // (while the scan that step 1 started runs, step 3 waits up to WAIT_MS for
  // an own tune of what was picked before it offers anything else)
  const waiting = () => scanning && Date.now() - step3At < WAIT_MS;
  function choose() {
    return pickTune({ picked, hints, start: startCandidates(payload()),
                      preds: deps.preds || {}, strict: waiting() });
  }
  function loadTunes() {
    const gen = ++tunesGen;
    lastAsk = Date.now();
    return doFetch('/api/home/first-run', { credentials: 'same-origin' })
      .then((r) => (r && r.ok ? r.json() : null))
      .then((j) => {
        if (gen !== tunesGen || !isOpen) return;
        hints = j && j.families && typeof j.families === 'object' ? j.families : {};
        // (the search indexes still being built: ask again in a moment)
        if (j && j.warming) setTimeout(() => { if (gen === tunesGen && isOpen && step === 3 && !played) loadTunes(); }, 3000);
        refresh3();
      }).catch(() => { if (gen === tunesGen && isOpen) { hints = hints || {}; refresh3(); } });
  }
  function refresh3() {
    if (isOpen && step === 3 && !played) paintStep3(false);
  }
  function phoneCard() {
    if (phoneNode) return phoneNode;
    phoneNode = _el('div', 'first-run-phone');
    phoneNode.appendChild(_el('h3', 'first-run-phone-title', WORDS.s3.phone));
    const card = _el('div', 'first-run-phone-card');
    const c = cfg();
    renderPhoneCard(card, {
      target: phoneTarget({ publicUrl: c.public_url, origin: globalThis.location?.origin, isAdmin: true }),
      canCreatePassword: c.can_create_app_password !== false,
      onCreatePassword: () => openSettings('account', 'my-subsonic-password'),
      onSetAddress: () => openSettings('services', 'public-address'),
    });
    card.querySelector('.phone-card-pw')?.classList.add('home-key');   // (Home's key look)
    phoneNode.appendChild(card);
    return phoneNode;
  }
  // Drawn again only when what it shows changed (a re-read every few
  // seconds keeps the focus and a press under way); the focus stays on the
  // key it was on.
  function paintStep3(force) {
    const w = WORDS.s3;
    if (!played) pick = choose();
    const wait = waiting() || hints === null;
    const sig = JSON.stringify([pick && pick.track.id, pick && pick.tab, played, wait]);
    if (!force && sig === sig3) return;
    sig3 = sig;
    const act = host.contains(document.activeElement) ? document.activeElement?.dataset?.act : null;
    title.textContent = w.title;
    const words = tuneWords(pick);
    sub.textContent = words ? words.line : '';
    body.textContent = '';
    foot.textContent = '';
    if (words) {
      const card = _el('div', 'first-run-tune');
      card.dataset.tab = pick.tab;
      const go3 = _btn('first-run-play', '', `${played ? w.playing : w.play} ${words.title}${words.by ? ` by ${words.by}` : ''}`);
      go3.dataset.act = 'play';
      go3.appendChild(_el('span', 'first-run-play-glyph', '\u25b6'));
      const text = _el('span', 'first-run-play-text');
      text.append(_el('span', 'first-run-tune-title', words.title));
      if (words.by) text.append(_el('span', 'first-run-tune-by', words.by));
      go3.appendChild(text);
      go3.appendChild(_el('span', 'first-run-tune-tab', pick.tab.toUpperCase()));
      go3.addEventListener('click', playIt);
      card.appendChild(go3);
      if (played) card.classList.add('is-playing');
      body.appendChild(card);
      if (scanning && !played && !pickSettled(pick, picked)) body.appendChild(_el('p', 'first-run-note', w.scanning));
    } else if (wait) {
      body.appendChild(_el('p', 'first-run-none', w.looking));
    } else {
      const set = new Set(picked);
      const onlyOwn = set.has('own') && FAMILIES.every((f) => !set.has(f));
      body.appendChild(_el('p', 'first-run-none', onlyOwn ? w.noneOwn : w.none));
      const again = _btn('first-run-key', w.again);
      again.dataset.act = 'again';
      again.addEventListener('click', () => { again.disabled = true; loadTunes(); });
      body.appendChild(again);
    }
    if (cfg().phone_card !== false) body.appendChild(phoneCard());
    if (!played) {
      const skip = _btn('first-run-key first-run-skip', w.skip);
      skip.dataset.act = 'skip';
      skip.addEventListener('click', () => finish('skip-3'));
      foot.append(skip);
    }
    const done = _btn('first-run-key first-run-key-lead', w.done);
    done.dataset.act = 'done';
    done.addEventListener('click', () => finish(played ? 'done' : 'done-unplayed'));
    foot.append(done);
    if (act) host.querySelector(`[data-act="${act}"]`)?.focus({ preventScroll: true });
  }
  // ▶ — in the click's own call stack: the player's start (and the audio
  // graph's wake-up) happens here.
  function playIt() {
    if (!pick || !deps.Player) return;
    deps.Player.setQueue([pick.track], 0, { oneOff: true });   // (on its own: no autoplay after it)
    played = true;
    if (pick.tab === 'piano' || pick.tab === 'voices') {
      // (Voices / Piano were opened for this account: their one-time hint is done)
      put({ voices_opened: true });
    }
    try { deps.openTab?.(pick.tab); } catch (_) { /* Track Info's own */ }
    paintStep3(true);
  }

  // A scan: step 3 waits for it a little (asking again at most every
  // ASK_GAP_MS), and reads once more when it ends.
  const onScan = (e) => {
    const m = (e && e.detail) || {};
    if (m.silent) return;
    const was = scanning;
    scanning = !!m.running;
    if (!isOpen || step !== 3 || played) return;
    if (scanning) {
      if (waiting() && !pickSettled(pick, picked) && Date.now() - lastAsk > ASK_GAP_MS) loadTunes();
    } else if (was) loadTunes();
  };
  // A folder added in Settings (a network share) while step 1 is open: it
  // lists it, with Next.
  const onDirs = () => { if (isOpen && step === 1) loadDirs(); };
  try {
    document.addEventListener('sb:scan-progress', onScan);
    document.addEventListener('soniqboom:dirs-changed', onDirs);
  } catch (_) { /* no DOM */ }

  const ctl = {
    el: host,
    get isOpen() { return isOpen; },
    get step() { return step; },
    get picked() { return [...picked]; },
    /** Show the steps: from step 1 (``again``: "Set up again" — the focus
     *  goes to the steps), or where this browser left them (``resume``:
     *  ``readState``'s {s, p}). */
    open({ again = false, resume = null } = {}) {
      if (isOpen && !again) return;
      lsSet(ONBOARDED_KEY, '1');           // (the guide stays away)
      isOpen = true;
      step = resume && !again ? resume.s : 1;
      picked = resume && !again ? [...resume.p] : [];
      pick = null;
      played = false;
      hints = null;
      dirs = null;
      dirsGen++;
      phoneNode = null;
      host.hidden = false;
      delete host.dataset.ended;
      say('');
      save();
      if (step === 3) {
        step3At = Date.now();
        clearTimeout(waitTimer);
        waitTimer = setTimeout(() => refresh3(), WAIT_MS + 50);
        loadTunes();
      }
      paint();
      changed();
      if (again) title.focus({ preventScroll: false });
    },
    close() {
      if (!isOpen) return;
      isOpen = false;
      browseGen++;
      tunesGen++;
      dirsGen++;
      clearTimeout(waitTimer);
      host.hidden = true;
      changed();
    },
    /** A new Home reply: step 3's Start-here fallback may change. */
    update() { refresh3(); },
    /** The external address changed (Settings): the phone card again. */
    addressChanged() { phoneNode = null; if (isOpen && step === 3) paintStep3(true); },
  };
  return ctl;
}
