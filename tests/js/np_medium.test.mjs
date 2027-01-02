// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The medium the phone's Now Playing deck shows (js/mobile/np_medium.js):
// which retro music gets which medium, the deck counter for a disk or a
// cartridge, the drawing, and how Now Playing / the CSS use them.
// Run: node --test tests/js/np_medium.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const FE = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend');
const read = (p) => readFileSync(resolve(FE, p), 'utf8');
const { mediumFor, mediumCounter, mediumMarkup, mediumArtBox, CASSETTE } =
  await import('../../soniqboom/frontend/js/mobile/np_medium.js');
const { subsongVirtualTrack } = await import('../../soniqboom/frontend/js/tunes.js');

const kind = (t) => { const m = mediumFor(t); return `${m.medium}/${m.variant}`; };

test('5¼-inch floppy: C64, Atari 8-bit, PC AdLib, X68000, PC-98, Sierra AGI', () => {
  for (const f of ['SID', 'PSID', 'GoatTracker', 'C64 Sidplayer']) assert.equal(kind({ format: f }), 'floppy525/c64', f);
  assert.equal(kind({ format: 'SAP' }), 'floppy525/atari8');
  for (const f of ['AdLib ROL', 'Creative Music', 'DOSBox OPL', 'AdLib Tracker 2']) assert.equal(kind({ format: f }), 'floppy525/dos', f);
  assert.equal(kind({ format: 'MDX' }), 'floppy525/x68000');
  assert.equal(kind({ format: 'S98' }), 'floppy525/pc98');
  assert.equal(kind({ format: 'Sierra AGI', genre: ['Amiga', 'Module'] }), 'floppy525/dos');
});

test('3-inch disk: ZX Spectrum and Amstrad CPC AY tunes (zxtune)', () => {
  for (const f of ['AY', 'Pro Tracker 3', 'Sound Tracker', 'ASC Sound Master', 'TurboFM', 'Sample Tracker'])
    assert.equal(kind({ format: f }), 'disk3/zx', f);
  assert.equal(kind({ format: 'AYC (Amstrad CPC)' }), 'disk3/cpc');
});

test('3½-inch DD floppy: Amiga, Atari ST, PC trackers, MSX, SAM Coupé, Archimedes', () => {
  for (const f of ['ProTracker', 'OctaMED', 'AHX', 'HivelyTracker', 'Amiga', 'Eureka Packer'])
    assert.equal(kind({ format: f }), 'floppy35/amiga', f);
  // an exotic uade format: genre-keyed (its name is uade's runtime label)
  assert.equal(kind({ format: 'TFMX Pro', genre: ['Amiga', 'Module'] }), 'floppy35/amiga');
  assert.equal(kind({ format: 'Ben Daglish SID', genre: ['Amiga', 'Module'] }), 'floppy35/amiga', 'an Amiga player, not a C64 SID');
  for (const f of ['SNDH', 'YM', 'SC68']) assert.equal(kind({ format: f }), 'floppy35/st', f);
  assert.equal(kind({ format: 'Jochen Hippel ST', genre: ['Amiga', 'Module'] }), 'floppy35/st');
  for (const f of ['ScreamTracker 3', 'FastTracker 2', 'Impulse Tracker', 'XMIDI', 'DMX MUS'])
    assert.equal(kind({ format: f }), 'floppy35/pc', f);
  assert.equal(kind({ format: 'MGSDRV' }), 'floppy35/msx');
  assert.equal(kind({ format: 'E-Tracker (SAM Coupé)' }), 'floppy35/sam');
  assert.equal(kind({ format: 'Digital Symphony' }), 'floppy35/acorn');
  for (const f of ['Digital Tracker', 'Megatracker']) assert.equal(kind({ format: f }), 'floppy35/falcon', f);
  // double density only: the sizes printed are a DD disk's
  assert.equal(mediumFor({ format: 'ProTracker' }).cap, '880 KB');
  assert.equal(mediumFor({ format: 'SNDH' }).cap, '720 KB');
  assert.doesNotMatch(mediumMarkup(mediumFor({ format: 'ProTracker' })), /\bHD\b|1\.44/);
});

