# soundmonrender

Renders a SoundMon module (Brian Postma's SoundMon, also called BP SoundMon:
`BPSM` at byte 26 for version 1.0, `V.2` for 1.1 to 2.1, `V.3` for 2.2) to a
16-bit stereo WAV.  SoniqBoom uses it for SoundMon 1.0 modules only, which
uade doesn't play; uade's original replayers play the later versions.  The
player is a C port of NostalgicPlayer's SoundMon player
(`Source/Agents/Players/SoundMon` at tag `v3.6.0`, commit
`18072a5cb65dc09b99988e07329ed03df4fe08df`) and of the parts of
NostalgicPlayer's mixer it uses.  NostalgicPlayer's player mimics the
original replayers: `SoundMon_v1_0.S` (1.0), `SoundMon_2_0.s` (1.1 - 2.0),
`SoundMon_v2_1.S` (2.1) and `SoundMon_v2_2.s` (2.2).

```
soundmonrender [-r rate] [-m max_seconds] [-f fade_ms] [-s subsong] [-t type] FILE OUT.wav
soundmonrender -i [same options] FILE
soundmonrender --version
```

With either form, `-v VU_FILE` also writes each channel's level, 30 times a
second, as a VUMR v1 file (SoniqBoom's per-channel meter data,
`docs/vu-cache-format.md`): the peak of the channel's mixed sample (sample
value times volume, 0–1 as 0–255) over each 1/30 s of the output (a last
partial window included), and each channel's side: 1 (left) for channels 0
and 3, 2 (right) for 1 and 2, 0 for a channel never heard.

The module's version is identified as NostalgicPlayer identifies it: `BPSM`
is 1.0, `V.3` is 2.2, and a `V.2` module is 2.1 when a track it plays uses
effect E or F, or uses effect 6 more often as a vibrato than as the repeat
count before a jump (1.1 - 2.0's loops), else 1.1 - 2.0.  `-t 10`, `11`,
`21` or `22` plays it as that version instead (a `BPSM` module only as 1.0,
a `V.2` / `V.3` one never as 1.0; exit 2 otherwise).

Sub-songs are found as NostalgicPlayer's position-based duration finds them:
the song starts at position 0 and ends on the tick that reaches a position
it has played before (not while a 1.x repeat loop runs; setting the repeat
count inside a running loop also ends it); a position no earlier sub-song
reached starts the next one.  `-s` (0-based, default 0) picks one.  It plays
until its end — the tick that reports the end is not played — or for `-m`
seconds (default 1800, at most 7200), whose last `-f` milliseconds (default
8000, at most 60000) fade out linearly.  A sub-song still playing at `-m`
is the last one looked for.  `-r` (default 44100, 8000 to 48000) is the
output rate.

The player runs 50 times a second; each tick lasts (int)(rate / 50) frames
(882 at 44100 Hz).  The four channels are mixed as NostalgicPlayer's mixer
mixes them — channels 0 and 3 fully left and 1 and 2 fully right, the mix
shifted up 7 bits and clamped to 32 bits, its down-mixer's volume scaling,
the top 16 bits of the 32-bit result — but what is heard follows Paula as
uade emulates it (uade 3.05 as SoniqBoom runs it, `--filter=A1200
--panning=0`: the engine of the later SoundMon versions), instead of
NostalgicPlayer's mixer:

- a channel plays at the exact rate of its period, 3546895 / period samples
  a second; NostalgicPlayer truncates the rate to whole Hz and its step to
  1/2048 of a sample, which plays notes up to 0.2 % flat and drifts their
  phase against uade's.  A period under 113.5 plays as 113.5 — two samples a
  PAL line of 227 colour clocks, one DMA word a line: uade's pitch for it,
  though not its timbre (see Validation; NostalgicPlayer: 113, 0.44 %
  sharp);
- each frame is the channel's output averaged over the frame's time — the
  sample values Paula holds, weighted by how long each is heard (UAE's
  default resampling); NostalgicPlayer takes the sample at or before the
  frame, which folds the images above the Nyquist frequency into the band
  (2–8 dB more energy above 8 kHz than uade);
- the volume the player writes keeps its low 7 bits, as AUDxVOL does, bit 6
  meaning full volume (65–127 and 192–255 play at 64, 128–191 at their low
  6 bits); NostalgicPlayer plays every value above 64 at 64.  A 2.2 synth
  sound's envelope can compute such values (`antidust.bp3` does, for six
  ticks);
- a sample's length is in words, as AUDxLEN takes it: up to 128 KiB;
  NostalgicPlayer keeps the length in bytes in 16 bits, so a sample from
  64 KiB on wraps (a shorter sample keeps NostalgicPlayer's 16-bit loop
  length, so it plays as there whatever its loop says);
- the Amiga LED filter, while the module has it on, is uade's A1200 model:
  three one-pole low-passes at 7000 Hz (their coefficient corrected for the
  bilinear transform), always running, heard while the LED is on;
  NostalgicPlayer's is a 2-pole Butterworth at 3275 Hz (12–50 dB lower than
  uade's above 8 kHz).

