// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// "Save audio" and stems, the client (js/export_audio.js) against a stub
// player, DOM and server: the export asked for with the tune's subsong, the
// voice and this browser's stereo width; followed to the end and handed to the
// browser's downloads; a cancel before or after the server answered removes
// the export there; the server's refusal is the error shown.
// Run: node --test tests/js/export_audio.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import * as nodeModule from 'node:module';

const HOOKS = typeof nodeModule.registerHooks === 'function';
const skip = HOOKS ? false : 'needs node:module registerHooks (Node 22.15 or later)';

globalThis.__eaPlayer = {
  stereoWidth: 60,
  isRenderedTrack: (t) => /^(SID|ProTracker|XMIDI|HMI MIDI|HMP MIDI|GMF MIDI|DMX MUS|KLM)$/.test(t.format || ''),
};
if (HOOKS) nodeModule.registerHooks({
  resolve(specifier, context, next) {
    if (context.parentURL && context.parentURL.includes('/export_audio.js') && specifier === './player.js') {
      return { url: 'data:text/javascript,' + encodeURIComponent('export const Player = globalThis.__eaPlayer;'),
               shortCircuit: true };
    }
    return next(specifier, context);
  },
});

// ── the downloads (an <a download> clicked), and the nodes of a notice ─────
const clicked = [];
class Node_ {
  constructor() {
    this.children = []; this.attrs = {}; this._t = ''; this.isConnected = true; this.style = {};
    const cls = this.classes = new Set();
    this.classList = { add: (c) => cls.add(c), contains: (c) => cls.has(c),
                       toggle: (c, on) => (on ? cls.add(c) : cls.delete(c), on) };
  }
  set textContent(v) { this._t = String(v); this.children = []; }
  get textContent() { return this._t + this.children.map((c) => c.textContent).join(''); }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  removeAttribute(k) { delete this.attrs[k]; }
  appendChild(c) { this.children.push(c); return c; }
}
globalThis.document = {
  createElement: (tag) => (tag === 'a'
    ? { style: {}, click() { clicked.push(this.href); }, remove() {} } : new Node_()),
  body: { appendChild() {} },
};

// ── the notices (utils.js Toast), recorded ─────────────────────────────────
// ``toasts``: every notice raised ({kind, msg, label, opts, el, onAction});
// ``said``: what a screen reader would hear of them — a notice's words when
// it comes and each time its read-out part changes (never an aria-hidden part).
const toasts = [], said = [];
function sayChanges(el) {
  let last = '';
  el._watch = () => {
    const words = el.firstChild._t;
    if (words !== last) { last = words; said.push(words); }
  };
  el._watch();
}
globalThis.window = {
  Toast: {
    action(msg, label, onAction, ms, opts) {
      const span = new Node_(); span.textContent = msg;
      const el = new Node_();
      Object.assign(el, { firstChild: span, _sbLeaving: false });
      el.children.push(span);
      toasts.push({ kind: opts?.kind === 'error' ? 'error-action' : 'action', msg, label, ms, opts, el, onAction });
      sayChanges(el);
      return el;
    },
    dismiss(el) { el.isConnected = false; el._sbLeaving = true; },
    info(msg) { toasts.push({ kind: 'info', msg }); said.push(msg); },
    error(msg) { toasts.push({ kind: 'error', msg }); said.push(msg); },
  },
};

// ── the server ─────────────────────────────────────────────────────────────
// ``plan``: the POST's answer, then the states the polls read in turn.
let calls = [], plan = null;
globalThis.fetch = async (url, opts = {}) => {
  const method = opts.method || 'GET';
  calls.push(`${method} ${url}`);
  await new Promise((r) => setTimeout(r, plan.delay ?? 1));
  if (method === 'POST') return { status: plan.post.status, json: async () => plan.post.body };
  if (method === 'DELETE') return { status: 200, ok: true, json: async () => ({ ok: true }) };
  const st = plan.polls.length > 1 ? plan.polls.shift() : plan.polls[0];
  return { status: st.status || 200, ok: !st.status, json: async () => st };
};

const EA = HOOKS ? await import('../../soniqboom/frontend/js/export_audio.js') : {};
const { startExport, canSaveAudio } = EA;
const TUNE = { id: 't/1', title: 'Three chips', format: 'SID', subsong: 2 };

function reset(p) { calls = []; clicked.length = 0; plan = p; toasts.length = 0; said.length = 0; }

test('only a library tune the server renders can be saved', { skip }, () => {
  assert.equal(canSaveAudio(TUNE), true);
  assert.equal(canSaveAudio({ id: 'x', format: 'MP3' }), false);
  assert.equal(canSaveAudio({ id: 'x', format: 'SID', stationId: 's1' }), false);
  assert.equal(canSaveAudio(null), false);
});

test('a stem: asked with subsong, voice and width, followed, then downloaded', { skip }, async () => {
  reset({ post: { status: 202, body: { id: 'e1', state: 'queued', progress: 0 } },
          polls: [{ state: 'rendering', progress: 0.5 }, { state: 'done', progress: 1, filename: 'x.flac' }] });
  const seen = [];
  const h = startExport(TUNE, { kind: 'stem', voice: 3, onProgress: (f, s) => seen.push([f, s]) });
  const st = await h.done;
  assert.equal(st.state, 'done');
  assert.equal(calls[0], 'POST /api/tracks/t%2F1/export?kind=stem&subsong=2&voice=3&width=60');
  assert.deepEqual(seen, [[0, 'queued'], [0.5, 'rendering'], [1, 'done']]);
  assert.deepEqual(clicked, ['/api/exports/e1/file']);
  assert.ok(!calls.some((c) => c.startsWith('DELETE')));
});

test('Save audio of a tune without a subsong sends none', { skip }, async () => {
  reset({ post: { status: 202, body: { id: 'e2', state: 'done', progress: 1 } }, polls: [] });
  await startExport({ id: 'm', format: 'ProTracker' }).done;
  assert.equal(calls[0], 'POST /api/tracks/m/export?kind=audio&width=60');
  assert.deepEqual(clicked, ['/api/exports/e2/file']);
});

test('a cancel while it is made removes it on the server; nothing is downloaded', { skip }, async () => {
  reset({ post: { status: 202, body: { id: 'e3', state: 'queued', progress: 0 } },
          polls: [{ state: 'rendering', progress: 0.2 }] });
  const h = startExport(TUNE, { kind: 'stems' });
  await new Promise((r) => setTimeout(r, 30));
  h.cancel();
  const st = await h.done;
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(st.state, 'cancelled');
  assert.ok(calls.includes('DELETE /api/exports/e3'), calls.join('\n'));
  assert.deepEqual(clicked, []);
});

