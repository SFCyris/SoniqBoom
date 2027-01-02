// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// A 2SID / 3SID tune's per-voice meter (2.3.1): 6 / 9 voices — the server's
// pass, and (since the browser's WASM engine is libsidplayfp 3.x) the desktop
// browser's own render of every chip's voices for the play; a 3-voice sidecar
// (the mono render keyed before 2.3.0, a one-chip pass) is never its meter.
// vu/vumr.js: the chip / voice counts, the re-ask ladder and the /vu reader's
// voice check; app.js, player.js and the phone use them.  vu-sid-worker.js:
// the browser's meter, checked against the real WASM engine.
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { createRequire } from 'node:module';

const HERE = dirname(fileURLToPath(import.meta.url));
const FRONT = resolve(HERE, '../../soniqboom/frontend');
const read = (p) => readFileSync(resolve(FRONT, p), 'utf8');
const VU = await import('../../soniqboom/frontend/js/vu/vumr.js');

const sid = (channels) => ({ id: 't', format: 'SID', channels });

test('a SID tune has 3 voices per chip; other tracks have no count known in advance', () => {
  assert.equal(VU.sidChips(sid(1)), 1);
  assert.equal(VU.sidChips(sid(2)), 2);
  assert.equal(VU.sidChips(sid(3)), 3);
  assert.equal(VU.sidChips({ format: 'SID' }), 1);              // (no channels stored: one chip)
  assert.equal(VU.sidChips(sid(7)), 3);                         // (clamped)
  assert.equal(VU.sidChips({ format: 'MOD', channels: 4 }), 0);
  assert.equal(VU.sidChips(null), 0);
  assert.deepEqual([1, 2, 3].map((c) => VU.vuExpectedVoices(sid(c))), [3, 6, 9]);
  assert.equal(VU.vuExpectedVoices({ format: 'ProTracker', channels: 4 }), 0);
  assert.deepEqual([1, 2, 3].map((c) => VU.multiSidTrack(sid(c))), [false, true, true]);
});

test('a multi-SID tune asks on at the last rung while it plays; the others stop at the end', () => {
  const L = VU.MULTI_SID_VU_RETRY_MS;
  assert.equal(VU.vuRetryDelay(sid(3), L, 0), 3000);
  assert.equal(VU.vuRetryDelay(sid(3), L, L.length + 500), 15000);
  assert.equal(VU.vuRetryDelay(sid(1), VU.SID_VU_RETRY_MS, VU.SID_VU_RETRY_MS.length), null);
  assert.equal(VU.vuRetryDelay({ format: 'MOD' }, VU.AMIGA_VU_RETRY_MS, 99), null);
});

test('a scope chunk some voice had not reached is asked again until every voice is in it', async () => {
  const MX = await import('../../soniqboom/frontend/js/voices/mixer.js');
  const player = { currentTime: 3.5, playing: true, audio: { volume: 1, muted: false },
                   voiceOverlay: () => null, on() {} };
  const asked = [];
  const answers = new Map();                         // (start → answers so far: the first two miss a voice)
  const fetchImpl = async (url) => {
    const q = new URL(url, 'http://x').searchParams;
    asked.push(`${q.get('kind')}:${q.get('start')}`);
    const k = q.get('start');
    answers.set(k, (answers.get(k) || 0) + 1);
    const n = Number(q.get('count'));
    const h = new Map([['X-Voices-Channels', '9'], ['X-Voices-Frames', String(n)],
                       ['X-Voices-Partial', answers.get(k) <= 2 ? '1' : null]]);
    const buf = new ArrayBuffer(9 * n * 2);
    const dv = new DataView(buf);
    for (let v = 0; v < 9; v++) for (let i = 0; i < n; i++) dv.setInt16((v * n + i) * 2, 1000 * (v + 1), true);
    return { ok: true, status: 200, headers: { get: (k) => h.get(k) ?? null }, arrayBuffer: async () => buf };
  };
  const m = MX.createVoiceMixer({ player, fetchImpl });
  m.attach({ id: 't', subsong: 0 }, { voices: Array.from({ length: 9 }, (_, i) => `V${i + 1}`),
                                      rate: 44100, scope_rate: 22050, scope: true });
  const out = new Float32Array(64);
  try {
    m.wantScopes(true);
    const until = Date.now() + 2200;
    while (Date.now() < until) { m.scopeWindow(0, 64, out); await new Promise((r) => setTimeout(r, 100)); }
    const cur = `scope:${3 * 22050}`;
    const again = asked.filter((a) => a === cur).length;
    assert.equal(again, 3, `twice partial, then complete — never again (${asked.join(', ')})`);
    assert.ok(m.scopeWindow(8, 64, out) && Math.abs(out[63] - 9000 / 32768) < 1e-6, 'voice 9 reads its own samples');
  } finally { m.wantScopes(false); m.detach(); }
});

