// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The client of "Audio and source", one instrument alone and several tunes in
// one ZIP (js/export_audio.js) against a stub player, notices and server: what
// is asked (the query, the JSON body), who is offered what (the options), the
// words of every phase, the notice's keys (Cancel, Hide), what is read out,
// and the refusals (the cap asks nothing; Try again sends the same list).
// Run: node --test tests/js/export_tunes.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import * as nodeModule from 'node:module';

const HOOKS = typeof nodeModule.registerHooks === 'function';
const skip = HOOKS ? false : 'needs node:module registerHooks (Node 22.15 or later)';

globalThis.__etPlayer = {
  stereoWidth: 80,
  isRenderedTrack: (t) => /^(SID|ProTracker|TFMX)$/.test(t.format || ''),
};
if (HOOKS) nodeModule.registerHooks({
  resolve(specifier, context, next) {
    if (context.parentURL && context.parentURL.includes('/export_audio.js') && specifier === './player.js') {
      return { url: 'data:text/javascript,' + encodeURIComponent('export const Player = globalThis.__etPlayer;'),
               shortCircuit: true };
    }
    return next(specifier, context);
  },
});

const clicked = [];
class Node_ {
  constructor() { this.children = []; this.attrs = {}; this._t = ''; }
  set textContent(v) { this._t = String(v); this.children = []; }
  get textContent() { return this._t + this.children.map((c) => c.textContent).join(''); }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  appendChild(c) { this.children.push(c); return c; }
}
globalThis.document = {
  createElement: (tag) => (tag === 'a'
    ? { style: {}, click() { clicked.push(this.href); }, remove() {} } : new Node_()),
  body: { appendChild() {} },
};

// ``toasts``: every notice ({kind, msg, label, opts, el, onAction}); ``said``:
// what the live regions read out (a notice's words, Toast.announce's lines).
const toasts = [], said = [];
globalThis.window = {
  Toast: {
    action(msg, label, onAction, ms, opts) {
      const span = new Node_(); span.textContent = msg;
      const el = { firstChild: span, isConnected: true, _sbLeaving: false };
      toasts.push({ kind: 'action', msg, label, ms, opts, el, onAction });
      said.push(msg);
      return el;
    },
    dismiss(el) { el.isConnected = false; el._sbLeaving = true; },
    announce(m) { said.push(m); },
    info(msg) { toasts.push({ kind: 'info', msg }); said.push(msg); },
    error(msg) { toasts.push({ kind: 'error', msg }); said.push(msg); },
  },
};

// The server: ``plan.options`` (GET /api/exports/options), ``plan.post`` (the
// POST's answer), ``plan.polls`` (the states read in turn).  ``calls``: what
// was asked, with a POST's body.
let calls = [], plan = null;
globalThis.fetch = async (url, opts = {}) => {
  const method = opts.method || 'GET';
  calls.push({ method, url, body: opts.body ? JSON.parse(opts.body) : null });
  await new Promise((r) => setTimeout(r, 1));
  if (url === '/api/exports/options') {
    return { ok: true, status: 200, json: async () => plan.options };
  }
  if (method === 'POST') {
    const p = Array.isArray(plan.post) ? plan.post.shift() : plan.post;
    return { ok: p.status < 300, status: p.status, json: async () => p.body };
  }
  if (method === 'DELETE') return { status: 200, ok: true, json: async () => ({ ok: true }) };
  const st = plan.polls.length > 1 ? plan.polls.shift() : plan.polls[0];
  return { status: 200, ok: true, json: async () => st };
};
const tick = (ms = 5) => new Promise((r) => setTimeout(r, ms));

const EA = HOOKS ? await import('../../soniqboom/frontend/js/export_audio.js') : {};
const OPTS = { source: true, source_for: 'all', tunes_max: 50 };
function reset(p) { calls = []; clicked.length = 0; plan = { options: OPTS, polls: [], ...p }; toasts.length = 0; said.length = 0; }
const posts = () => calls.filter((c) => c.method === 'POST');