test('a cancel before the server answered removes the export it then names', { skip }, async () => {
  reset({ delay: 20, post: { status: 202, body: { id: 'e4', state: 'queued', progress: 0 } },
          polls: [{ state: 'rendering' }] });
  const h = startExport(TUNE, { kind: 'stems' });
  h.cancel();
  const st = await h.done;
  await new Promise((r) => setTimeout(r, 40));
  assert.equal(st.state, 'cancelled');
  assert.deepEqual(calls, ['POST /api/tracks/t%2F1/export?kind=stems&subsong=2&width=60',
                           'DELETE /api/exports/e4']);
  assert.deepEqual(clicked, []);
});

test("the server's refusal and a failed export are errors with its words", { skip }, async () => {
  reset({ post: { status: 409, body: { detail: 'Play this tune first.' } }, polls: [] });
  assert.deepEqual(await startExport(TUNE, { kind: 'stems' }).done,
                   { state: 'error', error: 'Play this tune first.', status: 409 });
  reset({ post: { status: 202, body: { id: 'e5', state: 'rendering' } },
          polls: [{ state: 'error', error: 'Too large to save here (up to 9.1 GB).' }] });
  const st = await startExport(TUNE).done;
  assert.equal(st.state, 'error');
  assert.equal(st.error, 'Too large to save here (up to 9.1 GB).');
  assert.deepEqual(clicked, []);
  // an export gone on the server (a restart, the sweep) is not a cancel: an
  // error with a way out
  reset({ post: { status: 202, body: { id: 'e6', state: 'rendering' } }, polls: [{ status: 404 }] });
  const gone = await startExport(TUNE).done;
  assert.deepEqual(gone, { state: 'error', error: EA.GONE_ERROR, status: 404 });
  assert.equal(EA.recoveryOf(gone), 'retry');
  // signed out meanwhile: said so, at once
  reset({ post: { status: 202, body: { id: 'e6b', state: 'rendering' } }, polls: [{ status: 401 }] });
  assert.deepEqual(await startExport(TUNE).done,
                   { state: 'error', error: 'you are no longer signed in.', status: 401 });
  // a cancel before the POST answers, then refused: a cancel, not an error
  reset({ delay: 30, post: { status: 429, body: { detail: 'Other exports…' } }, polls: [] });
  const h = startExport(TUNE);
  h.cancel();
  assert.deepEqual(await h.done, { state: 'cancelled' });
});

test('a server that stays away ends the wait: an error once polls fail for the give-up time, not before', { skip, timeout: 20000 }, async () => {
  reset({ post: { status: 202, body: { id: 'e8', state: 'rendering' } },
          polls: [{ status: 502 }, { status: 502 }, { status: 502 }, { status: 502 }, { status: 502 },
                  { status: 502 }, { status: 502 }, { status: 502 }, { status: 502 },
                  { state: 'done', progress: 1 }] });
  assert.equal((await startExport(TUNE).done).state, 'done');      // (nine missed: it goes on)
  assert.equal(EA.POLL_GIVE_UP.ms, 60000);
  const was = EA.POLL_GIVE_UP.ms;
  EA.POLL_GIVE_UP.ms = 2000;
  try {
    reset({ post: { status: 202, body: { id: 'e9', state: 'rendering' } }, polls: [{ status: 503 }] });
    const t0 = Date.now();
    const st = await startExport(TUNE).done;
    assert.deepEqual(st, { state: 'error', error: 'the server failed (error 503).', status: 503 });
    assert.ok(Date.now() - t0 >= 2000);
    assert.ok(calls.filter((c) => c.startsWith('GET')).length >= 3);
    assert.equal(EA.recoveryOf(st), 'retry');
  } finally { EA.POLL_GIVE_UP.ms = was; }
});

test('P8: polls missed for POLL_WAIT — "Waiting for the server…", Cancel kept; a poll answered — on as before', { skip }, async () => {
  const [wasWait, wasGive] = [EA.POLL_WAIT.ms, EA.POLL_GIVE_UP.ms];
  assert.equal(wasWait, 10000);
  EA.POLL_WAIT.ms = 1000; EA.POLL_GIVE_UP.ms = 60000;
  const down = { status: 503 };
  reset({ post: { status: 202, body: { id: 'w1', state: 'rendering', phase: 'render', progress: 0 } },
          polls: [down, down, down, down, down,
                  { state: 'rendering', phase: 'files', progress: 0.5, files_done: 1, files_total: 2 },
                  { state: 'done', phase: 'files', progress: 1, filename: 'x.flac', size: 1000 }] });
  const job = { kind: 'stem', voiceName: 'Voice 1', title: 'Three chips', startedAt: Date.now() };
  const views = [];
  try {
    const h = startExport(TUNE, { kind: 'stem', voice: 0 });
    h.listen((st) => { job.st = st; views.push([EA.lineView(job).text, EA.lineView(job).key, EA.toastView(job).text]); });
    const st = await h.done;
    assert.equal(st.state, 'done');
  } finally { EA.POLL_WAIT.ms = wasWait; EA.POLL_GIVE_UP.ms = wasGive; }
  const w = views.findIndex(([t]) => t === 'Waiting for the server…');
  assert.ok(w > 0, JSON.stringify(views));
  assert.deepEqual(views[w].slice(1), ['cancel', '“Voice 1” of “Three chips”: waiting for the server…']);
  // (before POLL_WAIT: the render's words; after the poll answered: the files')
  assert.match(views[0][0], /^Rendering/);
  assert.ok(views.slice(w).some(([t]) => t === '“Voice 1”: making the FLAC…'), JSON.stringify(views));
});

test('P6: a server sentence after "Not saved:" starts lower-case (an acronym keeps its capitals)', { skip }, () => {
  const job = { kind: 'stems', family: 'tracker', title: 'T' };
  assert.equal(EA.lineView({ ...job, end: { state: 'error', error: 'The render left the cache — try again.' } }).text,
    'Not saved: the render left the cache — try again.');
  assert.equal(EA.lineView({ ...job, end: { state: 'error', error: 'SID chips: none.' } }).text, 'Not saved: SID chips: none.');
});

