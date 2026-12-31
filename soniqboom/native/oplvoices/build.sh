#!/bin/sh
# SPDX-FileCopyrightText: 2026 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Build oplvoices (SoniqBoom's AdLib / OPL renders, and the per-channel
# levels and channel-masked mixes of a tune, through AdPlug and its Nuked
# OPL3 core).
#
#   build.sh DEST_DIR [SOURCE_DIR]
#
# Installs DEST_DIR/oplvoices: oplvoices.cpp (one C++11 file) linked against
# its own static copy of libadplug (LGPL-2.1-or-later) — the AdPlug release
# below with patches/*.patch — so it plays the same with any AdPlug the
# system has, or none.  SOURCE_DIR may hold the release archive
# (adplug-<v>.tar.bz2); otherwise it is downloaded.  Either way its SHA-256
# is checked.  Needs a C++ compiler, make, patch, bzip2, curl, pkg-config and
# libbinio with its headers (Debian libbinio-dev, Homebrew libbinio).
# Licences: soniqboom/native/oplvoices/README.md.
set -eu

# The AdPlug adplay is built with (Dockerfile ARGs, install.sh); patches/ is
# made for 2.4.
ADPLUG_VER="${ADPLUG_VERSION:-2.4}"
ADPLUG_SHA="${ADPLUG_SHA256:-de18463bf7c0cb639a3228ad47e69eb7f78a5a197802d325f3a5ed7e1c56d57f}"

dest="${1:?usage: build.sh DEST_DIR [SOURCE_DIR]}"
srcdir="${2:-}"
here="$(cd "$(dirname "$0")" && pwd)"
cxx="${CXX:-c++}"
jobs="${JOBS:-$( (nproc || sysctl -n hw.ncpu) 2>/dev/null || echo 2)}"

work="$(mktemp -d "${TMPDIR:-/tmp}/oplvoices.XXXXXX")"
trap 'rm -rf "$work"' EXIT

sha256() { if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1"; else shasum -a 256 "$1"; fi; }

pkg-config --exists libbinio || { echo "build.sh: libbinio's headers not found" >&2; exit 1; }

tbz="$work/adplug.tar.bz2"
if [ -n "$srcdir" ] && [ -f "$srcdir/adplug-$ADPLUG_VER.tar.bz2" ]; then
  cp "$srcdir/adplug-$ADPLUG_VER.tar.bz2" "$tbz"
else
  curl -sfL --max-time 300 \
    "https://github.com/adplug/adplug/releases/download/adplug-$ADPLUG_VER/adplug-$ADPLUG_VER.tar.bz2" -o "$tbz"
fi
got="$(sha256 "$tbz" | cut -d' ' -f1)"
if [ "$got" != "$ADPLUG_SHA" ]; then
  echo "build.sh: adplug-$ADPLUG_VER.tar.bz2: SHA-256 $got, expected $ADPLUG_SHA" >&2
  exit 1
fi
mkdir "$work/adplug"
tar xjf "$tbz" -C "$work/adplug" --strip-components=1
for p in "$here"/patches/*.patch; do
  (cd "$work/adplug" && patch -p1 --no-backup-if-mismatch < "$p" >/dev/null)
done

prefix="$work/prefix"
( cd "$work/adplug" \
  && ./configure --prefix="$prefix" --disable-shared --enable-static --quiet \
  && make -j"$jobs" >/dev/null && make install >/dev/null )

# shellcheck disable=SC2046,SC2086
"$cxx" -O2 -std=c++11 ${CPPFLAGS:-} ${CXXFLAGS:-} -I"$prefix/include" \
  $(pkg-config --cflags libbinio) "$here/oplvoices.cpp" \
  "$prefix/lib/libadplug.a" $(pkg-config --libs libbinio) ${LDFLAGS:-} -o "$work/oplvoices"

mkdir -p "$dest"
install -m 0755 "$work/oplvoices" "$dest/oplvoices"
"$dest/oplvoices" --version
