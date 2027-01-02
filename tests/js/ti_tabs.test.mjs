// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Track Info's tabs per format (js/ti_tabs.js): Lyrics only for regular audio
// and Standard MIDI; Scene for retro music other than MIDI; Voices where the
// mixer plays; Piano for C64 SID.  (tests/test_ti_tabs_formats.py checks every
// format the server knows against the server's own rules.)
// Run: node --test tests/js/ti_tabs.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { tiTabs, voicesKind } from '../../soniqboom/frontend/js/ti_tabs.js';

const row = (format, genre = []) => tiTabs({ format, genre });
const AMIGA = ['Amiga', 'Module'];
// [format, genre, lyrics, scene, voices, piano]
const TABLE = [
  ['MP3', [], true, false, false, false],
  ['FLAC', [], true, false, false, false],
  ['MIDI', [], true, false, false, false],             // karaoke files carry lyrics
  ['RIFF MIDI', [], true, false, false, false],
  ['XMIDI', [], false, false, false, false],           // game MIDI: no lyrics, no scene
  ['DMX MUS', [], false, false, false, false],
  ['Creative Music', [], false, true, true, false],    // .cmf (AdLib)
  ['GBS', [], false, true, true, false],               // Game Boy
  ['NSF', [], false, true, true, false],
  ['SPC', [], false, true, true, false],
  ['VGM', [], false, true, true, false],
  ['Reality AdLib', [], false, true, true, false],
  ['SID', [], false, true, true, true],
  ['ProTracker', [], false, true, true, false],
  ['Impulse Tracker', [], false, true, true, false],
  ['ASYLUM/DMP', [], false, true, true, false],        // (a "/" inside the name)
  ['Imago Orpheus', [], false, true, false, false],
  ['AHX', [], false, true, false, false],
  ['TFMX Pro', AMIGA, false, true, false, false],      // uade
  ['SoundMon 1.0', AMIGA, false, true, false, false],  // soundmonrender, on uade's route
  ['ProTracker', AMIGA, false, true, false, false],    // a .mod uade plays
  ['SNDH', [], false, true, false, false],
  ['PSF', [], false, true, false, false],
  ['Pro Tracker 3', [], false, true, false, false],    // ZX (zxtune)
  ['GoatTracker', [], false, true, false, false],      // plays as SID, no PSID file
];

for (const [format, genre, lyrics, scene, voices, piano] of TABLE) {
  test(`${format}${genre.length ? ' (' + genre.join(' ') + ')' : ''}: the right tabs`, () => {
    // Tags: regular audio only (a Standard MIDI file has lyrics but no tags tab).
    const tags = lyrics && !/MIDI/.test(format);
    assert.deepEqual(row(format, genre), { info: true, lyrics, tags, scene, voices, piano });
  });
}

test('a station: no retro tabs', () => {
  const t = tiTabs({ format: 'MP3', station: true, title: 'FM' });
  assert.equal(t.scene, false); assert.equal(t.voices, false); assert.equal(t.piano, false);
  assert.equal(t.tags, false);
  assert.equal(voicesKind({ format: 'SID', station: true }), '');
});