test('a cancel while a poll is out: its "done" answer downloads nothing', { skip }, async () => {
  reset({ delay: 60, post: { status: 202, body: { id: 'e7', state: 'queued', progress: 0 } },
          polls: [{ state: 'done', progress: 1 }] });
  const h = startExport(TUNE, { kind: 'stems' });
  // (the POST answers at ~60 ms, the first poll goes out at ~180 ms — POLL_SOON — and answers at ~240 ms)
  await new Promise((r) => setTimeout(r, 210));
  assert.ok(calls.includes('GET /api/exports/e7'), calls.join('\n'));
  h.cancel();
  const st = await h.done;
  await new Promise((r) => setTimeout(r, 100));
  assert.equal(st.state, 'cancelled');
  assert.ok(calls.includes('DELETE /api/exports/e7'));
  assert.deepEqual(clicked, []);
});

// ── what the views say (the Voices tab's line, a progress notice) ──────────
const ZIP = { kind: 'stems', family: 'tracker', title: 'Action Platform', startedAt: 0, st: null, end: null };

test('the line: "Starting…", then the render with no fraction, then the files counted', { skip }, () => {
  const job = { ...ZIP };
  let v = EA.lineView(job, { now: 0 });
  assert.deepEqual([v.text, v.bar, v.key], ['Starting…', 'indeterminate', 'cancel']);
  job.st = { state: 'rendering', phase: 'render', progress: 0 };
  v = EA.lineView(job, { now: 12400 });
  assert.deepEqual([v.text, v.count, v.bar], ['Rendering “Action Platform” first…', ' 12 s', 'indeterminate']);
  assert.ok(!/%/.test(v.text + v.count));                       // (no "0 %" ever)
  job.st = { state: 'rendering', phase: 'files', progress: 0.25, files_done: 1, files_total: 5 };
  v = EA.lineView(job);
  assert.deepEqual([v.text, v.bar, v.key], ['Channel stems: 1 of 5 files', 0.25, 'cancel']);
  // the instruments, a SID's all stems, one stem, and a large one
  assert.equal(EA.lineView({ ...job, kind: 'instruments' }).text, 'Instrument stems: 1 of 5 files');
  assert.equal(EA.lineView({ ...job, family: 'sid' }).text, 'All stems: 1 of 5 files');
  assert.equal(EA.lineView({ ...job, kind: 'stem', voiceName: 'Channel 2' }).text, '“Channel 2”: making the FLAC…');
  job.st = { ...job.st, estimate_bytes: 7.5e9 };
  assert.equal(EA.lineView(job).text, 'Channel stems: 1 of 5 files This one is large (up to 7.5 GB).');
});

test('the line under another tune names the export\'s own', { skip }, () => {
  const job = { ...ZIP, st: { state: 'rendering', phase: 'files', progress: 0.7, files_done: 20, files_total: 29 } };
  assert.equal(EA.lineView(job, { same: false }).text, 'Channel stems of “Action Platform”: 20 of 29 files');
  assert.equal(EA.lineView({ ...job, kind: 'stem', voiceName: 'Voice 2' }, { same: false }).text,
               '“Voice 2” of “Action Platform”: making the FLAC…');
});

test('done: what was sent, Download again; the contents, the left-out instruments, a missing source', { skip }, () => {
  const st = { state: 'done', id: 'e9', filename: 'Test - Mod - channel stems.zip', size: 79_690_000,
               stems: 4, source: true, source_files: 1, width: 100 };
  let v = EA.lineView({ ...ZIP, end: st });
  assert.equal(v.key, 'again');
  assert.equal(v.text, 'Sent to your downloads: “Test - Mod - channel stems” (79.7 MB) — the full mix, 4 channels and the source file.');
  const inst = { ...st, filename: 'X - instrument stems.zip', stems: 1, skipped: 22, size: 640_000 };
  assert.equal(EA.doneText({ ...ZIP, kind: 'instruments' }, inst),
               'Sent to your downloads: “X - instrument stems” (640 KB) — the full mix, 1 instrument and the source file. 22 instruments that are never heard were left out.');
  assert.equal(EA.doneText({ ...ZIP, kind: 'instruments' }, { ...inst, skipped: 1, stems: 2 }).split('. ')[1],
               '1 instrument that is never heard was left out.');
  const sid = { ...st, filename: 'A - stems.zip', stems: 3, source: false, source_missing: true, width: 60 };
  assert.equal(EA.doneText({ ...ZIP, family: 'sid' }, sid),
               'Sent to your downloads: “A - stems” (79.7 MB) — the full mix and 3 voices. The source file couldn’t be read, so it isn’t included. At stereo width 60 %.');
  assert.equal(EA.doneText({ ...ZIP, family: 'adlib' }, { ...st, filename: 'R - stems.zip', stems: 9, source_files: 3 }),
               'Sent to your downloads: “R - stems” (79.7 MB) — the full mix, 9 voices and the source files.');
  // channels / voices silent all through the tune: left out, and said so
  assert.equal(EA.doneText({ ...ZIP, family: 'tracker' }, { ...st, stems: 19, skipped: 5 }),
               'Sent to your downloads: “Test - Mod - channel stems” (79.7 MB) — the full mix, 19 channels and the source file. 5 silent channels were left out.');
  assert.equal(EA.doneText({ ...ZIP, family: 'sid' }, { ...st, stems: 1, skipped: 1 }).split('. ')[1],
               '1 silent voice was left out.');
  assert.ok(!EA.doneText({ ...ZIP, family: 'sid' }, { ...st, stems: 3, skipped: 0 }).includes('left out'));
  assert.equal(EA.doneText({ ...ZIP, family: 'sid' }, { ...st, stems: 0, skipped: 3 }),
               'Sent to your downloads: “Test - Mod - channel stems” (79.7 MB) — the full mix and the source file. 3 silent voices were left out.');
  assert.equal(EA.doneText({ kind: 'audio' }, { filename: 'SX-64 Demo.flac', size: 6_480_000, width: 100 }),
               'Sent to your downloads: “SX-64 Demo.flac” (6.5 MB).');
  // gone on the server, cancelled
  assert.deepEqual([EA.lineView({ ...ZIP, end: { state: 'gone' } }).text, EA.lineView({ ...ZIP, end: { state: 'gone' } }).key],
                   ['This file is no longer kept — save it again.', null]);
  assert.equal(EA.lineView({ ...ZIP, end: { state: 'cancelled' } }).text, 'Cancelled — nothing was saved.');
});