test('cartridges by system family: tall 8-bit, rounded 16-bit, black 16-bit, portable, card', () => {
  for (const f of ['NSF', 'NSFe', 'FamiTracker', 'KSS']) assert.equal(kind({ format: f }), 'cart/tall8', f);
  for (const f of ['SPC', 'USF']) assert.equal(kind({ format: f }), 'cart/round16', f);
  for (const f of ['VGM', 'VGZ', 'GYM', 'DefleMask', 'Furnace']) assert.equal(kind({ format: f }), 'cart/black16', f);
  for (const f of ['GBS', 'GSF', '2SF', 'NCSF']) assert.equal(kind({ format: f }), 'cart/portable', f);
  assert.equal(kind({ format: 'HES' }), 'cart/card');
  assert.notEqual(mediumFor({ format: 'NSF' }).tone, mediumFor({ format: 'KSS' }).tone, 'colours by system');
  // one shape and colour, two labels: a kind is its own object (Now Playing redraws on a new one)
  const gym = mediumFor({ format: 'GYM' }), vgm = mediumFor({ format: 'VGM' });
  assert.equal(`${gym.variant}/${gym.tone}`, `${vgm.variant}/${vgm.tone}`);
  assert.notEqual(gym, vgm);
  assert.ok(mediumMarkup(gym).includes('MEGA DRIVE') && !mediumMarkup(vgm).includes('MEGA DRIVE'));
});

test('a CD: PlayStation, PlayStation 2, Saturn, Dreamcast (the PSF family\'s disc systems)', () => {
  assert.equal(kind({ format: 'PSF' }), 'cd/psx');
  assert.equal(kind({ format: 'PSF2' }), 'cd/ps2');
  assert.equal(kind({ format: 'SSF' }), 'cd/saturn');
  assert.equal(kind({ format: 'DSF (Dreamcast)' }), 'cd/dreamcast');
  assert.deepEqual(['PSF', 'PSF2', 'SSF', 'DSF (Dreamcast)'].map((f) => mediumFor({ format: f }).platform),
    ['PLAYSTATION', 'PLAYSTATION 2', 'SATURN', 'DREAMCAST']);
  // a generic black disc and silver ones (no system's own disc colours)
  assert.equal(mediumFor({ format: 'PSF' }).tone, 'black');
  for (const f of ['PSF2', 'SSF', 'DSF (Dreamcast)']) assert.equal(mediumFor({ format: f }).tone, 'silver', f);
  // a row without a format name: the suffix (".dsf" alone is DSD audio's too: the cassette)
  for (const [p, k] of [['a.psf', 'cd/psx'], ['a.minipsf', 'cd/psx'], ['a.psf2', 'cd/ps2'], ['a.minipsf2', 'cd/ps2'],
                        ['a.ssf', 'cd/saturn'], ['a.minissf', 'cd/saturn'], ['a.minidsf', 'cd/dreamcast'],
                        ['/m/set.zip::01 Title.MINIPSF', 'cd/psx'], ['a.dsf', 'cassette/']])
    assert.equal(kind({ path: `/m/${p}` }), k, p);
  // the other cartridge-era consoles with a CD drive have no format of their own:
  // their tunes keep their chip's medium (a Mega-CD VGM, a PC Engine CD HES)
  assert.equal(kind({ format: 'VGM' }), 'cart/black16');
  assert.equal(kind({ format: 'HES' }), 'cart/card');
  // the PSF family's cartridge systems stay cartridges
  for (const f of ['USF', 'GSF', '2SF', 'NCSF']) assert.equal(mediumFor({ format: f }).medium, 'cart', f);
});