const SID = { id: 's1', title: 'Three chips', format: 'SID' };
const MOD = { id: 'm1', title: 'Action', format: 'ProTracker' };
const TFMX = { id: 'x1', title: 'Acieed', format: 'TFMX', subsong: 2 };
const MP3 = { id: 'p1', title: 'Song', format: 'MP3' };

// ── who is offered what ────────────────────────────────────────────────────

test('Audio and source: offered by the options — for every rendered tune, or those without a Voices tab', { skip }, () => {
  const hasVoices = (t) => t.format === 'SID';
  assert.equal(EA.sourceOffered(SID, OPTS, hasVoices), true);                 // (O3 "all")
  assert.equal(EA.sourceOffered(SID, { ...OPTS, source_for: 'no-voices' }, hasVoices), false);
  assert.equal(EA.sourceOffered(TFMX, { ...OPTS, source_for: 'no-voices' }, hasVoices), true);
  assert.equal(EA.sourceOffered(TFMX, { ...OPTS, source: false }, hasVoices), false);   // (O5: not this account)
  assert.equal(EA.sourceOffered(TFMX, null, hasVoices), false);               // (not read yet)
  assert.equal(EA.sourceOffered(MP3, OPTS, hasVoices), false);                // (not a rendered tune)
});

test('the savable tunes of a selection: rendered, not offline, not one that can\'t be played, each tune once', { skip }, () => {
  const got = EA.savableTunes([SID, MP3, { ...MOD, offline: 'share' }, { ...TFMX, defect: 'unplayable' },
                               TFMX, { ...TFMX }, { ...TFMX, subsong: 3 }, null, { id: 'st', format: 'SID', stationId: 'r' }]);
  assert.deepEqual(got.map((t) => `${t.id}|${t.subsong ?? ''}`), ['s1|', 'x1|2', 'x1|3']);
  // the server's rule: undecodable and empty can't be played either; a partial tune plays
  const d = EA.savableTunes([{ ...MOD, id: 'c', defect: 'corrupt' }, { ...MOD, id: 'e', defect: 'empty' },
                             { ...MOD, id: 'p', defect: 'partial' }]);
  assert.deepEqual(d.map((t) => t.id), ['p']);
});

// ── one instrument alone ───────────────────────────────────────────────────

test('one instrument: asked by its number; its words name it as its file does', { skip }, async () => {
  reset({ post: { status: 202, body: { id: 'i1', state: 'done', progress: 1, filename: 'Action - 03 Bass.flac', size: 3e6, width: 80 } } });
  const st = await EA.startExport(MOD, { kind: 'instrument', instrument: 3 }).done;
  assert.equal(posts()[0].url, '/api/tracks/m1/export?kind=instrument&instrument=3&width=80');
  const job = { kind: 'instrument', voiceName: '03 Bass', title: 'Action', family: 'tracker' };
  assert.equal(EA.startAnnouncement(job), 'Saving “03 Bass” of “Action”.');
  assert.equal(EA.lineView({ ...job, st: { phase: 'files', progress: 0.4 } }).text, '“03 Bass”: making the FLAC…');
  assert.equal(EA.doneText(job, st), 'Sent to your downloads: “Action - 03 Bass.flac” (3.0 MB). At stereo width 80 %.');
  const never = EA.lineView({ ...job, end: { state: 'error', error: '“03 Bass” is never heard in this tune.' } });
  assert.deepEqual([never.text, never.key], ['Not saved: “03 Bass” is never heard in this tune.', null]);
});

// ── Audio and source ───────────────────────────────────────────────────────

