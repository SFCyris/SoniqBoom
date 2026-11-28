# sidwasm — WebAssembly SID engine

Source for `soniqboom/frontend/js/vendor/sidwasm.js` and
`soniqboom/frontend/js/vendor/sidwasm.wasm`, the in-browser C64 SID renderer
used by `frontend/js/vu-sid-worker.js` (per-voice VU and audio rendering).

The engine is libsidplayfp 3.1.2 with the reSIDfp emulation of libresidfp
1.3.0 (two small patches to libresidfp), and a C wrapper (`sidwasm.cpp`),
compiled to WebAssembly with Emscripten. Both libraries are linked
statically; libsidplayfp is configured against the patched libresidfp.

## Licence

GPL-2.0-or-later. The full licence text is in [`COPYING`](COPYING) (copied
from the libsidplayfp release; libresidfp ships the same text).

libsidplayfp copyright holders, as listed in the release's `AUTHORS.md`:

- Copyright (c) 2000 Simon White
- Copyright (c) 2007-2010 Antti Lankila
- Copyright (c) 2010-2026 Leandro Nini

libresidfp (reSIDfp), as its source files list them:

- Copyright 2011-2026 Leandro Nini
- Copyright 2007-2010 Antti Lankila
- Copyright 1999, 2004, 2010 Dag Lem
- Copyright 2018 VICE Project

libresidfp's `AUTHORS` names Dag Lem (the emulation engine), Antti S. Lankila
(distortion simulation, combined waveforms), Ken Händel (the Java conversion)
and Leandro Nini (the port back to C++, merge with reSID 1.0, further
improvements).

Contributed or derived work credited in libsidplayfp's `AUTHORS.md`: Dag Lem
(reSID), Michael Schwendt (SidTune, MD5), Simon White, Antti Lankila, Leandro
Nini, LaLa (stilview), André Fachat (reloc65), Jarno Paananen, Thibaut Varene,
LouD, Mihály Horváth (crSID, the base of the sidlite engine); VIC-II, CIA and
CPU-port emulation based on VICE; CIA SDR and interrupt handling based on the
Denise emulator; COMPUTE!'s Sidplayer by Craig Chamberlain and Harry Bratt.

libsidplayfp includes the hashlib MD5 code, MIT licence, Copyright (c) 2025
Cra3z; its licence text is in [`hashlib-LICENSE`](hashlib-LICENSE) (copied from
the libsidplayfp release, `src/libs/hashlib/LICENSE`).

`sidwasm.cpp` and the patches in `patches/` are distributed under the same
licence (GPL-2.0-or-later). The patches were written for SoniqBoom (first on
2026-10-07 for libsidplayfp 2.16.1's built-in reSIDfp, made again on
2026-11-27 for libresidfp 1.3.0); each patch file starts with a note of the
change, and each file they modify carries a dated modification notice.

`sidwasm.js` and `sidwasm.wasm` also contain the Emscripten runtime (MIT /
University of Illinois-NCSA) with musl libc (MIT) and LLVM libc++, libc++abi
and compiler-rt (Apache-2.0 WITH LLVM-exception), compiled in by Emscripten.

## Contents

