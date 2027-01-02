// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The Retro player bar's medium (js/player/bar_medium.js): in Retro the cover
// in the bar's corner is printed on the medium the phone's Now Playing shows
// (one drawing: mobile/np_medium.js + css/np-medium.css); Modern keeps the
// plain cover; a style switch moves what is painted, no reload.
// Run: node --test tests/js/bar_medium.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const FE = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend');
const read = (p) => readFileSync(resolve(FE, p), 'utf8');

// ── a small DOM: what bar_medium.js touches ─────────────────────────────────
class El {
  constructor(tag) {
    this.tagName = tag.toUpperCase(); this.children = []; this.parentNode = null;
    this.className = ''; this.dataset = {}; this.attrs = {}; this._html = ''; this._title = null;
    const props = new Map();
    this.style = { setProperty: (k, v) => props.set(k, String(v)), removeProperty: (k) => props.delete(k),
                   getPropertyValue: (k) => props.get(k) || '', props };
    const self = this;
    this.classList = {
      add: (c) => { const s = new Set(self.className.split(' ').filter(Boolean)); s.add(c); self.className = [...s].join(' '); },
      remove: (c) => { self.className = self.className.split(' ').filter((x) => x && x !== c).join(' '); },
      contains: (c) => self.className.split(' ').includes(c),
    };
  }
  get childNodes() { return this.children.slice(); }
  get firstChild() { return this.children[0] || null; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  append(...nodes) {
    for (const n of nodes) {
      if (n.parentNode) n.parentNode.children = n.parentNode.children.filter((c) => c !== n);
      n.parentNode = this; this.children.push(n);
    }
  }
  replaceChildren(...nodes) { for (const c of this.children) c.parentNode = null; this.children = []; this.append(...nodes); }
  // innerHTML: kept as text (np_medium.js' markup); its title element is the one query asked of it
  set innerHTML(h) { for (const c of this.children) c.parentNode = null; this.children = []; this._html = String(h); this._title = null; }
  get innerHTML() { return this._html; }
  getAnimations() { return (this._anims ||= [{ playbackRate: 1 }]); }
  querySelector(sel) {
    if (sel === 'img') return this.children.find((c) => c.tagName === 'IMG') || null;
    if (sel === '.m-npd-title') {
      if (!/m-npd-title/.test(this._html)) return null;
      return (this._title ||= { textContent: '' });
    }
    return null;                     // (.m-npd-cd: no disc animations here)
  }
  querySelectorAll() { return []; }
}
const store = new Map([['sb_ui_style', 'retro']]);
globalThis.localStorage = { getItem: (k) => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)), removeItem: (k) => store.delete(k) };
globalThis.document = { documentElement: new El('html'), createElement: (t) => new El(t), dispatchEvent() {} };
globalThis.window = globalThis.window || { addEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }) };

const { createBarMedium } = await import('../../soniqboom/frontend/js/player/bar_medium.js');
const { setUiStyle } = await import('../../soniqboom/frontend/js/ui_style.js');
const { mediumFor } = await import('../../soniqboom/frontend/js/mobile/np_medium.js');

function fakePlayer() {
  const subs = {};
  return {
    currentTrack: null, cuedTrack: null, cuedSec: 0, currentTime: 0, playing: false, stationMode: false,
    on(ev, cb) { (subs[ev] ||= []).push(cb); },
    emit(ev, d) { for (const cb of subs[ev] || []) cb(d); },
  };
}
function setup() {
  setUiStyle('retro');
  const host = new El('div');
  host.id = 'player-art'; host.className = 'art-thumb';
  const glyph = new El('span'); glyph.className = 'art-placeholder';
  host.append(glyph);
  const player = fakePlayer();
  const bm = createBarMedium({ host, player });
  return { host, glyph, player, bm };
}
const SID = { id: 's1', title: 'Commando', format: 'SID', duration: 200 };
const PSF = { id: 'p1', title: 'Opening', format: 'PSF', duration: 100 };
const MOD = { id: 'm1', title: 'Space Debris', format: 'ProTracker', duration: 300 };
const MP3 = { id: 'a1', title: 'Song', format: 'MP3', duration: 240 };

