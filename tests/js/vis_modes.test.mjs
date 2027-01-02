// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The visualizer's modes (soniqboom/frontend/js/viz/vis_modes.js): V steps to
// the next mode of the look, Shift+V to the previous one, both wrapping; Retro
// hi-fi shows a Modern-only mode as the oscilloscope (it stays saved) and steps
// from there; every mode has a name for the ⋯ › Visualizer menu and the label.
// Also the source wiring: visualizer.js reads the lists from here, Off
// (sb_vis_off) hides the canvas like the Settings gate and V turns it on again.
// Run: node --test tests/js/vis_modes.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const FE = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend');
const VM = await import(resolve(FE, 'js/viz/vis_modes.js'));

test('next / previous wrap in both looks', () => {
  const m = VM.modesFor('modern');
  assert.equal(VM.stepMode(m, 'oscilloscope', 1), 'crt');
  assert.equal(VM.stepMode(m, 'oscilloscope', -1), 'raccoon');
  assert.equal(VM.stepMode(m, 'raccoon', 1), 'oscilloscope');
  const r = VM.modesFor('retro');
  assert.deepEqual([...r], ['oscilloscope', 'analyser', 'crt']);
  assert.equal(VM.stepMode(r, 'crt', 1), 'oscilloscope');
  assert.equal(VM.stepMode(r, 'oscilloscope', -1), 'crt');
  // a full round of either direction visits every mode once
  for (const list of [m, r]) {
    for (const dir of [1, -1]) {
      const seen = new Set();
      let cur = list[0];
      for (let i = 0; i < list.length; i++) { seen.add(cur); cur = VM.stepMode(list, cur, dir); }
      assert.equal(seen.size, list.length);
      assert.equal(cur, list[0]);
    }
  }
});

test('Retro shows a Modern-only mode as the oscilloscope and steps from there', () => {
  assert.equal(VM.effectiveMode('globe', 'retro'), 'oscilloscope');
  assert.equal(VM.effectiveMode('globe', 'modern'), 'globe');
  assert.equal(VM.effectiveMode('nonsense', 'modern'), 'oscilloscope');
  const r = VM.modesFor('retro');
  assert.equal(VM.stepMode(r, VM.effectiveMode('globe', 'retro'), 1), 'analyser');
  assert.equal(VM.stepMode(r, VM.effectiveMode('globe', 'retro'), -1), 'crt');
});

test('every mode has a name', () => {
  for (const m of VM.VIS_MODES) assert.ok(VM.visLabel(m) && VM.visLabel(m) !== m, m);
  assert.equal(VM.visLabel('analyser'), 'Spectrum analyser');
});

test('wiring: Off is its own setting, start() honours it, V / Shift+V step and say the name', () => {
  const src = readFileSync(resolve(FE, 'js/visualizer.js'), 'utf8');
  assert.match(src, /localStorage\.getItem\(VIS_OFF_KEY\) === '1'/);
  assert.equal(VM.VIS_OFF_KEY, 'sb_vis_off');
  assert.match(src, /function toggleMode\(\) \{ return _step\(1\); \}/);
  assert.match(src, /function prevMode\(\) \{ return _step\(-1\); \}/);
  const step = src.match(/\nfunction _step\(dir\) \{[\s\S]*?\n\}\n/)[0];
  assert.match(step, /if \(_off\) setOff\(false\);\s+else setMode\(stepMode\(_modes\(\), _eff\(\), dir\)\);/);
  assert.match(step, /_sayMode\(/);
  assert.match(src, /start, stop, toggleMode, prevMode, setMode, setOff,/);
  // the Settings switch stays its own: Off never writes sb_viz_settings
  const setOff = src.match(/\nfunction setOff\(on\) \{[\s\S]*?\n\}\n/)[0];
  assert.doesNotMatch(setOff, /sb_viz_settings|setVizSettings/);
  const css = readFileSync(resolve(FE, 'css/visualizer-styles.css'), 'utf8');
  assert.match(css, /#vis-mode-label \{/);
  assert.match(css, /#vis-mode-label\.show \{ opacity: 1; \}/);
  assert.match(css, /:root\[data-ui-style="retro"\] #vis-mode-label \{/);
});
