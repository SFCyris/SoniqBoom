// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The setup link (``http://localhost:<port>/#setup=CODE``, core/setup_code
// setup_url) in soniqboom/frontend/js/auth.js: ``[auth-setup-hash:begin]``
// reads the code from the fragment as setup_code.normalize keeps it (upper
// case, no white space) but with its dashes; anything else is no setup link.
// And the wiring: the fragment is taken off the address at module load (the
// path and query stay), the overlay goes to the setup form with the code in
// it, focus on Username.
// Run: node --test tests/js/auth_setup_hash.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const SRC = readFileSync(process.env.SB_AUTH_JS || resolve(dirname(fileURLToPath(import.meta.url)),
  '../../soniqboom/frontend/js/auth.js'), 'utf8');
const region = (name) => {
  const m = SRC.match(new RegExp(`// \\[${name}:begin\\][^\\n]*\\n([\\s\\S]*?)// \\[${name}:end\\]`));
  if (!m) throw new Error(`${name} region not found`);
  return m[1];
};
const parseSetupHash = new Function(`${region('auth-setup-hash')}\nreturn parseSetupHash;`)();

test('a setup link gives its code, upper case, dashes kept', () => {
  assert.equal(parseSetupHash('#setup=ABCD-EFGH-IJKL'), 'ABCD-EFGH-IJKL');
  assert.equal(parseSetupHash('#setup=abcd-efgh-ijkl'), 'ABCD-EFGH-IJKL');
  assert.equal(parseSetupHash('setup=ABCDEFGHIJKL'), 'ABCDEFGHIJKL');
  assert.equal(parseSetupHash('#setup=ab%20cd-ef'), 'ABCD-EF');           // (an encoded space)
  assert.equal(parseSetupHash('#setup= ABCD EFGH '), 'ABCDEFGH');
});

test('anything else is no setup link', () => {
  for (const h of ['', '#', '#settings', '#settings/account', '#setup', '#setup=', '#setup=---',
                   '#setup=AB1C', '#setup=ABC0', '#setup=<img>', '#setup=A%ZZ', '#xsetup=ABCD',
                   '#setup=' + 'A'.repeat(65), null, undefined, 42]) {
    assert.equal(parseSetupHash(h), null, String(h));
  }
  assert.equal(parseSetupHash('#setup=' + 'A'.repeat(64)), 'A'.repeat(64));
});

test('wiring: the fragment leaves the address at load, the form gets the code, Username the focus', () => {
  // (taken off at module load — before app.js or the settings link read the hash)
  const load = SRC.slice(SRC.indexOf('// [auth-setup-hash:end]'), SRC.indexOf('function _ssoUi()'));
  assert.match(load, /if \(\/\^#setup=\/\.test\(location\.hash\)\) \{/);
  assert.match(load, /history\.replaceState\(history\.state, '', location\.pathname \+ location\.search\)/);
  // (the overlay: setup mode, the code filled once, focus on Username)
  assert.match(SRC, /const fromLink = _setupOpen\(\) \? _setupFromLink : null;/);
  assert.match(SRC, /if \(fromLink\) _mode = 'setup';/);
  assert.match(SRC, /if \(fromLink && _mode === 'setup'\) el\.querySelector\('#auth-setup-code'\)\.value = fromLink;/);
  assert.match(SRC, /_mode === 'setup' && !\(fromLink && codeEl\.value\) \? '#auth-setup-code'\s*: '#auth-username'/);
  // (a link of a setup that is done: the sign-in form says so)
  assert.match(SRC, /const stale = !fromLink && _setupFromLink !== null && !!STATE\.authStatus\?\.has_any_admin;/);
});
