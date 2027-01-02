// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * vis_modes.js — the full-screen visualizer's modes (pure: no DOM).
 *
 * Shared by visualizer.js (draws them) and the player bar's ⋯ › Visualizer
 * menu (app.js), which lists them without loading the visualizer.
 *
 *   VIS_MODES / RETRO_VIS_MODES   every mode / the ones Retro hi-fi shows
 *   VIS_LABELS                    the names the menu and the V label use
 *   modesFor(look)                the list for 'modern' | 'retro'
 *   effectiveMode(saved, look)    what shows: a mode the look lacks shows as
 *                                 the oscilloscope (it stays saved)
 *   stepMode(list, cur, dir)      the next (+1) / previous (-1) one, wrapping
 *
 * ``sb_vis_mode`` holds the chosen mode; ``sb_vis_off`` ('1') turns the
 * visualizer off without forgetting it — apart from Settings › Appearance ›
 * Visualizations, which also turns off the VU meters and scopes.
 */

export const VIS_MODE_KEY = 'sb_vis_mode';
export const VIS_OFF_KEY = 'sb_vis_off';

export const VIS_MODES = Object.freeze([
  'oscilloscope', 'crt', 'spectrogram', 'analyser',
  'hyperspace', 'synthwave', 'globe', 'cosmic', 'lavalamp', 'raccoon',
]);
// Retro hi-fi keeps to the modes that are hi-fi instruments.
export const RETRO_VIS_MODES = Object.freeze(['oscilloscope', 'analyser', 'crt']);

export const VIS_LABELS = Object.freeze({
  oscilloscope: 'Oscilloscope',
  crt: 'CRT scope',
  spectrogram: 'Spectrogram',
  analyser: 'Spectrum analyser',
  hyperspace: 'Hyperspace',
  synthwave: 'Synthwave',
  globe: 'Globe',
  cosmic: 'Cosmic eye',
  lavalamp: 'Lava lamp',
  raccoon: 'Raccoon',
});

export function modesFor(look) {
  return look === 'retro' ? RETRO_VIS_MODES : VIS_MODES;
}

export function effectiveMode(saved, look) {
  const list = modesFor(look);
  return list.includes(saved) ? saved : 'oscilloscope';
}

export function stepMode(list, cur, dir = 1) {
  if (!list || !list.length) return null;
  const i = list.indexOf(cur);
  if (i < 0) return dir < 0 ? list[list.length - 1] : list[0];
  const n = list.length;
  return list[(((i + (dir < 0 ? -1 : 1)) % n) + n) % n];
}

export function visLabel(mode) {
  return VIS_LABELS[mode] || mode;
}