test('Retro: the host holds the phone deck; what app.js painted goes on the label', () => {
  const { host, glyph, bm } = setup();
  assert.equal(bm.on, true);
  assert.ok(host.classList.contains('m-np') && host.classList.contains('art-thumb'), host.className);
  const stage = host.children[0];
  assert.equal(host.children.length, 1);
  assert.equal(stage.className, 'm-np-cassette');
  assert.deepEqual(stage.children.map((c) => c.className), ['m-np-art', 'm-np-tape', 'm-npd']);
  assert.equal(bm.slot(), stage.children[0], 'the label is the slot');
  assert.equal(glyph.parentNode, bm.slot(), 'the glyph moved onto the label');
  assert.equal(stage.children[1].children.length, 2, 'two reels');
  assert.equal(stage.children[1].getAttribute('aria-hidden'), 'true');
  assert.equal(stage.children[2].getAttribute('aria-hidden'), 'true');
  // nothing loaded: the cassette, stopped
  assert.equal(host.dataset.medium, undefined);
  assert.equal(host.dataset.state, 'stop');
  assert.equal(bm.shown.medium, 'cassette');
});

test('the medium follows the track: a floppy, a CD, the cassette for ordinary music and nothing', () => {
  const { host, player, bm } = setup();
  player.currentTrack = SID; player.playing = true;
  bm.paint(SID);
  assert.equal(host.dataset.medium, 'floppy525');
  assert.equal(host.dataset.variant, 'c64');
  assert.equal(host.dataset.state, 'playing');
  assert.equal(bm.shown, mediumFor(SID));
  const stage = host.children[0];
  assert.match(stage.children[2].innerHTML, /m-npd-body/, 'the drawing');
  assert.equal(stage.children[2].querySelector('.m-npd-title').textContent, 'Commando', 'the title written on the label');
  assert.ok(stage.style.props.get('--npd-aw'), 'the cover sits on the label (np_medium.js mediumArtBox)');
  player.currentTrack = PSF;
  bm.paint(PSF);
  assert.equal(host.dataset.medium, 'cd');
  player.currentTrack = MP3;
  bm.paint(MP3);
  assert.equal(host.dataset.medium, undefined, 'ordinary music: the cassette');
  assert.equal(stage.children[2].innerHTML, '');
  assert.equal(stage.style.props.get('--npd-aw'), undefined, 'the cassette\'s own label');
  player.currentTrack = null; player.playing = false;
  bm.paint(null);
  assert.equal(host.dataset.state, 'stop');
});

test('a station plays on the cassette (data-src="radio"), as on the phone', () => {
  const { host, player, bm } = setup();
  const st = { id: '', title: 'Test FM', station: true, format: 'SID' };
  player.currentTrack = st; player.stationMode = true; player.playing = true;
  bm.paint(st);
  assert.equal(host.dataset.medium, undefined);
  assert.equal(host.dataset.src, 'radio');
  assert.equal(host.dataset.state, 'playing');
  player.playing = false; player.emit('statechange', { playing: false });
  assert.equal(host.dataset.state, 'paused');
  player.stationMode = false; player.currentTrack = MOD; player.playing = true;
  bm.paint(MOD);
  assert.equal(host.dataset.src, undefined);
  assert.equal(host.dataset.medium, 'floppy35');
});

test('play / pause, the tape\'s position and a disk\'s head follow the player (no per-frame work)', () => {
  const { host, player, bm } = setup();
  player.currentTrack = MOD; player.playing = true;
  bm.paint(MOD);
  assert.equal(host.dataset.state, 'playing');
  player.emit('timeupdate', { current: 150, duration: 300 });
  assert.equal(host.style.props.get('--np-pos'), '0.5');
  const head = Number(host.style.props.get('--npd-head'));
  assert.ok(head > 0.45 && head < 0.55, `head ${head}`);
  player.playing = false; player.emit('statechange', { playing: false });
  assert.equal(host.dataset.state, 'paused');
  // its own timeupdate moves it; one that comes while another track is current does not
  player.emit('timeupdate', { current: 0, duration: 300 });
  assert.equal(host.style.props.get('--np-pos'), '0');
  player.currentTrack = SID;
  player.emit('timeupdate', { current: 240, duration: 300 });
  assert.equal(host.style.props.get('--np-pos'), '0', 'not the bar\'s track: ignored');
  player.currentTrack = MOD;
  // a cartridge has no head
  const NSF = { id: 'n1', title: 'x', format: 'NSF', duration: 100 };
  player.currentTrack = NSF;
  bm.paint(NSF);
  assert.equal(host.style.props.get('--npd-head'), undefined);
  // a cued track (restored queue): its position
  player.currentTrack = null; player.cuedTrack = SID; player.cuedSec = 50;
  bm.paint(SID);
  assert.equal(host.style.props.get('--np-pos'), '0.25');
  assert.equal(host.dataset.state, 'paused');
  const src = read('js/player/bar_medium.js').replace(/^\s*\/\/.*$/gm, '');
  assert.doesNotMatch(src, /requestAnimationFrame|setInterval/, 'the CSS animates');
});

