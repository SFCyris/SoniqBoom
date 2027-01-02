// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// "SoniqBoom on your phone" (soniqboom/frontend/js/phone_card.js): which
// address the QR carries (the Public address first, else the page's own
// unless it is a loopback one), and what the card holds in each case.
// Run: node --test tests/js/phone_card.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';

// a minimal DOM for renderPhoneCard
class El {
  constructor(tag) { this.tagName = tag.toUpperCase(); this.children = []; this._cls = new Set();
                     this._text = ''; this._html = ''; this.listeners = {}; this.type = ''; this.title = ''; }
  get className() { return [...this._cls].join(' '); }
  set className(v) { this._cls = new Set(String(v).split(/\s+/).filter(Boolean)); }
  get classList() {
    const s = this._cls;
    return { add: (c) => s.add(c), contains: (c) => s.has(c),
             toggle: (c, on) => { if (on) s.add(c); else s.delete(c); } };
  }
  set textContent(v) { this._text = String(v); this.children = []; this._html = ''; }
  get textContent() { return this._text + this.children.map((c) => c.textContent).join(''); }
  set innerHTML(v) { this._html = String(v); }
  get innerHTML() { return this._html; }
  appendChild(c) { this.children.push(c); return c; }
  addEventListener(t, fn) { this.listeners[t] = fn; }
  all(pred, out = []) { for (const c of this.children) { if (pred(c)) out.push(c); c.all(pred, out); } return out; }
  byClass(c) { return this.all((e) => e._cls.has(c)); }
}
globalThis.document = { createElement: (t) => new El(t) };

const { phoneTarget, phoneAppAddress, isLoopbackHost, renderPhoneCard } =
  await import('../../soniqboom/frontend/js/phone_card.js');

test('phoneTarget: the Public address wins, then a non-loopback origin, else none', () => {
  const t = (publicUrl, origin, isAdmin = false) => phoneTarget({ publicUrl, origin, isAdmin });
  assert.deepEqual(t('https://music.example.org/', 'http://localhost:8080'),
                   { url: 'https://music.example.org', source: 'public' });
  assert.deepEqual(t('https://music.example.org/sb/', 'http://192.168.1.20:8080'),
                   { url: 'https://music.example.org/sb', source: 'public' });
  assert.deepEqual(t('', 'http://192.168.1.20:8080'), { url: 'http://192.168.1.20:8080', source: 'origin' });
  assert.deepEqual(t('', 'http://nas.local:8080'), { url: 'http://nas.local:8080', source: 'origin' });
  assert.deepEqual(t('', 'http://[fd00::5]:8080'), { url: 'http://[fd00::5]:8080', source: 'origin' });
  for (const lo of ['http://localhost:8080', 'http://127.0.0.1:8080', 'http://127.1.2.3',
                    'http://[::1]:8080', 'http://0.0.0.0:8080', 'http://app.localhost:8080',
                    'http://[::ffff:127.0.0.1]:8080']) {
    assert.deepEqual(t('', lo, true), { url: null, reason: 'loopback', admin: true }, lo);
    assert.deepEqual(t(undefined, lo), { url: null, reason: 'loopback', admin: false }, lo);
  }
  // not an http(s) Public address: as if none
  assert.deepEqual(t('javascript:alert(1)', 'http://localhost:1'), { url: null, reason: 'loopback', admin: false });
  assert.deepEqual(t('ftp://x.example', 'http://10.1.2.3:80'), { url: 'http://10.1.2.3', source: 'origin' });
  assert.deepEqual(phoneTarget(), { url: null, reason: 'loopback', admin: false });
  // a Public address that names this computer: as if none
  assert.deepEqual(t('http://localhost:8080', 'http://192.168.1.20:8080'),
                   { url: 'http://192.168.1.20:8080', source: 'origin' });
  assert.deepEqual(t('http://127.0.0.1:8080', 'http://localhost:8080', true),
                   { url: null, reason: 'loopback', admin: true });
});

test('isLoopbackHost', () => {
  for (const h of ['localhost', 'LOCALHOST', '127.0.0.1', '[::1]', '::1', '0.0.0.0', 'a.localhost', '']) {
    assert.equal(isLoopbackHost(h), true, h);
  }
  for (const h of ['192.168.1.2', 'nas.local', '[fd00::1]', '128.0.0.1', 'localhost.example.com', '10.0.0.1']) {
    assert.equal(isLoopbackHost(h), false, h);
  }
});

test('the full card: QR, the address, the lead, apps per platform, the password key', () => {
  const el = new El('div');
  let clicked = 0;
  const out = renderPhoneCard(el, { target: { url: 'https://music.example.org', source: 'public' },
                                    onCreatePassword: () => { clicked++; } });
  assert.equal(out.url, 'https://music.example.org');
  assert.ok(el.classList.contains('phone-card') && !el.classList.contains('phone-card--compact'));
  const svg = el.byClass('phone-card-qr-img')[0].innerHTML;
  assert.match(svg, /^<svg [^>]*aria-label="QR code of https:\/\/music\.example\.org"/);
  assert.equal(el.byClass('phone-card-url')[0].textContent, 'https://music.example.org');
  assert.match(el.byClass('phone-card-lead')[0].textContent, /offline, CarPlay, Android Auto/);
  const labels = el.byClass('phone-card-platform-label').map((e) => e.textContent);
  assert.deepEqual(labels, ['iPhone and iPad', 'Android', 'Computer']);
  const tested = el.byClass('is-tested');
  assert.equal(tested.length, 1);
  assert.match(tested[0].textContent, /^Amperfy/);
  const btn = el.byClass('phone-card-pw')[0];
  assert.equal(btn.textContent, 'Create an app password');
  btn.listeners.click();
  assert.equal(clicked, 1);
});