test('errors: the words, and the way out — Try again, Play, or none', { skip }, async () => {
  const cases = [
    [{ status: 500, body: { detail: 'Internal Server Error' } }, 'the server failed (error 500).', 'retry'],
    [{ status: 502, body: {} }, 'the server failed (error 502).', 'retry'],
    [{ status: 429, body: { detail: 'Other exports are still being made — try again when they are done.' } }, null, 'retry'],
    [{ status: 409, body: { detail: 'Play this tune first.' } }, 'Play this tune first.', 'play'],
    [{ status: 409, body: { detail: 'The voices are still being read — try again shortly.' } }, null, 'retry'],
    [{ status: 422, body: { detail: 'Instrument stems are made for tracker modules only.' } }, null, null],
  ];
  for (const [post, words, way] of cases) {
    reset({ post, polls: [] });
    const st = await startExport(TUNE, { kind: 'stems' }).done;
    if (words) assert.equal(st.error, words);
    assert.equal(EA.recoveryOf(st), way, JSON.stringify(st));
    const v = EA.lineView({ ...ZIP, end: st });
    assert.ok(v.error && v.text.startsWith('Not saved: ') && v.key === way, JSON.stringify(v));
  }
  // the network down
  const real = globalThis.fetch;
  globalThis.fetch = async () => { throw new TypeError('Failed to fetch'); };
  try {
    const st = await startExport(TUNE).done;
    assert.deepEqual([st.error, EA.recoveryOf(st)], ['the server could not be reached.', 'retry']);
  } finally { globalThis.fetch = real; }
  // a poll's error: the render settings changed → Play; a render left the cache → Try again
  assert.equal(EA.recoveryOf({ state: 'error', error: 'The render settings changed — play the tune again.' }), 'play');
  assert.equal(EA.recoveryOf({ state: 'error', error: 'The render left the cache — try again.' }), 'retry');
  assert.equal(EA.recoveryOf({ state: 'error', error: "This module's render differs from the one that plays — no stems." }), null);
});

test('a progress notice: one key (Cancel), no ×; the count never read out; at most 4 things said', { skip }, async () => {
  reset({ post: { status: 202, body: { id: 'n1', state: 'rendering', phase: 'render', progress: 0 } },
          polls: [{ state: 'rendering', phase: 'render', progress: 0 },
                  { state: 'rendering', phase: 'files', progress: 0.2, files_done: 1, files_total: 9 },
                  { state: 'rendering', phase: 'files', progress: 0.6, files_done: 5, files_total: 9 },
                  { state: 'done', phase: 'files', progress: 1, files_done: 9, files_total: 9, id: 'n1',
                    filename: 'T - channel stems.zip', size: 2_000_000, stems: 8, source: true, source_files: 1, width: 100 }] });
  const job = { ...ZIP, title: 'Three chips', startedAt: Date.now() };
  const h = startExport(TUNE, { kind: 'stems' });
  const el = EA.followInToast(h, job);
  const t = toasts[0];
  // (N4: a progress notice says so — the Retro amber lamp; Hide only for several tunes)
  assert.deepEqual([t.label, t.opts], ['Cancel', { closable: false, kind: 'progress', hide: false }]);
  const seen = [];
  const look = () => { el._watch(); seen.push(el.firstChild.textContent); };
  h.listen(look);
  const iv = setInterval(look, 40);
  const st = await h.done;
  clearInterval(iv);
  await new Promise((r) => setTimeout(r, 5));
  assert.equal(st.state, 'done');
  // (P4: the words stay through the files phase, the count beside them)
  assert.ok(seen.some((x) => /^Channel stems of “Three chips”: making 9 files… 5 done$/.test(x)), seen.join(' | '));
  // (P2: the render phase — over within QUIET_MS — is never shown nor said)
  assert.ok(!seen.some((x) => /Rendering/.test(x)), seen.join(' | '));
  assert.deepEqual(said, ['Saving channel stems of “Three chips”…', 'Channel stems of “Three chips”: making 9 files…',
                          'Sent to your downloads: “T - channel stems” (2.0 MB) — the full mix, 8 channels and the source file.']);
  // the count is in an aria-hidden span: what is read is the words alone
  const count = el.firstChild.children[0];
  assert.equal(count.attrs['aria-hidden'], 'true');
  assert.ok(said.length <= 4, said.join(' | '));
  assert.ok(!said.some((x) => /of 9 files/.test(x)), said.join(' | '));
  // the end: the notice goes, Download again offered — it downloads at once, no request
  assert.equal(el.isConnected, false);
  const end = toasts[toasts.length - 1];
  assert.equal(end.label, 'Download again');
  assert.match(end.msg, /^Sent to your downloads: “T - channel stems” \(2\.0 MB\) — the full mix, 8 channels and the source file\.$/);
  const before = calls.length;
  clicked.length = 0;
  end.onAction();
  assert.deepEqual(clicked, ['/api/exports/n1/file']);
  assert.equal(calls.length, before);
});

test('a progress notice\'s bar: indeterminate until something is made, then the fraction — never back', { skip }, () => {
  const L = { ...ZIP, kind: 'logic' };
  assert.equal(EA.toastBar({ ...L, st: null }), 'indeterminate');                       // starting
  assert.equal(EA.toastBar({ ...L, st: { state: 'rendering', phase: 'files', waiting: true, progress: 0.5 } }, 0.3),
               'indeterminate');                                                         // the server away
  assert.equal(EA.toastBar({ ...L, st: { state: 'rendering', phase: 'render', progress: 0 } }), 'indeterminate');
  // (files phase at 0: no dead bar at 0)
  assert.equal(EA.toastBar({ ...L, st: { state: 'rendering', phase: 'files', progress: 0 } }), 'indeterminate');
  assert.equal(EA.toastBar({ ...L, st: { state: 'rendering', phase: 'files', progress: 0.42 } }), 0.42);
  // never below what was shown; clamped to 1
  assert.equal(EA.toastBar({ ...L, st: { state: 'rendering', phase: 'files', progress: 0.3 } }, 0.42), 0.42);
  assert.equal(EA.toastBar({ ...L, st: { state: 'rendering', phase: 'files', progress: 7 } }), 1);
  // several tunes: the tunes done of all (the server's progress), indeterminate before the first
  const T = { kind: 'tunes', title: '', st: { state: 'rendering', phase: 'files', progress: 0, files_done: 0, files_total: 4 } };
  assert.equal(EA.toastBar(T), 'indeterminate');
  assert.equal(EA.toastBar({ ...T, st: { ...T.st, progress: 0.5, files_done: 2 } }), 0.5);
});