test('the cassette: ordinary audio (CD rips and DSD too), plain MIDI, unknown formats, radio, nothing', () => {
  for (const f of ['MP3', 'FLAC', 'ALAC', 'Opus', 'WAV', 'DSD', 'DSD64', 'MIDI', 'SunVox', 'Totally New Format'])
    assert.equal(mediumFor({ format: f }), CASSETTE, f);
  assert.equal(mediumFor(null), CASSETTE);
  assert.equal(mediumFor(undefined), CASSETTE);
  // a station (radio-player.js shows it on the cassette; nowplaying.js never asks for it)
  assert.equal(mediumFor({ sid: 's1', name: 'Test FM', url: 'https://x/stream' }), CASSETTE);
  assert.equal(mediumMarkup(CASSETTE), '');
  assert.equal(mediumArtBox(CASSETTE), null);
});

test('a row without a format name: its suffix decides (inside an archive too)', () => {
  assert.equal(kind({ path: '/m/Hubbard/Commando.sid' }), 'floppy525/c64');
  assert.equal(kind({ path: '/m/mods.lha::space_debris.MOD' }), 'floppy35/amiga');
  assert.equal(kind({ path: '/m/x.nsf' }), 'cart/tall8');
  assert.equal(kind({ path: '/m/song.mp3' }), 'cassette/');
  // a format name wins over the suffix
  assert.equal(kind({ format: 'MP3', path: '/m/odd.sid' }), 'cassette/');
});

test('a picked tune of a multi-tune file has its file\'s medium; the memo follows a re-read', () => {
  const base = { id: 'h1', format: 'SID', title: 'Commando', subsongs: 3 };
  const tune = subsongVirtualTrack(base, 2, { count: 3, start: 1 });
  assert.equal(tune.subsong, 2);
  assert.equal(kind(tune), 'floppy525/c64');
  const nsf = subsongVirtualTrack({ id: 'n1', format: 'NSF', subsongs: 20 }, 7, { count: 20, start: 1 });
  assert.equal(kind(nsf), 'cart/tall8');
  // memoised (not enumerable: never in a clone or the JSON)…
  const t = { format: 'SPC' };
  assert.equal(mediumFor(t), mediumFor(t));
  assert.equal(Object.keys(t).includes('_npMedium'), false);
  assert.equal(JSON.stringify(t), '{"format":"SPC"}');
  // …and asked again when the row comes back with another format
  t.format = 'GBS';
  assert.equal(kind(t), 'cart/portable');
  const frozen = Object.freeze({ format: 'SNDH' });
  assert.equal(kind(frozen), 'floppy35/st');
});

test('the deck counter: a disk\'s head track (stepping), a cartridge\'s bank; none for the cassette', () => {
  assert.equal(mediumCounter('cassette', '', 0.5), null);
  assert.equal(mediumCounter(undefined, undefined, 0.5), null);
  // a 1541 disk: tracks 1…35
  assert.deepEqual(mediumCounter('floppy525', 'c64', 0), { unit: 'TRK', digits: '001', head: 0 });
  assert.equal(mediumCounter('floppy525', 'c64', 1).digits, '035');
  assert.equal(mediumCounter('floppy525', 'c64', 1).head, 1);
  assert.equal(mediumCounter('floppy35', 'amiga', 0.5).digits, '040');
  assert.equal(mediumCounter('disk3', 'zx', 0.999).digits, '039');
  // the head steps track by track: two places on one track, one head position
  const a = mediumCounter('floppy525', 'dos', 0.501), b = mediumCounter('floppy525', 'dos', 0.52);
  assert.equal(a.head, b.head);
  assert.ok(mediumCounter('floppy525', 'dos', 0.8).head > a.head);
  assert.deepEqual(mediumCounter('cart', 'tall8', 0), { unit: 'BANK', digits: '000', head: 0 });
  assert.equal(mediumCounter('cart', 'card', 1).digits, '01F');
  assert.equal(mediumCounter('floppy525', 'c64', 7).digits, '035', 'clamped');
  // a CD: track 1 (one tune a file); the pickup's radius grows as √time at
  // constant linear velocity (25 → 58 mm), the disc turning slower out there
  assert.deepEqual(mediumCounter('cd', 'psx', 0), { unit: 'TRK', digits: '001', head: 0, spin: 1 });
  const out = mediumCounter('cd', 'ps2', 1);
  assert.equal(out.head, 1);
  assert.equal(out.spin, +(25 / 58).toFixed(2));
  const half = mediumCounter('cd', 'saturn', 0.5);
  assert.ok(Math.abs(half.head - (Math.sqrt((25 * 25 + 58 * 58) / 2) - 25) / 33) < 0.003, `${half.head}`);
  assert.ok(half.head > 0.5, 'outward fast at first, slower later');
  const rates = [0, 0.1, 0.3, 0.6, 0.8, 1].map((p) => mediumCounter('cd', 'dreamcast', p).spin);
  assert.deepEqual([...rates].sort((a, b) => b - a), rates, 'slower as it moves out');
  assert.equal(mediumCounter('cd', 'psx', 0.4).digits, '001');
});

