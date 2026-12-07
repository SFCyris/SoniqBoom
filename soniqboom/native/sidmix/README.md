# sidmix

A C64 SID tune with some of its voices muted, from any point of the tune, at
once: SoniqBoom's Mute / Solo mixes of a SID tune (`soniqboom/api/voices.py`,
the Voices tab of Track Info).

A SID emulation can't start part-way into a tune: with the `sidplayfp` CLI, a
mix that mutes a voice two minutes in renders those two minutes first (about
5 s for a one-chip tune, about 14 s for a 3SID tune on an Apple M-series
Mac).  `sidmix` plays the tune once with every voice heard, the way the
`sidplayfp` CLI renders it, writing nothing, and keeps a **checkpoint** every
`--every` seconds: a forked copy of itself, waiting on a pipe.  A **branch**,
the tune from a checkpoint with voices muted, is a fork of that checkpoint:
it mutes the voices there and renders on to the end, at most `--every`
seconds of emulation away from where it was asked for.

```
sidmix [options] FILE
sidmix --notes=NOTES_FILE [options] FILE
sidmix --version
```

The options are the `sidplayfp` ones SoniqBoom's SID renders pass
(`api/stream.py` `_sid_render_cmd`), with the same meaning:

- `-o<tune>`: the 1-based tune (default: the file's start song).
- `-mo`, `-mn`: MOS6581 / MOS8580 when the file names no model; `-mof`, `-mnf`: always.
- `-nf`: no filter emulation.
- `--fcurve=<0..1>`: the reSIDfp filter curve (default 0.5).
- `--digiboost`: digiboost for the 8580.
- `-f<Hz>`: output rate.
- `-s` / `-m`: stereo / mono (default: stereo for a 2SID / 3SID tune).
- `-t<seconds>`: the length (needed).
- `-fob<seconds>`: a fade over the last seconds of the length (whole seconds, as the CLI reads it: `-fob2.5` fades 2 s).
- `--delay=<cycles>`: the C64 power-on delay (sidplayfp: random; here 0 unless given).

Accepted and ignored: `-w<file>`, `-u<voice>`, `-q`, `-v`, `--residfp`.
Its own options:

- `--every=<seconds>`: a checkpoint every so many seconds (default 1).
- `--nice=<n>`: lower its scheduling priority by n (0–19); the run and its
  branches then yield to other work.

It raises its soft limit of open files to the hard one: the run keeps a pipe
to each checkpoint.

## Protocol

Commands come on standard input, one per line:

- `branch <id> <mask> <frame> <path>`: render the tune from the last
  checkpoint at or before output frame `<frame>`, with only the voices in
  `<mask>` heard (bit v = voice v + 1, three per SID chip), to `<path>` (the
  rest of the line): raw 16-bit little-endian PCM, interleaved, starting at
  that checkpoint's frame.  The branch stops early when `<path>` is removed.
- End of input: the checkpoints and the run end; branches still rendering go
  on to their end.

Events go to standard output, one per line:

- `ready <rate> <channels> <chips> <every>`
- `snap <frame>`: a checkpoint at output frame `<frame>`.
- `end <frame>`: the run is through (`<frame>` frames in all).
- `branch <id> <frame> <pid>`: a branch started at checkpoint `<frame>`.
- `done <id> <frame>`: a branch rendered to the end of the tune (frame
  `<frame>`) and ended.
- `error <id> <message>`: `<id>` is `-` outside a command.  A branch that
  can't go on — an emulation error, or a write that fails (a full disk) —
  ends with an `error <id>` line and exit status 1, never `done` (1.4: until
  1.3 it said `done` at the frame it had reached, and a short mix passed for
  a whole one).

A checkpoint whose process has gone is dropped; a branch asked for its span
starts from the checkpoint before.  Each checkpoint ignores SIGCHLD again
itself (1.3): on macOS a forked process no longer has its exited children
reaped for it although the signal stays ignored, and every finished branch
stayed a zombie until its run ended.

Exit status 0 at the end of input, 1 when the file can't be played, 2 on
usage.

## The tune's notes (`--notes`, 1.5)

`sidmix --notes=NOTES_FILE [the same options] FILE` plays the tune once — no
checkpoints, no commands on stdin — and writes into `NOTES_FILE`, for the
Logic Pro export (`soniqboom/core/daw/sidnotes.py`):

```
notes <rate> <chips> <pal|ntsc>
<frame> <voice> <control> <frequency>      one line per change
end <frames>
```

After every emulation step (2000 CPU cycles, ~2 ms) it reads each chip's
registers (`sidplayfp::getSidStatus`) and writes a line for every voice
(0-based, three per chip) whose control register (bit 0 the gate, bits 4–7
the waveform) or frequency register changed, with the output frame the step
began at.  stdout gets `end <frames>` (or an `error` line, exit status 1).
The notes come from the C64, not from the SID emulation: a developer's build
with `-DSIDMIX_SIDLITE` (libsidplayfp's own SIDLite builder, for a machine
without libresidfp) writes the same notes; it is never the installed sidmix —
its mixes are not reSIDfp's.

## How it plays

`sidmix` configures libsidplayfp in the order the `sidplayfp` CLI does (the
settings first, with no tune: libsidplayfp powers the C64 on with the
settings it had before the call that loads the tune), fills one-second
buffers as the CLI's WAV writer does, mixes the chips with the CLI's own
mixer (`mixer.h`, `mixer.cpp`, from sidplayfp 3.2.3: the chips' stereo
placement, the scaling and the fade's steps) compiled with `-DNDEBUG` as the
CLI is (before 3.2.3 the mixer divided a signed sample by the unsigned
`VOLUME_MAX` in a fade, failing its 16-bit `assert` for every negative
sample), and
keeps the CLI's 32-bit buffer-size arithmetic (`remainingMs * frequency`
wraps while more than ~97.4 s of the tune is left at 44.1 kHz: one buffer
comes out short where about 97.4 s are left, and at each further 97.4 s;
the audio stays continuous).  It
reads no `sidplayfp.ini`: it renders with the CLI's built-in defaults, which
is what SoniqBoom's renders get unless the server's user has such a file.

Checked against the `sidplayfp` 3.2.3 CLI (`--delay=0`), libsidplayfp 3.1.2,
libresidfp 1.3.0:

- every voice heard, a fade included: the CLI's render, sample for sample
  (RMS difference 0.00 on a one-chip, a 2SID and a 3SID tune — libresidfp
  1.3's noise is the same every run; with 1.2's random dither two CLI runs
  of a tune differed by about 1.2);
- voices muted from the start: the CLI's render with the same `-u` options,
  also for a 3SID tune in stereo (`-u2 -u5 -u9`) (`tests/test_sidmix.py`;
  the numbers below were measured with sidplayfp 3.1.0 / libresidfp 1.2.2);
- muted at a checkpoint mid-tune: the voice's waveform is cut there, and
  what the mix has more than the CLI's muted render is not that voice
  (correlation 0.05; without the patch below, 0.98).  For the first ~5 ms
  a click from the cut and the voice's release remain (RMS 650–3000).  Then
  the SID's output settles slowly, below 60 Hz: 0.3–0.6 s after the cut the
  difference was 89–198 RMS (about −45 dBFS) on three tunes, 1–11 above
  60 Hz; from 0.6 s to 3 s 2–4 on two of them, 57 on the third (a 3SID
  tune).  SoniqBoom branches 0.5 s before the frame it plays from
  (`api/voices.py` `_SIDMIX_PREROLL_S`): the click is never heard, and
  what is left of the settling is a low-frequency offset well below
  hearing.
- a fade (`-fob`): the CLI's.
- the Linux (Debian 13, arm64) and macOS builds render the same (RMS
  difference 0.86).

`tests/test_sidmix.py` repeats these checks when `sidmix` and `sidplayfp`
are both installed (`sidmix` on PATH, or `SIDMIX` naming it).

## The patch

libsidplayfp mutes a voice by masking the waveform and gate bits of the
writes to its control register (`sidemu::writeReg`): a mute takes effect at
the voice's next control-register write, which some players make only at the
next note.  `patches/0001-sidemu-mute-at-once.patch` makes `sidemu::voice`
write the voice's last control value again when its mute changes while the
tune plays, so the mute applies at once (unmuted, the bits are back).
Without it a voice muted mid-note sounds on to its next control write —
in some players, the next note (`tests/test_sidmix.py` tells the two
apart).

## Building

```
sh soniqboom/native/sidmix/build.sh DEST_DIR [SOURCE_DIR]
```

`build.sh` builds static libresidfp and libsidplayfp (the release tarballs,
from `SOURCE_DIR` or downloaded, SHA-256 checked; libsidplayfp with
`patches/*.patch`) in a temporary folder and links them into
`DEST_DIR/sidmix`, which then needs no SID library at run time.  The versions
are the ones the `sidplayfp` renderer is built from: `RESIDFP_VERSION`,
`RESIDFP_SHA256`, `LIBSIDPLAYFP_VERSION` and `LIBSIDPLAYFP_SHA256` in the
environment (the Dockerfile's ARGs; `install.sh` reads them from the
Dockerfile), else libresidfp 1.3.0 and libsidplayfp 3.1.2.  Needs a C++17
compiler, make, patch and curl, and uses pkg-config when there is one.  `install.sh` and the Docker image run
it; without `sidmix` a mix renders from the tune's start with `sidplayfp`.

## Licence

GPL-2.0-or-later.  The full text is in [`COPYING`](COPYING) (from the
libsidplayfp release).

- `sidmix.cpp`, `sidcxx11.h` and the patch: Copyright (C) 2026 S.F. Cyris,
  GPL-2.0-or-later.
- `mixer.h`, `mixer.cpp`: from sidplayfp 3.2.3, unchanged.  Copyright
  2011-2025 Leandro Nini, 2007-2010 Antti Lankila, (C) 2000 Simon White;
  GPL-2.0-or-later.
- The binary contains libsidplayfp 3.1.2 and libresidfp 1.3.0
  (GPL-2.0-or-later; their authors are listed in each release's `AUTHORS`),
  with libsidplayfp's hashlib MD5 code (MIT).