test('a multi-SID tune is asked again often enough for the server pass, for minutes', () => {
  const L = VU.MULTI_SID_VU_RETRY_MS;
  const total = L.reduce((a, b) => a + b, 0);
  assert.ok(total >= 240000, `the ladder ends after ${total} ms`);
  assert.ok(Math.max(...L) <= 15000 && L.slice(0, 10).every((ms) => ms <= 3000));
  assert.equal(VU.vuRetryLadder(sid(3), false), L);
  assert.equal(VU.vuRetryLadder(sid(1), false), VU.SID_VU_RETRY_MS);
  assert.equal(VU.vuRetryLadder({ format: 'MOD' }, true), VU.AMIGA_VU_RETRY_MS);
});

function vumr(channels, frames = 2) {
  const buf = new ArrayBuffer(16 + channels + frames * channels);
  const dv = new DataView(buf);
  [...'VUMR'].forEach((c, i) => dv.setUint8(i, c.charCodeAt(0)));
  dv.setUint8(4, 1); dv.setUint8(5, channels);
  dv.setUint32(8, 30, true); dv.setUint32(12, frames, true);
  return buf;
}

async function withFetch(body, fn) {
  const urls = [];
  const saved = globalThis.fetch;
  globalThis.fetch = async (url) => {
    urls.push(String(url));
    return new Response(body, { status: body ? 200 : 204 });
  };
  try { return { got: await fn(), urls }; } finally { globalThis.fetch = saved; }
}

test('the /vu reader turns away a sidecar with fewer voices, and a multi-SID meter has its own URL', async () => {
  const f = VU.createVumrFetcher();
  // a 3SID tune, an old 3-voice sidecar: not its meter — "not yet"
  let r = await withFetch(vumr(3), () => f.fetch('t', 0, { voices: 9 }));
  assert.equal(r.got, null);
  assert.match(r.urls[0], /\/api\/tracks\/t\/vu\?subsong=0&voices=9$/);
  // its 9 voices: the meter
  r = await withFetch(vumr(9), () => f.fetch('t', 0, { voices: 9 }));
  assert.equal(r.got.channels, 9);
  // a row that doesn't carry the tune's chips yet (3 expected): the server's
  // 9-voice meter is the tune's — taken
  r = await withFetch(vumr(9), () => f.fetch('t', 0, { voices: 3 }));
  assert.equal(r.got.channels, 9);
  // a one-chip SID: the URL it always had (its cached answers stay valid)
  r = await withFetch(vumr(3), () => f.fetch('t', 0, { voices: 3 }));
  assert.equal(r.got.channels, 3);
  assert.match(r.urls[0], /\/vu\?subsong=0$/);
  // no count asked (a tracker): any sidecar, as before
  r = await withFetch(vumr(4), () => f.fetch('t', undefined));
  assert.equal(r.got.channels, 4);
  assert.match(r.urls[0], /\/vu$/);
});

