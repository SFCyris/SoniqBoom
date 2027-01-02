// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * settings_status.js — what Settings says about the server's state, without
 * DOM: Renderers' status summary (and its rail badge) and what lowering a
 * cache size frees.  Imported by admin.js only (tests:
 * tests/js/settings_w3.test.mjs).
 */

/** The engines /api/admin/renderers reports, in Renderers' order. */
export const RENDERER_NAMES = ['ffmpeg', 'sidplayfp', 'fluidsynth', 'openmpt123',
  'uade123', 'hvl2wav', 'gme', 'adplay', 'psgplay', 'ym2wav', 'sc68', 'zxtune123',
  'kssrender', 'dsfrender', 'milkyrender', 'mlrender', 'mdxrender', 'gt2reloc',
  'sunvoxrender', 'furnace', 'xmprender', 'sawteethrender', 'soundmonrender', 'midirender'];

/**
 * Engines SoniqBoom needs or brings itself: ffmpeg plays and converts
 * everything else, and the two "bundled" engines are built from SoniqBoom's
 * own sources on first use (api/admin.py ``_bundled``).  Every other engine
 * is optional: not installed only means its formats don't play (the server
 * logs that as information at start, and a "fails to load" as a warning —
 * main.py ``_probe_renderer_health``).
 */
export const REQUIRED_RENDERERS = new Set(['ffmpeg', 'ym2wav', 'hvl2wav']);

// (a configured path names a file: /admin/renderers answers that path, also
// when nothing is there; with no path set it answers "" for "not on PATH")
const _configuredPath = (info) => typeof (info && info.path) === 'string'
  && info.path.trim() !== '' && !info.path.startsWith('(');

/**
 * The engines the admin should act on in a /admin/renderers answer, as
 * [name, why]: one that is found or configured but fails to run, ffmpeg
 * without encoders it needs, a required or bundled engine that is missing,
 * and an engine whose configured path finds nothing.  An optional engine
 * that is simply not installed is no problem (rendererMissing lists those).
 */
export function rendererProblems(data, names = RENDERER_NAMES) {
  const out = [];
  for (const n of names) {
    const info = data && data[n];
    if (!info || !info.installed) {
      if (_configuredPath(info)) {
        out.push([n, `Nothing found at the configured path ${info.path}. Fix the path under Advanced: engine paths, or clear it.`]);
      } else if (REQUIRED_RENDERERS.has(n)) {
        // (a bundled engine not built yet says why in ``path``: "builds on first use — …")
        out.push([n, (info && info.path) || 'Not found.']);
      }
    } else if (info.runs === false) {
      out.push([n, `Found at ${info.path || '(configured path)'} but it fails to run: a system `
        + 'library it depends on was likely upgraded. Reinstall or replace it (the Log shows the exact error).']);
    } else if (n === 'ffmpeg' && info.fully_capable === false) {
      const miss = Array.isArray(info.missing) && info.missing.length ? info.missing.join(', ') : 'some encoders';
      out.push([n, `Installed, but missing: ${miss}.`]);
    }
  }
  return out;
}

/** The optional engines that are not installed (their formats don't play). */
export function rendererMissing(data, names = RENDERER_NAMES) {
  return names.filter((n) => {
    const info = data && data[n];
    return !(info && info.installed) && !REQUIRED_RENDERERS.has(n) && !_configuredPath(info);
  });
}

/** "24 engines: 21 ready, 1 needs attention, 2 not installed." */
export function rendererSummary(total, problemCount, missingCount = 0) {
  const ready = total - problemCount - missingCount;
  const parts = [`${ready} ready`];
  if (problemCount) parts.push(`${problemCount} ${problemCount === 1 ? 'needs' : 'need'} attention`);
  if (missingCount) parts.push(`${missingCount} not installed`);
  return `${total} engines: ${parts.join(', ')}.`;
}

/**
 * Lowering a cache from ``curBytes`` to ``newBytes`` (with ``usedBytes`` in
 * it; null: not known): null when it is not a lowering (raising or the same
 * size never asks), else { freed } — the bytes deleted at once (null: not
 * known; 0: the cache holds less than the new size).
 */
export function cacheLowering(curBytes, newBytes, usedBytes) {
  if (!(Number(curBytes) > Number(newBytes))) return null;
  if (usedBytes == null || !Number.isFinite(Number(usedBytes))) return { freed: null };
  return { freed: Math.max(0, Number(usedBytes) - Number(newBytes)) };
}
