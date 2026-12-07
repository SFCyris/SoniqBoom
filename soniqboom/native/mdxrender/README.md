# mdxrender

Renders a Sharp X68000 MDX song, with the PDX ADPCM sample file it names, to
a 16-bit stereo WAV with portable_mdx — the MXDRV 2.06+17 driver with
m_puusan's X68Sound OPM (YM2151) and ADPCM (MSM6258, PCM8) emulation — for
SoniqBoom's MDX playback (`soniqboom/api/stream.py`, `_render_mdx`).

```
mdxrender [-r rate] [-l loops] [-m max_seconds] [-f fade_ms] [-p PDX]
          [-M heard] [-n NOTES.txt] FILE OUT.wav
mdxrender -i [-l loops] FILE
mdxrender --version
```

The length is MXDRV's own measure: a song plays until it has looped `-l`
times (default 2) and then fades out with MXDRV's fade-out; a song that
doesn't loop plays to its end; 2 s are added for the release.  The render
has exactly that length — the fade-out starts at the same loop as in the
measure.  A song longer than `-m` seconds (default 180) is cut there, its
last `-f` milliseconds (default 8000) faded out.  `-r` is 44100 (default),
48000 or 96000 Hz.

The PDX file is the one the song names (".PDX" added to a name without an
extension, a DOS path in it dropped — split outside Shift-JIS two-byte
characters), looked up beside `FILE` as spelled, else in any letter case —
by the song's own (Shift-JIS) spelling, then by that name in UTF-8 —, or
given with `-p`.  `-i` prints `seconds=`, `pdx=` (the name as the song
spells it, Shift-JIS) and `pdx_found=0|1`, and renders nothing; it reads
no PDX (the length doesn't depend on the samples).

Exit status: 0 with audio written, 1 on a file it can't read as MDX
("not an MDX file …"), on running out of memory ("out of memory"), on a
PDX it can't read ("read error: …" — one over 64 MB too) or a failed
write, 2 on usage, 3 when the PDX the song names isn't found.
MXDRV checks no bounds: a damaged song can end the process with a signal.

## Channels and notes (1.2)

SoniqBoom's Logic Pro export (`soniqboom/api/deep_mdx.py`) makes a track of
each channel and reads the song's notes with these; the play uses neither.

- `-M heard` — only the channels whose bits are set are heard: bits 0-7
  the YM2151's FM channels 1-8, bits 8-15 the PCM channels 1-8 (PCM8's;
  PCM channel 1 is the song's ADPCM channel).  Decimal, or hex after `0x`.
  The song plays exactly as without it — every channel sequenced, every
  register written at the same time, the LFO and the noise running as
  they do — and X68Sound leaves the other channels' outputs out of its
  mix (below: "Changes to X68Sound").  The channels rendered one by one
  add up to the full render to within X68Sound's own rounding: 50 to 57 dB
  under it, at most 14 of 32768 on a sample, on the ten songs measured.
  (Where the full mix clips — X68Sound limits the PCM channels' sum, then
  the whole — the channels, each clipped alone, add up to more than it.)
  The default, 0xffff, is every channel: the same bytes as without `-M`.
  (MXDRV's own channel mask is not used: a channel it masks writes no
  key-on, pitch or level, nor its LFO resets, and the writes that remain
  reach the chip sooner.  Measured on three songs, its channels' sum
  differed from the mix by 0 to 4.5 dB under the mix's level — no closer
  than unrelated sound.)
- `-n NOTES.txt` — also write what the song plays, by the output frame (at
  the rate) it happens in: a first line `mdx RATE`, then
  `FRAME REG VAL` for every register write MXDRV makes to the YM2151 (hex;
  through portable_mdx's `MXDRV_SetOpmWriteCallback` — X68Sound applies a
  write within about a millisecond, as its command buffer drains),
  `FRAME voice CH N` just before a key-on of FM channel CH (0-7) whose
  MXDRV voice is `@N`, `FRAME pcm CH SAMPLE VOL` where PCM channel CH (0-7)
  starts sample SAMPLE of the PDX (its bank × 96 + its note) at MXDRV's
  volume VOL (hex: 0-15, or 0x80 + an attenuation step), and a last
  `end FRAMES`.  The render is then made a frame at a time, so that each
  write's frame is known; its audio is the same bytes.

## Building

`build.sh DEST_DIR` clones portable_mdx at the commit pinned in the
Dockerfile (`ARG PORTABLE_MDX_COMMIT`), applies `patches/*.patch` to its
X68Sound files (with `patch -p1 -N -F0`: a patch that doesn't apply as it is
stops the build) and builds `DEST_DIR/mdxrender` from `src/mxdrv`
(unmodified), `src/x68sound` (patched) and `src/mdx_util.c` (unmodified)
with a C and a C++11 compiler and `patch` (no other dependency).
`LICENSE_DIR=dir build.sh …` also copies portable_mdx's readme, which holds
its licence terms.  `install.sh` and the Docker build both use it.

## Changes to X68Sound

`patches/x68sound-channel-mask.patch` (2026-12-05, made for portable_mdx
dc50b060405a; `include/x68sound.h`, `src/x68sound/x68sound.cpp`,
`x68sound_opm.cpp`, `x68sound_opm.h`): `X68Sound_ChannelMask(context,
mask)` — a set bit leaves that channel's output out of the mix (bits 0-7 the
FM channels, 8-15 the PCM8 channels, bit 8 the MSM6258 ADPCM too).  The
channel still runs: its operators, the LFO and the noise are computed, its
PCM8 or ADPCM sample read, as when it is heard.  The mask 0 — the default —
is the output without the patch.  X68Sound's terms allow modifying it and
publishing the modified code; MXDRV's files (`include/mxdrv.h`,
`src/mxdrv/*`), which have no written licence, are not changed.

## Licences

- `mdxrender.cpp`: AGPL-3.0-or-later (SoniqBoom); `patches/*.patch`:
  SoniqBoom's changes to X68Sound's files, which stay under X68Sound's terms.
- [portable_mdx](https://github.com/yosshin4004/portable_mdx), as its
  readme ("ライセンス") states:
  - Yosshin's files — `include/mxdrv_context.h`, `include/x68sound_context.h`,
    `include/mdx_util.h`, `src/mdx_util` and the examples: Apache-2.0
    (portable_mdx ships no licence text; the Docker image adds Debian's).
  - `include/mxdrv.h` and `src/mxdrv/*`: from MXDRV.X (milk., K.MAEKAWA,
    Missy.M, Yatsube) by way of GORRY's C conversion MXDRVg; Yosshin's
    changes follow their licence, of which there is no written statement
    (the readme calls it freeware by X68000 convention).
  - `include/x68sound.h` and `src/x68sound/*`: from X68Sound.dll
    (© m_puusan), whose terms allow modifying it, publishing the modified
    code, building it into other software and distributing that software
    (m_puusan takes no responsibility for any damage); Yosshin's changes
    follow them.  mdxrender builds them with SoniqBoom's patch (above).