test('the desktop and the phone ask with the count; the desktop renders a multi-SID meter, the flag-on one-chip render keeps off', () => {
  const app = read('js/app.js');
  assert.match(app, /_fetchVUMR\(track\.id, track\.subsong,\s*\{ start: !serverPassTrack\(track\), voices: vuExpectedVoices\(track\) \}\)/);
  assert.match(app, /_fetchVUMR\(track\.id, track\.subsong, \{ voices: vuExpectedVoices\(track\) \}\)/);
  // (the browser's VU render runs for a 2SID / 3SID tune with "Play SID in
  // browser" on too — player.js's background render skips those — and also
  // while the key's re-ask ladder runs: a tune whose chips were learned late,
  // or played again; not when a render for that key is under way)
  assert.match(app, /_scheduleSidVURetry\(track, key\);\n    \}\n(?:\s*\/\/[^\n]*\n)*\s*if \(primary === 'SID' && \(!sidWasmPlaybackEnabled\(\) \|\| multiSidTrack\(track\)\)\n\s*&& !\(_sidVuPending && _sidVuPending\.key === key\)\) \{\n\s*_debouncedSidVU\(track, key\);/);
  // a render still running for a tune left behind is stopped for the new one
  assert.match(app, /if \(_sidVuPending && _sidVuPending\.key !== key\) _cancelSidVURender\(\);/);
  assert.match(app, /_sidVuPending = \{ id, resolve, reject, onPartial, key \};/);
  assert.match(app, /async function _generateSidVUClient\(track, key\) \{\n\s*if \(_sidVuUnavailable\) return false;/);
  assert.match(app, /if \(multiSidTrack\(Player\.currentTrack\)\) return;/);
  assert.match(app, /multiSidTrack\(track\) \? MULTI_SID_VU_RETRY_MS/);
  const player = read('js/player.js');
  assert.match(player, /isC64SidTrack\(track\) && !multiSidTrack\(track\) && sidWasmSupported\(\)/);
  const np = read('js/mobile/views/np_visuals.js');
  assert.equal((np.match(/voices: vuExpectedVoices\(t\)/g) || []).length, 2);
  assert.match(np, /_poll\(t, key, vuRetryLadder\(t, amiga\), amiga, 0, 0\)/);
  assert.match(read('js/mobile/views/nowplaying.js'),
               /const ch = Number\(t\.channels\) > 0 \? \(vuExpectedVoices\(t\) \|\| Number\(t\.channels\)\) : 0;/);
});

// (tests/test_multisid_meter.py::test_the_header_chip_count_in_python_and_js reads this
// table too — metadata.psid_chip_count must agree)
const CHIP_CASES = [
  ['PSID', 2, 0x00, 0x00, 1], ['PSID', 3, 0x42, 0x00, 2], ['PSID', 4, 0x42, 0x44, 3],
  ['PSID', 4, 0x42, 0x42, 2], ['PSID', 3, 0x43, 0x00, 1], ['PSID', 3, 0x40, 0x00, 1],
  ['PSID', 3, 0xE0, 0x00, 2], ['PSID', 4, 0x42, 0xFF, 2], ['RSID', 4, 0x50, 0xE2, 3],
  ['PSID', 3, 0x42, 0x44, 2], ['PSID', 4, 0x00, 0x44, 1], ['MODX', 4, 0x42, 0x44, 1],
];

function psidHeader(magic, version, a, b, len = 0x7C) {
  const h = new Uint8Array(len);
  for (let i = 0; i < 4; i++) h[i] = magic.charCodeAt(i);
  h[4] = version >> 8; h[5] = version & 0xFF;
  if (len > 0x7B) { h[0x7A] = a; h[0x7B] = b; }
  return h;
}

test("a SID file's header names its chips, as the server reads it", () => {
  for (const [magic, version, a, b, want] of CHIP_CASES) {
    assert.equal(VU.psidChipCount(psidHeader(magic, version, a, b)), want, `${magic} v${version} ${a} ${b}`);
    assert.equal(VU.psidChipCount(psidHeader(magic, version, a, b).buffer), want);   // (an ArrayBuffer)
  }
  assert.equal(VU.psidChipCount(psidHeader('PSID', 4, 0x42, 0x44, 0x7B)), 1);   // (too short)
  assert.equal(VU.psidChipCount(null), 1);
});

test('the desktop meter learns a late chip count: from the bytes it fetched, or a re-read row', () => {
  const app = read('js/app.js');
  const gen = app.slice(app.indexOf('async function _generateSidVUClient'), app.indexOf('// Eligibility for the per-voice meter'));
  // the fetched bytes name 2 / 3 chips: no one-chip render — the server's pass
  // (only for a row that stores no count: a stored one is what the server renders by)
  assert.match(gen, /const chips = psidChipCount\(new Uint8Array\(sidBytes\)\);\n\s*if \(chips >= 2 && !\(Number\(track\.channels\) > 0\)\) \{/);
  assert.match(gen, /_noteSidChips\(track\.id, chips\);/);
  const note = app.slice(app.indexOf('function _noteSidChips'), app.indexOf('// The page learned'));
  assert.match(note, /Player\.patchTrackFields\?\.\(id, fields\);/);
  assert.match(note, /Library\.patchTrack\(id, fields\)/);
  assert.match(note, /'soniqboom:track-refreshed'/);
  assert.match(app, /if \(_vumr && _vumr\.channels > parsed\.channels\) return;/);
  assert.match(gen, /_sidChipsLearned\(track\);\n\s*return false;/);
  // the meter is for the stored chip count: the worker renders that many
  // chips' voices; a render already running paints nothing once the count
  // changed (another render's meter), nor over a meter with more voices
  assert.match(gen, /const voices = _sidVoices\(track\);/);
  assert.match(gen, /_renderSidVUInWorker\(\s*sidBytes, track\.subsong \|\| 0, _sidDurFor\(track\), voices \/ 3, onPartial, key\)/);
  assert.match(gen, /if \(key !== _vuKey \|\| _sidVoices\(track\) !== voices \|\| m\.channels !== voices\) return;/);
  // (it goes up on the spectrum only — never over another meter, the server's
  // with any count of voices — and again after a replay put the spectrum up)
  assert.match(gen, /if \(_vumr && _vumr !== streamVumr\) return;/);
  assert.match(gen, /if \(!_vumr\) \{\n\s*_initVU\(voices, \{ useVUMR: true, vumr: streamVumr \}\);/);
  assert.match(gen, /if \(key !== _vuKey \|\| _sidVoices\(track\) !== voices \|\| !result \|\| !result\.vumr\) return false;/);
  assert.match(gen, /if \(_vumr && _vumr !== streamVumr\) return false;/);
  // POST /vu takes one chip's meter: a 2SID / 3SID one is the server pass's
  assert.match(gen, /if \(voices === 3\) _uploadVUMR\(track\.id, track\.subsong \|\| 0, result\.vumr, result\.tune\);/);
  const voicesOf = app.slice(app.indexOf('function _sidVoices'), app.indexOf('// A SID tune\'s chip count read'));
  assert.match(voicesOf, /Math\.max\(mine, vuExpectedVoices\(cur\)\)/);
  const learned = app.slice(app.indexOf('function _sidChipsLearned'), app.indexOf('// Fetch the raw .sid'));
  assert.match(learned, /_cancelSidVURender\(\);\n\s*if \(_sidClientDone === _vuKey\) _sidClientDone = '';\n\s*_handleVU\(t\);/);
  const player = read('js/player.js');
  assert.match(player, /if \(_status && _status\.ready\) return;[^\n]*\n(?:\s*\/\/[^\n]*\n)*\s*if \(multiSidTrack\(track\)\) return;/);
  assert.match(player, /renderSidForPlayback\(_bgId, _bgSub, _target,\s*\{ chipsUnknown: !\(Number\(track\.channels\) > 0\) \}\)/);
  const wasm = read('js/sid-wasm-player.js');
  assert.match(wasm, /if \(chipsUnknown && psidChipCount\(new Uint8Array\(sidBytes\)\) >= 2\) return null;/);
  // a file the engine played on two or three chips (a row storing one): its
  // mix is never the server's warm audio
  assert.match(wasm, /chips: Number\.isInteger\(chips\) \? chips : null/);
  assert.match(player, /_status\.target_seconds === _target && r\.wav\n\s*&& r\.chips === 1\) \{/);
});

// ── The browser's meter, from the real WASM engine (vendor/sidwasm.*) ────────

// A PSID whose init holds one voice per SID chip — chip c (at $D400, $D420,
// $D440) sounds its voice c+1 only, each with its own waveform and pitch — so
// a meter's every column says which chip and voice it reads.
function heldVoicesPsid(chips) {
  const code = [];
  const sta = (v, a) => code.push(0xA9, v, 0x8D, a & 0xFF, a >> 8);
  const tones = [[0x1D, 0x11], [0x2B, 0x21], [0x13, 0x41]];
  for (let c = 0; c < chips; c++) {
    const base = 0xD400 + 0x20 * c, v = base + 7 * c;
    sta(0x0F, base + 0x18);
    sta(0, v); sta(tones[c][0], v + 1); sta(0, v + 2); sta(8, v + 3);
    sta(0x09, v + 5); sta(0xF0, v + 6); sta(tones[c][1], v + 4);
  }
  code.push(0x60);
  const load = 0x1000, play = load + code.length;
  code.push(0x60);
  const h = new Uint8Array(0x7C);
  h.set([...'PSID'].map((ch) => ch.charCodeAt(0)), 0);
  const be16 = (o, x) => { h[o] = x >> 8; h[o + 1] = x & 0xFF; };
  be16(4, chips === 1 ? 2 : chips === 2 ? 3 : 4);  // version
  be16(6, 0x7C);                                   // data offset
  be16(10, load); be16(12, play); be16(14, 1); be16(16, 1);
  h.set([...'SB test'].map((ch) => ch.charCodeAt(0)), 0x16);
  be16(0x76, (1 << 2) | (1 << 4) | (chips >= 2 ? 1 << 6 : 0) | (chips >= 3 ? 1 << 8 : 0));
  if (chips >= 2) h[0x7A] = 0x42;
  if (chips >= 3) h[0x7B] = 0x44;
  const out = new Uint8Array(0x7C + 2 + code.length);
  out.set(h, 0); out[0x7C] = load & 0xFF; out[0x7D] = load >> 8; out.set(code, 0x7E);
  return out;
}

// vu-sid-worker.js as a classic worker would run it: importScripts brings the
// glue (here: the real one, its .wasm read from the vendor folder).
function loadWorker() {
  const glue = resolve(FRONT, 'js/vendor/sidwasm.js');
  const require = createRequire(import.meta.url);
  const create = new Function('require', '__filename', '__dirname',
    `${readFileSync(glue, 'utf8')};return createSidModule;`)(require, glue, dirname(glue));
  const posted = [];
  const self = { postMessage: (m) => posted.push(m) };
  const run = new Function('self', 'importScripts', 'createSidModule',
    `${read('js/vu-sid-worker.js')}\nreturn self.onmessage;`);
  let engines = 0;
  const onmessage = run(self, () => {},
    (opts) => { engines++; return create({ ...opts, locateFile: (p) => resolve(dirname(glue), p) }); });
  const render = async (data) => {
    posted.length = 0;
    await onmessage({ data: { id: 1, subsong: 0, dur: 2, ...data } });
    return posted.slice();
  };
  render.engines = () => engines;
  return render;
}

// The meter's columns that move: the per-voice peaks of the frames after the
// attack (VUMR: 16 + channels header bytes, then frames × channels).
function liveColumns(buf) {
  const v = VU.parseVUMR(buf);
  const on = [];
  for (let ch = 0; ch < v.channels; ch++) {
    let peak = 0;
    for (let f = 10; f < v.frames; f++) peak = Math.max(peak, v.samples[f * v.channels + ch]);
    if (peak > 32) on.push(ch);
  }
  return { channels: v.channels, frames: v.frames, on };
}

test('the browser meter has every voice of every chip, each in its own column', async () => {
  const render = loadWorker();
  for (const chips of [1, 2, 3]) {
    for (const mode of [undefined, 'audiovu']) {
      const msgs = await render({ sidBytes: heldVoicesPsid(chips).buffer, chips, mode });
      const done = msgs.find((m) => m.type === 'done');
      assert.ok(done, `${chips} chip(s), ${mode || 'vu'}: ${JSON.stringify(msgs.map((m) => m.error || m.type))}`);
      assert.equal(done.chips, chips);
      assert.equal(done.channels, 3 * chips);
      const got = liveColumns(done.vumr);
      // chip c sounds its voice c+1: column 3c + c
      assert.deepEqual(got, { channels: 3 * chips, frames: 60, on: [0, 4, 8].slice(0, chips) },
                       `${chips} chip(s), ${mode || 'vu'}`);
      if (mode === 'audiovu') assert.equal(new DataView(done.wav).getUint16(22, true), 1, 'mono audio');
      if (!mode) {
        const partials = msgs.filter((m) => m.type === 'partial');
        assert.ok(partials.length >= 1 && partials.every((m) => m.channels === 3 * chips));
      }
    }
  }
});

test('a one-chip meter of a multi-SID file is each voice number loudest over the chips; another count is refused', async () => {
  const render = loadWorker();
  const doneOf = (msgs) => msgs.find((m) => m.type === 'done');
  for (const chips of [undefined, 1]) {                // (no chips: the callers from before)
    const done = doneOf(await render({ sidBytes: heldVoicesPsid(3).buffer, chips }));
    assert.ok(done);
    assert.equal(done.chips, 3);
    assert.deepEqual(liveColumns(done.vumr), { channels: 3, frames: 60, on: [0, 1, 2] });
  }
  for (const [file, chips] of [[3, 2], [2, 3], [1, 2]]) {
    const msgs = await render({ sidBytes: heldVoicesPsid(file).buffer, chips });
    assert.equal(msgs.length, 1);
    assert.equal(msgs[0].type, 'error');
    assert.match(msgs[0].error, new RegExp(`plays ${file} SID chip\\(s\\), its meter is for ${chips}`));
  }
  // …and the next render is whole again
  const done = doneOf(await render({ sidBytes: heldVoicesPsid(2).buffer, chips: 2 }));
  assert.deepEqual(liveColumns(done.vumr), { channels: 6, frames: 60, on: [0, 4] });
});

test('a file the engine rejects fails its own render only: the next one starts from a fresh engine', async () => {
  const render = loadWorker();
  await render({ sidBytes: heldVoicesPsid(1).buffer, chips: 1 });
  assert.equal(render.engines(), 1, 'one engine for any number of renders');
  // (libsidplayfp rejects it by throwing, which this build does not catch: the call aborts)
  const bad = await render({ sidBytes: new Uint8Array(200).fill(0x41).buffer, chips: 1 });
  assert.equal(bad.length, 1);
  assert.equal(bad[0].type, 'error');
  for (const chips of [1, 3]) {
    const done = (await render({ sidBytes: heldVoicesPsid(chips).buffer, chips })).find((m) => m.type === 'done');
    assert.ok(done, `${chips} chip(s) after the failure`);
    assert.deepEqual(liveColumns(done.vumr).on, [0, 4, 8].slice(0, chips));
  }
  assert.equal(render.engines(), 2, 'the render after the failure made a fresh engine, the next reused it');
});

// The engine itself (vendor/sidwasm.js + .wasm), outside the worker.
async function engine() {
  const glue = resolve(FRONT, 'js/vendor/sidwasm.js');
  const require = createRequire(import.meta.url);
  const create = new Function('require', '__filename', '__dirname',
    `${readFileSync(glue, 'utf8')};return createSidModule;`)(require, glue, dirname(glue));
  const M = await create({ locateFile: (p) => resolve(dirname(glue), p) });
  M.load = (bytes, sampling = 0) => {
    M._sid_set_power_delay(0); M._sid_set_sampling(sampling);
    const p = M._malloc(bytes.length); M.HEAPU8.set(bytes, p);
    const songs = M._sid_load(p, bytes.length, 0); M._free(p);
    assert.ok(songs > 0, M.UTF8ToString(M._sid_error()));
    return M._sid_chips();
  };
  return M;
}

test('sid_render_vu writes 3 floats per chip per frame, and not one more', async () => {
  const M = await engine();
  for (const chips of [1, 2, 3]) {
    assert.equal(M.load(heldVoicesPsid(chips)), chips);
    const n = 10, room = n * 9 + 16;
    const ptr = M._malloc(room * 4);
    M.HEAPF32.fill(-7, ptr >> 2, (ptr >> 2) + room);
    assert.equal(M._sid_render_vu(ptr, n, 1470), n);
    const out = M.HEAPF32.subarray(ptr >> 2, (ptr >> 2) + room);
    const written = out.findIndex((x) => x === -7);
    assert.equal(written, 3 * chips * n, `${chips} chip(s)`);
    M._free(ptr);
  }
});

test("the meter's tap leaves the audio as it is (the same samples with it on and off)", async () => {
  // (the voice outputs are read where the filter reads them: reading them a
  // second time per cycle advances the waveform generators' output stage)
  for (const chips of [1, 3]) {
    for (const sampling of [0, 1]) {
      const frames = 150, spf = 1470;
      const a = await engine();
      a.load(heldVoicesPsid(chips), sampling);
      const pa = a._malloc(frames * spf * 2);
      assert.equal(a._sid_render(pa, frames * spf), frames * spf);
      const plain = Int16Array.from(a.HEAP16.subarray(pa >> 1, (pa >> 1) + frames * spf));
      const b = await engine();
      b.load(heldVoicesPsid(chips), sampling);
      const pb = b._malloc(frames * spf * 2), pv = b._malloc(frames * 9 * 4);
      assert.equal(b._sid_render_audio_vu(pb, pv, frames, spf), frames);
      const tapped = b.HEAP16.subarray(pb >> 1, (pb >> 1) + frames * spf);
      const first = plain.findIndex((x, i) => x !== tapped[i]);
      assert.equal(first, -1, `${chips} chip(s), sampling ${sampling}: first difference at sample ${first}`);
      assert.ok(plain.some((x) => x !== plain[0]), 'the tune sounds');
    }
  }
});