test('Audio and source: kind=source, Save audio\'s phases in a notice, then what the ZIP holds', { skip }, async () => {
  reset({ post: { status: 202, body: { id: 'a1', state: 'rendering', phase: 'render', progress: 0 } },
          polls: [{ state: 'rendering', phase: 'files', progress: 0.5 },
                  { state: 'done', phase: 'files', progress: 1, id: 'a1', filename: 'Acieed.zip', size: 4_200_000,
                    width: 100, source: true, source_files: 2 }] });
  const h = EA.saveAudioWithSource(TFMX);
  assert.equal(EA.saveAudioWithSource(TFMX), h);                  // (a second click: the same one)
  const prog = toasts[0];
  assert.deepEqual([prog.label, prog.opts], ['Cancel', { closable: false, kind: 'progress', hide: false }]);
  assert.equal(prog.msg, 'Saving “Acieed” with its source…');
  await h.done; await tick();
  assert.equal(posts()[0].url, '/api/tracks/x1/export?kind=source&subsong=2&width=80');
  const end = toasts[toasts.length - 1];
  assert.equal(end.label, 'Download again');
  assert.equal(end.opts.kind, 'ok');                              // (N4: the green lamp)
  assert.equal(end.msg, 'Sent to your downloads: “Acieed” (4.2 MB) — the FLAC and 2 source files.');
  assert.deepEqual(clicked, ['/api/exports/a1/file']);
});

test('Audio and source done: one file, some unreadable, none readable', { skip }, () => {
  const job = { kind: 'source', title: 'T' };
  const base = { filename: 'T.zip', size: 1_000_000, width: 100 };
  assert.equal(EA.doneText(job, { ...base, source: true, source_files: 1 }),
    'Sent to your downloads: “T” (1.0 MB) — the FLAC and 1 source file.');
  assert.equal(EA.doneText(job, { ...base, source: true, source_files: 3, source_missing: 2 }),
    'Sent to your downloads: “T” (1.0 MB) — the FLAC and 3 source files; 2 couldn’t be read and aren’t included.');
  assert.equal(EA.doneText(job, { ...base, source: false, source_missing: 1 }),
    'Sent to your downloads: “T” (1.0 MB) — the FLAC; the source couldn’t be read, so it isn’t included.');
  assert.equal(EA.toastView({ ...job, st: { phase: 'render' }, startedAt: Date.now() }).text, 'Rendering “T” first…');
  assert.equal(EA.toastView({ ...job, st: { phase: 'files' } }).text, 'Saving “T” with its source…');
});

// ── several tunes ──────────────────────────────────────────────────────────

const RUN = (over = {}) => ({ id: 'z1', kind: 'tunes', state: 'rendering', phase: 'files', progress: 0,
                              files_done: 0, files_total: 3, skipped: 1, current_title: 'Three chips', ...over });

test('several tunes: the whole selection posted in order, the notice from the server\'s answer, Cancel and Hide', { skip }, async () => {
  reset({ post: { status: 202, body: RUN() },
          polls: [RUN({ progress: 0.34, files_done: 1, current_title: 'Action' }),
                  RUN({ progress: 0.67, files_done: 2, current_title: 'Acieed' }),
                  { ...RUN(), state: 'done', progress: 1, files_done: 3, saved: 3, skipped: 1,
                    filename: 'Mixed - 3 tunes.zip', size: 52_000_000 }] });
  let accepted = 0;
  const halfWas = EA.HALF_AFTER.ms;
  EA.HALF_AFTER.ms = 0;                     // ("Half done." waits ≥ 5 s: not in test time)
  const h = await EA.saveTunes([SID, MP3, MOD, TFMX], { onAccepted: () => { accepted++; } });
  const p = posts()[0];
  assert.equal(p.url, '/api/exports');
  assert.deepEqual(p.body, { tunes: [{ id: 's1' }, { id: 'p1' }, { id: 'm1' }, { id: 'x1', subsong: 2 }], width: 80 });
  await tick(20);
  assert.equal(accepted, 1);                                       // (the selection goes on the 202)
  const prog = toasts[0];
  assert.deepEqual([prog.label, prog.opts], ['Cancel', { closable: false, kind: 'progress', hide: true }]);
  assert.equal(prog.msg, 'Saving 3 tunes as FLAC (1 of the selection can’t be saved this way)');
  await h.done; await tick();
  EA.HALF_AFTER.ms = halfWas;
  // the count is aria-hidden: never read out; "Half done." once; ≤ 3 things said
  const count = prog.el.firstChild.children[0];
  assert.equal(count.attrs['aria-hidden'], 'true');
  assert.ok(!said.some((x) => /of 3 done/.test(x)), said.join(' | '));
  assert.equal(said.filter((x) => x === 'Half done.').length, 1);
  assert.ok(said.length <= 3, said.join(' | '));
  const end = toasts[toasts.length - 1];
  assert.equal(end.msg, 'Sent to your downloads: “Mixed - 3 tunes” (52.0 MB) — 3 tunes as FLAC. '
    + '1 couldn’t be saved; About these files.txt lists it.');   // (P6: one — "it")
  assert.deepEqual([end.label, end.opts.kind], ['Download again', 'ok']);
  assert.deepEqual(clicked, ['/api/exports/z1/file']);
});

