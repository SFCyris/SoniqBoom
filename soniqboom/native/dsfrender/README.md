# dsfrender

Renders a Sega Dreamcast or Naomi DSF rip — a `.dsf`, or a `.minidsf` with
the `.dsflib` libraries its `_lib` tags name — to a 16-bit stereo 44.1 kHz
WAV, for SoniqBoom's Dreamcast DSF playback (`soniqboom/core/dsf_render.py`,
called from `soniqboom/api/stream.py`'s `_render_psf`).  Since 1.4 also a
Sega Saturn SSF rip (a `.ssf`, or a `.minissf` with its `.ssflib`
libraries), for the Logic Pro export (below); the file's PSF version byte
says which (0x12 Dreamcast, 0x11 Saturn).

```
dsfrender [-r rate] [-m max_seconds] [-f fade_ms] [-n KEYLOG] [-s DIR [-k max] [-D]] FILE OUT.wav
dsfrender --version
```

The rip plays for `-m` seconds (decimals allowed, at most 3600; up to a
microsecond over counts as 3600) and fades out over its last `-f`
milliseconds (linearly).  Without `-m` it plays its `length` tag plus its
`fade` tag, or 180 s when it states no length; without `-f` it fades over its
`fade` tag (no fade when it has none).  Each program section is loaded into
the 8 MB of sound RAM a Naomi board has (a Saturn rip's into the Saturn's
512 KB).  `-r` must be 44100, the AICA's (and the SCSP's) output rate.

