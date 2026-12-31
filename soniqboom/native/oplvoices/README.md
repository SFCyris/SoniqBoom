# oplvoices

SoniqBoom's AdLib / OPL renderer, and the per-channel side of a tune for its
per-channel VU meters and its voice mixer (mute / solo, per-channel scopes).
The tune is played by AdPlug's player through the Nuked OPL3 core that
libadplug carries — the same player and emulator as `adplay -e nuked
--stereo -O disk`, which renders AdLib tunes where oplvoices 1.3 is missing
or Settings → Renderers names an adplay.

```
oplvoices [-s N] [-r RATE] [-m MASK] [-t MAXSECS] [-w OUT.wav] [-v OUT.vu] [-c OUT.raw]
          [-n OUT.txt] FILE
oplvoices --serve [-s N] [-r RATE] -t SECS [--every=S] [--align=N] [--nice=N] FILE
oplvoices --version
```

- `-s N` — the subsong (as adplay's `-s`; without it the player's default).
- `-r RATE` — the output rate (default 49716 Hz, the OPL chip's own).
- `-m MASK` — the OPL channels to hear, bit c = channel c (0–17); every
  other channel is left out of the mix (default: all).
- `-t MAXSECS` — stop after this many seconds (default 3600).
- `-w OUT.wav` — write the mix as a 16-bit stereo WAV (`-`: standard output,
  with its sizes left at 0xFFFFFFFF).
- `-v OUT.vu` — write each channel's level, 30 times a second, as a VUMR v1
  sidecar (`docs/vu-cache-format.md`) with the channel names.
- `-c OUT.raw` — write each channel's output as 18 interleaved 16-bit
  little-endian mono samples per frame, at RATE (`-`: standard output).

The results (`channels=` with `-v`, `frames=`, `seconds=`) are printed to
standard output, or to standard error when the audio goes there.  Exit status
0 on success, 1 when AdPlug can't read FILE or an output can't be written, 2
on usage.

- `-n OUT.txt` (1.2) — write every register the tune's player writes to the
  chip: a first line `opl <rate>`, then `<frame> <register> <value>` per write
  (register and value in hex; the frame is the output frame, at RATE, the
  write is made at; a register of the second OPL3 set or the second chip is
  0x100 + its number), and a last `end <frames>`.  It may be the only output.
  SoniqBoom's Logic Pro export reads a tune's notes and instruments from it
  (`soniqboom/core/daw/oplnotes.py`) — whatever the tune's format — and
  records each instrument alone by playing a register file of its own (a
  DOSBox OPL capture) with `-w`.

## Mixes from any point: `--serve`

The voice mixer's Mute / Solo mix of an AdLib tune, from where the tune
plays, at once — as `soniqboom/native/sidmix` makes a SID tune's, with its
protocol (`soniqboom/native/sidmix/README.md`).  The tune plays once with
every channel heard, writing nothing, and keeps a **checkpoint** — a forked
copy of the process, waiting on a pipe — at the first 512-sample block of
every `--every` seconds (default 1).  A **branch** is a fork of a checkpoint
that leaves channels out from there on, as `-m` does (their output enables
cleared before every sample: the chip emulates on unchanged), and writes the
mix — raw 16-bit little-endian stereo at RATE — to its file until the song
ends, `-t` is reached, or the file is removed.  A FIFO is waited for, at most
10 s (a resampler reads it).

- `-t SECS` — the length (needed).
- `--align=N` — a branch's file starts at the last multiple of N at or before
  its checkpoint, with the run's own samples (every channel heard; at most
  1,536) before the checkpoint, so a resampler fed from there puts out the
  frames a resampler fed from the start does: from the chip's 49,716 Hz to
  44.1 kHz, N = 1,381 (1,225 output frames).
- `--nice=N` — lower the scheduling priority by N (0–19).