test('Modern keeps the plain cover; switching moves what is painted back and forth, live', () => {
  const { host, glyph, player, bm } = setup();
  player.currentTrack = SID; player.playing = true;
  bm.paint(SID);
  const img = new El('img'); img.className = 'loaded';
  bm.slot().replaceChildren(img);                    // (app.js: the cover arrived)
  setUiStyle('modern');
  assert.equal(bm.on, false);
  assert.equal(bm.slot(), host);
  assert.deepEqual(host.children, [img], 'the cover itself, straight in the thumb');
  assert.equal(host.className, 'art-thumb');
  for (const k of ['medium', 'variant', 'state', 'src']) assert.equal(host.dataset[k], undefined, k);
  assert.equal(host.style.props.get('--np-pos'), undefined);
  assert.equal(bm.shown, null);
  // painting in Modern goes straight into the thumb
  const ph = new El('span'); ph.className = 'art-placeholder';
  bm.slot().replaceChildren(ph);
  player.currentTrack = PSF;
  bm.paint(PSF);
  assert.deepEqual(host.children, [ph]);
  setUiStyle('retro');
  assert.equal(bm.on, true);
  assert.equal(host.dataset.medium, 'cd', 'the track painted meanwhile');
  assert.equal(ph.parentNode, bm.slot(), 'the glyph on the label again');
  assert.equal(glyph.parentNode, null);
});