A library named by a `_lib` tag is looked up in FILE's folder: its path as
written (`/` or `\` separated), then its file name in any case, then a file
of that name beside FILE.  A `..` component or a leading separator in a
library path is not followed (only the file name beside FILE is then tried).

The WAV is written while it renders (a 44-byte header first, its sizes
patched at the end), in 0.1-second blocks, so a reader can follow it.  Exit
status 0 with audio written, 1 on a file it can't play or a write failure, 2
on usage.

## Sega Saturn SSF (1.4)

SoniqBoom plays an SSF through zxtune123, whose Saturn emulation is Highly
Theoretical: the SCSP sound chip (`yam.c`, the AICA's code) and the 68000
CPU beside it, C68K.  dsfrender 1.4 builds the same (`satsound.c` with its
default 68000 core, C68K), so its render of a Saturn rip is zxtune123's
r5112, sample for sample — measured on the three test rips, 7 s to 418 s,
the 10 s fade included (`tests/test_dsfrender.py`: two of them, at their
own lengths; `tests/test_deep_ssf.py`: the 418 s one with its fade, where
the export checks dsfrender's mix against the play's render byte for byte).  The play is not
moved: an SSF still plays through zxtune123; the Logic Pro export
(`soniqboom/api/deep_ssf.py`) uses dsfrender's `-n` / `-s` / `-D` on it,
which work as for a Dreamcast rip (the SCSP has 32 slots, and its samples
are 16-bit or 8-bit, `PCMS` 0 or 1).

## Instruments and the key log (1.2; `-D` 1.3)

The AICA's 64 slots (the SCSP's 32) are handed out by the game's own sound driver as it
plays, so a slot is no voice; the sample a slot plays (its address and
format in sound RAM) is.  An *instrument* here is one such sample, numbered
from 0 in the order the tune first plays it.  Neither option changes the
emulation or `OUT.wav`: it is the same file, byte for byte.  SoniqBoom's
Logic Pro export uses both (`soniqboom/api/deep_dsf.py`).

`-n KEYLOG` writes every key-on that starts a slot and every key-off of a
sounding slot, at the output sample it happens at, after a `#` header line:

```
FRAME on SLOT SA PCMS LOOP LSA LEA OCT FNS TL DISDL DIPAN DSPLEVEL DSPCHAN INST
FRAME off SLOT
```

`SA` is the sample's address (6 hex digits), `PCMS` its format (0 16-bit,
1 8-bit, 2 ADPCM), `LOOP` 1 when it loops, `LSA`/`LEA` the loop's start and
end; `OCT` (0–15, 8–15 below 0) and `FNS` (its 11 register bits) its pitch —
the sample plays at 2^OCT × (1 + FNS/1024) × 44,100 samples a second (for FNS
under 1024; Highly Theoretical steps it by (FNS ^ 1024) << (OCT ^ 8), and an
ADPCM sample twice as fast for OCT 2–7); `TL` its attenuation (0.375 dB
steps); `DISDL`/`DSPLEVEL` its direct and effect send levels (0 off, 15 full,
3 dB steps), `DIPAN` its pan, `DSPCHAN` the DSP input it sends to; `INST` its
instrument.  Then `inst N SA PCMS PEAK` per instrument (`PEAK` the largest
sample in its `-s` file, −1 without `-s`) and last `end FRAMES INSTRUMENTS
RESIDUAL WORST`: how far the instruments' files added up are from the mix
(the power of their difference under the mix's, in dB), and the same for
the worst second (against that second's mix, or the tune's mean second
where it is quieter); `-` without `-s`.  A log without its `end` line was
cut off.

`-s DIR` writes, besides `OUT.wav`, each instrument alone as `DIR/NNN.wav`
(`000.wav` first), as long as the mix: every slot that plays it — its direct
output, plus the DSP's output of its effect sends — scaled, clipped and
faded as the mix is.  The DSP (reverb, echo …) runs apart for each
instrument: the chip's program and registers, its own working state and
delay memory, which start as the chip's were just before a slot first sent
to it (1.3; 1.2 took the DSP's first run, which a driver may make before it
has given the DSP its program and delay memory — on such a rip every
instrument's effects ran on whatever sound RAM held there).  The
files therefore add up to the mix but for the DSP's rounding and each
file's own rounding and clipping: 41 to 55 dB under the mix on the rips
measured (`RESIDUAL`; `WORST` within a dB of it).  More than `max`
instruments (`-k`, 1–1000, default 256; 1000 with `-n` alone) is an error
(exit 1).

`-D` (with `-s`, 1.3) makes the instruments' files dry — their slots'
direct output alone, no DSP — and writes `DIR/effects.wav`: the mix minus
all of them, sample by sample (a sample past 16 bits is clipped and
counted), so the files add up to `OUT.wav` exactly.  `RESIDUAL`/`WORST`
then measure the dry instruments against the mix's own direct output, made
in the same run, and a line `effects CLIPPED PEAK` comes before the `end`
line.  A `-D` run takes about as long as a plain render.

Without `-D`, `-s` runs the
DSP once more per instrument that sends to it: about 4 to 12 times as long
as a plain render (3 minutes of a rip with 11 to 41 instruments: 27 to 124 s
on an Apple M-series Mac; a Saturn rip of 418 s and 22 instruments, 148 s
against 12 s).

When a Saturn rip's driver moves the DSP's delay memory (its RBP / RBL
registers) every instrument's DSP starts again from the chip's state just
before a slot next sends to it (1.4; the SCSP alone — a Dreamcast rip's
instruments are 1.3's, byte for byte): the Saturn's sound driver sends to the DSP
before it has placed its delay memory, which is then the 68000's own
program.  On the one Saturn rip with effects measured (`main menu.ssf`)
the instruments with their own effects still come to −2.2 dB against the
mix (1.3's rule: +3.0 dB, every file clipping): that program's effects
don't split per instrument — `-D` does (dry instruments −62 dB against
the chip's dry output, `effects.wav` the rest).

## Building

`build.sh DEST_DIR` clones Highly Theoretical and psflib at the commits
pinned in the Dockerfile (`ARG HT_COMMIT`, `ARG PSFLIB_COMMIT`), applies
`patches/*.patch` to Highly Theoretical (below) and builds
`DEST_DIR/dsfrender` with a C compiler; it needs git, patch and zlib's
headers (`zlib1g-dev` on Debian).  `build.sh DEST_DIR HT_SOURCE_DIR PSFLIB_SOURCE_DIR`
builds from existing checkouts instead.  Of Highly Theoretical it compiles
`sega.c`, `dcsound.c`, `yam.c`, `arm.c` (the Dreamcast) and, since 1.4,
`satsound.c` with C68K (`c68k/c68k.c`, `c68k/c68kexec.c`, with
`C68K_NO_JUMP_TABLE`; `c68kexec.c` takes about three minutes to compile),
and of psflib only `psflib.c`.  `LICENSE_DIR=dir build.sh …`
also copies the licence files.  `install.sh` and the Docker build both use
it.  The build is for little-endian machines (x86-64, ARM64).

## Changes to Highly Theoretical

`patches/highly-theoretical-instruments.patch` (2026-12-05, made for commit
`2998a4bf5509`; `build.sh` applies it to a copy, with `patch -N -F0`, after
turning `Core/yam.c` and `Core/yam.h`'s CRLF line ends into LF, and stops
when it doesn't apply) adds `yam_sb_hooks` to `Core/yam.c` / `Core/yam.h`:
a callback at each key-on and key-off with the slot's registers (the
AICA's, and since 2026-12-06 the SCSP's), and each instrument's own output
(its slots' direct output and its own run of the DSP, started again when
the driver moves the DSP's delay memory).  Until `yam_sb_hooks` is called nothing changes — `dsfrender` calls it
only for `-n` / `-s`.  The patch is under Highly Theoretical's licence,
GPL-3.0.

## Licences

- `dsfrender.c`: AGPL-3.0-or-later (SoniqBoom).
- [Highly Theoretical](https://github.com/kode54/Highly_Theoretical): GPL-3.0
  (`LICENSE.TXT`), with SoniqBoom's patch above (GPL-3.0; the combined
  program is distributed under AGPL-3.0-or-later's terms for `dsfrender.c`
  and GPL-3.0's for Highly Theoretical, which section 13 of each allows).  Of its
  68000 cores only C68K (`Core/c68k`, Stephane Dallongeville's, from
  Yabause: GPL-2.0-or-later, so under GPL-3.0 here) is built, since 1.4,
  unchanged; Musashi (`Core/m68k`, "free for any non-commercial purpose")
  and Starscream (`Core/Starscream`) are not.
- [psflib](https://github.com/kode54/psflib) by Christopher Snowhill: MIT
  (`LICENSE`).