test('a progress notice\'s bar in the notice: one progressbar, added once, its value only when known, nothing more said', { skip }, async () => {
  reset({ post: { status: 202, body: { id: 'b1', state: 'rendering', phase: 'render', progress: 0 } },
          polls: [{ state: 'rendering', phase: 'render', progress: 0 },
                  { state: 'rendering', phase: 'files', progress: 0.5, files_done: 0, files_total: 1 },
                  { state: 'rendering', phase: 'files', progress: 0.25, files_done: 0, files_total: 1 },
                  { state: 'rendering', phase: 'files', progress: 0.75, files_done: 0, files_total: 1 },
                  { state: 'done', phase: 'files', progress: 1, files_done: 1, files_total: 1, id: 'b1',
                    filename: 'T - LogicPro.zip', size: 1000, family: 'sid', layout: 'audio', width: 100 }] });
  const job = { ...ZIP, kind: 'logic', title: 'Three chips', startedAt: Date.now() };
  const h = startExport(TUNE, { kind: 'logic' });
  const el = EA.followInToast(h, job);
  const bars = () => el.children.filter((c) => c.attrs?.role === 'progressbar');
  assert.equal(bars().length, 1);
  const bar = bars()[0], fill = bar.children[0];
  assert.ok(el.firstChild !== bar);                       // (not in the read-out words)
  assert.ok(bar.classList.contains('sb-toast-bar-indeterminate'));
  assert.equal(bar.getAttribute('aria-valuenow'), null);
  const seen = [];
  h.listen(() => seen.push([bar.classList.contains('sb-toast-bar-indeterminate'), bar.getAttribute('aria-valuenow'), fill.style.width]));
  await h.done;
  // (the render: indeterminate, no value; then 50, held at 50 when the server said 25, then 75)
  const runs = seen.filter((x, i) => i === 0 || JSON.stringify(x) !== JSON.stringify(seen[i - 1]));
  assert.deepEqual(runs.slice(0, 3), [[true, null, undefined], [false, '50', '50.0%'], [false, '75', '75.0%']],
                   JSON.stringify(seen));
  assert.equal(bars().length, 1);                         // (never added again)
  assert.ok(!said.some((x) => /%|Progress/.test(x)), said.join(' | '));
});

test('a progress notice\'s Cancel cancels: nothing downloaded, the export removed, "Cancelled" said', { skip }, async () => {
  reset({ post: { status: 202, body: { id: 'n2', state: 'rendering', phase: 'render', progress: 0 } },
          polls: [{ state: 'rendering', phase: 'render', progress: 0 }] });
  const h = startExport(TUNE, { kind: 'audio' });
  EA.followInToast(h, { kind: 'audio', title: 'Three chips', startedAt: Date.now(), st: null });
  await new Promise((r) => setTimeout(r, 20));
  toasts[0].onAction();                          // (Cancel)
  assert.equal((await h.done).state, 'cancelled');
  await new Promise((r) => setTimeout(r, 10));
  assert.ok(calls.includes('DELETE /api/exports/n2'));
  assert.deepEqual(clicked, []);
  assert.deepEqual(toasts.slice(1).map((x) => [x.kind, x.msg]), [['info', 'Cancelled — “Three chips” was not saved.']]);
});

test('a failed export in a notice: Try again / Play where there is a way out; an unfetched tune says so', { skip }, async () => {
  reset({ post: { status: 503, body: {} }, polls: [] });
  let again = 0, play = 0;
  const h = startExport(TUNE, { kind: 'audio' });
  EA.followInToast(h, { kind: 'audio', title: 'Three chips', startedAt: 0, st: null },
                   { onRetry: () => again++, onPlay: () => play++ });
  await h.done; await new Promise((r) => setTimeout(r, 5));
  let end = toasts[toasts.length - 1];
  assert.deepEqual([end.kind, end.label, end.msg], ['error-action', 'Try again', '“Three chips” was not saved: the server failed (error 503).']);
  end.onAction();
  assert.equal(again, 1);
  reset({ post: { status: 409, body: { detail: 'Play this tune first.' } }, polls: [] });
  const h2 = startExport(TUNE, { kind: 'audio' });
  EA.followInToast(h2, { kind: 'audio', title: 'Three chips', startedAt: 0, st: null },
                   { onRetry: () => again++, onPlay: () => play++ });
  await h2.done; await new Promise((r) => setTimeout(r, 5));
  end = toasts[toasts.length - 1];
  assert.deepEqual([end.kind, end.label, end.msg],
                   ['error-action', 'Play', '“Three chips” isn’t on this server yet — play it once, then save it.']);
  end.onAction();
  assert.equal(play, 1);
  // a refusal with no way out: a plain error notice
  reset({ post: { status: 422, body: { detail: 'Only tunes the server renders can be saved this way.' } }, polls: [] });
  const h3 = startExport(TUNE, { kind: 'audio' });
  EA.followInToast(h3, { kind: 'audio', title: 'X', startedAt: 0, st: null });
  await h3.done; await new Promise((r) => setTimeout(r, 5));
  assert.deepEqual(toasts.slice(1).map((x) => x.kind), ['error']);
});

test('Save audio clicked again while its done notice is up: the same file, no new export', { skip }, async () => {
  reset({ post: { status: 202, body: { id: 's1', state: 'done', phase: 'files', progress: 1, filename: 'x.flac',
                                       size: 1000, width: 60 } }, polls: [] });
  const t = { id: 'again', title: 'Again', format: 'SID' };
  await EA.saveAudio(t).done;
  await new Promise((r) => setTimeout(r, 5));
  assert.deepEqual(clicked, ['/api/exports/s1/file']);
  const posts = calls.filter((c) => c.startsWith('POST')).length;
  assert.equal(EA.saveAudio(t), null);
  assert.deepEqual(clicked, ['/api/exports/s1/file', '/api/exports/s1/file']);
  assert.equal(calls.filter((c) => c.startsWith('POST')).length, posts);
  // its notice gone (or another width): a new export
  toasts[toasts.length - 1].el.isConnected = false;
  plan.post.body = { ...plan.post.body, id: 's2' };
  await EA.saveAudio(t).done;
  assert.equal(calls.filter((c) => c.startsWith('POST')).length, posts + 1);
});

