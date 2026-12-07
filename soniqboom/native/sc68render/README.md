# sc68render — an `.sc68` disk's voices and YM register log

SoniqBoom plays Atari ST (and Amiga) `.sc68` disks through the sc68 2.2.1
command line player (`soniqboom/api/stream.py`, `_render_sc68`: `sc68 FILE
--track=N`).  The player can't mute a voice or say which notes the sound
chip plays, so the Logic export (`soniqboom/api/deep_sc68.py`) uses
`sc68render`: the same player, built on the same sc68 2.2.1 libraries, with
those two things added.

```
sc68render FILE --track=N                  # raw PCM on stdout: sc68's, to the byte
sc68render FILE --track=N --wav=OUT.wav    # the same PCM in a WAV (16-bit stereo)
sc68render FILE --track=N --ym=5           # YM voices A and C only (1 A, 2 B, 4 C)
sc68render FILE --track=N --paula=2        # Amiga Paula voice 2 only (1, 2, 4, 8)
sc68render FILE --track=N --stems=PREFIX   # PREFIX.A.wav .B .C (.DMA), or .1 … .4
sc68render FILE --track=N --log=FILE       # the YM-2149's register writes
sc68render FILE --info                     # tracks=N, then per track ym= ste= amiga= rate= time_ms= replay=
sc68render --version                       # sc68render 1.0 (sc68 2.2.1)
```

`--home=DIR` and `--data=DIR` are sc68's user folder (its `config.txt`) and
shared folder (`Replay/`, the drivers of disks that play through a ripped
replay) — as `SC68_HOME` and `SC68_DATA` are for the player.

## Byte for byte the player's

With no `--ym` / `--paula` the PCM is what `sc68 FILE --track=N` writes:
`main` makes the library calls the player makes, in its order, and asks for
the same 512-sample blocks (`api68_process`), so even the last, partly-filled
block ends where the player's does.  `deep_sc68.prepare` checks this on every
export (it renders `--wav` and compares the audio with the render that plays);
a tool that differs leaves the project of the full mix.

## How, without changing sc68

sc68's sources are **not modified**.  `build.sh` builds sc68 2.2.1's static
libraries (api68, io68, emu68, file68, unice68) from the release archive
(SHA-256 checked) with the three fixes the Dockerfile's sc68 build makes,
and links them with `sc68render.c`.  The io68 chip emulators are tables of
functions (`io68_t`: the read/write functions and `adjust_cycle`, which the
emulator calls when each emulation pass starts) that the libraries export, so
`sc68render` puts its own functions in front of them before the disk plays:

- **YM register log**: the YM's write functions note `ym.ctrl` / the value
  for a data-port write, at the 68000 cycle of the write; the pass hook turns
  cycles into output samples (`pass start + cycle × pass samples ÷ cycles per
  pass`).  `--log` asks the library for one sample at a time so each pass's
  first sample is exact; its PCM can then differ from the play's in the last
  512-sample block only (the log ends at the track's end, `L`).
- **YM voice mask** (`--ym`): `YM_set_activeVoices`, the YM emulator's own
  voice switch.
- **Paula voice mask** (`--paula`): the Paula write functions write 0 into a
  masked voice's volume register (AUDxVOL).

Log lines: `P <pass> <sample>` where pass `<pass>` starts; `W <sample>
<register> <value>` for each write to registers 0–13, at the sample it is
heard from; `L <pass>` once: the track's last pass (sc68 goes on into the
disk's next track).  `soniqboom/core/daw/sc68log.py` reads it.

## `--stems`: voices that add up to the play

The YM-2149 mixes its three voices through one non-linear 16×16×16 volume
table (one voice at full level is 36754 of 65535; all three, 65535), so the
three solo renders add up to a louder, different sound than the play.
`--stems` (alone: no other option but `--track`, `--home`, `--data`) renders the play under all eight YM voice masks at once
(eight forked children, read in lockstep) and gives each voice its **Shapley
share** of the play — its average contribution over the orders the three
voices can be added in:

    6·A = 2(r_A − r_∅) + (r_AB − r_B) + (r_AC − r_C) + 2(r_ABC − r_BC)   (B, C alike)

The three add up to `r_ABC − r_∅` (rounding: ≤ 1 LSB); `r_∅` (no YM voice) is
an STE tune's DMA sound — written as `PREFIX.DMA.wav` — and silence on a
plain ST.  An Amiga tune's four Paula voices are mixed linearly: each is
rendered alone.  An `--info` probe (in its own child) picks the hardware.

## Measured (macOS arm64, against Homebrew's sc68 2.2.1)

- Default PCM equal to `sc68`'s (SHA-1): `gear.sc68` tracks 1–5,
  `beachtro music.sc68` track 1, the Homebrew sample `About-Intro.sc68`
  (1243 s, 219 MB).
- `--stems` sum − play: max 1 LSB (−81.9 dB) on gear track 3, −82.0 dB on
  beachtro; a crafted Amiga Future Composer 1.3 disk max 3 LSB (−80.0 dB); a
  crafted STE disk: DMA track = the `--ym=0` render exactly.  Each Shapley
  share correlates 0.986–0.991 with its solo render (0.5–0.9 dB quieter).
- Time: gear track 1 (391 s of music) 0.53 s play, 1.43 s `--stems`, 0.65 s
  `--log`; About-Intro `--stems` 5.3 s.

## Building

    [LICENSE_DIR=dir] sh build.sh DEST_DIR [SC68_SRC]

Needs make, a C compiler, zlib's headers, automake's `config.guess` /
`config.sub` (the archive's of 2003 know no arm64 / aarch64) and curl (or
`SC68_SRC`: the release archive or its unpacked folder).  The Dockerfile builds it in the sc68 step
from the archive that step downloads; `install.sh` builds it where an `sc68`
player is installed and the installed `sc68render` isn't this version.

## Licences

`sc68render.c` and `build.sh`: AGPL-3.0-or-later (SoniqBoom).  sc68 2.2.1
(Benjamin Gerard; `COPYING`: GPL-2; most source headers "either version 2 …
or any later version", the rest carry a copyright line only):
GPL-2.0-or-later, as THIRD-PARTY-LICENSES.md lists it, linked unmodified — the combined binary is
distributed under the AGPL-3.0-or-later, which GPL-2.0-or-later code may be
combined with (via GPL-3.0).  `LICENSE_DIR` gets sc68's `COPYING` and
`AUTHORS` in its `sc68/` folder.
