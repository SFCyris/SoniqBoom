// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Which Track Info tabs a track gets — one rule for every format, used by
// trackinfo.js (Lyrics, Scene), voices/voices_tab.js (Voices) and
// sidview/sid_view.js (Piano), and checked format by format in
// tests/js/ti_tabs.test.mjs.
//
//   Info    always.
//   Lyrics  regular audio, and Standard MIDI files (a karaoke file carries its
//           lyrics; the server looks them up for those only — api/tracks.py
//           lyrics).  Not for the other retro music: chip tunes, trackers,
//           SID, Amiga / Atari / console rips, AdLib, game MIDI.
//   Scene   retro music (as core/retro.is_retro_format) except MIDI files.
//   Voices  what the Voices mixer can play (voicesKind; a tune the server has
//           said it can't mix loses the tab — voices_tab.js).
//   Piano   C64 SID tunes (PSID / RSID: the browser's SID engine reads them).
import {
  TRACKER_FORMAT_NAMES, CHIP_FORMAT_NAMES, ADLIB_FORMAT_NAMES, UADE_FORMAT_NAMES,
  MIDI_FORMAT_NAMES, GAME_MIDI_FORMAT_NAMES, isModuleFamily,
} from './utils.js';
import { isC64SidTrack } from './sid-wasm-player.js';

// The format's name: a known one as it is ("ASYLUM/DMP"), else its main part
// ("SID / 2SID" → "SID").
const KNOWN = new Set([...TRACKER_FORMAT_NAMES, ...CHIP_FORMAT_NAMES, ...MIDI_FORMAT_NAMES]);
const fmtOf = (t) => {
  const f = String((t && t.format) || '').trim();
  return KNOWN.has(f) ? f : f.split('/')[0].trim();
};
// The MIDI family (core/retro._MIDI): Standard MIDI files and the game formats.
const isMidiFamily = (f) => MIDI_FORMAT_NAMES.has(f) || f === 'General MIDI';

/** Retro music — what the server's ``is_retro_format`` calls retro: the module
 *  family (trackers, SID, Amiga, Atari ST, PSF-route rips …), chip tunes
 *  (libgme, AdLib) and the MIDI family. */
export function isRetroTrack(t) {
  if (!t || t.station) return false;
  const f = fmtOf(t);
  return isModuleFamily(t) || CHIP_FORMAT_NAMES.has(f) || isMidiFamily(f);
}

/** The Lyrics tab: regular audio and Standard MIDI files (not game MIDI). */
export function lyricsOffered(t) {
  if (!t) return false;
  const f = fmtOf(t);
  if (isMidiFamily(f)) return !GAME_MIDI_FORMAT_NAMES.has(f);
  return !isRetroTrack(t);
}

/** The Tags tab (every tag of the file): regular audio — MP3, FLAC, M4A, Ogg,
 *  WAV … — not retro music, MIDI files or a station.  Track Info hides it
 *  again when a local file turns out to have no tags. */
export function tagsOffered(t) {
  return !!t && !t.station && !isRetroTrack(t);
}

/** The Scene tab: retro music other than MIDI files. */
export function sceneOffered(t) {
  return isRetroTrack(t) && !isMidiFamily(fmtOf(t));
}

/** What the Voices tab offers for ``track``: 'mixer' (mute / solo / scopes)
 *  or '' (no tab).  A tracker module libopenmpt plays has one: not AHX /
 *  Hively, nor a module the scan found to be uade's (genre Amiga + Module —
 *  uade has no channel mutes), nor Imago Orpheus (``.imf``: the server's
 *  AdLib route); the server says which others it can't mix. */
export function voicesKind(track) {
  if (!track || track.station) return '';
  const p = fmtOf(track);
  if (p === 'SID' || ADLIB_FORMAT_NAMES.has(p)) return 'mixer';
  if (CHIP_FORMAT_NAMES.has(p) && !TRACKER_FORMAT_NAMES.has(p)) return 'mixer';
  const g = Array.isArray(track.genre) ? track.genre : [];
  if (TRACKER_FORMAT_NAMES.has(p) && !UADE_FORMAT_NAMES.has(p) && p !== 'Imago Orpheus'
      && !(g.includes('Amiga') && g.includes('Module'))) return 'mixer';
  return '';
}

/** The Piano tab: a C64 SID tune. */
export function pianoOffered(t) {
  return !!t && !t.station && isC64SidTrack(t);
}

/** Every tab's verdict for ``t`` (the tests' table). */
export function tiTabs(t) {
  return {
    info: true,
    lyrics: lyricsOffered(t),
    tags: tagsOffered(t),
    scene: sceneOffered(t),
    voices: !!voicesKind(t),
    piano: pianoOffered(t),
  };
}