| File | Description |
|---|---|
| `sidwasm.cpp` | C API exported to JavaScript (`sid_load`, `sid_chips`, `sid_render`, `sid_render_vu`, `sid_render_audio_vu`, `sid_mute`, `sid_set_model`, `sid_set_sampling`, `sid_set_power_delay`, `sid_reg`, `sid_is_playing`, `sid_cur_song`, `sid_songs`, `sid_time_ms`, `sid_error`). The header comment documents each function. |
| `patches/0001-residfp-per-voice-vu-tap.patch` | Adds the globals `sb_vu_tap` (off by default) and `sb_vu_peak[9]` to libresidfp. Each `SID` takes the lowest free of three tap slots when it is made (libsidplayfp makes a tune's first, second and third chip in that order), and while the tap is on, `Filter::clock()` records the maximum of `\|voice[i].output()\|` (before the filter) of the chip's three voices in `sb_vu_peak[3 * slot + i]`. It takes the values the filter reads anyway: `output()` also clocks the waveform generator's output stage, so a second call per cycle would change the emulation (the tap of the libsidplayfp 2.16.1 build did that). With the tap on the audio is the same as with it off. |
| `patches/0002-residfp-sequential-filter-tables.patch` | Builds the 6581/8580 filter lookup tables one after another instead of in parallel `std::thread`s (the build has no threads). |
| `banner.js` | Copyright, licence and source notice placed at the top of `sidwasm.js`. |
| `build.sh` | Reproducible build script (below). |
| `COPYING` | GNU General Public License, version 2. |
| `hashlib-LICENSE` | The MIT licence of libsidplayfp's hashlib MD5 code. |

## Behaviour

- One tune is loaded at a time; `sid_load` builds a new engine for each
  tune. The engine is set up as the sidplayfp 3.2 command-line player sets it
  up by default: PAL, MOS6526 CIA, a MOS6581 SID unless the tune names its
  model (or `sid_set_model` forces one), no ROMs, filter on, its reSIDfp
  settings; the power-on delay is 0 unless `sid_set_power_delay` says
  otherwise.
- Audio is mono, 16-bit, 44100 Hz. A one-chip tune's samples are the chip's
  output, as `sidplayfp -m -f44100` writes them (with the same power-on delay
  and sampling method; sidplayfp itself drops some 100–150 samples where
  ~97.4 s of a longer render are left — one short buffer, from its 32-bit
  buffer-size arithmetic — this engine does not). A 2SID / 3SID tune's samples are sidplayfp's mono mix
  of its chips (their sum divided by √2 or √3), clamped to 16 bits. For a
  tune the library stores as 2SID / 3SID the server renders stereo audio and
  refuses a browser upload, so the browser uses this engine for the per-voice
  meter of those tunes only.
- The per-voice peaks are 3 per chip: `sid_render_vu` and
  `sid_render_audio_vu` write `3 * sid_chips()` floats per frame (chip 0's
  voices, then chip 1's, then chip 2's); for a one-chip tune that is the 3 they
  always wrote.
- `sid_mute(v, on)` takes any chip's voice (`3 * chip + voice`); `sid_reg(n)`
  any chip's register (`32 * chip + register`).

## Upstream source

- libresidfp 1.3.0:
  <https://github.com/libsidplayfp/libresidfp/releases/download/v1.3.0/libresidfp-1.3.0.tar.gz>,
  SHA-256 `6de8880dcfc11b993107f71b538262f08ae07fd0e595297ce776f641b5435b38`
- libsidplayfp 3.1.2:
  <https://github.com/libsidplayfp/libsidplayfp/releases/download/v3.1.2/libsidplayfp-3.1.2.tar.gz>,
  SHA-256 `6d16c20e523ac4d3e385531dafe247a830b59bcb4eb73a557f15cf4e7ae6da84`

The libsidplayfp release tarball contains the pre-generated `src/psiddrv.bin`,
`src/poweron.bin`, `src/sidtune/sidplayer1.bin` and
`src/sidtune/sidplayer2.bin`; the build uses them as shipped.

## Toolchain

Docker image `emscripten/emsdk:6.0.11`, pinned by digest:

```
emscripten/emsdk:6.0.11@sha256:cdefec943f04fd4b2b2fe23b0a1a346be9fc560ef5784a83faa27dd351381372
```

Compiler and linker flags:

- libraries and wrapper: `-O2 -msimd128`
- libresidfp configure: `--disable-shared --enable-static --disable-tests
  --with-simd=none`
- libsidplayfp configure: `--disable-shared --enable-static --disable-tests
  --without-exsid --without-usbsid`, with `RESIDFP_CFLAGS` / `RESIDFP_LIBS`
  set to what the installed `libresidfp.pc` gives (the image has no
  pkg-config; configure's `PKG_CHECK_MODULES` takes the two as given)
- both built with empty `PTHREAD_CFLAGS` / `PTHREAD_LIBS`
- link: the wrapper with `libsidplayfp.a` and `libresidfp.a`,
  `-sMODULARIZE=1 -sEXPORT_NAME=createSidModule
  -sENVIRONMENT=web,worker,node -sALLOW_MEMORY_GROWTH=1 --extern-pre-js banner.js`, the exported
  functions listed above plus `_malloc` and `_free`, and the runtime methods
  `ccall`, `cwrap`, `getValue`, `setValue`, `UTF8ToString`, `HEAPU8`,
  `HEAP16`, `HEAPF32`

The output uses WebAssembly SIMD (fixed-width, 128-bit). The shipped files
were built on linux/arm64 and have these SHA-256 hashes:

```
932c51d378b9d921ba63e7da198d092a616d0b07d30f093598661a05e874536e  sidwasm.js
0f8b6403f339b31de4c8846efdf3691980cd4999891d8e0b370ce884349aed0e  sidwasm.wasm
```

## Rebuilding

Requires Docker. From the repository root:

```
bash soniqboom/native/sidwasm/build.sh
```

This downloads the libresidfp and libsidplayfp tarballs inside the container,
checks their SHA-256, applies `patches/*.patch` to libresidfp, builds both
libraries and the wrapper, and writes `sidwasm.js` and `sidwasm.wasm` to
`soniqboom/frontend/js/vendor/`. An output directory can be given as the first
argument. Two environment variables are read: `SIDWASM_ENVIRONMENT` (the
`-sENVIRONMENT` value, default `web,worker,node`) and `SIDWASM_JOBS` (parallel
make jobs in the container, default 4). The script prints the Emscripten
version, the build platform, the libresidfp and libsidplayfp versions and
SHA-256s, the environment value and the SHA-256 of both outputs.

After replacing the vendor files, bump `WASM_V` in
`soniqboom/frontend/js/vu-sid-worker.js` and `SHELL_VERSION` in
`soniqboom/frontend/sw.js` (and the `vu-sid-worker.js?v=` of the worker URL in
`app.js` and `sid-wasm-player.js` when the worker changes).
