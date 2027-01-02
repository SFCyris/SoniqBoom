// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * settings_log.js — Settings › Log: which lines show (Show: all / warnings and
 * errors / errors, and a text filter) and Copy.  Imported by admin.js only;
 * ``filterLogLines`` has no DOM (tests: tests/js/settings_w3.test.mjs).
 *
 * A log line starts "YYYY-MM-DD HH:MM:SS LEVEL logger — message"; a line
 * that does not (a traceback, a wrapped message) belongs to the line above it
 * and shows or hides with it.  A server started by run.sh also writes
 * uvicorn's own lines there ("INFO:     127.0.0.1:… - \"GET … HTTP/1.1\" 404 …").
 * An HTTP access line (always INFO) counts by its status: 5xx as an error,
 * 4xx as a warning.
 */

const _HEAD = /^(?:\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d\S*\s+([A-Z]+)\b|(DEBUG|INFO|WARNING|ERROR|CRITICAL):\s)/;
const _RANK = { DEBUG: 0, INFO: 1, WARNING: 2, WARN: 2, ERROR: 3, CRITICAL: 4, FATAL: 4 };
const _MIN = { all: -1, warnings: 2, errors: 3 };
const _ACCESS = /"[A-Z]+ \S+ HTTP\/[\d.]+"\s+([1-5]\d\d)\b/;

// A line's rank for Show (null: a continuation line).
function _rank(line) {
  const lvl = lineLevel(line);
  if (lvl === null) return null;
  const r = _RANK[lvl] ?? 1;
  const m = _ACCESS.exec(line);
  if (!m) return r;
  const code = Number(m[1]);
  return Math.max(r, code >= 500 ? 3 : code >= 400 ? 2 : r);
}

/** A log line's level ("INFO", …), or null for a continuation line. */
export function lineLevel(line) {
  const m = _HEAD.exec(String(line || ''));
  return m ? (m[1] || m[2]) : null;
}

/**
 * The lines to show: ``show`` 'all' | 'warnings' (warnings and errors) |
 * 'errors'; ``text`` a case-insensitive filter, matched against a whole entry
 * (its first line and the lines that continue it).
 */
export function filterLogLines(lines, { show = 'all', text = '' } = {}) {
  const min = _MIN[show] ?? -1;
  const needle = String(text || '').trim().toLowerCase();
  if (min < 0 && !needle) return [...lines];
  const out = [];
  let entry = [];
  let rank = -1;
  const flush = () => {
    if (!entry.length) return;
    const okLevel = min < 0 || rank >= min;
    const okText = !needle || entry.some((l) => l.toLowerCase().includes(needle));
    if (okLevel && okText) out.push(...entry);
    entry = [];
  };
  for (const raw of lines) {
    const line = String(raw ?? '');
    const r = _rank(line);
    if (r !== null || !entry.length) {
      flush();
      rank = r === null ? -1 : r;
    }
    entry.push(line);
  }
  flush();
  return out;
}

/**
 * Copy ``text``, called straight from the click (a user gesture).  The
 * Clipboard API needs a secure context (https or localhost); on plain http
 * the text is put in a hidden textarea, selected and copied with
 * ``execCommand('copy')`` — synchronously, while the gesture still counts.
 * Resolves true when copied.
 */
export function copyText(text, doc = globalThis.document) {
  const nav = globalThis.navigator;
  if (globalThis.isSecureContext && nav && nav.clipboard && nav.clipboard.writeText) {
    return nav.clipboard.writeText(text).then(() => true, () => _copyBySelection(text, doc));
  }
  return Promise.resolve(_copyBySelection(text, doc));
}

function _copyBySelection(text, doc) {
  if (!doc || !doc.body) return false;
  const was = doc.activeElement;
  const ta = doc.createElement('textarea');
  ta.value = text;
  ta.setAttribute('readonly', '');
  ta.setAttribute('aria-hidden', 'true');
  ta.style.cssText = 'position:fixed;top:0;left:0;width:1px;height:1px;opacity:0;pointer-events:none';
  // (inside the open dialog: a focus trap would pull focus back from <body>)
  const host = (was && was.closest && was.closest('[role="dialog"]')) || doc.body;
  host.appendChild(ta);
  let ok = false;
  try {
    ta.focus();
    ta.select();
    ta.setSelectionRange(0, text.length);
    ok = !!doc.execCommand('copy');
  } catch (_) {
    ok = false;
  } finally {
    ta.remove();
    try { if (was && was.focus) was.focus(); } catch (_) { /* gone */ }
  }
  return ok;
}