test('several tunes running: the words stay, how far it is changes beside them', { skip }, () => {
  const job = { kind: 'tunes', count: 3, leftAtStart: 0, st: RUN({ files_done: 1, current_title: 'Action', skipped: 0 }) };
  assert.deepEqual(EA.toastView(job), { text: 'Saving 3 tunes as FLAC', count: ' — 1 of 3 done, now “Action”' });
  assert.equal(EA.startAnnouncement(job), 'Saving 3 tunes as FLAC.');
  assert.equal(EA.doneText(job, { filename: 'A - B.zip', size: 2e6, saved: 1, skipped: 0 }),
    'Sent to your downloads: “A - B” (2.0 MB) — 1 tune as FLAC.');
  assert.equal(EA.doneText(job, { filename: 'A - B.zip', size: 2e6, saved: 4, skipped: 2 }),
    'Sent to your downloads: “A - B” (2.0 MB) — 4 tunes as FLAC. 2 couldn’t be saved; About these files.txt lists them.');
});

test('more savable tunes than one ZIP takes: the error notice, nothing asked', { skip }, async () => {
  reset({ post: { status: 202, body: RUN() } });
  const many = Array.from({ length: 51 }, (_, i) => ({ id: `s${i}`, title: `T${i}`, format: 'SID' }));
  const h = await EA.saveTunes([...many, MP3]);
  assert.equal(h, null);
  assert.equal(posts().length, 0);
  assert.deepEqual(toasts.map((t) => [t.kind, t.msg]),
    [['error', 'Select at most 50 tunes to save at once — 51 of the selected tracks can be saved.']]);
  // (50: asked)
  reset({ post: { status: 202, body: RUN() }, polls: [RUN()] });
  const h50 = await EA.saveTunes(many.slice(0, 50));
  assert.equal(posts()[0].body.tunes.length, 50);
  h50.cancel(); await h50.done;
});

test('a refusal keeps the selection; Try again sends the same list again', { skip }, async () => {
  reset({ post: [{ status: 429, body: { detail: 'Other exports are still being made — try again when they are done.' } },
                 { status: 202, body: RUN() }],
          polls: [{ ...RUN(), state: 'done', progress: 1, saved: 3, skipped: 0, filename: 'x.zip', size: 1e6 }] });
  let accepted = 0;
  const h = await EA.saveTunes([SID, MOD, TFMX], { onAccepted: () => { accepted++; } });
  await h.done; await tick();
  assert.equal(accepted, 0);
  const err = toasts[toasts.length - 1];
  assert.equal(err.msg, 'Other exports are still being made — try again when they are done.');
  assert.deepEqual([err.label, err.opts.kind], ['Try again', 'error']);
  err.onAction();
  await tick(30);
  const [a, b] = posts();
  assert.deepEqual(b.body, a.body);
  assert.equal(posts().length, 2);
  assert.equal(accepted, 1);                       // (the Try again taken: the selection goes)
});