test('§3: a tracker ZIP\'s done text counts its Samples/ WAVs ("1 sample"; none: not said)', { skip }, () => {
  const job = { kind: 'stems', family: 'tracker', title: 'T' };
  const st = { filename: 'T - channel stems.zip', size: 2e6, stems: 4, source: true, source_files: 1 };
  assert.equal(EA.doneText(job, { ...st, samples: 23 }),
    'Sent to your downloads: “T - channel stems” (2.0 MB) — the full mix, 4 channels, the source file and 23 samples.');
  assert.equal(EA.doneText(job, { ...st, samples: 1 }),
    'Sent to your downloads: “T - channel stems” (2.0 MB) — the full mix, 4 channels, the source file and 1 sample.');
  assert.equal(EA.doneText(job, { ...st, samples: 0 }),
    'Sent to your downloads: “T - channel stems” (2.0 MB) — the full mix, 4 channels and the source file.');
  assert.equal(EA.doneText({ ...job, kind: 'instruments' }, { ...st, samples: 15, skipped: 6 }),
    'Sent to your downloads: “T - channel stems” (2.0 MB) — the full mix, 4 instruments, the source file and 15 samples.'
    + ' 6 instruments that are never heard were left out.');
});

// ── LX: a Logic Pro project and a MIDI file ────────────────────────────────
const store = new Map();
globalThis.localStorage = { getItem: (k) => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)) };
const events = [];
globalThis.dispatchEvent = (e) => { events.push(e.type); return true; };
const MOD = { id: 'm/7', title: 'Action Platform', format: 'ProTracker' };

test('LX: a Logic Pro project is asked with this browser\'s audio tracks (unset: per channel); a MIDI file with none', { skip }, async () => {
  store.clear();
  reset({ post: { status: 202, body: { id: 'l1', state: 'done', progress: 1 } }, polls: [] });
  await startExport(MOD, { kind: 'logic' }).done;
  assert.equal(calls[0], 'POST /api/tracks/m%2F7/export?kind=logic&tracks=channel&width=60');
  store.set('sb_logic_tracks', 'instrument');
  reset({ post: { status: 202, body: { id: 'l2', state: 'done', progress: 1 } }, polls: [] });
  await startExport({ ...TUNE }, { kind: 'logic' }).done;
  assert.equal(calls[0], 'POST /api/tracks/t%2F1/export?kind=logic&tracks=instrument&subsong=2&width=60');
  store.set('sb_logic_tracks', 'bogus');                  // (an unknown value: the default)
  assert.equal(EA.logicTracks(), 'channel');
  events.length = 0;
  EA.setLogicTracks('instrument');
  assert.deepEqual([store.get('sb_logic_tracks'), events], ['instrument', ['sb:logic-tracks']]);
  EA.setLogicTracks('whatever');
  assert.equal(store.get('sb_logic_tracks'), 'channel');
  reset({ post: { status: 202, body: { id: 'l3', state: 'done', progress: 1 } }, polls: [] });
  await startExport(MOD, { kind: 'midi' }).done;
  assert.equal(calls[0], 'POST /api/tracks/m%2F7/export?kind=midi&width=60');
  store.clear();
});

test('LX: offered only with the server\'s switch on, for a tune it renders; the MIDI file for a tracker module', { skip }, () => {
  const on = { source: true, source_for: 'all', logic: true }, off = { ...on, logic: false };
  const tracker = (t) => t.format === 'ProTracker';
  assert.equal(EA.logicOffered(MOD, on), true);
  assert.equal(EA.logicOffered(TUNE, on), true);
  assert.equal(EA.logicOffered(MOD, off), false);
  assert.equal(EA.logicOffered(MOD, { source: true }), false);      // (an older server: no key)
  assert.equal(EA.logicOffered(MOD, null), false);
  assert.equal(EA.logicOffered({ id: 'x', format: 'MP3' }, on), false);
  assert.equal(EA.midiOffered(MOD, on, tracker), true);
  assert.equal(EA.midiOffered(TUNE, on, tracker), false);
  assert.equal(EA.midiOffered(MOD, off, tracker), false);
  assert.equal(EA.midiOffered(MOD, on), false);
  // a game MIDI song (XMIDI, HMI / HMP, GMF, DMX MUS): its General MIDI file, where the
  // server's midirender writes one (options.gm) — no Voices tab needed
  const xmi = { ...TUNE, format: 'XMIDI' }, klm = { ...TUNE, format: 'KLM' };
  const gm = { ...on, gm: true };
  assert.equal(EA.gmOffered(xmi, gm), true);
  assert.equal(EA.midiOffered(xmi, gm), true);
  // "General MIDI file" where the song's instrument numbers are General MIDI's (DMX MUS,
  // HMI, HMP); an XMIDI or GMF song's are often its game's own: "MIDI file"
  assert.equal(EA.midiLabel(xmi, gm), 'MIDI file');
  assert.equal(EA.midiLabel({ ...TUNE, format: 'GMF MIDI' }, gm), 'MIDI file');
  for (const f of ['HMI MIDI', 'HMP MIDI', 'DMX MUS']) assert.equal(EA.midiLabel({ ...TUNE, format: f }, gm), 'General MIDI file', f);
  assert.equal(EA.midiLabel({ ...TUNE, format: 'DMX MUS' }, on), 'MIDI file');   // (not offered: the plain words)
  for (const f of ['HMI MIDI', 'HMP MIDI', 'GMF MIDI', 'DMX MUS']) assert.equal(EA.midiOffered({ ...TUNE, format: f }, gm), true, f);
  assert.equal(EA.midiOffered(xmi, on), false);            // (an older midirender)
  assert.equal(EA.midiOffered(xmi, { ...off, gm: true }), false);
  assert.equal(EA.midiOffered(klm, gm), false);            // (OPL register writes: no MIDI events)
  assert.equal(EA.midiLabel(MOD, gm), 'MIDI file');
});

test('LX: the options are read again after a change (exportOptionsChanged), and the views told', { skip }, async () => {
  reset({ post: { status: 202, body: {} }, polls: [{ source: true, source_for: 'all', tunes_max: 50, logic: true }] });
  events.length = 0;
  assert.equal((await EA.exportOptions()).logic, true);
  await EA.exportOptions();
  assert.equal(calls.filter((c) => c === 'GET /api/exports/options').length, 1);       // (read once)
  plan.polls = [{ source: true, source_for: 'all', tunes_max: 50, logic: false }];
  EA.exportOptionsChanged();
  assert.deepEqual(events, ['sb:export-options']);
  assert.equal((await EA.exportOptions()).logic, false);
  assert.equal(calls.filter((c) => c === 'GET /api/exports/options').length, 2);
});