test('app.js paints into the slot; the shells link one medium stylesheet', () => {
  const app = read('js/app.js');
  assert.match(app, /import \{ createBarMedium \} from '\.\/player\/bar_medium\.js';/);
  assert.match(app, /const barMedium\s+= createBarMedium\(\{ host: playerArt, player: Player \}\);/);
  assert.match(app, /function _paintBarArt\(track, bust = false\) \{\s*_barArtTrack = track;\s*barMedium\.paint\(track\);/);
  assert.match(app, /barMedium\.slot\(\)\.replaceChildren\(img\);/);
  assert.match(app, /barMedium\.paint\(null\);\s*barMedium\.slot\(\)\.innerHTML = '<span class="art-placeholder">&#128266;<\/span>';/);
  // no paint lands on the thumb itself (it would go under the medium in Retro)
  assert.doesNotMatch(app, /playerArt\.(innerHTML|appendChild|replaceChildren)/);
  // the click target keeps its role, focus and name (the whole medium)
  assert.match(app, /playerArt\.setAttribute\('role', 'button'\);/);
  assert.match(app, /playerArt\.setAttribute\('tabindex', '0'\);/);
  const bm = read('js/player/bar_medium.js');
  assert.match(bm, /from '\.\.\/mobile\/np_medium\.js';/, 'the phone\'s module: one source');
  const html = read('index.html').replace(/<!--[\s\S]*?-->/g, '');
  assert.match(html, /<div class="player-art-info np-medium-host">\s*<div id="player-art" class="art-thumb">/);
  const links = html.match(/\/assets\/css\/np-medium\.css\?v=\d+/g) || [];
  assert.equal(links.length, 1);
  assert.ok(html.indexOf('/assets/css/np-medium.css') < html.indexOf('/assets/css/player-styles.css'),
    'before player-styles.css (which sizes it)');
  const css = read('css/player-styles.css');
  assert.match(css, /#player-art\.m-np > \.m-np-cassette \{[^}]*width: 300px;[^}]*transform: translate\([\s\S]*?\)\s*scale\(var\(--pm-k\)\);/);
  // the medium's own rules live once, in np-medium.css, not in the desktop's sheets
  for (const f of ['css/player-styles.css', 'css/app.css'])
    assert.doesNotMatch(read(f).replace(/\/\*[\s\S]*?\*\//g, ''), /\.m-npd-|\.m-np-reel|\.m-np-tape/, f);
});

// ── the bar's box: the Modern cover's (css/player-styles.css) ──────────────
const _noComments = (css) => css.replace(/\/\*[\s\S]*?\*\//g, '');
// the body of the first rule for ``sel`` at the top level, or inside any block ``within`` opens
function _ruleBody(css, sel, within) {
  const esc = sel.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const re = new RegExp(`(?:^|[}\\s])${esc}\\s*\\{([^}]*)\\}`);
  if (!within) { const m = css.replace(/@media[^{]*\{(?:[^{}]*\{[^}]*\})*\s*\}/g, '').match(re); return m ? m[1] : null; }
  for (let at = css.indexOf(within); at >= 0; at = css.indexOf(within, at + 1)) {
    let depth = 0, i = css.indexOf('{', at);
    const start = i + 1;
    for (; i < css.length; i++) { if (css[i] === '{') depth++; else if (css[i] === '}' && --depth === 0) break; }
    const m = css.slice(start, i).match(re);
    if (m) return m[1];
  }
  return null;
}
const HOST = ':root[data-ui-style="retro"] #player-bar #player-art.m-np';

test('Retro: the bay is the Modern cover\'s box at every width (app.css .art-thumb), its size never its own', () => {
  const app = _noComments(read('css/app.css'));
  const css = _noComments(read('css/player-styles.css'));
  // Modern's sizes: --player-h - 2 px, then 104 px (901–1200), 48 px (≤ 900)
  const ph = Number((app.match(/:root\s*\{[^}]*--player-h:\s*(\d+)px/) || [])[1]);
  assert.match(app, /\.art-thumb \{[^}]*width: calc\(var\(--player-h\) - 2px\);[^}]*height: calc\(var\(--player-h\) - 2px\);/);
  const px = (body) => Number((body.match(/width: (\d+)px; height: \1px;/) || [])[1]);
  const mid = px(_ruleBody(app, '.player-art-info .art-thumb', '@media (min-width: 901px) and (max-width: 1200px)'));
  const narrow = px(_ruleBody(app, '.player-art-info .art-thumb', '@media (max-width: 900px)'));
  assert.ok(ph > 0 && mid > 0 && narrow > 0, JSON.stringify({ ph, mid, narrow }));
  // the Retro host's --pm-box (the scale's number) is that size at each width
  const box = (body) => Number((body.match(/--pm-box: (\d+);/) || [])[1]);
  const base = _ruleBody(css, HOST);
  assert.equal(box(base), ph - 2);
  assert.equal(box(_ruleBody(css, HOST, '@media (min-width: 901px) and (max-width: 1200px)')), mid);
  assert.equal(box(_ruleBody(css, HOST, '@media (max-width: 900px)')), narrow);
  // …and it takes app.css's box: no width / height of its own anywhere in Retro's rules for it
  // (rules on the host itself — not its stage, not its ::before lamp / ::after sheen)
  let n = 0;
  for (const m of css.matchAll(/([^{}]*#player-art[^{}]*)\{([^}]*)\}/g)) {
    if (!m[1].split(',').some((sel) => /#player-art(?:\.[\w-]+|\[[^\]]+\]|:[\w-]+(?:\([^)]*\))?)*\s*$/.test(sel))) continue;
    n++;
    assert.doesNotMatch(m[2], /(^|[;\s])(width|height|min-width|min-height|max-width|max-height|flex|padding|margin|border-width|border)\s*:(?!\s*0;)/, m[1].trim());
  }
  assert.ok(n >= 3, `${n} host rules`);
  assert.match(base, /overflow: hidden;/, 'the stage beyond the outline is cut off at the box');
});

// the outline's bounding box in stage units (M/L/H/V/A, m/l/h/v/a, Z): an arc
// counts with its whole sweep (SVG 1.1 F.6.5: end points → centre, sampled)
function _arcPoints(x1, y1, rx, ry, phi, fa, fs, x2, y2) {
  const c = Math.cos(phi * Math.PI / 180), s = Math.sin(phi * Math.PI / 180);
  const dx = (x1 - x2) / 2, dy = (y1 - y2) / 2;
  const xp = c * dx + s * dy, yp = -s * dx + c * dy;
  rx = Math.abs(rx); ry = Math.abs(ry);
  const lam = (xp * xp) / (rx * rx) + (yp * yp) / (ry * ry);
  if (lam > 1) { rx *= Math.sqrt(lam); ry *= Math.sqrt(lam); }
  const num = rx * rx * ry * ry - rx * rx * yp * yp - ry * ry * xp * xp;
  const k = (fa === fs ? -1 : 1) * Math.sqrt(Math.max(0, num / (rx * rx * yp * yp + ry * ry * xp * xp)));
  const cxp = k * rx * yp / ry, cyp = -k * ry * xp / rx;
  const cx = c * cxp - s * cyp + (x1 + x2) / 2, cy = s * cxp + c * cyp + (y1 + y2) / 2;
  const ang = (ux, uy, vx, vy) => Math.atan2(ux * vy - uy * vx, ux * vx + uy * vy);
  const t1 = ang(1, 0, (xp - cxp) / rx, (yp - cyp) / ry);
  let dt = ang((xp - cxp) / rx, (yp - cyp) / ry, (-xp - cxp) / rx, (-yp - cyp) / ry);
  if (!fs && dt > 0) dt -= 2 * Math.PI; else if (fs && dt < 0) dt += 2 * Math.PI;
  const pts = [];
  for (let i = 0; i <= 64; i++) {
    const t = t1 + dt * i / 64;
    pts.push([c * rx * Math.cos(t) - s * ry * Math.sin(t) + cx, s * rx * Math.cos(t) + c * ry * Math.sin(t) + cy]);
  }
  return pts;
}
function _pathBox(d) {
  const tok = d.match(/[MmLlHhVvAaZz]|-?(?:\d+\.?\d*|\.\d+)/g);
  let x = 0, y = 0, sx = 0, sy = 0, cmd = '', i = 0;
  const pts = [];
  const num = () => Number(tok[i++]);
  while (i < tok.length) {
    if (/[A-Za-z]/.test(tok[i])) cmd = tok[i++];
    if (cmd === 'Z' || cmd === 'z') { x = sx; y = sy; continue; }
    switch (cmd) {
      case 'M': x = num(); y = num(); sx = x; sy = y; cmd = 'L'; break;
      case 'm': x += num(); y += num(); sx = x; sy = y; cmd = 'l'; break;
      case 'L': x = num(); y = num(); break;
      case 'l': x += num(); y += num(); break;
      case 'H': x = num(); break;
      case 'h': x += num(); break;
      case 'V': y = num(); break;
      case 'v': y += num(); break;
      case 'A': case 'a': {
        const [rx, ry, phi, fa, fs] = [num(), num(), num(), num(), num()];
        let ex = num(), ey = num();
        if (cmd === 'a') { ex += x; ey += y; }
        pts.push(..._arcPoints(x, y, rx, ry, phi, fa, fs, ex, ey));
        x = ex; y = ey; break;
      }
      default: throw new Error(`path command ${cmd}`);
    }
    pts.push([x, y]);
  }
  const xs = pts.map((p) => p[0]), ys = pts.map((p) => p[1]);
  const r = (v) => Math.round(v * 10) / 10;
  return [r(Math.min(...xs)), r(Math.min(...ys)), r(Math.max(...xs) - Math.min(...xs)), r(Math.max(...ys) - Math.min(...ys))];
}

test('the outline reader counts an arc\'s sweep, not only its end points', () => {
  assert.deepEqual(_pathBox('M0 0H10a2 2 0 0 1-4 0Z'), [0, 0, 10, 2]);     // (a notch bulging down)
  assert.deepEqual(_pathBox('M0 0H10a2 2 0 0 0-4 0Z'), [0, -2, 10, 2]);    // (…and up)
  assert.deepEqual(_pathBox('M2 0H8a2 2 0 0 1 2 2V8H0V2A2 2 0 0 1 2 0Z'), [0, 0, 10, 8]);   // (rounded corners stay inside)
});

test('Retro: each medium\'s box in the bay (--pm-bx … --pm-bh) is its drawing\'s own outline', async () => {
  const { mediumMarkup, mediumArtBox } = await import('../../soniqboom/frontend/js/mobile/np_medium.js');
  const css = _noComments(read('css/player-styles.css'));
  // every medium np_medium.js defines (its K(...) table), not a hand-kept list
  const src = read('js/mobile/np_medium.js');
  const kinds = new Map();
  for (const [, medium, variant, tone] of src.matchAll(/K\('(\w+)', '(\w*)', '[^']*'(?:, \{[^}]*?tone: '(\w+)')?/g))
    if (medium !== 'cassette') kinds.set(medium === 'cart' ? `cart/${variant}` : medium, { medium, variant, tone: tone || variant, platform: 'X', cap: '1 KB', dens: 'D' });
  assert.deepEqual([...kinds.keys()].sort(), ['cart/black16', 'cart/card', 'cart/portable', 'cart/round16', 'cart/tall8', 'cd', 'disk3', 'floppy35', 'floppy525']);
  for (const [kind, m] of kinds) {
    const sel = m.medium === 'cart' ? `${HOST}[data-medium="cart"][data-variant="${m.variant}"]` : `${HOST}[data-medium="${m.medium}"]`;
    const body = _ruleBody(css, sel);
    assert.ok(body, `no box for ${kind}`);
    const got = ['bx', 'by', 'bw', 'bh'].map((k) => Number((body.match(new RegExp(`--pm-${k}: (-?[\\d.]+);`)) || [])[1]));
    let want;
    if (m.medium === 'cd') {           // the disc's square (the cover's ring is printed on it)
      const b = mediumArtBox(m);
      want = [parseFloat(b.left) * 1.6, parseFloat(b.top), parseFloat(b.width) * 1.6, parseFloat(b.height)].map((v) => Math.round(v * 10) / 10);
    } else {
      want = _pathBox(mediumMarkup(m).match(/<svg class="m-npd-body"[^>]*>[\s\S]*?<path d="([^"]+)"/)[1]);
    }
    assert.deepEqual(got, want, kind);
  }
  // the cassette is its whole stage (the default); the scale fits the outline in the box less the rim, both ways
  const host = _ruleBody(css, HOST);
  assert.match(host, /--pm-bx: 0; --pm-by: 0; --pm-bw: 160; --pm-bh: 100;/);
  assert.match(host.replace(/\s+/g, ' '), /--pm-k: min\(\(var\(--pm-box\) - 2 \* var\(--pm-pad\)\) \/ \(1\.875 \* var\(--pm-bw\)\), \(var\(--pm-box\) - 2 \* var\(--pm-pad\)\) \/ \(1\.875 \* var\(--pm-bh\)\)\);/);
});

test('the cassette\'s reels turn at the tape\'s rates; a station\'s sit in the middle', () => {
  const { host, player, bm } = setup();
  const reels = host.children[0].children[1].children.map((r) => r.children[0]);
  player.currentTrack = MP3; player.playing = true;
  bm.paint(MP3);
  assert.deepEqual(reels.map((i) => i.getAnimations()[0].playbackRate), [0.7, 1.75], 'start: the take-up reel is the empty one');
  player.emit('timeupdate', { current: 240, duration: 240 });
  assert.deepEqual(reels.map((i) => i.getAnimations()[0].playbackRate), [1.75, 0.7]);
  const st = { id: '', title: 'FM', station: true };
  player.currentTrack = st; player.stationMode = true;
  bm.paint(st);
  assert.deepEqual(reels.map((i) => i.getAnimations()[0].playbackRate), [1, 1]);
});

test('another track: the last cover leaves the label at once; the glyph is the medium\'s', () => {
  const { host, player, bm } = setup();
  player.currentTrack = MP3; player.playing = true;
  bm.paint(MP3);
  const img = new El('img'); img.className = 'loaded';
  bm.slot().replaceChildren(img);
  bm.paint(MP3);                                    // (the same track again: a re-ask keeps it)
  assert.deepEqual(bm.slot().children, [img]);
  player.currentTrack = MOD;
  bm.paint(MOD);
  assert.equal(img.parentNode, null, 'the MP3\'s cover is off the floppy');
  const ph = bm.slot().children[0];
  assert.equal(ph.className, 'art-placeholder');
  assert.equal(ph.textContent, bm.glyph(MOD));
  assert.equal(bm.glyph({ format: 'NSF', title: 'x' }).codePointAt(0), 0x1F3AE, 'a cartridge: the pad');
  assert.equal(bm.glyph(null), '\u{1F50A}');
  setUiStyle('modern');
  assert.equal(bm.glyph({ format: 'MP3' }), '\u{1F50A}', 'Modern: the plain glyph');
  setUiStyle('retro');
});

test('slow play (the Piano tab): the reels turn at the playing element\'s speed', () => {
  const { host, player, bm } = setup();
  const reels = host.children[0].children[1].children.map((r) => r.children[0]);
  player.audio = { playbackRate: 1 };
  player.currentTrack = MP3; player.playing = true;
  bm.paint(MP3);
  assert.deepEqual(reels.map((i) => i.getAnimations()[0].playbackRate), [0.7, 1.75]);
  player.audio.playbackRate = 0.5;
  player.emit('timeupdate', { current: 0, duration: 240 });
  assert.deepEqual(reels.map((i) => i.getAnimations()[0].playbackRate), [0.35, 0.875]);
  player.audio.playbackRate = 1;
  player.emit('timeupdate', { current: 0, duration: 240 });
  assert.deepEqual(reels.map((i) => i.getAnimations()[0].playbackRate), [0.7, 1.75]);
});

test('waiting for sound (buffering, a station tuning) stops the reels; sound again starts them', async () => {
  const { host, player, bm } = setup();
  const audio = new EventTarget();
  player.audio = audio;
  player.currentTrack = MP3; player.playing = true;
  bm.paint(MP3);
  player.emit('statechange', { playing: true });
  assert.equal(host.dataset.state, 'playing');
  assert.equal('wait' in host.dataset, false);
  audio.dispatchEvent(new Event('waiting'));
  assert.equal('wait' in host.dataset, false, 'a short wait: nothing yet');
  await new Promise((r) => setTimeout(r, 380));
  assert.equal('wait' in host.dataset, true, 'still waiting: the reels stop');
  assert.equal(host.dataset.state, 'playing', 'the deck stays "playing" (no flicker)');
  audio.dispatchEvent(new Event('playing'));
  assert.equal('wait' in host.dataset, false);
  // a blip shorter than the wait threshold never marks it
  audio.dispatchEvent(new Event('stalled'));
  audio.dispatchEvent(new Event('playing'));
  await new Promise((r) => setTimeout(r, 380));
  assert.equal('wait' in host.dataset, false);
  // another element (a crossfade): the old one is no longer listened to
  const next = new EventTarget();
  player.audio = next;
  player.emit('statechange', { playing: true });
  audio.dispatchEvent(new Event('waiting'));
  await new Promise((r) => setTimeout(r, 380));
  assert.equal('wait' in host.dataset, false);
});

test('the stylesheet stops the reels and discs under data-wait (the phone never sets it)', () => {
  const css = read('css/np-medium.css');
  assert.match(css, /\.m-np\[data-state="playing"\]\[data-wait\] \.m-np-reel i/);
  assert.match(css, /\[data-wait\] \.m-npd-disk/);
  assert.match(css, /\[data-medium="cd"\]\[data-state="playing"\]\[data-wait\]/);
  assert.equal(/dataset\.wait/.test(read('js/mobile/views/nowplaying.js') + read('js/mobile/views/np_visuals.js')), false);
});

test('a time update at the stop itself is no sound; time moving on is', async () => {
  const { host, player, bm } = setup();
  const audio = new EventTarget();
  player.audio = audio; player.currentTime = 42;
  player.currentTrack = MP3; player.playing = true;
  bm.paint(MP3);
  player.emit('statechange', { playing: true });
  audio.dispatchEvent(new Event('waiting'));
  await new Promise((r) => setTimeout(r, 380));
  assert.equal('wait' in host.dataset, true);
  player.emit('timeupdate', { current: 42.02, duration: 240 });
  assert.equal('wait' in host.dataset, true, 'the stop\'s own update keeps it');
  player.emit('timeupdate', { current: 42.4, duration: 240 });
  assert.equal('wait' in host.dataset, false, 'played on: sound again');
});

test('a seek while waiting (a spurious stall, then back into the buffer) lets the reels turn again', async () => {
  const { host, player, bm } = setup();
  const audio = new EventTarget();
  player.audio = audio; player.currentTime = 100;
  player.currentTrack = MP3; player.playing = true;
  bm.paint(MP3);
  player.emit('statechange', { playing: true });
  audio.dispatchEvent(new Event('stalled'));
  await new Promise((r) => setTimeout(r, 380));
  assert.equal('wait' in host.dataset, true);
  audio.dispatchEvent(new Event('seeked'));
  assert.equal('wait' in host.dataset, false, 'a seek ends it');
  audio.dispatchEvent(new Event('stalled'));
  await new Promise((r) => setTimeout(r, 380));
  player.emit('timeupdate', { current: 10, duration: 240 });       // (time moved — backwards)
  assert.equal('wait' in host.dataset, false, 'time moving either way is sound');
});

test('the cartridge stops glinting while the sound waits', () => {
  assert.match(read('css/np-medium.css'), /\[data-medium="cart"\]\[data-state="playing"\]\[data-wait\] \.m-np-art::after/);
});