test('the same list again before the server answered: one request, one ZIP', { skip }, async () => {
  reset({ post: { status: 202, body: RUN() },
          polls: [{ ...RUN(), state: 'done', progress: 1, saved: 3, skipped: 0, filename: 'x.zip', size: 1e6 }] });
  let accepted = 0;
  const [h1, h2] = await Promise.all([EA.saveTunes([SID, MOD, TFMX], { onAccepted: () => { accepted++; } }),
                                      EA.saveTunes([SID, MOD, TFMX], { onAccepted: () => { accepted++; } })]);
  assert.equal(h1, h2);
  await h1.done; await tick();
  assert.equal(posts().length, 1);
  assert.equal(accepted, 1);
  assert.equal(toasts.filter((t) => t.opts?.kind === 'progress').length, 1);
  // answered: the same list is a new request (the selection was cleared; asked again on purpose)
  reset({ post: { status: 202, body: RUN() },
          polls: [{ ...RUN(), state: 'done', progress: 1, saved: 3, skipped: 0, filename: 'x.zip', size: 1e6 }] });
  const h3 = await EA.saveTunes([SID, MOD, TFMX]);
  assert.notEqual(h3, h1);
  await h3.done;
  assert.equal(posts().length, 1);
});

test('none saved: the server\'s sentence; the renders failed — Try again', { skip }, async () => {
  reset({ post: { status: 202, body: RUN() },
          polls: [{ ...RUN(), state: 'error', error: 'None of these tunes could be saved: the renders failed.' }] });
  const h = await EA.saveTunes([SID, MOD]);
  await h.done; await tick();
  const end = toasts[toasts.length - 1];
  assert.equal(end.msg, 'None of these tunes could be saved: the renders failed.');
  assert.equal(end.label, 'Try again');
  // (offline shares: nothing to try again)
  reset({ post: { status: 422, body: { detail: 'None of these tunes could be saved: their shares are offline.' } } });
  const h2 = await EA.saveTunes([SID, MOD]);
  await h2.done; await tick();
  assert.deepEqual(toasts.map((t) => [t.kind, t.msg]),
    [['error', 'None of these tunes could be saved: their shares are offline.']]);
});

test('several tunes cancelled: nothing downloaded, the job removed, said so', { skip }, async () => {
  reset({ post: { status: 202, body: RUN() }, polls: [RUN()] });
  const h = await EA.saveTunes([SID, MOD]);
  await tick(20);
  toasts[0].onAction();                                           // (Cancel)
  await h.done; await tick(10);
  assert.ok(calls.some((c) => c.method === 'DELETE' && c.url === '/api/exports/z1'));
  assert.deepEqual(clicked, []);
  assert.equal(toasts[toasts.length - 1].msg, 'Cancelled — the ZIP was not saved.');
});

test('one savable tune in the selection: Save audio of it, no ZIP of one', { skip }, async () => {
  reset({ post: { status: 202, body: { id: 'o1', state: 'done', progress: 1, filename: 'S.flac', size: 1e6 } } });
  let accepted = 0;
  await EA.saveTunes([MP3, SID], { onAccepted: () => { accepted++; } });
  await tick(20);
  assert.equal(accepted, 1);
  assert.equal(posts()[0].url, '/api/tracks/s1/export?kind=audio&width=80');
  // refused: the selection stays (taken only with the server's answer)
  reset({ post: { status: 429, body: { detail: 'Other exports are still being made — try again when they are done.' } } });
  accepted = 0;
  const h = await EA.saveTunes([MP3, MOD], { onAccepted: () => { accepted++; } });
  await h.done; await tick();
  assert.equal(accepted, 0);
});