Commands on standard input: `branch <id> <mask> <frame> <path>` (from the
checkpoint at or before `<frame>`; `<mask>`: the channels heard, bit c =
channel c).  Events on standard output: `ready <rate> 2 18 <every>`,
`snap <frame>`, `end <frame>`, `branch <id> <first frame of its file> <pid>`,
`done <id> <frame>`, `error <id> <message>`.  The end of input ends the run
and its checkpoints; branches go on to their end.  Each checkpoint ignores
SIGCHLD again itself: on macOS a forked process no longer has its exited
children reaped for it although the signal stays ignored, and finished
branches stayed zombies.

Checked (CLASS05.A2M, `tests/test_oplmix.py`): a branch with every channel
heard is the `-w` render from the checkpoint on, sample for sample; one with
a channel left out is the `-m` render's but for the first 3 samples after
the checkpoint (Nuked OPL3's output delay); resampled from its file's first
frame (ffmpeg's resampler, or soxr) it is the resampled `-m` render from the
start within the dither (RMS 0.7) from 10 ms on, to the same last frame.

## How it plays

Playback follows adplay's disk writer: the player's `update()` runs whenever
the sample counter (the rate per tick, the refresh rate times the samples per
sample, in adplay's float arithmetic) goes below zero; the emulator renders in
blocks of at most 512 samples, rounded to 4 samples per tick; the song ends
with the 512-sample block in which the player reports its end.  With every
channel heard the WAV is adplay's (`adplay -q -O disk -e nuked --stereo -f
RATE`), byte for byte — checked against adplay 1.9 / AdPlug 2.4 on three
AdLib Tracker 2 tunes (`tests/test_voices_mixer.py` checks one of them) and
on 82 of the tunes in AdPlug's own `test/testmus`, over its formats.  At
a rate other than the chip's, Nuked OPL3 may run two chip samples for one
output sample, and a channel's output enables a register write restores in
the first are cleared only before the next: a muted channel can sound for
one chip sample, and the per-channel output is read once per output sample.

A channel is left out of the mix by clearing its output enables (`cha` …
`chd`, the bits register C0–C8 sets in OPL3 mode, always on in OPL2 mode)
before every sample: the chip emulates as before, and the mix is the
reference mix without that channel's term.  The mixes of each channel alone
add up to the full mix exactly, unless the mix clips.

The per-channel output (`-v`, `-c`) is read after every sample from the
operator outputs each channel's mix term is made of, masked by its left /
right enables as the mix masks them: exactly each channel's own share of the
mix, one chip sample ahead of the left output and two ahead of the right
(Nuked OPL3's own output delays).  `-v` keeps only the channels that made a
sound, names them `OPL <n>` (n = 1–18) — with `BD`, `SD/HH` or `TOM/CY` for a
channel that played percussion in rhythm mode — and takes the peak of
max(|left|, |right|) over each 1/30 s, scaled so the loudest frame of any
channel is 255, and each channel's side from its summed left and right
magnitudes (left / right when one is 1.5 times the other).

## Building

```
sh soniqboom/native/oplvoices/build.sh DEST_DIR
```

One C++11 file linked against its own static copy of libadplug: the AdPlug
2.4 release (downloaded, SHA-256 checked — or taken from a `SOURCE_DIR` given
as the second argument) with the patches in `patches/`.  libbinio is found
with `pkg-config libbinio` (Homebrew `libbinio`, Debian / Ubuntu
`libbinio-dev`).  `install.sh`, SoniqBoom's own player updates and the Docker
build run it.

- `patches/0001-a2m-v2-unset-instrument.patch` — AdPlug's commit
  [8b77c648](https://github.com/adplug/adplug/commit/8b77c64862f528f49e4c0d454b72135a81de77c0)
  (Dmitry Smagin) and a modification notice: an AdLib Tracker 2 tune that sets the volume of
  a channel with no instrument on it reads a null pointer in 2.4 and crashes
  the player, at once or part-way.

## Licence

`oplvoices.cpp` and `build.sh`: AGPL-3.0-or-later, as SoniqBoom.  It links
libadplug (AdPlug, LGPL-2.1-or-later), which contains Nuked OPL3
(LGPL-2.1-or-later), statically, and libbinio (LGPL-2.1-or-later),
dynamically — see `THIRD-PARTY-LICENSES.md`.  The patch is AdPlug's, under
AdPlug's licence.
