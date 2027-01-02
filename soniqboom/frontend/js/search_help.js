// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// What a search that found nothing — or found only near matches — says: the
// same words in the desktop preview (search.js), the desktop results
// (library.js) and the phone (mobile/views/search.js).  ``GET
// /api/search/page`` retries a search without matches with near matches of
// its misspelt words and names them (``corrected`` {typed: correction},
// ``corrected_q`` the text it ran); ``exact=1`` turns that off.
// No DOM at module load: tests/js/search_help.test.mjs imports it as is.

// The field operators the "search a field" chips offer: ``[op, label]`` — a
// chip adds its operator at the caret (``op``; the label may show an example).
export const HINT_OPS = [
  ['artist:', 'artist:'], ['album:', 'album:'], ['game:', 'game:'],
  ['year:>', 'year:>2020'], ['format:', 'format:FLAC'],
  ['added:<', 'added:<30d'], ['length:>', 'length:>5:00'], ['rating:>=', 'rating:>=4'],
  ['folder:', 'folder:'], ['status:', 'status:broken'], ['source:', 'source:hvsc'],
  ['bpm:', 'bpm:120-130'], ['has:', 'has:stil'],
];

export const NO_MATCH_HELP = 'Check the spelling, try fewer words, or search a field:';
export const EXACT_LINK = 'Only exact matches';

/** The first sentence for a search ``q`` with no matches. */
export function noMatchTitle(q) {
  return `No matches for "${String(q ?? '').trim()}".`;
}

/** The whole "no matches" line (title + help), as one string. */
export function noMatchText(q) {
  return `${noMatchTitle(q)} ${NO_MATCH_HELP}`;
}

/** The words a corrected search used instead of the misspelt ones (``j``: the
 *  page answer — ``corrected`` {typed: correction}), or null when it was not
 *  corrected.  The corrections only: the operators and filters of the search
 *  (the phone's scope and Filters) are as they were. */
export function correctedText(j) {
  if (!j || !j.corrected || typeof j.corrected !== 'object') return null;
  return Object.values(j.corrected).join(' ') || null;
}

/** The line over the results of a corrected search. */
export function correctedLine(shown) {
  return `No exact matches — showing results for ${shown}`;
}

/** Build the "showing results for" line with its "only exact" link into
 *  ``doc`` elements: ``<div class=cls><span role=status>line</span> <button>link</button></div>``.
 *  ``onExact()``: the link was clicked. */
export function buildCorrectedNote(doc, shown, onExact, cls) {
  const box = doc.createElement('div');
  box.className = cls;
  const line = doc.createElement('span');
  line.className = `${cls}-text`;
  line.setAttribute('role', 'status');           // (the line only, not the button)
  line.textContent = correctedLine(shown);
  const link = doc.createElement('button');
  link.type = 'button';
  link.className = `${cls}-exact`;
  link.textContent = EXACT_LINK;
  link.addEventListener('click', (e) => { e.preventDefault(); onExact(); });
  box.append(line, ' ', link);
  return box;
}

/** Build the "no matches" help: ``<div class=cls><div>title help</div><div>chips</div></div>``;
 *  ``onOp(op)``: a chip was picked.  ``chipCls``: the chips' class(es);
 *  ``title``: the first sentence (the phone names its scope and filters). */
export function buildNoMatchHelp(doc, q, onOp, cls, chipCls, title = noMatchTitle(q)) {
  const box = doc.createElement('div');
  box.className = cls;
  const line = doc.createElement('div');
  line.className = `${cls}-text`;
  line.textContent = `${title} ${NO_MATCH_HELP}`;
  const ops = doc.createElement('div');
  ops.className = `${cls}-ops`;
  for (const [op, label] of HINT_OPS) {
    const b = doc.createElement('button');
    b.type = 'button';
    b.className = chipCls;
    b.dataset.op = op;
    b.textContent = label;
    b.setAttribute('aria-label', `Add ${op} to the search`);
    ops.append(b, ' ');
  }
  ops.addEventListener('click', (e) => {
    const b = e.target.closest('button[data-op]');
    if (b) onOp(b.dataset.op);
  });
  box.append(line, ops);
  return box;
}
