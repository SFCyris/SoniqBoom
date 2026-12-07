# xmprender

Renders a module libxmp plays to a 16-bit stereo WAV, for SoniqBoom's
playback of the formats no other engine here reads — Archimedes Tracker,
Coconizer, FlexTrax, Funktracker, Liquid Tracker, Megatracker and the packed
Amiga modules of libxmp's ProWizard loaders (Titanics Player, STIM, The Dark
Demon, Eureka) — and of the ProTracker modules `soniqboom/core/prowizard.py`
converts other packed modules to (`soniqboom/api/stream.py`, `_render_xmp`).

```
xmprender [-s sequence] [-r rate] [-m max_seconds] [-f fade_ms] [-l loops] FILE OUT.wav
xmprender -i [same options] FILE
xmprender [-k channel] [-g ROWS.txt] [same options] FILE [OUT.wav]
xmprender --version
```

The sequence (a subsong; default 0) plays until it has looped `-l` times
(default 1) — to its end, for a module that doesn't loop — or for `-m`
seconds (default 1800, at most 7200), whose last `-f` milliseconds (default
8000) fade out.  Mixing: libxmp's defaults (full stereo separation) with
cubic-spline interpolation; there is no limiter, so a loud module can clip.
The WAV is written as it renders, its header's sizes patched at the end.
`-i` plays the sequence the same way without writing it and prints
`seconds=` (the length a render with the same options has), `sequences=`,
`channels=`, `format=` (libxmp's name for the format) and `title=`.  Exit
status 0 with audio written, 1 on a file libxmp can't load, an empty module,
a sequence that plays nothing or a failed write, 2 on usage.

Since 1.1, for the Logic Pro export (`soniqboom/api/deep_xmp.py`):

- `-k CHANNEL` (from 1) plays the module with every other channel muted
  (libxmp's `xmp_channel_mute`; a channel the module itself mutes stays
  muted) — otherwise the same render, the same length and fade, so the
  channels add up to the full render (libxmp's mixer is linear; where the
  full render clips, the channels are not cut off).  A channel the module
  doesn't have is exit status 1.
- `-g ROWS.txt` writes a log of the rows the play passes, one line per row
  as the player enters it — `row FRAME ORDER PATTERN ROW SPEED BPM`, FRAME
  the output frame the row starts at — then `ev CHANNEL NOTE INS VOL FXT FXP
  F2T F2P` for each channel whose pattern event isn't empty (libxmp's
  `xmp_event`: NOTE 0 none, 1… a key, 49 being ProTracker's C-1, 0x81 / 0x82
  / 0x83 key off / cut / fade; INS from 1, 0 none; VOL the volume column + 1,
  0 none), after a head of `rate`, `channels`, `vol_base` and `ins I NAME`
  lines and before a last `end FRAMES`.  Without OUT.wav (and without `-i`)
  the module is played for the log alone.  Parsed by
  `soniqboom/core/daw/xmprows.py`.

Without `-k` and `-g` the output is byte-for-byte that of 1.0.

## Building

`build.sh DEST_DIR [LIBXMP_SOURCE_DIR]` downloads the libxmp release archive
pinned in the Dockerfile (`ARG LIBXMP_VERSION`, checked against
`ARG LIBXMP_SHA256`), builds libxmp unmodified as a static library with its
own CMake build and links `DEST_DIR/xmprender`.  It needs CMake, make, a C
compiler and curl.  `LICENSE_DIR=dir build.sh …` also writes libxmp's licence
texts (`libxmp-LICENSE`).  `install.sh` and the Docker build both use it.

## Licences

- `xmprender.c`: AGPL-3.0-or-later (SoniqBoom).
- [libxmp](https://github.com/libxmp/libxmp): MIT (© Claudio Matsuoka,
  Hipolito Carraro Jr and contributors, `docs/COPYING`); its ProWizard
  loaders MIT too (© Sylvain "Asle" Chipaux, Claudio Matsuoka and Hipolito
  Carraro Jr, `src/loaders/prowizard/LICENSE.txt`); a few of its depackers
  and its Vorbis decoder state in their source that they are in the public
  domain.