test('the drawing: per medium its parts; the platform as plain text, no logo', () => {
  const m525 = mediumMarkup(mediumFor({ format: 'SID' }));
  for (const part of ['m-npd-disk', 'm-npd-head', 'm-npd-body', 'm-npd-scrawl', 'm-npd-led', 'C64 · 170 KB'])
    assert.ok(m525.includes(part), part);
  assert.ok(m525.includes('DOUBLE DENSITY'));
  assert.ok(mediumMarkup(mediumFor({ format: 'MDX' })).includes('HIGH DENSITY'), 'a 1.2 MB X68000 disk is 2HD');
  const m35 = mediumMarkup(mediumFor({ format: 'SNDH' }));
  for (const part of ['m-npd-shutter35', 'm-npd-disk', 'ATARI ST', 'DD · 720 KB']) assert.ok(m35.includes(part), part);
  const m3 = mediumMarkup(mediumFor({ format: 'AY' }));
  assert.ok(m3.includes('m-npd-shutter3') && m3.includes('ZX SPECTRUM'));
  // the 3" head shutter is a flat sliding plate (no round "coin")
  const sh3 = m3.slice(m3.indexOf('m-npd-shutter3'));
  assert.match(sh3, /viewBox="0 0 14 24"/);
  assert.doesNotMatch(sh3, /<circle/);
  // the 5¼" label is a big one: the cover at least twice the old 23 × 23 units, 2 : 1 at most
  const b525 = mediumArtBox(mediumFor({ format: 'SID' }));
  const w = parseFloat(b525.width) * 1.6, h = parseFloat(b525.height);
  assert.ok(w * h >= 2 * 23 * 23 && w / h <= 2.05, `${w} × ${h}`);
  assert.ok(m525.includes('npd-hc') && m525.includes('npd-hn'), 'a header beside the cover and one for no cover');
  for (const f of ['NSF', 'SPC', 'VGM', 'GBS', 'HES']) {
    const c = mediumMarkup(mediumFor({ format: f }));
    for (const part of ['m-npd-band', 'm-npd-fill', 'm-npd-print', 'npd-au']) assert.ok(c.includes(part), `${f} ${part}`);
    assert.doesNotMatch(c, /m-npd-disk|<image|href=/, `${f}: no disk, no external picture`);
  }
  // a CD: the tray, the sled, the turning disc, rim band and glare; the platform
  // printed (plain text), the title spot for no cover; no floppy parts, no picture
  for (const f of ['PSF', 'PSF2', 'SSF', 'DSF (Dreamcast)']) {
    const m = mediumFor({ format: f }), c = mediumMarkup(m);
    for (const part of ['m-npd-body', 'm-npd-sled', 'm-npd-cd m-npd-spin', 'm-npd-cdring m-npd-spin', 'm-npd-cdglare',
                        'm-npd-title m-npd-cdt', 'm-npd-led', `>${m.platform}</textPath>`, 'LASER PRODUCT'])
      assert.ok(c.includes(part), `${f} ${part}`);
    assert.ok(c.includes(`data-tone="${m.tone}"`), `${f} tone`);
    assert.doesNotMatch(c, /m-npd-disk|m-npd-head|m-npd-shutter|<image|href="(?!#)/, `${f}: no floppy parts, no external picture`);
    const b = mediumArtBox(m);
    assert.equal(+(parseFloat(b.width) * 1.6).toFixed(3), +parseFloat(b.height).toFixed(3), `${f}: the cover's box is the disc's square`);
  }
  // the cover sits on the label, inside the stage
  for (const f of ['SID', 'AY', 'ProTracker', 'NSF', 'SPC', 'VGM', 'GBS', 'HES', 'PSF']) {
    const b = mediumArtBox(mediumFor({ format: f }));
    const n = (v) => parseFloat(v);
    assert.ok(n(b.left) >= 0 && n(b.left) + n(b.width) <= 100 && n(b.top) >= 0 && n(b.top) + n(b.height) <= 100, f);
    assert.match(b.gs, /cqw$/);
  }
});

test('Now Playing paints the medium; the CSS animates it as the reels (paused, reduced motion)', () => {
  const np = read('js/mobile/views/nowplaying.js');
  assert.match(np, /import \{ mediumFor, mediumMarkup, mediumArtBox, mediumGlyph, CASSETTE \} from '\.\.\/np_medium\.js';/);
  assert.match(np, /<div class="m-npd" id="m-npd" aria-hidden="true"><\/div>/);
  assert.match(np, /const m = \(MobileRadio\.active \|\| !t\) \? CASSETTE : mediumFor\(t\);/, 'a station keeps the cassette');
  assert.match(np, /paintMedium\(null\);\s+paintStationArt\(art,/);
  assert.match(np, /if \(m !== _medShown\) \{/, 'redrawn per kind object, not per shape');
  const v = read('js/mobile/views/np_visuals.js');
  assert.match(v, /import \{ mediumCounter, reelRates, createDiscSpin \} from '\.\.\/np_medium\.js';/);
  assert.match(v, /np\.style\.setProperty\('--npd-head'/);
  // (one sheet for the phone's deck and the desktop's Retro bar: its rules under
  // either host, an id's weight on the phone as before)
  const css = read('css/np-medium.css');
  const H = ':is\\(#m-view-nowplaying, \\.np-medium-host\\)';
  assert.match(css, /\.m-npd-disk \{[^}]*animation: m-npd-spin[^}]*animation-play-state: paused;/);
  assert.match(css, /\.m-np\[data-state="playing"\] \.m-npd-disk \{ animation-play-state: running; \}/);
  assert.match(css, new RegExp(`@media \\(prefers-reduced-motion: reduce\\) \\{\\s*${H} \\.m-npd-disk,`));
  assert.match(css, /transform: scaleX\(var\(--np-pos, 0\)\);/);
  assert.match(css, /\.m-np\[data-state="playing"\] \.m-npd-shutter3 \{ transform: translateX\(114\.3%\); \}/, 'the 3" plate only slides');
  assert.match(css, /\.m-np\[data-medium="floppy525"\] \.m-np-cassette:not\(:has\(\.m-np-art img\.loaded\)\) \.m-npd-scrawl \{/);
  // (the deck's caption is the phone's: mobile-visuals.css)
  const vcss = read('css/mobile-visuals.css');
  for (const m of ['floppy525', 'floppy35', 'disk3', 'cart', 'cd'])
    assert.match(vcss, new RegExp(`\\.m-np\\[data-medium="${m}"\\] \\.m-np-deck::before \\{ content: "SONIQBOOM`), m);
  // a CD: the disc, its rim band and the cover on it turn (paused unless it
  // plays, still under reduced motion) at np_visuals.js' rate; the sled follows
  // the pickup's radius; its caption and lamp
  assert.match(vcss, /\.m-np\[data-medium="cd"\] \.m-np-deck::before \{ content: "SONIQBOOM \\00B7  CD PLAYER";/);
  assert.match(css, new RegExp(`${H} \\.m-npd-cd,\\s*${H} \\.m-npd-cdring,\\s*${H} \\.m-np\\[data-medium="cd"\\] \\.m-np-art \\{\\s*animation: m-npd-spin[^}]*animation-play-state: paused;`));
  assert.match(css, /\.m-np\[data-medium="cd"\]\[data-state="playing"\] :is\(\.m-npd-cd, \.m-npd-cdring, \.m-np-art\) \{ animation-play-state: running; \}/);
  assert.match(css, new RegExp(`@media \\(prefers-reduced-motion: reduce\\) \\{\\s*${H} \\.m-npd-disk,\\s*${H} \\.m-npd-cd,\\s*${H} \\.m-npd-cdring,\\s*${H} \\.m-np\\[data-medium="cd"\\] \\.m-np-art,`));
  assert.match(css, /\.m-npd-sled \{[^}]*transform: translateX\(calc\(var\(--npd-head, 0\) \* 56\.25%\)\);/);
  assert.match(css, /\.m-np:is\(\[data-medium="cart"\], \[data-medium="cd"\]\) \.m-npd-led::after \{ content: "PLAY"; \}/);
  assert.match(v, /if \(mc && mc\.spin\) disc\.spin\(mc\.spin\);/);
  assert.match(v, /const disc = createDiscSpin\(np, '\.m-npd-spin, #m-np-art'\);/);
  const med = read('js/mobile/np_medium.js');
  assert.match(med, /for \(const el of root\.querySelectorAll\(layers\)\) all\.push\(\.\.\.el\.getAnimations\(\)\);\s*for \(const a of all\) \{ try \{ if \(a\.playbackRate !== rate\) a\.playbackRate = rate; \}/);
  assert.match(med, /if \(fresh\) ref\.ready\.then\(\(\) => \{\s*for \(const a of all\) if \(a !== ref\) \{ try \{ a\.currentTime = ref\.currentTime; \}/, 'a redrawn disc: the cover takes its phase');
  assert.match(v, /if \(disc\.reset\(\)\) _counter\(Player\.currentTime \|\| 0\);/, 'a view shown again: the rate again');
  assert.match(css, new RegExp(`${H} \\.m-npd-head,\\s*${H} \\.m-npd-sled \\{ transition: none; \\}`));
  assert.match(np, /span\.textContent = mediumGlyph\(medium, artPlaceholderEmoji\(t\)\);/);
  assert.match(read('js/mobile/np_medium.js'), /: medium === 'cd' \? \(glyph === '\\u\{1F50A\}' \? '\\u\{1F4BF\}' : glyph\)/, 'a game disc keeps its pad');
  // the cassette's own caption stays the phone's
  const mcss = read('css/mobile.css');
  assert.match(mcss, /content: "SONIQBOOM \\00B7  STEREO CASSETTE PLAYER";/);
});

test('the CD\'s geometry: the CSS boxes are the drawing\'s (disc, cover, sled over the program area)', () => {
  const css = read('css/np-medium.css');
  const box = mediumArtBox(mediumFor({ format: 'PSF' }));
  const disc = css.match(/:is\(\.m-npd-cd, \.m-npd-cdring, \.m-npd-cdglare\) \{\s*left: ([\d.]+)%; top: ([\d.]+)%; width: ([\d.]+)%; height: ([\d.]+)%;/);
  assert.ok(disc, 'the disc box');
  assert.deepEqual(disc.slice(1).map(Number), [box.left, box.top, box.width, box.height].map(parseFloat), 'the cover lies on the disc');
  // stage units: x = % × 1.6; the disc's centre and its scale (90 units = 120 mm)
  const cx = (+disc[1] + +disc[3] / 2) * 1.6, upm = (+disc[3] * 1.6) / 120;
  assert.ok(Math.abs(cx - 61) < 0.01 && Math.abs(upm - 0.75) < 0.001, `${cx} ${upm}`);
  const markup = mediumMarkup(mediumFor({ format: 'PSF' }));
  assert.match(markup, /<circle cx="61" cy="50" r="46\.6"/, 'the well round the disc');
  // the sled: its lens (5 units in) under the 25 mm radius at the start, moved 58 − 25 mm by the end
  const sled = css.match(/\.m-npd-sled \{[^}]*left: ([\d.]+)%; top: [\d.]+%; width: ([\d.]+)%;[^}]*\* ([\d.]+)%\)\);/);
  assert.ok(sled, 'the sled box');
  const lens = +sled[1] * 1.6 + 5, w = +sled[2] * 1.6, travel = w * +sled[3] / 100;
  assert.match(markup, /<span class="m-npd-sled"[^>]*><svg viewBox="0 0 44 10"[\s\S]*?<circle cx="5" cy="5"/);
  assert.ok(Math.abs(w - 44) < 0.01, `sled ${w}`);
  assert.ok(Math.abs((lens - cx) / upm - 25) < 0.01, `start ${(lens - cx) / upm} mm`);
  assert.ok(Math.abs(travel / upm - 33) < 0.01, `travel ${travel / upm} mm`);
  // the cover's ring: from the printed area's inner edge (23 mm) to its outer one (58 mm)
  const mask = css.match(/data-medium="cd"\] \.m-np-art \{[^}]*?-webkit-mask: radial-gradient\(circle closest-side, transparent ([\d.]+)%, #000 ([\d.]+)%, #000 ([\d.]+)%/);
  assert.ok(mask && Math.abs(+mask[2] / 100 * 60 - 23) < 0.5 && Math.abs(+mask[3] / 100 * 60 - 58) < 0.5, 'the cover ring');
});

test('one medium for the phone and the desktop: the shared sheet, the reels\' and the disc\'s rates', async () => {
  const { reelRates, createDiscSpin } = await import('../../soniqboom/frontend/js/mobile/np_medium.js');
  // the emptier reel turns faster (the tape at a constant speed); a station: the middle
  assert.deepEqual(reelRates(0), [0.7, 1.75]);
  assert.deepEqual(reelRates(1), [1.75, 0.7]);
  assert.deepEqual(reelRates(0.5), [1, 1]);
  // a CD's layers take the disc's rate; asked again only for a new rate or disc
  const mk = () => ({ playbackRate: 1, currentTime: 0, ready: Promise.resolve() });
  const discAnim = mk(), artAnim = mk();
  const discEl = { getAnimations: () => [discAnim] };
  const root = { querySelector: (s) => (s === '.m-npd-cd' ? discEl : null),
                 querySelectorAll: () => [discEl, { getAnimations: () => [artAnim] }] };
  const d = createDiscSpin(root, '.m-npd-spin, .m-np-art');
  d.spin(0.78);
  assert.equal(discAnim.playbackRate, 0.78);
  assert.equal(artAnim.playbackRate, 0.78);
  artAnim.playbackRate = 1;
  d.spin(0.78);
  assert.equal(artAnim.playbackRate, 1, 'same disc, same rate: not asked again');
  assert.equal(d.reset(), true);
  d.spin(0.78);
  assert.equal(artAnim.playbackRate, 0.78, 'after reset: asked again');
  assert.equal(createDiscSpin({ querySelector: () => null }, '').reset(), false);
  // the phone links the sheet after its own two; the desktop before player-styles.css
  const m = read('mobile.html').replace(/<!--[\s\S]*?-->/g, '');
  assert.equal((m.match(/\/assets\/css\/np-medium\.css\?v=\d+/g) || []).length, 1);
  assert.ok(m.indexOf('/assets/css/np-medium.css') > m.indexOf('/assets/css/mobile-visuals.css'));
  // the moved rules are gone from the phone's sheets (one source)
  const strip = (p) => read(p).replace(/\/\*[\s\S]*?\*\//g, '');
  assert.doesNotMatch(strip('css/mobile.css'), /\.m-np-reel|\.m-np-tape \{|\.m-np-cassette::before|--np-shell: linear-gradient\(180deg, #2a2a2e/);
  assert.doesNotMatch(strip('css/mobile-visuals.css'), /\.m-npd-/);
  // the phone's light scheme still sets the cassette's tokens (over np-medium.css' :where() defaults)
  assert.match(strip('css/mobile.css'), /@media \(prefers-color-scheme: light\) \{\s*\.m-np \{[^}]*--np-shell: linear-gradient\(180deg, #f3f0e8/);
  assert.match(strip('css/np-medium.css'), /:where\(\.m-np\) \{\s*--np-shell: linear-gradient\(180deg, #2a2a2e/);
});
