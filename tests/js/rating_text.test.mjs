// Per-user ratings (GitHub #53): the text Track Info (desktop) and the phone
// Rate sheet show for a ``GET /api/tracks/{id}/rating`` reply — the account's
// own stars and the read-only average of every account's.
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const here = dirname(fileURLToPath(import.meta.url));
const region = (file, name) => {
  const src = readFileSync(resolve(here, '../../soniqboom/frontend/js', file), 'utf8');
  const m = src.match(new RegExp(`// \\[${name}:begin\\][^\\n]*\\n([\\s\\S]*?)// \\[${name}:end\\]`));
  if (!m) throw new Error(`${name} region not found in ${file}`);
  return m[1];
};

const ti = new Function(`${region('trackinfo.js', 'ti-rating')}\nreturn _ratingText;`)();
const sheet = new Function(
  `${region('mobile/views/_common.js', 'rate-sheet').replace(/^export /m, '')}\nreturn rateSheetText;`)();

test('Track Info: own stars beside the average; own stars alone without one', () => {
  assert.equal(ti({ rating: 4, average: 3.5, ratings: 2 }), '4★ yours · average 3.5★ from 2 accounts');
  assert.equal(ti({ rating: 0, average: 5, ratings: 1 }), 'Not rated by you · average 5★ from 1 account');
  assert.equal(ti({ rating: 0, average: null, ratings: 0 }), null);
  // fewer than three accounts rated: the server sends no average, own stars still show
  assert.equal(ti({ rating: 4, average: null, ratings: 0 }), '4★ yours');
  assert.equal(ti(null), null);
});

test('phone Rate sheet: own stars, then the average when anyone rated', () => {
  assert.equal(sheet({ rating: 2, average: 3.5, ratings: 2 }),
    'Your rating: 2 of 5 stars. Average of every account: 3.5 (2 ratings).');
  assert.equal(sheet({ rating: 0, average: 4.3, ratings: 3 }),
    'You have not rated it. Average of every account: 4.3 (3 ratings).');
  assert.equal(sheet({ rating: 5, average: 5, ratings: 1 }),
    'Your rating: 5 of 5 stars. Average of every account: 5 (1 rating).');
  assert.equal(sheet({ rating: 0, average: null, ratings: 0 }), 'You have not rated it.');
  assert.equal(sheet(null), 'You have not rated it.');
});