test('LX: turned off on the server (403): its words, no way out, "Logic Pro" keeps its capitals; the options re-read', { skip }, async () => {
  const words = 'Logic Pro and MIDI exports are turned off on this server.';
  reset({ post: { status: 403, body: { detail: words } }, polls: [] });
  events.length = 0;
  const st = await startExport(MOD, { kind: 'logic' }).done;
  assert.deepEqual([st.state, st.status, st.error, EA.recoveryOf(st)], ['error', 403, words, null]);
  assert.deepEqual(events, ['sb:export-options']);
  const job = { kind: 'logic', family: 'tracker', title: 'Action Platform' };
  const v = EA.lineView({ ...job, end: st });
  assert.deepEqual([v.text, v.key, v.error], [`Not saved: ${words}`, null, true]);
  // a notice: the subject is one project, "was"
  EA.endToast(job, st);
  assert.equal(toasts[toasts.length - 1].msg, `The Logic Pro project of “Action Platform” was not saved: ${words}`);
  // a 403 of an older kind is not about the switch
  reset({ post: { status: 403, body: { detail: 'Not allowed.' } }, polls: [] });
  events.length = 0;
  await startExport(MOD, { kind: 'stems' }).done;
  assert.deepEqual(events, []);
  // the MIDI file of a tune that isn't a tracker module (the server's 422): its words, no way out
  reset({ post: { status: 422, body: { detail: 'A MIDI file is made for tracker modules only.' } }, polls: [] });
  const m = await startExport(TUNE, { kind: 'midi' }).done;
  assert.equal(EA.lineView({ kind: 'midi', title: 'T', end: m }).text, 'Not saved: a MIDI file is made for tracker modules only.');
  assert.equal(EA.recoveryOf(m), null);
  // not playing: Play
  reset({ post: { status: 409, body: { detail: 'Play this tune first.' } }, polls: [] });
  const p = await startExport(MOD, { kind: 'logic' }).done;
  assert.equal(EA.recoveryOf(p), 'play');
  let played = 0;
  EA.endToast(job, p, { onPlay: () => played++ });
  const end = toasts[toasts.length - 1];
  assert.deepEqual([end.label, end.msg], ['Play', 'The Logic Pro project of “Action Platform” was not saved: play this tune first.']);
  end.onAction();
  assert.equal(played, 1);
});

test('LX: the words — label, announcements, the line and the notice while it is made', { skip }, () => {
  const L = { kind: 'logic', family: 'tracker', title: 'Action Platform', startedAt: 0 };
  const M = { kind: 'midi', family: 'tracker', title: 'Action Platform', startedAt: 0 };
  assert.deepEqual([EA.kindLabel(L), EA.kindLabel(M)], ['Logic Pro project', 'MIDI file']);
  assert.equal(EA.startAnnouncement(L), 'Saving “Action Platform” as a Logic Pro project.');
  assert.equal(EA.startAnnouncement(M), 'Saving “Action Platform” as a MIDI file.');
  const files = { state: 'rendering', phase: 'files', progress: 0.25, files_done: 3, files_total: 12 };
  assert.equal(EA.startFilesAnnouncement(L, files), 'Saving “Action Platform” as a Logic Pro project — 12 files.');
  assert.equal(EA.lineView({ ...L, st: files }).text, 'Logic Pro project: 3 of 12 files');
  assert.equal(EA.lineView({ ...L, st: files }, { same: false }).text, 'Logic Pro project of “Action Platform”: 3 of 12 files');
  assert.equal(EA.lineView({ ...M, st: { ...files, files_done: 0, files_total: 1 } }).text, 'MIDI file: writing the notes…');
  // (a MIDI file: one file — no number said)
  assert.equal(EA.startFilesAnnouncement(M, { ...files, kind: 'midi', files_total: 1 }), 'Saving “Action Platform” as a MIDI file.');
  assert.equal(EA.filesAnnouncement({ ...files, kind: 'midi', files_total: 1 }), 'Rendered — writing the notes.');
  assert.equal(EA.filesAnnouncement({ ...files, kind: 'logic' }), 'Rendered — making 12 files.');
  assert.equal(EA.lineView({ ...L, st: { state: 'rendering', phase: 'render' } }).text, 'Rendering “Action Platform” first…');
  assert.equal(EA.toastView({ ...L, st: null }).text, 'Saving “Action Platform” as a Logic Pro project…');
  assert.deepEqual(EA.toastView({ ...L, st: files }), { text: 'Logic Pro project of “Action Platform”: making 12 files…', count: ' 3 done' });
  assert.equal(EA.toastView({ ...M, st: files }).text, 'MIDI file of “Action Platform”: writing the notes…');
  assert.equal(EA.toastView({ ...L, st: { ...files, waiting: true } }).text, 'Logic Pro project of “Action Platform”: waiting for the server…');
});