The WAV is written as it renders (a 44-byte header first, its sizes patched
at the end), flushed every 0.1 s of audio, so a reader can follow it.  `-i`
plays the sub-song the same way without writing it and prints `seconds=`
(the length a render with the same options has), `title=` (the module name,
Latin-1 decoded as UTF-8, control characters as spaces, trailing spaces
dropped), `format=` (`SoundMon 1.0`, `SoundMon 1.1 - 2.0`, `SoundMon 2.1` or
`SoundMon 2.2`), `subsongs=`, `positions=` and `channels=4`.  Exit status 0
with audio written, 1 on a file that isn't a SoundMon module (under 512
bytes, or no mark), a damaged one, a sub-song it hasn't, one with nothing to
play, or a failed write (a partial WAV may be left), 2 on usage (also a `-t`
type the module's mark rules out).  A file over 32 MiB is not read.

A module is damaged where NostalgicPlayer fails to load it: a short read of
the header, the instruments, the positions, the tracks, the wave tables or
the sample data, or no positions.  Where NostalgicPlayer fails while it
plays (an exception), soundmonrender does this instead:

- a position whose track number is 0 or past the last track: an empty row;
- a 1.x jump (effect 7) to a position past the end: position 0, as 2.x's
  jump does;
- a sample whose loop starts past its end, a synth sound whose wave table
  is past the module's tables or whose length is 0: the channel is muted;
- a synth effect that writes past the wave tables: the write is dropped;
  one that reads past the sample data after them: 0.

## Validation

uade plays `V.2` modules with the original 2.0 replayer and `V.3` modules
with the 2.2 one, so those versions were compared with uade 3.05
(`--filter=A1200 --panning=0`, as SoniqBoom runs it).  Built with
`-DSM_TRACE`, soundmonrender prints each tick's period, volume and sample
start per channel to stderr; uade's `--write-audio` dump has every Paula
register write.  On four `V.2` modules played as 1.1 - 2.0 (`yes.bp`,
`commando - hiscore.bp`, `Bach.bp`, `Bagitman Intro.bp`: 15,796 ticks) and a
`V.3` module as 2.2 (`antidust.bp3`: 2,874 ticks), every channel's period
and volume after every tick equal uade's, and every sample start comes with
a uade length write of the same length in the same tick; the songs end
within one tick of uade's end (2.2's replayer doesn't report one).  The 1.0
sample (`reaching for the sky.bp`, 7,515 ticks) played as 1.0 matches uade's
2.0 replayer on a copy marked `V.2` the same way: it uses only effects 0, 1
and 2, which 1.0 and 1.1 - 2.0 play alike, and both versions play only the
loop of a looped sample.  The
output stage was measured against uade's on synthesized modules (a looped
noise sample and a square, LED off and on): with the LED off the energy in
each 1 kHz band from 0 to 22 kHz is uade's within 0.03 dB at periods 428 and
214 and within 0.43 dB at periods 151 to 113; with the LED on the filter's
response is uade's within 0.1 dB in every band; sample for sample the
renders correlate with uade's at 0.98–0.999, depending on where between two
output samples uade's later start falls (NostalgicPlayer's mixing:
0.91–0.97).  On real music — `yes.bp` and `commando - hiscore.bp`
as 1.1 - 2.0, `antidust.bp3` as 2.2, 2 to 38 s — every 1 kHz band's share
of the energy is uade's within 0.27 dB, and the share above 8 kHz within
0.05 dB (NostalgicPlayer's mixing: up to 5 dB per band, 2.2–2.5 dB more
above 8 kHz).  Two differences remain: uade's emulated CPU writes each
register at its own moment in the tick, NostalgicPlayer's model at the tick
start (a phase difference); and a period under 113.5 plays with uade's
pitch but not its timbre: uade plays each byte at the shorter period and
holds one a period longer whenever the next DMA word isn't there yet, where
soundmonrender plays the period as 113.5 (at period 90: up to 5.5 dB apart
per band, a sample correlation of 0.66).  NostalgicPlayer's identification plays all four `V.2` modules as
2.1, which uade's 2.0 replayer doesn't (`commando - hiscore.bp` uses effect
F): SoniqBoom keeps them on uade.

## Building

`build.sh DEST_DIR` compiles `soundmonrender.c` (C99, libc and libm only)
with `${CC:-cc} -O2 -std=c99 -ffp-contract=off` and installs
`DEST_DIR/soundmonrender`; nothing is downloaded.  `LICENSE_DIR=dir build.sh
DEST_DIR` also copies NostalgicPlayer's licence to
`dir/NostalgicPlayer-LICENSE`.

## Licences

- `soundmonrender.c`: AGPL-3.0-or-later (SoniqBoom); its playback code is
  ported from [NostalgicPlayer](https://github.com/neumatho/NostalgicPlayer):
  MIT, © 2023 Thomas Neumann (`NostalgicPlayer-LICENSE`).