test('no key without a flow or when the account has no login password', () => {
  const t = { url: 'http://192.168.1.20:8080', source: 'origin' };
  let el = new El('div');
  renderPhoneCard(el, { target: t });
  assert.equal(el.byClass('phone-card-pw').length, 0);
  el = new El('div');
  renderPhoneCard(el, { target: t, onCreatePassword() {}, canCreatePassword: false });
  assert.equal(el.byClass('phone-card-pw').length, 0);
});

test('loopback without a Public address: no QR; the admin is told where to set it', () => {
  let el = new El('div');
  const out = renderPhoneCard(el, { target: { url: null, reason: 'loopback', admin: true } });
  assert.equal(out.url, null);
  assert.equal(el.byClass('phone-card-qr').length, 0);
  assert.ok(el.classList.contains('phone-card--no-qr'));
  assert.equal(el.byClass('phone-card-note')[0].textContent,
               'Open SoniqBoom at this server\u2019s network address, or set an external address in Settings \u203a Services, to show a code for your phone.');
  el = new El('div');
  renderPhoneCard(el, { target: { url: null, reason: 'loopback', admin: false }, compact: true });
  assert.match(el.byClass('phone-card-note')[0].textContent, /Ask your administrator/);
});

test('onSetAddress: the administrator\u2019s way to the external address, worded by what the card shows', () => {
  const card = (target, more = {}) => {
    const el = new El('div');
    let opened = 0;
    renderPhoneCard(el, { target, onSetAddress() { opened++; }, ...more });
    const b = el.byClass('phone-card-set');
    b[0]?.listeners.click?.();
    return { n: b.length, text: b[0]?.textContent, opened };
  };
  assert.deepEqual(card({ url: 'http://192.168.1.20:8080', source: 'origin' }),
                   { n: 1, text: 'Behind a proxy? Set the external address', opened: 1 });
  assert.deepEqual(card({ url: 'https://music.example.org', source: 'public' }),
                   { n: 1, text: 'Change the external address', opened: 1 });
  assert.equal(card({ url: null, reason: 'loopback', admin: true }).n, 1);
  // other accounts, the compact card and the phone: none
  assert.equal(card({ url: 'http://192.168.1.20:8080', source: 'origin' }, { onSetAddress: null }).n, 0);
  assert.equal(card({ url: 'http://192.168.1.20:8080', source: 'origin' }, { compact: true }).n, 0);
  assert.equal(card({ url: null }, { appAddress: 'http://10.1.2.3:8080' }).n, 0);
});

test('compact: the QR and its caption only', () => {
  const el = new El('div');
  renderPhoneCard(el, { target: { url: 'http://192.168.1.20:8080', source: 'origin' }, compact: true,
                        onCreatePassword() {} });
  assert.ok(el.classList.contains('phone-card--compact'));
  assert.equal(el.byClass('phone-card-qr').length, 1);
  assert.equal(el.byClass('phone-card-body').length, 0);
  assert.equal(el.byClass('phone-card-pw').length, 0);
  // drawn again: replaced, not appended
  renderPhoneCard(el, { target: { url: 'http://192.168.1.21:8080', source: 'origin' }, compact: true });
  assert.equal(el.byClass('phone-card-qr').length, 1);
  assert.match(el.byClass('phone-card-qr-img')[0].innerHTML, /192\.168\.1\.21/);
});

test('on the phone (appAddress): the server address to type into an app, no QR and no Public-address hint', () => {
  assert.equal(phoneAppAddress({ publicUrl: 'https://music.example.org/', origin: 'http://10.1.2.3:8080' }),
               'https://music.example.org');
  assert.equal(phoneAppAddress({ publicUrl: '', origin: 'http://10.1.2.3:8080' }), 'http://10.1.2.3:8080');
  // (a loopback Public address is no help: the page's own origin)
  assert.equal(phoneAppAddress({ publicUrl: 'http://localhost:8080', origin: 'http://10.1.2.3:8080' }),
               'http://10.1.2.3:8080');
  assert.equal(phoneAppAddress({ publicUrl: '', origin: 'http://localhost:8203' }), 'http://localhost:8203');
  assert.equal(phoneAppAddress({}), null);
  for (const target of [{ url: null, reason: 'loopback', admin: true },
                        { url: 'http://10.1.2.3:8080', source: 'origin' }]) {
    const el = new El('div');
    renderPhoneCard(el, { target, appAddress: 'http://10.1.2.3:8080', onCreatePassword() {} });
    assert.equal(el.byClass('phone-card-qr').length, 0);
    assert.equal(el.byClass('phone-card-note').length, 0);
    assert.ok(!/Public address/.test(el.textContent));
    assert.ok(el.classList.contains('phone-card--on-phone'));
    assert.equal(el.byClass('phone-card-url')[0].textContent, 'http://10.1.2.3:8080');
    assert.match(el.byClass('phone-card-lead')[0].textContent, /server address/);
    assert.equal(el.byClass('phone-card-pw').length, 1);
  }
});
