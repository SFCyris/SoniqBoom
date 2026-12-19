# syntax=docker/dockerfile:1
# SPDX-FileCopyrightText: 2026 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# SoniqBoom — self-hosted music server.  https://github.com/SFCyris/SoniqBoom
# One image, every format: chiptune · tracker · SID · MIDI · lossless · DSD.
#
# Multi-stage: a `builder` stage carries the full toolchain and compiles/fetches
# the renderers that aren't in Debian's apt archive, or not in the version
# SoniqBoom needs (psgplay, sc68, uade123, libgme, the sidplayfp chain, and
# libopenmpt / openmpt123, AdPlug / adplay, lhasa and FluidSynth in stages of
# their own; zxtune123 is a prebuilt fetch)
# AND pre-builds the vendored StSound (.ym) / HivelyTracker (.hvl) engines.
# The final runtime stage copies only the results,
# so it ships NO compiler — smaller, immutable, and quick to start.  Build on a
# machine of the target CPU: cross-building the source-compiled players under
# emulation can fail (DEPLOY.md, "Does my CPU (ARM vs AMD/Intel) matter?").
# The release workflow builds each architecture on its own runner.

# ════════════════════════ Stage 1a: libopenmpt / openmpt123 ════════════════════════
# Tracker modules (MOD, XM, S3M, IT, … and Face The Music, which libopenmpt
# reads from 0.8 on; Debian 13 ships 0.7.13).  Built from the upstream release
# tarball in its own stage, so it compiles alongside the builder stage below,
# which copies the results into /out.  Same libraries as Debian's package:
# libopenmpt with zlib, mpg123, ogg, vorbis and vorbisfile; openmpt123 with
# libsndfile (its WAV writer on Linux), FLAC, PortAudio and PulseAudio.
# libopenmpt goes to /usr/local/lib/<multiarch>, which the dynamic linker
# searches before /usr/lib/<multiarch>, where Debian's libopenmpt.so.0 stays
# installed for ffmpeg (libavformat depends on it), so openmpt123, ffmpeg and
# the server's ctypes load all use this build (the runtime gate checks it).
# Compiled with Debian's hardening flags (dpkg-buildflags, hardening=+all: stack
# protector, FORTIFY_SOURCE, full RELRO / BIND_NOW, as Debian's package has), and
# stripped (the autotools default -g leaves libopenmpt at ~90 MB).  Licence texts:
# libopenmpt's own, its mpt library's, and the attribution of the TinyFFT code
# compiled in (soundlib/TinyFFT.cpp, Ryuhei Mori, BSD-2-Clause).
FROM python:3.12-slim-trixie AS openmpt
ARG ALLOW_MISSING_RENDERERS=0
ENV DEBIAN_FRONTEND=noninteractive
ARG LIBOPENMPT_VERSION=0.8.10
ARG LIBOPENMPT_SHA256=976d259288c40cd285771f77d09eff3d02514511d5677ecfcfb53be5013317e2
RUN set -eux; \
    apt-get update && apt-get install -y --no-install-recommends \
        build-essential ca-certificates curl pkg-config \
        zlib1g-dev libmpg123-dev libogg-dev libvorbis-dev \
        libsndfile1-dev libflac-dev portaudio19-dev libpulse-dev; \
    rm -rf /var/lib/apt/lists/*; \
    MA="$(gcc -dumpmachine)"; \
    mkdir -p /out/bin "/out/lib/$MA" /out/share/doc/third-party; \
    ( curl -sfL --max-time 300 \
        "https://lib.openmpt.org/files/libopenmpt/src/libopenmpt-${LIBOPENMPT_VERSION}+release.autotools.tar.gz" \
        -o /tmp/libopenmpt.tar.gz \
      && echo "$LIBOPENMPT_SHA256  /tmp/libopenmpt.tar.gz" | sha256sum -c - \
      && mkdir -p /tmp/libopenmpt && tar xzf /tmp/libopenmpt.tar.gz -C /tmp/libopenmpt --strip-components=1 \
      && cd /tmp/libopenmpt \
      && eval "$(DEB_BUILD_MAINT_OPTIONS=hardening=+all dpkg-buildflags --export=sh)" \
      && ./configure --prefix=/usr/local --libdir="/usr/local/lib/$MA" --disable-static \
           --disable-examples --disable-tests --disable-doxygen-doc \
           --with-zlib --with-mpg123 --with-ogg --with-vorbis --with-vorbisfile \
           --with-sndfile --with-flac --with-portaudio --with-pulseaudio \
           --without-portaudiocpp --without-sdl2 \
      && { make -j"$(nproc)" || make -j"$(nproc)" || make -j1; } \
      && make install \
      && install -m0755 /usr/local/bin/openmpt123 /out/bin/openmpt123 \
      && cp -a "/usr/local/lib/$MA"/libopenmpt.so* "/out/lib/$MA/" \
      && strip --strip-unneeded /out/bin/openmpt123 "/out/lib/$MA"/libopenmpt.so.0.* \
      && mkdir -p /out/share/doc/third-party/libopenmpt \
      && cp LICENSE README.md /out/share/doc/third-party/libopenmpt/ \
      && cp src/mpt/LICENSE.BSD-3-Clause.txt src/mpt/LICENSE.BSL-1.0.txt \
            /out/share/doc/third-party/libopenmpt/ \
      && sed -n '1,/\*\//p' soundlib/TinyFFT.cpp > /out/share/doc/third-party/libopenmpt/TinyFFT-NOTICE \
      && grep -q "BSD 2-clause" /out/share/doc/third-party/libopenmpt/TinyFFT-NOTICE ) \
      || { echo "NOTE: libopenmpt build failed — tracker modules disabled." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
    rm -rf /tmp/libopenmpt /tmp/libopenmpt.tar.gz

# ═══════════════════════ Stage 1b: AdPlug / adplay / oplvoices ═══════════════════════
# AdLib / OPL FM formats.  AdPlug (libadplug, LGPL-2.1-or-later, with its
# Nuked OPL3 core) and its player adplay (GPL-2.0-or-later) are built from the
# upstream release tarballs: Debian 13 ships AdPlug 2.3.3 / adplay 1.8.1, whose
# Westwood ADL player never ends a tune that loops (AdPlug 2.4 has ScummVM's
# ADL player); 2.4 / 1.9 are the versions install.sh gets from Homebrew on
# macOS.  libadplug is a shared library (/usr/local/lib/libadplug-<version>.so.0)
# linked against Debian's libbinio (1.5; AdPlug 2.4 needs 1.4 or newer — the
# runtime installs libbinio1v5).  Compiled with Debian's hardening flags
# (dpkg-buildflags, hardening=+all), as Debian's packages are.  adplay keeps only its file writers (disk, raw)
# and the null output SoniqBoom uses — no sound-card drivers, so no SDL / ALSA
# at run time.  oplvoices (soniqboom/native/oplvoices, AGPL-3.0-or-later; the
# per-channel meters and the voice mixer of AdLib tunes) is built here against
# the same libadplug, so Voices and the render play through the same player.
# The builder gate requires adplay and oplvoices (without oplvoices AdLib
# tunes would still play, with the spectrum meter and no voice mixer).
FROM python:3.12-slim-trixie AS adplug
ARG ALLOW_MISSING_RENDERERS=0
ENV DEBIAN_FRONTEND=noninteractive
ARG ADPLUG_VERSION=2.4
ARG ADPLUG_SHA256=de18463bf7c0cb639a3228ad47e69eb7f78a5a197802d325f3a5ed7e1c56d57f
ARG ADPLAY_VERSION=1.9
ARG ADPLAY_SHA256=949b2618092a3aae5c278a98dfa3231130ef35a791b3afcaa0ebe45443ce82c8
COPY soniqboom/native/oplvoices /src/native/oplvoices
RUN set -eux; \
    apt-get update && apt-get install -y --no-install-recommends \
        build-essential ca-certificates curl bzip2 pkg-config libbinio-dev; \
    rm -rf /var/lib/apt/lists/*; \
    mkdir -p /out/bin /out/lib /out/share/doc/third-party/adplug /out/share/doc/third-party/adplay; \
    eval "$(DEB_BUILD_MAINT_OPTIONS=hardening=+all dpkg-buildflags --export=sh)"; \
    ( curl -sfL --max-time 300 \
        "https://github.com/adplug/adplug/releases/download/adplug-${ADPLUG_VERSION}/adplug-${ADPLUG_VERSION}.tar.bz2" \
        -o /tmp/adplug.tar.bz2 \
      && echo "$ADPLUG_SHA256  /tmp/adplug.tar.bz2" | sha256sum -c - \
      && mkdir -p /tmp/adplug && tar xjf /tmp/adplug.tar.bz2 -C /tmp/adplug --strip-components=1 \
      && ( cd /tmp/adplug && ./configure --prefix=/usr/local --disable-static \
           && { make -j"$(nproc)" || make -j"$(nproc)" || make -j1; } && make install ) \
      && ldconfig \
      && curl -sfL --max-time 300 \
        "https://github.com/adplug/adplay-unix/releases/download/v${ADPLAY_VERSION}/adplay-${ADPLAY_VERSION}.tar.bz2" \
        -o /tmp/adplay.tar.bz2 \
      && echo "$ADPLAY_SHA256  /tmp/adplay.tar.bz2" | sha256sum -c - \
      && mkdir -p /tmp/adplay && tar xjf /tmp/adplay.tar.bz2 -C /tmp/adplay --strip-components=1 \
      && ( cd /tmp/adplay && PKG_CONFIG_PATH=/usr/local/lib/pkgconfig \
           ./configure --prefix=/usr/local --disable-output-oss --disable-output-esound \
             --disable-output-qsa --disable-output-sdl --disable-output-alsa --disable-output-ao \
           && { make -j"$(nproc)" || make -j1; } ) \
      && install -m0755 /tmp/adplay/src/adplay /out/bin/adplay \
      && cp -a /usr/local/lib/libadplug-*.so.* /out/lib/ \
      && strip --strip-unneeded /out/bin/adplay /out/lib/libadplug-*.so.*.* \
      && cp /tmp/adplug/COPYING /tmp/adplug/AUTHORS /tmp/adplug/README /out/share/doc/third-party/adplug/ \
      && cp /tmp/adplay/COPYING /tmp/adplay/AUTHORS /tmp/adplay/README /out/share/doc/third-party/adplay/ \
      && /out/bin/adplay --version ) \
      || { echo "NOTE: AdPlug / adplay build failed — AdLib / OPL formats disabled." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
    if [ -x /out/bin/adplay ]; then \
      export PKG_CONFIG_PATH=/usr/local/lib/pkgconfig; \
      ADPLUG_CFLAGS="$(pkg-config --cflags adplug) $CPPFLAGS $CXXFLAGS" \
      ADPLUG_LIBS="$(pkg-config --libs adplug) $LDFLAGS" \
        sh /src/native/oplvoices/build.sh /out/bin \
        || { echo "NOTE: oplvoices build failed — AdLib tunes play without per-channel meters." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
      strip --strip-unneeded /out/bin/oplvoices 2>/dev/null || true; \
    fi; \
    rm -rf /tmp/adplug /tmp/adplug.tar.bz2 /tmp/adplay /tmp/adplay.tar.bz2

# ═══════════════════════════════ Stage 1c: lhasa ═══════════════════════════════
# The reference ``lha`` program (lhasa, ISC): the last resort for an LHA archive
# packed with a method SoniqBoom's own readers don't decode (-lh2-, -lh3-,
# PMarc, LHark).  Built from the upstream release (Debian 13 ships 0.4.0; 0.6.0
# fixes a read overflow in the -pm2- decoder and extracts the Aminet archives
# with empty-named entries 0.4.0 extracted only in part), with liblhasa linked
# in statically, so only ``lha`` ships.  Debian's hardening flags.
FROM python:3.12-slim-trixie AS lhasa
ARG ALLOW_MISSING_RENDERERS=0
ENV DEBIAN_FRONTEND=noninteractive
ARG LHASA_VERSION=0.6.0
ARG LHASA_SHA256=9840154367f73e9d9c3196f944a121ab4d398d84e921c8fe8fca8a931274aed7
RUN set -eux; \
    apt-get update && apt-get install -y --no-install-recommends \
        build-essential ca-certificates curl; \
    rm -rf /var/lib/apt/lists/*; \
    mkdir -p /out/bin /out/share/doc/third-party/lhasa; \
    eval "$(DEB_BUILD_MAINT_OPTIONS=hardening=+all dpkg-buildflags --export=sh)"; \
    ( curl -sfL --max-time 300 \
        "https://github.com/fragglet/lhasa/releases/download/v${LHASA_VERSION}/lhasa-${LHASA_VERSION}.tar.gz" \
        -o /tmp/lhasa.tar.gz \
      && echo "$LHASA_SHA256  /tmp/lhasa.tar.gz" | sha256sum -c - \
      && mkdir -p /tmp/lhasa && tar xzf /tmp/lhasa.tar.gz -C /tmp/lhasa --strip-components=1 \
      && ( cd /tmp/lhasa && ./configure --prefix=/usr/local --disable-shared \
           && { make -j"$(nproc)" || make -j1; } ) \
      && { /tmp/lhasa/src/lha 2>&1 | grep -q "Lhasa v${LHASA_VERSION} "; } \
      && install -m0755 /tmp/lhasa/src/lha /out/bin/lha \
      && strip --strip-unneeded /out/bin/lha \
      && cp /tmp/lhasa/COPYING.md /tmp/lhasa/AUTHORS /out/share/doc/third-party/lhasa/ ) \
      || { echo "NOTE: lhasa build failed — LHA archives the built-in readers can't decode don't open." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
    rm -rf /tmp/lhasa /tmp/lhasa.tar.gz

# ═══════════════════════════════ Stage 1d: FluidSynth ═══════════════════════════════
# MIDI on a SoundFont (FluidSynth, LGPL-2.1-or-later).  Built from the upstream
# release (Debian 13 ships 2.4.4; 2.6 has the Dattorro reverb, higher-order
# sinc interpolation and the sample fine-tune fix — what install.sh gets from
# Homebrew on macOS — and 2.6.4 fixes SoundFont / MIDI file parser over-reads).
# Its compile-time math library GCE-Math (gcem, Apache-2.0; a git submodule the
# release archive leaves empty) is fetched at the revision and SHA-256 the
# FluidSynth release pins (cmake_admin/FindGCEM.cmake).  Only the file writer
# (libsndfile, for ``-T wav``) and OpenMP are on: no sound-card, D-Bus,
# systemd, LADSPA, network or readline support, and not the optional
# Signalsmith reverb / limiter (another submodule).  libfluidsynth is a shared
# library (/usr/local/lib/libfluidsynth.so.3); Debian's hardening flags.
FROM python:3.12-slim-trixie AS fluidsynth
ARG ALLOW_MISSING_RENDERERS=0
ENV DEBIAN_FRONTEND=noninteractive
ARG FLUIDSYNTH_VERSION=2.6.4
ARG FLUIDSYNTH_SHA256=ee31ce876b17ab2d0e65f8f53269e99994e9b0621bf870dfdd1d2da750a10f9f
ARG GCEM_COMMIT=012ae73c6d0a2cb09ffe86475f5c6fba3926e200
ARG GCEM_SHA256=28159274c54e9640354852e172d10d88eb159f4e7f2fea42edbcd20105ed3526
RUN set -eux; \
    apt-get update && apt-get install -y --no-install-recommends \
        build-essential ca-certificates curl cmake pkg-config libsndfile1-dev; \
    rm -rf /var/lib/apt/lists/*; \
    mkdir -p /out/bin /out/lib /out/share/doc/third-party/fluidsynth /out/share/doc/third-party/gcem; \
    eval "$(DEB_BUILD_MAINT_OPTIONS=hardening=+all dpkg-buildflags --export=sh)"; \
    export CFLAGS="$CFLAGS $CPPFLAGS" CXXFLAGS="$CXXFLAGS $CPPFLAGS"; \
    ( curl -sfL --max-time 300 \
        "https://github.com/FluidSynth/fluidsynth/archive/refs/tags/v${FLUIDSYNTH_VERSION}.tar.gz" \
        -o /tmp/fluidsynth.tar.gz \
      && echo "$FLUIDSYNTH_SHA256  /tmp/fluidsynth.tar.gz" | sha256sum -c - \
      && curl -sfL --max-time 300 "https://github.com/kthohr/gcem/archive/${GCEM_COMMIT}.zip" -o /tmp/gcem.zip \
      && echo "$GCEM_SHA256  /tmp/gcem.zip" | sha256sum -c - \
      && mkdir -p /tmp/fluidsynth && tar xzf /tmp/fluidsynth.tar.gz -C /tmp/fluidsynth --strip-components=1 \
      && grep -q "GCEM_REVISION \"${GCEM_COMMIT}\"" /tmp/fluidsynth/cmake_admin/FindGCEM.cmake \
      && python3 -I -m zipfile -e /tmp/gcem.zip /tmp/ \
      && cmake -S /tmp/fluidsynth -B /tmp/fluidsynth/build -DCMAKE_BUILD_TYPE=Release \
           -DCMAKE_INSTALL_PREFIX=/usr/local -DCMAKE_INSTALL_LIBDIR=lib \
           -DGCEM_INCLUDE_DIR="/tmp/gcem-${GCEM_COMMIT}/include" \
           -Denable-libsndfile=on -Denable-aufile=on -Denable-openmp=on \
           -Denable-alsa=off -Denable-jack=off -Denable-pulseaudio=off -Denable-pipewire=off \
           -Denable-sdl3=off -Denable-oss=off -Denable-portaudio=off -Denable-midishare=off \
           -Denable-dbus=off -Denable-systemd=off -Denable-readline=off -Denable-ladspa=off \
           -Denable-network=off -Denable-signalsmith=off \
      && { cmake --build /tmp/fluidsynth/build -j"$(nproc)" || cmake --build /tmp/fluidsynth/build -j1; } \
      && cmake --install /tmp/fluidsynth/build \
      && ldconfig \
      && install -m0755 /usr/local/bin/fluidsynth /out/bin/fluidsynth \
      && cp -a /usr/local/lib/libfluidsynth.so.* /out/lib/ \
      && strip --strip-unneeded /out/bin/fluidsynth /out/lib/libfluidsynth.so.*.* \
      && cp /tmp/fluidsynth/LICENSE /tmp/fluidsynth/AUTHORS /tmp/fluidsynth/THANKS \
            /out/share/doc/third-party/fluidsynth/ \
      && cp "/tmp/gcem-${GCEM_COMMIT}/LICENSE" "/tmp/gcem-${GCEM_COMMIT}/NOTICE.txt" \
            /out/share/doc/third-party/gcem/ \
      && /out/bin/fluidsynth --version ) \
      || { echo "NOTE: FluidSynth build failed — MIDI on a SoundFont doesn't play." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
    rm -rf /tmp/fluidsynth /tmp/fluidsynth.tar.gz /tmp/gcem.zip /tmp/gcem-*

# ═══════════════════════════════ Stage 1: builder ═══════════════════════════════
FROM python:3.12-slim-trixie AS builder
ARG ALLOW_MISSING_RENDERERS=0
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential git ca-certificates curl cmake \
        autoconf automake libtool pkg-config zlib1g-dev unzip \
        libsdl1.2-compat-dev libasound2-dev libjack-jackd2-dev \
    && rm -rf /var/lib/apt/lists/*
# (unzip: the GoatTracker / SunVox Library release archives; SDL 1.2's headers
# for gt2reloc, which links no SDL; ALSA / JACK headers for the SunVox Library)
# /out/bin  → binaries copied onto the final image's PATH
# /out/sc68 → sc68 `make install` DESTDIR (staged /usr/local tree). Pre-create
#             both so a best-effort renderer failure still leaves a copyable dir.
# Pre-create every /out subtree the runtime stage COPYs from — including
# sc68's share dir — so a SLIM build (which skips sc68/uade) still has empty
# dirs to copy and the runtime COPYs don't fail on a missing source path.
# /out/share/doc/third-party/<name> → licence and copyright files of each
# component built or downloaded below (ends up in /usr/local/share/doc/third-party).
RUN mkdir -p /out/bin /out/lib /out/share /out/share/doc/third-party \
    /out/sc68/usr/local/bin /out/sc68/usr/local/lib /out/sc68/usr/local/share

# SLIM=1 skips the two heavy source-compiled renderers (uade123's Amiga
# "exotica" family and sc68's native .sc68 disks) for a smaller, faster-building
# image aimed at low-RAM boxes that only want the mainstream + common retro
# formats; AHX plays through uade123, so it is left out too.  Everything else —
# SID, MIDI, trackers, HivelyTracker, YM/SNDH, console chiptune, PSF, AdLib, all
# modern codecs — still ships.
ARG SLIM=0

# YM (.ym) + HVL (.hvl): pre-build the vendored engines the app would otherwise
# compile on first play — same compile commands as api/stream.py's _build_*.
# Only the native/ sources are needed, so this layer caches independently of app code.
COPY soniqboom/native /src/native
RUN set -eux; \
    ( cc  -O2 -w /src/native/hvl/hvl2wav.c /src/native/hvl/replay.c -o /out/bin/hvl2wav -lm ) \
      || { echo "NOTE: hvl2wav pre-build failed — .hvl falls back to a runtime build (needs a compiler)." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
    ( c++ -O2 -w -o /out/bin/ym2wav \
          /src/native/stsound/Ym2Wav/Ym2Wav.cpp \
          /src/native/stsound/StSoundLibrary/*.cpp \
          /src/native/stsound/StSoundLibrary/LZH/*.cpp \
          -I /src/native/stsound/StSoundLibrary -I /src/native/stsound/StSoundLibrary/LZH ) \
      || { echo "NOTE: ym2wav pre-build failed — .ym falls back to a runtime build (needs a compiler)." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; }

# libgme — console chiptunes (NSF, SPC, GBS, VGM, AY, KSS, SAP, HES, GYM).
# Built from the upstream release: Debian 12 (and 13) ship 0.6.3; 0.6.5 has
# crash and security fixes, 0.6.6 (what install.sh gets from Homebrew on
# macOS) more crash fixes (AY, GBS, VGM, SPC) and FDS bank switching.  The server loads it from /usr/local/lib
# (core/gme_render.py), ahead of the Debian copy ffmpeg pulls in.
ARG LIBGME_URL=https://github.com/libgme/game-music-emu/releases/download/0.6.6/libgme-0.6.6-src.tar.gz
ARG LIBGME_SHA256=e24407e28b0f9cff49fe725c9b5f71c0d6afd85176e907a3413188dc8dc142b7
RUN set -eux; \
    ( curl -sfL --max-time 300 "$LIBGME_URL" -o /tmp/libgme.tar.gz \
      && echo "$LIBGME_SHA256  /tmp/libgme.tar.gz" | sha256sum -c - \
      && mkdir -p /tmp/libgme && tar xzf /tmp/libgme.tar.gz -C /tmp/libgme --strip-components=1 \
      && cmake -S /tmp/libgme -B /tmp/libgme/build -DCMAKE_BUILD_TYPE=Release \
           -DCMAKE_INSTALL_PREFIX=/usr/local -DGME_BUILD_SHARED=ON -DGME_BUILD_STATIC=OFF \
           -DGME_BUILD_EXAMPLES=OFF -DGME_BUILD_TESTING=OFF \
      && cmake --build /tmp/libgme/build -j"$(nproc)" \
      && cmake --install /tmp/libgme/build \
      && cp -a /usr/local/lib/libgme.so* /out/lib/ \
      && mkdir -p /out/share/doc/third-party/libgme \
      && cp /tmp/libgme/license.txt /tmp/libgme/license.gpl2.txt /tmp/libgme/readme.txt \
            /out/share/doc/third-party/libgme/ ) \
      || { echo "NOTE: libgme build failed — console chiptunes use the Debian libgme." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
    rm -rf /tmp/libgme /tmp/libgme.tar.gz

# psgplay — Atari ST SNDH (.sndh).  Plain C, pinned commit; the post-checkout
# submodule sync is a no-op if the pin has no submodules.
ARG PSGPLAY_COMMIT=6f1c39ffdacd4e568893c634033a571b2a34a01a
RUN set -eux; \
    ( git clone https://github.com/frno7/psgplay.git /tmp/psgplay \
      && git -C /tmp/psgplay checkout "$PSGPLAY_COMMIT" \
      && git -C /tmp/psgplay submodule update --init --recursive \
      && { make -C /tmp/psgplay -j"$(nproc)" psgplay || make -C /tmp/psgplay -j"$(nproc)" psgplay \
           || make -C /tmp/psgplay -j1 psgplay; } \
      && install -m0755 /tmp/psgplay/psgplay /out/bin/psgplay \
      && mkdir -p /out/share/doc/third-party/psgplay \
      && ( cd /tmp/psgplay && tar cf - licence lib/toslibc/licence lib/*/LICENCE ) \
         | tar xf - -C /out/share/doc/third-party/psgplay ) \
      || { echo "NOTE: psgplay build failed — Atari ST SNDH (.sndh) disabled." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
    rm -rf /tmp/psgplay

# kssrender — MSX / Sega Master System KSS and MSX MGSDRV songs
# (soniqboom/native/kssrender): libkss at a pinned commit with its chip cores
# (MIT) and kmz80 (public domain); of its kss-drivers (not under libkss's
# licence) only the MGSDRV header (free, embedded unmodified — Ain./Gigamix),
# pinned by commit + SHA-256.
ARG LIBKSS_COMMIT=2ed958823237d054da1ca7965620d8e62a0f9a1d
ARG KSS_DRIVERS_COMMIT=e8032da38ea8439caca699954fce82b5050bf86f
ARG MGSDRV_H_SHA256=2e3a3f7f146e1b8e4dc7d5201245114ff2dca8958fc420c222daa2e9c8f799ca
RUN set -eux; \
    LIBKSS_COMMIT="$LIBKSS_COMMIT" KSS_DRIVERS_COMMIT="$KSS_DRIVERS_COMMIT" \
    MGSDRV_H_SHA256="$MGSDRV_H_SHA256" LICENSE_DIR=/out/share/doc/third-party/libkss \
      sh /src/native/kssrender/build.sh /out/bin \
      || { echo "NOTE: kssrender build failed — KSS plays through libgme, MGSDRV songs don't play." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
    strip --strip-unneeded /out/bin/kssrender 2>/dev/null || true

# dsfrender — Sega Dreamcast / Naomi DSF and (since 1.4) Saturn SSF
# (soniqboom/native/dsfrender): Highly Theoretical's sound cores (GPL-3.0) with
# its C68K 68000 core (GPL-2.0-or-later; not Musashi, not Starscream) and
# psflib (MIT) at pinned commits.  C68K's one big file takes a few minutes.
ARG HT_COMMIT=2998a4bf550949cd2daee249e725a64462cf15e0
ARG PSFLIB_COMMIT=95509e0c6f13d769593bbf51a1b0e0efdc355ba1
RUN set -eux; \
    for try in 1 2 3; do \
      HT_COMMIT="$HT_COMMIT" PSFLIB_COMMIT="$PSFLIB_COMMIT" \
        LICENSE_DIR=/out/share/doc/third-party/dsfrender \
        sh /src/native/dsfrender/build.sh /out/bin && break; \
    done; \
    [ -x /out/bin/dsfrender ] \
      || { echo "NOTE: dsfrender build failed — Dreamcast DSF plays through zxtune123, Saturn SSF has no Logic instruments." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
    strip --strip-unneeded /out/bin/dsfrender 2>/dev/null || true

# milkyrender — early Digital Sound Interface Kit modules ("DSM\x10" .dsm;
# soniqboom/native/milkyrender): MilkyPlay (BSD-3-Clause) from MilkyTracker at
# a pinned commit, only the MilkyPlay files the build lists.
ARG MILKYTRACKER_COMMIT=e3ceb05105e8c5bdc907d6451245bf5a1926b1f9
RUN set -eux; \
    for try in 1 2 3; do \
      MILKYTRACKER_COMMIT="$MILKYTRACKER_COMMIT" LICENSE_DIR=/out/share/doc/third-party/milkyplay \
        sh /src/native/milkyrender/build.sh /out/bin && break; \
    done; \
    [ -x /out/bin/milkyrender ] \
      || { echo "NOTE: milkyrender build failed — early DSIK modules (.dsm, not RIFF) don't play." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
    strip --strip-unneeded /out/bin/milkyrender 2>/dev/null || true

# mlrender — Musicline Editor tunes uade renders only as silence
# (soniqboom/native/mlrender): musicline_playback, the C++ port of the Musicline
# Editor 1.16 replayer, from DEViLBOX at a pinned commit — only the port's
# replayer sources and DEViLBOX's licence files are fetched.
ARG DEVILBOX_COMMIT=57b3e19d2f312c70501f9675436062b947f94acb
RUN set -eux; \
    for try in 1 2 3; do \
      DEVILBOX_COMMIT="$DEVILBOX_COMMIT" LICENSE_DIR=/out/share/doc/third-party/musicline_playback \
        sh /src/native/mlrender/build.sh /out/bin && break; \
    done; \
    [ -x /out/bin/mlrender ] \
      || { echo "NOTE: mlrender build failed — Musicline Editor tunes uade renders only as silence don't play." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
    strip --strip-unneeded /out/bin/mlrender 2>/dev/null || true

# mdxrender — Sharp X68000 MDX songs and their PDX samples
# (soniqboom/native/mdxrender): portable_mdx (MXDRV + X68Sound) at a pinned
# commit, X68Sound with the channel-mask patch in
# soniqboom/native/mdxrender/patches (needs patch), the rest unmodified; its
# readme (with its licence terms) is kept, with the Apache-2.0 text its own
# files are under (portable_mdx ships none).
ARG PORTABLE_MDX_COMMIT=dc50b060405a9e82c3b64573b4e524cd8ba83ff3
RUN set -eux; \
    for try in 1 2 3; do \
      PORTABLE_MDX_COMMIT="$PORTABLE_MDX_COMMIT" LICENSE_DIR=/out/share/doc/third-party/portable_mdx \
        sh /src/native/mdxrender/build.sh /out/bin && break; \
    done; \
    [ -x /out/bin/mdxrender ] \
      && cp /usr/share/common-licenses/Apache-2.0 /out/share/doc/third-party/portable_mdx/Apache-2.0 \
      || { echo "NOTE: mdxrender build failed — MDX songs don't play." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
    strip --strip-unneeded /out/bin/mdxrender 2>/dev/null || true

# gt2reloc — GoatTracker 2 songs (soniqboom/native/goattracker): GoatTracker's
# packer from the pinned release archive (GPL-2.0-or-later), linked without
# SDL (sdlstub.c); it converts a song to a PSID that sidplayfp plays.  Its
# example song is kept in /selftest for the render check below (never copied
# into the image).
ARG GOATTRACKER_VERSION=2.77
ARG GOATTRACKER_SHA256=96c2bd6a6ab3aca2f5bb18b1c764ac6ea69ac245cae14002a72cd87c554561ef
RUN set -eux; \
    for i in 1 2 3; do \
      GOATTRACKER_VERSION="$GOATTRACKER_VERSION" GOATTRACKER_SHA256="$GOATTRACKER_SHA256" \
      LICENSE_DIR=/out/share/doc/third-party/goattracker SELFTEST_DIR=/selftest \
        sh /src/native/goattracker/build.sh /out/bin && break; \
      sleep 5; done; \
    [ -x /out/bin/gt2reloc ] \
      || { echo "NOTE: gt2reloc build failed — GoatTracker songs don't play." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
    strip --strip-unneeded /out/bin/gt2reloc 2>/dev/null || true

# sunvoxrender — SunVox projects (soniqboom/native/sunvoxrender): the SunVox
# Library built from the source in its pinned release archive (MIT; its use
# terms ask for the "Powered by SunVox" credit and its licence texts), linked
# statically.
ARG SUNVOX_LIB_VERSION=2.1.4d
ARG SUNVOX_LIB_SHA256=abe851de9d65a10e06673bf33257154591a2ff63ad2bb298488a5941cc5f4057
RUN set -eux; \
    for i in 1 2 3; do \
      SUNVOX_LIB_VERSION="$SUNVOX_LIB_VERSION" SUNVOX_LIB_SHA256="$SUNVOX_LIB_SHA256" \
      LICENSE_DIR=/out/share/doc/third-party/sunvox SELFTEST_DIR=/selftest \
        sh /src/native/sunvoxrender/build.sh /out/bin && break; \
      sleep 5; done; \
    [ -x /out/bin/sunvoxrender ] \
      || { echo "NOTE: sunvoxrender build failed — SunVox projects don't play." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
    strip --strip-unneeded /out/bin/sunvoxrender 2>/dev/null || true

# furnace — FamiTracker modules (soniqboom/native/furnace): Furnace's
# headless player (GPL-2.0-or-later) at the pinned v0.6.8.3 commit.
ARG FURNACE_COMMIT=f2619dbd988c92bf9c7173648d191648f60aecbf
RUN set -eux; \
    for i in 1 2 3; do \
      FURNACE_COMMIT="$FURNACE_COMMIT" LICENSE_DIR=/out/share/doc/third-party/furnace \
      SELFTEST_DIR=/selftest \
        sh /src/native/furnace/build.sh /out/bin && break; \
      sleep 5; done; \
    [ -x /out/bin/furnace-headless ] \
      || { echo "NOTE: furnace build failed — FamiTracker modules don't play." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
    strip --strip-unneeded /out/bin/furnace-headless 2>/dev/null || true

# xmprender — the modules only libxmp plays (Archimedes Tracker, Coconizer,
# FlexTrax, Funktracker, Liquid Tracker, Megatracker, packed Amiga modules;
# soniqboom/native/xmprender): libxmp (MIT) from its pinned release archive,
# built unmodified as a static library with CMake.
ARG LIBXMP_VERSION=4.7.4
ARG LIBXMP_SHA256=a25583aa3b031c78ba0b4e83387fa596fb05742622e60f60d1540ee2af79b8d9
RUN set -eux; \
    for i in 1 2 3; do \
      LIBXMP_VERSION="$LIBXMP_VERSION" LIBXMP_SHA256="$LIBXMP_SHA256" \
      LICENSE_DIR=/out/share/doc/third-party/libxmp \
        sh /src/native/xmprender/build.sh /out/bin && break; \
      sleep 5; done; \
    [ -x /out/bin/xmprender ] \
      || { echo "NOTE: xmprender build failed — the libxmp-only modules don't play." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
    strip --strip-unneeded /out/bin/xmprender 2>/dev/null || true

# sawteethrender — Sawteeth songs (soniqboom/native/sawteethrender):
# NostalgicPlayer's Sawteeth player (MIT) ported to C, compiled from the
# source in this repository.
RUN set -eux; \
    LICENSE_DIR=/out/share/doc/third-party/sawteethrender \
      sh /src/native/sawteethrender/build.sh /out/bin \
      || { echo "NOTE: sawteethrender build failed — Sawteeth songs don't play." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
    strip --strip-unneeded /out/bin/sawteethrender 2>/dev/null || true

# soundmonrender — SoundMon 1.0 modules, which uade refuses
# (soniqboom/native/soundmonrender): NostalgicPlayer's SoundMon player (MIT)
# ported to C, compiled from the source in this repository.
RUN set -eux; \
    LICENSE_DIR=/out/share/doc/third-party/soundmonrender \
      sh /src/native/soundmonrender/build.sh /out/bin \
      || { echo "NOTE: soundmonrender build failed — SoundMon 1.0 modules don't play." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
    strip --strip-unneeded /out/bin/soundmonrender 2>/dev/null || true

# midirender — MIDI-family songs on an OPL3 or OPN2 FM synth or an MT-32, and
# the game MIDI formats (XMI, DMX MUS, HMI / HMP, GMF, KLM;
# soniqboom/native/midirender): libADLMIDI and libOPNMIDI (LGPL / GPL-3.0-or-
# later parts; libADLMIDI without its "grey zone" banks) and libmt32emu
# (munt, LGPL-2.1-or-later) from their pinned release archives (SHA-256
# checked), built as static libraries with CMake — libADLMIDI with the patch
# in soniqboom/native/midirender/patches, the others unmodified.  No MT-32 ROMs
# are included: a user points Settings → Renderers → MIDI synths at their own.
ARG ADLMIDI_VERSION=1.6.2.1
ARG ADLMIDI_SHA256=e01aec7b2bc284476eedab77a8b6e177c5beda2bc2f4545166339badfc0464c5
ARG OPNMIDI_VERSION=1.6.2
ARG OPNMIDI_SHA256=59bc4e9a88d57fa810b499932b829cd80cb88fce100bab9e3da82158edd5550d
ARG MUNT_VERSION=2_8_4
ARG MUNT_SHA256=75f29ed4b56c830e71005ce2d3ffc0b6b19a89ca8e3119054fa0d315b8bcc384
RUN set -eux; \
    for i in 1 2 3; do \
      ADLMIDI_VERSION="$ADLMIDI_VERSION" ADLMIDI_SHA256="$ADLMIDI_SHA256" \
      OPNMIDI_VERSION="$OPNMIDI_VERSION" OPNMIDI_SHA256="$OPNMIDI_SHA256" \
      MUNT_VERSION="$MUNT_VERSION" MUNT_SHA256="$MUNT_SHA256" \
      LICENSE_DIR=/out/share/doc/third-party \
        sh /src/native/midirender/build.sh /out/bin && break; \
      sleep 5; done; \
    [ -x /out/bin/midirender ] \
      || { echo "NOTE: midirender build failed — XMI / MUS / HMI songs and the OPL3 / OPN2 / MT-32 MIDI synths don't play." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
    strip --strip-unneeded /out/bin/midirender 2>/dev/null || true

# zxtune123 — PSF console-music family (PSF/PSF2/USF/GSF/2SF/SSF/DSF/NCSF),
# S98 FM dumps and Farbrausch V2 songs.
# Official prebuilt; fetch the arch that matches the build — BOTH x86_64 and
# arm64 are published on storage.zxtune.ru (built against glibc 2.35; Debian 13
# ships 2.41, so it runs).
# The licence files come from the source tree of the same tag (the prebuilt
# archive has none).
ARG ZXTUNE_REV=r5112
ARG ZXTUNE_SHA256_X86_64=7c00cd2b4187fd46c855c7005efe064fec1c7f68ee7effbd243bd7dbed044083
ARG ZXTUNE_SHA256_ARM64=de3a4ba0b6fc2f5d8631b92ac1ff9522cc3841cda341d2f47d0698c2f00b2ecb
RUN set -eux; \
    case "$(uname -m)" in \
      x86_64)        ZXARCH=x86_64; ZXSHA="$ZXTUNE_SHA256_X86_64" ;; \
      aarch64|arm64) ZXARCH=arm64;  ZXSHA="$ZXTUNE_SHA256_ARM64" ;; \
      *)             ZXARCH="" ;; \
    esac; \
    if [ -n "$ZXARCH" ]; then \
      ( mkdir -p /tmp/zx \
        && curl -sfL --max-time 300 \
             "https://storage.zxtune.ru/builds/public/${ZXTUNE_REV}/linux/${ZXARCH}/zxtune_${ZXTUNE_REV}_linux_${ZXARCH}.tar.gz" \
             -o /tmp/zx.tar.gz \
        && echo "$ZXSHA  /tmp/zx.tar.gz" | sha256sum -c - \
        && tar xzf /tmp/zx.tar.gz -C /tmp/zx \
        && install -m0755 "$(find /tmp/zx -name zxtune123 -type f | head -1)" /out/bin/zxtune123 \
        && curl -sfL --max-time 600 \
             "https://github.com/vitamin-caig/zxtune/archive/refs/tags/${ZXTUNE_REV}.tar.gz" \
             -o /tmp/zxsrc.tar.gz \
        && mkdir -p /out/share/doc/third-party/zxtune \
        && tar tzf /tmp/zxsrc.tar.gz \
           | grep -E '/(LICEN[CS]E[^/]*|COPYING[^/]*|license\.txt|LICENSES|AUTHORS)$' > /tmp/zxlic \
        && tar xzf /tmp/zxsrc.tar.gz -C /out/share/doc/third-party/zxtune --strip-components=1 -T /tmp/zxlic ) \
        || { echo "NOTE: zxtune123 fetch failed — PSF family (.psf/.usf/.gsf/…), S98 and V2M disabled." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
      rm -rf /tmp/zx /tmp/zx.tar.gz /tmp/zxsrc.tar.gz /tmp/zxlic ; \
    else \
      { echo "NOTE: no zxtune123 prebuilt for $(uname -m) — PSF family, S98 and V2M disabled." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
    fi

# sc68 — Atari ST .sc68.  Built from the 2.2.1 release tarball (autotools) and
# staged into /out/sc68 via DESTDIR (binary + its shared libs).  Three fixes make
# this 2002-era tree build on modern Debian:
#   1. automake's fresh config.guess/config.sub + explicit --build (the ancient
#      config.guess/sub don't recognise aarch64/x86_64);
#   2. hardcode the six `#if @HAVE_*@` knobs in config_platform68.h.in that this
#      release's configure leaves UNSUBSTITUTED (bare `#if` → compile error);
#   3. -fcommon / implicit-decl CFLAGS (gcc 14 also makes its mismatched
#      allocator pointer type an error: back to a warning), and drop the
#      Makefiles' -O3
#      to -O1 (emu68 has -O3 aggressive-loop UB; -O3 also crashes gcc under qemu
#      cross-emulation).  On a native amd64 host this builds cleanly.
# The `make || make || make -j1` retry absorbs qemu-user's NON-DETERMINISTIC
# "cc1: internal compiler error: Segmentation fault" — building the amd64 image
# on an Apple-Silicon host (buildx + qemu) faults on a random translation unit;
# make resumes from cached objects, so a retry re-compiles only the crashed file,
# and the -j1 last resort removes emulation concurrency pressure.  No-op natively.
# sc68render (soniqboom/native/sc68render, the Logic export's voices and YM
# register log) is built from the same checked archive with the same three
# fixes, its static libraries linked into one binary in /out/bin.
ARG SC68_URL=https://downloads.sourceforge.net/project/sc68/sc68/2.2.1/sc68-2.2.1.tar.gz
ARG SC68_SHA256=d7371f0f406dc925debf50f64df1f0700e1d29a8502bb170883fc41cc733265f
RUN set -eux; \
    if [ "$SLIM" = "1" ]; then echo "SLIM build — skipping sc68 (.sc68 disabled)"; exit 0; fi; \
    ( curl -sfL --max-time 300 "$SC68_URL" -o /tmp/sc68.tar.gz \
      && echo "$SC68_SHA256  /tmp/sc68.tar.gz" | sha256sum -c - \
      && tar xzf /tmp/sc68.tar.gz -C /tmp \
      && cd /tmp/sc68-2.2.1 \
      && cp /usr/share/automake-*/config.guess ./config.guess \
      && cp /usr/share/automake-*/config.sub   ./config.sub \
      && sed -i -e 's/#if @HAVE_VSPRINTF@/#if 1/'  -e 's/#if @HAVE_VSNPRINTF@/#if 1/' \
                -e 's/#if @HAVE_GETENV@/#if 1/'     -e 's/#if @HAVE_ZLIB_H@/#if 1/' \
                -e 's/#if @HAVE_READLINE_READLINE_H@/#if 0/' \
                -e 's/#if @HAVE_READLINE_HISTORY_H@/#if 0/' config_platform68.h.in \
      && CFLAGS="-fcommon -Wno-implicit-function-declaration -Wno-error=incompatible-pointer-types" \
         ./configure --prefix=/usr/local --build="$(gcc -dumpmachine)" \
      && find . -name Makefile -exec sed -i 's/-O3/-O1/g' {} + \
      && { make -j"$(nproc)" || make -j"$(nproc)" || make -j1; } \
      && make install DESTDIR=/out/sc68 \
      && mkdir -p /out/share/doc/third-party/sc68 && cp COPYING AUTHORS /out/share/doc/third-party/sc68/ ) \
      || { echo "NOTE: sc68 build failed — Atari ST .sc68 disabled (SNDH/YM unaffected)." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
    if [ -x /out/sc68/usr/local/bin/sc68 ]; then \
      ( sh /src/native/sc68render/build.sh /out/bin /tmp/sc68.tar.gz \
        || sh /src/native/sc68render/build.sh /out/bin /tmp/sc68.tar.gz \
        || JOBS=1 sh /src/native/sc68render/build.sh /out/bin /tmp/sc68.tar.gz ) \
        || { echo "NOTE: sc68render build failed — .sc68 Logic exports hold the full mix only." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
      strip --strip-unneeded /out/bin/sc68render 2>/dev/null || true; \
    fi; \
    rm -rf /tmp/sc68.tar.gz /tmp/sc68-2.2.1

# uade123 — Amiga "exotica" family (TFMX, Future Composer, David Whittaker, …).
# Not in Debian's apt archive, so built from source: uade 3.05 + its two deps
# (bencodetools, libzakalwe).  WAV output comes from libao inside uade123 itself;
# the resulting binary links only libao + libzakalwe/bencodetools (verified via ldd).
# --without-write-audio drops uade's optional SDL2/GL oscilloscope tool, whose
# install step runs `python3 setup.py install` and crashes on Python 3.12 (distutils
# was removed) — it is NOT the render path, so skipping it also removes the SDL2 dep.
# Best-effort: a failure disables only the uade family.  Artifacts staged to /out:
# uade123 → bin; the two .so + the lib/uade/uadecore m68k engine (uade123 spawns
# it per render — without it, --version works but playback dies) → lib; the
# eagleplayer/score/player data → share/uade.
ARG BENCODETOOLS_REF=v1.0.1
ARG BENCODETOOLS_COMMIT=3b28b62e1815d817cb39d609902f99c551aaa9dc
ARG LIBZAKALWE_REF=v1.0.0
ARG LIBZAKALWE_COMMIT=b53b65812353e472588e1b24ead12891f174760a
ARG UADE_URL=https://zakalwe.fi/uade/uade3/uade-3.05.tar.bz2
ARG UADE_SHA256=1a2dd9fdf8cf47c4587dcc09df16f1bb49374a9e7f8f53cdb4816d50c87e4f4c
RUN set -eux; \
    if [ "$SLIM" = "1" ]; then echo "SLIM build — skipping uade123 (Amiga exotica disabled)"; exit 0; fi; \
    ( apt-get update \
      && apt-get install -y --no-install-recommends libao-dev bzip2 \
      && git clone https://gitlab.com/heikkiorsila/bencodetools.git /tmp/bt \
      && ( cd /tmp/bt && git checkout -q "$BENCODETOOLS_REF" \
           && [ "$(git rev-parse HEAD)" = "$BENCODETOOLS_COMMIT" ] \
           && ./configure --prefix=/usr/local --without-python \
           && { make -j"$(nproc)" || make -j"$(nproc)" || make -j1; } && make install ) \
      && git clone https://gitlab.com/hors/libzakalwe.git /tmp/lz \
      && ( cd /tmp/lz && git checkout -q "$LIBZAKALWE_REF" \
           && [ "$(git rev-parse HEAD)" = "$LIBZAKALWE_COMMIT" ] && ./configure \
           && { make install PREFIX=/usr/local CC=cc || make install PREFIX=/usr/local CC=cc \
                || make -j1 install PREFIX=/usr/local CC=cc; } ) \
      && curl -sfL --max-time 300 "$UADE_URL" -o /tmp/uade.tar.bz2 \
      && echo "$UADE_SHA256  /tmp/uade.tar.bz2" | sha256sum -c - \
      && tar xjf /tmp/uade.tar.bz2 -C /tmp \
      && ( cd /tmp/uade-3.05 \
           && ./configure --prefix=/usr/local --libzakalwe-prefix=/usr/local \
              --bencode-tools-prefix=/usr/local --without-uadefs --without-write-audio \
           && { make -j"$(nproc)" || make -j"$(nproc)" || make -j1; } && make install ) \
      && install -m0755 /usr/local/bin/uade123 /out/bin/uade123 \
      && cp -a /usr/local/lib/libzakalwe.so* /usr/local/lib/libbencodetools.so* /out/lib/ \
      && cp -a /usr/local/lib/uade /out/lib/uade \
      && cp -a /usr/local/share/uade /out/share/uade \
      && mkdir -p /out/share/doc/third-party/uade /out/share/doc/third-party/bencodetools /out/share/doc/third-party/libzakalwe \
      && tar tjf /tmp/uade.tar.bz2 | grep -E '/(COPYING[^/]*|copying|AUTHORS)$' > /tmp/uadelic \
      && tar xjf /tmp/uade.tar.bz2 -C /out/share/doc/third-party/uade --strip-components=1 -T /tmp/uadelic \
      && cp /tmp/bt/LICENSE /tmp/bt/LICENSE.bencode /tmp/bt/AUTHORS /out/share/doc/third-party/bencodetools/ \
      && cp /tmp/lz/COPYING /out/share/doc/third-party/libzakalwe/ ) \
      || { echo "NOTE: uade123 build failed — Amiga exotica (TFMX/FC/…) disabled." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
    rm -rf /tmp/bt /tmp/lz /tmp/uade-3.05 /tmp/uade.tar.bz2 /tmp/uadelic /var/lib/apt/lists/*

# C64 SID — the accurate reSIDfp chain, built from the upstream releases:
# libresidfp (the reSIDfp engine) → libsidplayfp (+reSIDfp) → the sidplayfp
# CLI, the same versions install.sh builds on macOS.  Debian's sidplayfp (2.x)
# renders RSID tunes that call the C64 KERNAL as silence and overshoots the
# requested length; libsidplayfp 3.x's KERNAL stub plays them.  No SIMD flags
# (the default): one image runs on every x86-64 / arm64 CPU.  Compiled into the
# binaries under MIT, their notices shipped too: libsidplayfp's hashlib (MD5),
# sidplayfp's ghc::filesystem.  (Last of the builds here: a pin bump rebuilds
# nothing else.)
ARG RESIDFP_VERSION=1.3.0
ARG RESIDFP_SHA256=6de8880dcfc11b993107f71b538262f08ae07fd0e595297ce776f641b5435b38
ARG LIBSIDPLAYFP_VERSION=3.1.2
ARG LIBSIDPLAYFP_SHA256=6d16c20e523ac4d3e385531dafe247a830b59bcb4eb73a557f15cf4e7ae6da84
ARG SIDPLAYFP_VERSION=3.2.3
ARG SIDPLAYFP_SHA256=083a21a80e5da57a0cef15451f326ea3dbb4c28e0b453daefad0814070a1a440
# (sid_src <name> <version> <sha256>: fetch, verify and unpack into /tmp/<name>.)
RUN set -eux; \
    sid_src() { \
      curl -sfL --max-time 300 \
        "https://github.com/libsidplayfp/$1/releases/download/v$2/$1-$2.tar.gz" -o "/tmp/$1.tar.gz" \
      && echo "$3  /tmp/$1.tar.gz" | sha256sum -c - \
      && mkdir -p "/tmp/$1" && tar xzf "/tmp/$1.tar.gz" -C "/tmp/$1" --strip-components=1; \
    }; \
    ( sid_src libresidfp "$RESIDFP_VERSION" "$RESIDFP_SHA256" \
      && ( cd /tmp/libresidfp && ./configure --prefix=/usr/local --disable-static \
           && { make -j"$(nproc)" || make -j"$(nproc)" || make -j1; } && make install ) \
      && sid_src libsidplayfp "$LIBSIDPLAYFP_VERSION" "$LIBSIDPLAYFP_SHA256" \
      && ( cd /tmp/libsidplayfp && PKG_CONFIG_PATH=/usr/local/lib/pkgconfig \
           ./configure --prefix=/usr/local --disable-static --without-usbsid --without-exsid \
           && { make -j"$(nproc)" || make -j"$(nproc)" || make -j1; } && make install ) \
      && sid_src sidplayfp "$SIDPLAYFP_VERSION" "$SIDPLAYFP_SHA256" \
      && ( cd /tmp/sidplayfp && PKG_CONFIG_PATH=/usr/local/lib/pkgconfig \
           ./configure --prefix=/usr/local \
           && { make -j"$(nproc)" || make -j"$(nproc)" || make -j1; } ) \
      && install -m0755 "$(find /tmp/sidplayfp -name sidplayfp -type f -perm -u+x | head -1)" /out/bin/sidplayfp \
      && cp -a /usr/local/lib/libresidfp.so* /usr/local/lib/libsidplayfp.so* /out/lib/ \
      && for n in libresidfp libsidplayfp sidplayfp; do \
           mkdir -p "/out/share/doc/third-party/$n" \
           && cp /tmp/$n/COPYING /tmp/$n/AUTHORS* "/out/share/doc/third-party/$n/" || exit 1; \
         done \
      && cp /tmp/libsidplayfp/src/libs/hashlib/LICENSE \
            /out/share/doc/third-party/libsidplayfp/hashlib-LICENSE \
      && sed -n '1,/^\/\/ SOFTWARE\.$/p' /tmp/sidplayfp/libs/filesystem/filesystem.hpp \
            > /out/share/doc/third-party/sidplayfp/ghc-filesystem-LICENSE ) \
      || { echo "NOTE: sidplayfp chain build failed — C64 SID (.sid) disabled." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
    rm -rf /tmp/libresidfp* /tmp/libsidplayfp* /tmp/sidplayfp*

# sidmix — a C64 SID tune's Mute / Solo mix from where the tune plays, at once
# (soniqboom/native/sidmix, GPL-2.0-or-later): its own static libresidfp +
# libsidplayfp at the pins above (SHA-256 checked; libsidplayfp with the
# patch in patches/), so it needs no SID library at run time.  Their licence
# texts are the ones above.  Best-effort: without it a mix renders from the
# tune's start.
RUN set -eux; \
    RESIDFP_VERSION="$RESIDFP_VERSION" RESIDFP_SHA256="$RESIDFP_SHA256" \
      LIBSIDPLAYFP_VERSION="$LIBSIDPLAYFP_VERSION" LIBSIDPLAYFP_SHA256="$LIBSIDPLAYFP_SHA256" \
      sh /src/native/sidmix/build.sh /out/bin \
      || { echo "NOTE: sidmix build failed — SID Mute / Solo render from the tune's start." >&2; [ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1; } ; \
    strip --strip-unneeded /out/bin/sidmix 2>/dev/null || true

# libopenmpt / openmpt123 from its own stage (Stage 1a above): openmpt123 → bin,
# libopenmpt.so* → lib/<multiarch>, licence texts → share/doc/third-party.
COPY --from=openmpt /out/ /out/
# AdPlug / adplay / oplvoices from their own stage (Stage 1b above): adplay and
# oplvoices → bin, libadplug-<version>.so* → lib, licence texts → share/doc/third-party.
COPY --from=adplug /out/ /out/
# lhasa's lha and FluidSynth from their own stages (Stages 1c, 1d above).
COPY --from=lhasa /out/ /out/
COPY --from=fluidsynth /out/ /out/

# ── Gate: every renderer must be present before we build the runtime image ──────
# Each step above prints a clear NOTE when it fails and then fails the build
# there (so Docker never caches the failed step as done), unless
# ALLOW_MISSING_RENDERERS=1 lets it continue without that renderer.  This gate turns "no
# gaps if we go live" into a hard guarantee: if ANY expected artifact is missing
# — including the two data files that are easy to forget (uade's uadecore engine,
# sc68's mcoder replay driver) — the build FAILS here listing them, so a silent-
# gap image can never ship.  The usual cause is a qemu cross-emulation cc1
# segfault that outlived the compile retries: build linux/amd64 on a native amd64
# host.  To deliberately ship without a renderer, pass
# --build-arg ALLOW_MISSING_RENDERERS=1.
RUN set -eu; \
    req="/out/bin/zxtune123 /out/bin/psgplay /out/bin/ym2wav /out/bin/hvl2wav \
         /out/bin/kssrender \
         /out/share/doc/third-party/libkss/libkss-LICENSE.md /out/share/doc/third-party/libkss/kmz80.txt \
         /out/bin/dsfrender \
         /out/share/doc/third-party/dsfrender/Highly_Theoretical-LICENSE.TXT \
         /out/share/doc/third-party/dsfrender/psflib-LICENSE \
         /out/bin/milkyrender /out/share/doc/third-party/milkyplay/milkyplay-LICENSE \
         /out/bin/mlrender /out/share/doc/third-party/musicline_playback/DEViLBOX-LICENSE \
         /out/share/doc/third-party/musicline_playback/DEViLBOX-THIRD_PARTY_NOTICES.md \
         /out/share/doc/third-party/libkss/MGSDRV-NOTICE.txt \
         /out/bin/gt2reloc /out/share/doc/third-party/goattracker/COPYING \
         /out/bin/sunvoxrender /out/share/doc/third-party/sunvox/LICENSE.txt \
         /out/share/doc/third-party/sunvox/lib_sunvox-LICENSE \
         /out/bin/furnace-headless /out/share/doc/third-party/furnace/LICENSE \
         /out/bin/xmprender /out/share/doc/third-party/libxmp/libxmp-LICENSE \
         /out/bin/sawteethrender /out/share/doc/third-party/sawteethrender/NostalgicPlayer-LICENSE \
         /out/bin/soundmonrender /out/share/doc/third-party/soundmonrender/NostalgicPlayer-LICENSE \
         /out/bin/midirender /out/share/doc/third-party/libadlmidi/LICENSE \
         /out/share/doc/third-party/libadlmidi/NOTICE /out/share/doc/third-party/libopnmidi/LICENSE \
         /out/share/doc/third-party/libopnmidi/NOTICE /out/share/doc/third-party/munt/COPYING.LESSER.txt \
         /out/bin/mdxrender /out/share/doc/third-party/portable_mdx/portable_mdx-readme.md \
         /out/share/doc/third-party/portable_mdx/Apache-2.0 \
         /out/bin/sidplayfp /out/lib/libsidplayfp.so /out/lib/libresidfp.so \
         /out/share/doc/third-party/libresidfp/COPYING /out/share/doc/third-party/libresidfp/AUTHORS \
         /out/share/doc/third-party/libsidplayfp/COPYING /out/share/doc/third-party/libsidplayfp/AUTHORS.md \
         /out/share/doc/third-party/libsidplayfp/hashlib-LICENSE \
         /out/share/doc/third-party/sidplayfp/COPYING /out/share/doc/third-party/sidplayfp/AUTHORS.md \
         /out/share/doc/third-party/sidplayfp/ghc-filesystem-LICENSE \
         /out/lib/libgme.so.0 /out/share/doc/third-party/libgme/license.txt \
         /out/share/doc/third-party/zxtune/LICENSE.md /out/share/doc/third-party/zxtune/3rdparty/unrar/license.txt \
         /out/share/doc/third-party/psgplay/licence/GPL-2.0 /out/share/doc/third-party/psgplay/lib/toslibc/licence/GPL-2.0 \
         /out/bin/adplay /out/bin/oplvoices /out/share/doc/third-party/adplug/COPYING \
         /out/share/doc/third-party/adplay/COPYING \
         /out/bin/lha /out/share/doc/third-party/lhasa/COPYING.md \
         /out/bin/fluidsynth /out/lib/libfluidsynth.so.3 /out/share/doc/third-party/fluidsynth/LICENSE \
         /out/share/doc/third-party/gcem/LICENSE /out/share/doc/third-party/gcem/NOTICE.txt \
         /out/bin/openmpt123 /out/lib/$(gcc -dumpmachine)/libopenmpt.so.0 \
         /out/share/doc/third-party/libopenmpt/LICENSE \
         /out/share/doc/third-party/libopenmpt/LICENSE.BSD-3-Clause.txt \
         /out/share/doc/third-party/libopenmpt/LICENSE.BSL-1.0.txt \
         /out/share/doc/third-party/libopenmpt/TinyFFT-NOTICE"; \
    if [ "$SLIM" != "1" ]; then \
      req="$req /out/bin/uade123 /out/lib/uade/uadecore /out/lib/libzakalwe.so \
           /out/lib/libbencodetools.so /out/share/uade/eagleplayer.conf \
           /out/sc68/usr/local/bin/sc68 /out/sc68/usr/local/share/sc68/Replay/mcoder.bin /out/bin/sc68render \
           /out/share/doc/third-party/sc68/COPYING /out/share/doc/third-party/uade/COPYING /out/share/doc/third-party/uade/COPYING.GPL \
           /out/share/doc/third-party/bencodetools/LICENSE /out/share/doc/third-party/libzakalwe/COPYING"; \
    fi; \
    missing=""; \
    for f in $req; do [ -e "$f" ] || missing="$missing $f"; done; \
    readelf -d /out/lib/libsidplayfp.so 2>/dev/null | grep -q 'libresidfp' \
      || missing="$missing (libsidplayfp-without-reSIDfp)"; \
    readelf -d /out/bin/openmpt123 2>/dev/null | grep -q 'libsndfile' \
      || missing="$missing (openmpt123-without-libsndfile:no-WAV-output)"; \
    adplug_so="$(readelf -d /out/bin/adplay 2>/dev/null | sed -n 's/.*(NEEDED).*\[\(libadplug[^]]*\)\].*/\1/p')"; \
    { [ -n "$adplug_so" ] && [ -e "/out/lib/$adplug_so" ]; } \
      || missing="$missing (adplay-without-the-libadplug-built-here)"; \
    if [ -e /out/bin/oplvoices ]; then \
      readelf -d /out/bin/oplvoices | grep -q "\[$adplug_so\]" \
        || missing="$missing (oplvoices-not-on-the-libadplug-adplay-uses)"; \
    fi; \
    readelf -d /out/lib/libfluidsynth.so.3 2>/dev/null | grep -q 'libsndfile' \
      || missing="$missing (fluidsynth-without-libsndfile:no-WAV-output)"; \
    if [ -n "$missing" ]; then \
      echo "═══ RENDERER GAP — missing artifacts:$missing" >&2; \
      [ "$ALLOW_MISSING_RENDERERS" = "1" ] \
        && echo "    (ALLOW_MISSING_RENDERERS=1 — shipping anyway)" >&2 \
        || { echo "    build linux/amd64 on a native amd64 host, or override with" >&2; \
             echo "    --build-arg ALLOW_MISSING_RENDERERS=1 (or SLIM=1 to drop uade/sc68)." >&2; exit 1; }; \
    fi; \
    echo "All required renderers present in /out (SLIM=${SLIM})."

# ── Gate: GoatTracker, SunVox and Furnace example songs must render ──────────
# Here, in the builder: the example songs their own sources ship (/selftest —
# a GoatTracker 2 example, a SunVox Library example project, a Furnace NES
# demo) are rendered by gt2reloc → sidplayfp, sunvoxrender and furnace as the
# server does and must come out audible, as must a synthesized GoatTracker
# song and FamiTracker module; none of them reaches the image.
RUN --mount=type=bind,source=scripts/render_selftest.py,target=/tmp/render_selftest.py \
    set -eu; \
    export LD_LIBRARY_PATH=/out/lib; \
    for n in gt2reloc sunvoxrender furnace; do \
      b="/out/bin/$n"; [ "$n" = furnace ] && b=/out/bin/furnace-headless; \
      python3 -B -I /tmp/render_selftest.py --only "$n" --"$n" "$b" \
          --sidplayfp /out/bin/sidplayfp --examples /selftest \
        || { [ "$ALLOW_MISSING_RENDERERS" = "1" ] \
             && echo "    (ALLOW_MISSING_RENDERERS=1 — shipping anyway)" >&2 || exit 1; }; \
    done

# ═══════════════════════════════ Stage 2: runtime ═══════════════════════════════
FROM python:3.12-slim-trixie

LABEL org.opencontainers.image.title="SoniqBoom" \
      org.opencontainers.image.description="Self-hosted music server — chiptune, tracker, SID, MIDI, lossless and DSD." \
      org.opencontainers.image.source="https://github.com/SFCyris/SoniqBoom" \
      org.opencontainers.image.licenses="AGPL-3.0-or-later"

ENV DEBIAN_FRONTEND=noninteractive

# ── Runtime renderers via apt (NO compiler / build tools in the final image) ──
#   ffmpeg            transcoding + DSD/ALAC/etc.
#   fluid-soundfont-gm the General-MIDI SoundFont MIDI plays on out of the box
#                     (FluidSynth itself: the build above; Debian's 2.4.4 package
#                     is NOT installed)
#   libgomp1          runtime lib (OpenMP) for the source-built FluidSynth
#   flac              ``metaflac``: a seek table for a FLAC copied from a remote
#                     share (core/remote_cache — Chromium can't seek in one
#                     without)
#   libgme0           ffmpeg's (SoniqBoom loads the libgme built above)
#   libbinio1v5       runtime lib for the source-built AdPlug / adplay (AdLib /
#                     OPL FM; Debian's adplay package — AdPlug 2.3.3 — is NOT
#                     installed)
#   libasound2t64/zlib1g runtime libs for the copied-in renderers (zxtune/sc68,
#                     sunvoxrender; furnace's zlib)
#   libao4            runtime lib for the source-built uade123
#   libmpg123-0t64 libogg0 libvorbis0a libvorbisfile3 libsndfile1 libflac14
#   libportaudio2 libpulse0
#                     runtime libs for the source-built libopenmpt / openmpt123
#                     (tracker modules; Debian's openmpt123 package is NOT
#                     installed — ffmpeg still pulls in Debian's libopenmpt,
#                     which the build above takes precedence over; libsndfile1
#                     is FluidSynth's WAV writer too)
# (C64 SID, tracker modules, AdLib, MIDI on a SoundFont and lhasa's ``lha``:
# the builds above)
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        fluid-soundfont-gm libgomp1 flac \
        libgme0 libbinio1v5 \
        libasound2t64 zlib1g libao4 \
        libmpg123-0t64 libogg0 libvorbis0a libvorbisfile3 \
        libsndfile1 libflac14 libportaudio2 libpulse0 \
        curl ca-certificates tini \
    && rm -rf /var/lib/apt/lists/*

# Renderers built in the builder stage: psgplay/zxtune123/ym2wav/hvl2wav/uade123/
# sidplayfp/openmpt123/kssrender/dsfrender/milkyrender/mlrender/mdxrender/gt2reloc/
# sunvoxrender/furnace-headless/xmprender/sawteethrender/soundmonrender/midirender/sc68render/
# adplay/oplvoices/lha/fluidsynth onto PATH (the app finds ym2wav/hvl2wav via shutil.which —
# no runtime compiler); libsidplayfp / libresidfp / libstilview / libadplug / libfluidsynth
# into /usr/local/lib,
# libopenmpt into /usr/local/lib/<multiarch>;
# uade's libzakalwe/bencodetools .so + its eagleplayer/score data into /usr/local;
# sc68 + its shared libs into /usr/local.  sc68's share/sc68/Replay/*.bin are the
# m68k replay drivers it loads at render time (compiled-in path is
# /usr/local/share/sc68); without them sc68 parses a tune but emits no PCM
# (SC68rsc_open(…,mcoder,…) : not found), so its share tree must ship too.
COPY --from=builder /out/bin/                  /usr/local/bin/
COPY --from=builder /out/lib/                  /usr/local/lib/
COPY --from=builder /out/share/                /usr/local/share/
COPY --from=builder /out/sc68/usr/local/bin/   /usr/local/bin/
COPY --from=builder /out/sc68/usr/local/lib/   /usr/local/lib/
COPY --from=builder /out/sc68/usr/local/share/ /usr/local/share/
RUN ldconfig

# ── Gate: tracker modules must render ────────────────────────────────────────
# The self-test synthesizes a ProTracker MOD and a Face The Music module,
# renders both with openmpt123 as the server does, and fails the build unless
# each WAV is audible; it also checks that libopenmpt.so.0 (loaded by SONAME,
# as the server's ctypes code loads it) is 0.8 or newer, reads Face The Music
# and is the build above — for openmpt123 and for ffmpeg's libavformat alike —
# and not Debian's 0.7 copy in /usr/lib.  --build-arg ALLOW_MISSING_RENDERERS=1
# turns a failure into a warning, as in the builder's gate.
ARG ALLOW_MISSING_RENDERERS=0
RUN --mount=type=bind,source=scripts/openmpt_selftest.py,target=/tmp/openmpt_selftest.py \
    python -B -I /tmp/openmpt_selftest.py --prefix /usr/local/lib \
        --linked /usr/lib/*-linux-gnu/libavformat.so.[0-9]* \
    || { [ "$ALLOW_MISSING_RENDERERS" = "1" ] \
         && echo "    (ALLOW_MISSING_RENDERERS=1 — shipping anyway)" >&2; }

# ── Gate: AdLib, KSS, DSF, DSIK, Musicline, MDX, GoatTracker, FamiTracker, libxmp, Sawteeth, SoundMon, MIDI, FluidSynth
# A synthesized IMF through adplay, a synthesized KSS through kssrender, a
# synthesized Dreamcast DSF through dsfrender, a synthesized DSIK v1 module
# through milkyrender, a synthesized Musicline Editor module through
# mlrender, a synthesized MDX song through mdxrender, a synthesized
# GoatTracker song through gt2reloc → sidplayfp, a synthesized FamiTracker
# module through furnace, a synthesized ProTracker module through
# xmprender, a synthesized Sawteeth song through sawteethrender, a
# synthesized SoundMon 1.0 module through soundmonrender and a
# synthesized MIDI file and DMX MUS song through midirender (OPL3 and OPN2;
# MT-32 must be compiled in — no ROMs, so not rendered) and the MIDI file
# through FluidSynth on the General-MIDI SoundFont must each
# come out audible — a renderer that starts but can't
# read its format fails the build.  sunvoxrender must start (a
# SunVox example project is rendered in the builder's gate).
RUN --mount=type=bind,source=scripts/render_selftest.py,target=/tmp/render_selftest.py \
    python -B -I /tmp/render_selftest.py \
    || { [ "$ALLOW_MISSING_RENDERERS" = "1" ] \
         && echo "    (ALLOW_MISSING_RENDERERS=1 — shipping anyway)" >&2; }

# ── App ──────────────────────────────────────────────────────────────────────
WORKDIR /app
COPY . /app
# Editable install keeps the bundled frontend assets resolvable from the source
# tree (no dependence on package_data wiring).  A couple of deps (e.g. lhafile,
# for Amiga LHA archives) build a C extension with no prebuilt wheel, so add a
# compiler JUST for pip and purge it in the SAME layer — the final image keeps
# no toolchain (YM/HVL are already pre-built in the builder stage).
# ``[cast]``: the casting packages (pyproject's ``cast`` extra — pychromecast,
# pyatv, async-upnp-client; MIT / Apache-2.0, with zeroconf, LGPL-2.1-or-later,
# whose Python source is what the image holds), so Cast / AirPlay / DLNA
# (Beta) work in a container without a ``pip install`` of its own.  zeroconf
# is pinned: the release's third-party sources hold that version's source
# (scripts/collect_third_party_sources.sh).
ARG ZEROCONF_VERSION=0.154.0
ARG ZEROCONF_SHA256=830315497af9bbd75924c2218cd3b64f0bde0e808ee316aabb5d9288836c0c43
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential \
    && pip install --no-cache-dir -e '.[cast]' "zeroconf==${ZEROCONF_VERSION}" \
    && apt-get purge -y --auto-remove build-essential \
    && rm -rf /var/lib/apt/lists/*

# ── Gate: archive members must read back intact ──────────────────────────────
# lhafile's decoder was just compiled for THIS architecture, and a scan reads
# archive members from forked worker processes (Linux).  The self-test builds
# an LHA archive (stored + -lh5- members) and a ZIP in a temp dir, then checks
# every member's bytes and CRC through lhafile and through fork-started workers
# reading via soniqboom.core.archive, as a scan does.  Any mismatch fails the
# build, so an image that drops archive members can't ship (in one scan 274 of
# AHXSONGS.LHA's 513 members failed "crc is not matched").  A hung worker fails
# it too (--deadline, 600 s).  -B: no .pyc in the layer.
RUN python -B /app/scripts/archive_selftest.py

# ── Runtime contract ─────────────────────────────────────────────────────────
# Mount your library read-only at /music; ALL state lives under /data so one
# named volume persists everything across updates:
#   /data                    library index, users, logs, scene/radio data
#   /data/soniqboom          SoniqBoom.conf, prefs.json, cover-art and render caches
#                            (XDG_DATA_HOME — the settings folder on Linux)
#   /data/soniqboom/soundfonts  SoundFonts added in Settings; the apt-provided
#                            GM SoundFont is linked in while it holds none, so
#                            MIDI plays out of the box (the bundled soundfonts/
#                            folder, ~260 MB, is excluded from the image)
#   /data/credential.key     the key saved share passwords and scrobbling tokens
#                            are encrypted with (a container's host name changes
#                            on every recreate)
# A new deployment's first start (an empty /data) also downloads what can't be
# bundled: every SoundFont of Settings → Renderers → Soundfonts and the TOSEC /
# Redump game-title lists (core/setup_requests; `no` or a list of names in
# docker-compose.yml / `-e` instead — the online collections and the scene
# information, the UADE song database among them, are SONIQBOOM_COLLECTIONS /
# SONIQBOOM_SCENE_INFO, yes when unset).
ENV SONIQBOOM_SOUNDFONTS=yes \
    SONIQBOOM_GAME_TITLES=yes
ENV SONIQBOOM_DATA_DIR=/data \
    XDG_DATA_HOME=/data \
    SONIQBOOM_SOUNDFONTS_DIR=/data/soniqboom/soundfonts \
    SONIQBOOM_DEFAULT_SOUNDFONT=/usr/share/sounds/sf2/FluidR3_GM.sf2 \
    SONIQBOOM_CREDENTIAL_KEY_FILE=/data/credential.key \
    PYTHONUNBUFFERED=1
VOLUME ["/data"]
EXPOSE 8080

# The server binds 0.0.0.0:8080 by default (config server.host/port), so it's
# reachable from outside the container with no extra flags.
HEALTHCHECK --interval=30s --timeout=5s --start-period=45s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8080/api/health || exit 1

# How the image was made, for the update notice (core/update_check): the
# release workflow builds with --build-arg SONIQBOOM_INSTALL_TYPE=docker-prebuilt;
# a local build says docker-source.
ARG SONIQBOOM_INSTALL_TYPE=docker-source
ENV SONIQBOOM_INSTALL_TYPE=${SONIQBOOM_INSTALL_TYPE}

# tini as PID 1 reaps the renderer subprocesses (ffmpeg, sidplayfp, …) cleanly.
ENTRYPOINT ["tini", "--"]
CMD ["soniqboom"]
