# kssrender

Renders one song of an MSX or Sega Master System KSS file (KSCC and KSSX:
PSG, SCC, OPLL / FM-PAC, MSX-AUDIO, SN76489), or an MSX MGSDRV song (`.mgs`),
to a 16-bit stereo WAV, for SoniqBoom's KSS playback
(`soniqboom/api/stream.py`, `_render_kss`) and MGSDRV playback (`_render_mgs`).

```
kssrender [-s song] [-r rate] [-m max_seconds] [-f fade_ms] [-l loops] [-q quality]
          [-M device:mask]... [-L frames] [-n LOG] FILE OUT.wav
kssrender -i [same options] FILE
kssrender --version
```

A song plays until it has looped (`-l`, default once) or stopped, or for
`-m` seconds (default 180), then fades over `-f` milliseconds (default 8000);
one that falls silent for 3 s ends there.  `-i` plays the song the same way
without writing it and prints `seconds=` — the length a render with the same
options has.

### Voices and register writes (1.3)

For a song's voices one at a time — SoniqBoom's Logic Pro export of an
MGSDRV song (`soniqboom/api/deep_kss.py`):

- `-M device:mask` mutes channels of one sound chip with libkss's
  `KSSPLAY_set_channel_mask`: `device` is `psg`, `scc`, `opll` or `opl`;
  bit n of `mask` (decimal or `0x…`) mutes channel n — for the OPLL and the
  OPL bits 0-8 the FM channels, 9-13 the rhythm's hi-hat, cymbal, tom,
  snare and bass drum, for the OPL bit 14 its ADPCM.  `device:off` mutes the whole chip
  (`KSSPLAY_set_device_mute`).  Repeat it for several chips.  The driver
  plays the song exactly as before — its timing, loops and fade — and only
  the muted voices aren't heard; a voice keeps its level in the full render
  (a song's voices rendered one by one add up to it but for 16-bit rounding
  — 55 to 64 dB under the mix on the songs measured — and libkss's soft
  limiting of a mix louder than 80 % of full scale, which a voice alone
  doesn't reach).  With `-M` the
  3-second silence stop is off (a voice alone may rest longer than the song
  does); give the full render's length with `-L`.
- `-L frames` stops after at most this many frames.
- `-n LOG` writes the sound chips' register writes, each at the output
  frame it is heard from.  While it logs, the song is rendered a frame per
  `KSSPLAY_calc` call: an MGSDRV song's audio is byte for byte the same as
  without `-n` (its driver counts its own loops); a KSS file's loops are
  found by libkss's loop detector, which runs once a call, so its fade may
  start elsewhere (it didn't on the four KSS files tried at 44.1 kHz).  Text: a
  first line `# kssrender-log 1 rate=… cpu=… fmpac=0|1 msx_audio=0|1
  sn76489=0|1 pal=0|1 type=mgs|kss`, then one line a write —
  `FRAME io PORT VALUE` for each write the driver makes to a sound port (PSG
  `a0`/`a1`, OPLL `7c`/`7d` and `f0`/`f1`, MSX-AUDIO `c0`/`c1`, the 1-bit DAC
  `aa`/`ab`, SN76489 `7e`/`7f` and `06`), `FRAME scc REG VALUE` for each
  change of the SCC's registers as emu2212 holds them (`KSSPLAY_read_device_regs`:
  `00`-`9f` the five waveforms, `c0`-`c9` the periods, `d0`-`d4` the volumes,
  `e2` the flags; `e1` the channels enabled, read from emu2212's `SCC`
  struct — all five after a reset, which its register copy doesn't show) —
  ports, registers and values in hex — and last `# end FRAMES`, the frames
  played.

Nothing in libkss, its chip cores or the MGSDRV driver is changed: these
use libkss's API (`KSSPLAY_set_channel_mask`, `KSSPLAY_set_device_mute`,
`KSSPLAY_set_iowrite_handler`, `KSSPLAY_read_device_regs`) and read one
field of emu2212's SCC struct.

## Building

`build.sh DEST_DIR` clones libkss at the commit pinned in the Dockerfile
(`ARG LIBKSS_COMMIT`), with only the sound-chip and Z80 submodules, fetches
the MGSDRV driver header (`drivers/mgsdrv.h` of libkss's `kss-drivers` at
`KSS_DRIVERS_COMMIT`, checked against `MGSDRV_H_SHA256`) and builds
`DEST_DIR/kssrender` with a C compiler, git and curl; it checks that the
driver is in the binary.  `LICENSE_DIR=dir build.sh …` also copies the
licence files (`MGSDRV-NOTICE.txt` among them).  `install.sh` and the Docker
build both use it.

## Licences

- `kssrender.c`: AGPL-3.0-or-later (SoniqBoom).
- [libkss](https://github.com/digital-sound-antiques/libkss) by Mitsutaka
  Okazaki: ISC-style licence (`LICENSE.md`).
- Its sound-chip cores emu2149, emu2212, emu2413, emu8950, emu76489: MIT.
- Its Z80 core kmz80 by Mamiya (from NEZplug): public domain ("License: PDS",
  `kmz80.txt`).
- MGSDRV (MGSDRV (C) Ain./Gigamix, <https://www.gigamix.jp/mgsdrv/>): free
  software; its embedding licence allows building it, unmodified, into other
  software, paid or free, with that credit — and counts libkss's driver
  header, used unmodified, as unmodified.
- libkss's other drivers (KINROU5 for MuSICA `.bgm`, MoonBlaster `.mbm`,
  OPX4KSS for OPLLDRV `.opx`, MPK) state no licence and are compiled out
  (`EXCLUDE_DRIVER_*`): those formats are not played.
