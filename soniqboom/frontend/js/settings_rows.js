// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * settings_rows.js — Settings' rows: a label, the first sentence of its help
 * under it, "More" for the rest of the help, and a status slot that keeps its
 * place (index.html ``.admin-setting``; app.css ``.set-row``).
 *
 * A row's help is written once, in full, as ``<p class="setting-desc">`` right
 * after its ``<label>`` (index.html, sso_settings.js, admin.js online
 * collections).  ``mountRowHelp(root)`` splits it into the first sentence
 * (always shown) and the rest (behind a "More" button with ``aria-expanded``),
 * and points the row's control at both parts with ``aria-describedby`` — so a
 * screen reader reads the whole help with the setting, folded or not.  The
 * help's words are never changed.  Imported by admin.js only; ``splitHelp`` has
 * no DOM (tests: tests/js/settings_w3.test.mjs).
 */

// A sentence ends at . ! or ? (and a closing quote or bracket) followed by
// a space and a capital, a digit or an opening quote / bracket — so "0.5",
// ".zip", "folder.jpg" and "e.g. a" don't end one.
const _SENTENCE_END = /^[\s\S]*?[.!?][”"’)\]]*(?=\s+[A-Z0-9“"‘'(\[])/;

/** ``text`` → { first: its first sentence, rest: the others ('' for none) }. */
export function splitHelp(text) {
  const t = String(text ?? '').replace(/\s+/g, ' ').trim();
  const m = _SENTENCE_END.exec(t);
  if (!m) return { first: t, rest: '' };
  return { first: m[0], rest: t.slice(m[0].length).trim() };
}

let _seq = 0;

// The control a description belongs to: ``data-for``, its row's label's
// ``for``, else the row's first field.
function _controlOf(desc) {
  const doc = desc.ownerDocument;
  if (desc.dataset.for) return doc.getElementById(desc.dataset.for);
  const row = desc.closest('.admin-setting');
  if (!row) return null;
  const lbl = row.querySelector(':scope > label[for]');
  return (lbl && doc.getElementById(lbl.htmlFor))
    || row.querySelector(':scope > input, :scope > select, :scope > textarea');
}

// The words of the row's label (without a screen-reader-only aside).
function _labelText(desc, ctl) {
  const row = desc.closest('.admin-setting');
  const lbl = row?.querySelector(':scope > label') || (ctl && ctl.labels && ctl.labels[0]);
  if (lbl) {
    const copy = lbl.cloneNode(true);
    copy.querySelectorAll('.sr-only, .admin-setting-note').forEach((e) => e.remove());
    const t = copy.textContent.replace(/\s+/g, ' ').trim();
    if (t) return t;
  }
  return (ctl && ctl.getAttribute('aria-label')) || '';
}

/** Show or hide the rest of a row's help (``open``: true / false / toggle). */
export function setHelpOpen(btn, open) {
  const rest = btn && btn.ownerDocument.getElementById(btn.getAttribute('aria-controls'));
  if (!rest) return;
  const on = open === undefined ? btn.getAttribute('aria-expanded') !== 'true' : !!open;
  rest.hidden = !on;
  btn.setAttribute('aria-expanded', on ? 'true' : 'false');
  btn.textContent = on ? 'Less' : 'More';
  const what = btn.dataset.what;
  if (what) btn.setAttribute('aria-label', `${on ? 'Less' : 'More'} about ${what}`);
}

/**
 * Every not-yet-split ``.setting-desc`` under ``root``: its first sentence, the
 * rest behind "More", the control described by both.  Rows (``.admin-setting``)
 * with a description, and every row of an instant grid (``.settings-instant``:
 * its "Saved" line), take the row layout with its status slot (``.set-row``).
 */
export function mountRowHelp(root) {
  if (!root || !root.querySelectorAll) return;
  root.querySelectorAll('.settings-instant > .admin-setting').forEach((r) => r.classList.add('set-row'));
  root.querySelectorAll('.setting-desc:not([data-help-ready])').forEach((desc) => {
    const doc = desc.ownerDocument;
    desc.dataset.helpReady = '1';
    desc.closest('.admin-setting')?.classList.add('set-row');
    const ctl = _controlOf(desc);
    const { first, rest } = splitHelp(desc.textContent);
    const base = `${(ctl && ctl.id) || 'setting'}-help-${++_seq}`;
    desc.textContent = '';
    const firstEl = doc.createElement('span');
    firstEl.id = `${base}-first`;
    firstEl.className = 'setting-desc-first';
    firstEl.textContent = first;
    desc.appendChild(firstEl);
    const ids = [firstEl.id];
    if (rest) {
      const restEl = doc.createElement('span');
      restEl.id = `${base}-rest`;
      restEl.className = 'setting-desc-rest';
      restEl.hidden = true;
      restEl.textContent = ` ${rest}`;
      const btn = doc.createElement('button');
      btn.type = 'button';
      btn.className = 'setting-more';
      btn.setAttribute('aria-controls', restEl.id);
      btn.dataset.what = _labelText(desc, ctl);
      desc.append(restEl, ' ', btn);
      setHelpOpen(btn, false);
      btn.addEventListener('click', () => setHelpOpen(btn));
      ids.push(restEl.id);
    }
    if (ctl) {
      // (a reference to the paragraph itself would read "More" too: the parts instead)
      const prev = (ctl.getAttribute('aria-describedby') || '').split(/\s+/)
        .filter((x) => x && x !== desc.id);
      ctl.setAttribute('aria-describedby', [...ids, ...prev].join(' '));
    }
  });
}