test('LX: done — what the Logic Pro project holds, per layout; the MIDI file; no stereo width said', { skip }, () => {
  const st = { state: 'done', id: 'l9', filename: 'Artist - Title - LogicPro.zip', size: 128_000_000, width: 60 };
  const L = { kind: 'logic', family: 'tracker', title: 'T' };
  assert.equal(EA.doneText(L, { ...st, layout: 'notes', audio_tracks: 4, midi_tracks: 16, source: true, source_files: 1 }),
    'Sent to your downloads: “Artist - Title - LogicPro” (128.0 MB) — a Logic Pro project of 4 audio and 16 MIDI tracks, the full mix, the MIDI file and the source file.');
  // a tune with notes and no instrument loaded: the one project of its notes
  assert.equal(EA.doneText({ ...L, family: 'sid' }, { ...st, layout: 'notes', notes_project: true, projects: 1, audio_tracks: 3, midi_tracks: 0, notes: 80, source: true, source_files: 1 }),
    'Sent to your downloads: “Artist - Title - LogicPro” (128.0 MB) — a Logic Pro project of 3 audio tracks, the full mix, the MIDI file and the source file.');
  assert.equal(EA.doneText({ ...L, family: 'sid' }, { ...st, layout: 'stems', audio_tracks: 3, midi_tracks: 0, source: true, source_files: 1, skipped: 2 }),
    'Sent to your downloads: “Artist - Title - LogicPro” (128.0 MB) — a Logic Pro project of 3 audio tracks, the full mix and the source file. 2 silent voices were left out.');
  // a tracker project too big for its MIDI tracks: no MIDI tracks, the MIDI file still in the ZIP — never "0 MIDI tracks"
  const big = EA.doneText(L, { ...st, layout: 'notes', audio_tracks: 19, midi_tracks: 0, notes: 5120, source: true, source_files: 1 });
  assert.equal(big, 'Sent to your downloads: “Artist - Title - LogicPro” (128.0 MB) — a Logic Pro project of 19 audio tracks, the full mix, the MIDI file and the source file.');
  assert.doesNotMatch(big, /0 MIDI/);
  // (the family from the state: a view that couldn't tell — Track Info, the library)
  assert.equal(EA.doneText({ kind: 'logic', family: null, title: 'T' }, { ...st, family: 'adlib', layout: 'stems', audio_tracks: 8, skipped: 1 }).split('. ')[1],
    '1 silent channel was left out.');
  // (a Logic export of one counted file: no "making 1 files…")
  assert.deepEqual(EA.toastView({ kind: 'logic', title: 'T', st: { phase: 'files', files_total: 1, files_done: 0 } }),
    { text: 'Logic Pro project of “T”: making the project…', count: '' });
  // a project more where the MIDI tracks' instruments are loaded
  assert.equal(EA.doneText(L, { ...st, layout: 'notes', notes_project: true, projects: 2, instruments_loaded: 16, audio_tracks: 4, midi_tracks: 16, source: true, source_files: 1 }),
    'Sent to your downloads: “Artist - Title - LogicPro” (128.0 MB) — two Logic Pro projects (Notes of 4 audio and 16 MIDI tracks; Instruments, with the MIDI tracks’ instruments loaded), the full mix, the MIDI file and the source file.');
  // (more MIDI tracks than a project holds: several Instruments projects)
  assert.equal(EA.doneText(L, { ...st, layout: 'notes', notes_project: true, projects: 3, instruments_loaded: 90, audio_tracks: 9, midi_tracks: 90, project_midi_tracks: 0, notes: 500 }),
    'Sent to your downloads: “Artist - Title - LogicPro” (128.0 MB) — three Logic Pro projects (Notes of 9 audio tracks; 2 Instruments projects, with the MIDI tracks’ instruments loaded), the full mix and the MIDI file.');
  // (a tune too big to cut at its notes: its voices whole, and the Instruments project)
  assert.equal(EA.doneText({ kind: 'logic', title: 'T' }, { ...st, layout: 'stems', unit: 'part', projects: 2, instruments_loaded: 4, audio_tracks: 4, midi_tracks: 4, notes: 40 }),
    'Sent to your downloads: “Artist - Title - LogicPro” (128.0 MB) — two Logic Pro projects (one of 4 audio and 4 MIDI tracks; Instruments, with the MIDI tracks’ instruments loaded), the full mix and the MIDI file.');
  // (a family the server reads from the tune's own file says what its tracks are: ``unit``)
  assert.equal(EA.doneText({ kind: 'logic', title: 'T' }, { ...st, family: 'v2m', unit: 'channel', layout: 'stems', audio_tracks: 5, midi_tracks: 7, notes: 900, skipped: 2 }),
    'Sent to your downloads: “Artist - Title - LogicPro” (128.0 MB) — a Logic Pro project of 5 audio and 7 MIDI tracks, the full mix and the MIDI file. 2 silent channels were left out.');
  assert.equal(EA.doneText({ kind: 'logic', title: 'T' }, { ...st, family: 'ay', unit: 'voice', layout: 'notes', projects: 2, audio_tracks: 2, midi_tracks: 4, skipped: 1 }).split('. ')[1],
    '1 silent voice was left out.');
  assert.equal(EA.doneText({ kind: 'logic', title: 'T' }, { ...st, family: null, layout: 'mix', audio_tracks: 1, source: true, source_files: 3 }),
    'Sent to your downloads: “Artist - Title - LogicPro” (128.0 MB) — a Logic Pro project of 1 audio track and the source files.');
  assert.equal(EA.doneText({ kind: 'logic', title: 'T' }, { ...st, layout: 'mix', audio_tracks: 1, source: false }),
    'Sent to your downloads: “Artist - Title - LogicPro” (128.0 MB) — a Logic Pro project of 1 audio track.');
  assert.equal(EA.doneText({ kind: 'logic', title: 'T' }, { ...st, layout: 'mix', audio_tracks: 1, source: false, source_missing: true }),
    'Sent to your downloads: “Artist - Title - LogicPro” (128.0 MB) — a Logic Pro project of 1 audio track. The source file couldn’t be read, so it isn’t included.');
  assert.equal(EA.doneText({ kind: 'midi', title: 'T' }, { state: 'done', filename: 'Artist - Title.mid', size: 12_000, width: 60 }),
    'Sent to your downloads: “Artist - Title.mid” (12 KB).');
  const v = EA.lineView({ ...L, end: { ...st, layout: 'notes', audio_tracks: 4, midi_tracks: 16 } });
  assert.equal(v.key, 'again');
});

test('LX: saveLogicProject / saveMidi — followed in a notice, the family taken from the state, one at a time per tune', { skip }, async () => {
  store.clear();
  reset({ post: { status: 202, body: { id: 'n1', state: 'rendering', phase: 'render', family: 'sid', progress: 0 } },
          polls: [{ state: 'done', id: 'n1', phase: 'files', progress: 1, family: 'sid', filename: 'A - B - LogicPro.zip',
                    size: 2_000_000, layout: 'stems', audio_tracks: 3, skipped: 1, source: true, source_files: 1 }] });
  const h = EA.saveLogicProject(TUNE);
  assert.equal(EA.saveLogicProject(TUNE), h);                       // (a second click: the same one)
  assert.equal(toasts[0].msg, 'Saving “Three chips” as a Logic Pro project…');
  await h.done; await new Promise((r) => setTimeout(r, 5));
  assert.equal(calls[0], 'POST /api/tracks/t%2F1/export?kind=logic&tracks=channel&subsong=2&width=60');
  const end = toasts[toasts.length - 1];
  assert.deepEqual([end.label, end.msg], ['Download again',
    'Sent to your downloads: “A - B - LogicPro” (2.0 MB) — a Logic Pro project of 3 audio tracks, the full mix and the source file. 1 silent voice was left out.']);
  assert.deepEqual(clicked, ['/api/exports/n1/file']);
  reset({ post: { status: 202, body: { id: 'n2', state: 'done', progress: 1, filename: 'A - B.mid', size: 3000 } }, polls: [] });
  const h2 = EA.saveMidi(MOD);
  await h2.done; await new Promise((r) => setTimeout(r, 5));
  assert.equal(calls[0], 'POST /api/tracks/m%2F7/export?kind=midi&width=60');
  assert.equal(toasts[toasts.length - 1].msg, 'Sent to your downloads: “A - B.mid” (3 KB).');
});
