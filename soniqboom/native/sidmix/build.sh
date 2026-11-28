#!/bin/sh
# SPDX-FileCopyrightText: 2026 S.F. Cyris
# SPDX-License-Identifier: GPL-2.0-or-later
#
# Build sidmix (the C64 SID voice mixer's renders: the tune with voices
# muted, from any point of it at once) — soniqboom/native/sidmix/README.md.
#
#   build.sh DEST_DIR [SOURCE_DIR]
#
# Installs DEST_DIR/sidmix: sidmix.cpp + the vendored sidplayfp mixer, linked
# against its own static copy of libresidfp + libsidplayfp (the versions the
# sidplayfp renderer is built from; libsidplayfp with patches/*.patch), so it
# depends on no SID library at run time.  SOURCE_DIR may hold the release
# tarballs (libresidfp-<v>.tar.gz, libsidplayfp-<v>.tar.gz); otherwise they
# are downloaded.  Either way their SHA-256 is checked.  Needs a C++17
# compiler, make, patch and curl (pkg-config when there is one).
set -eu

# The versions the sidplayfp renderer is built from (Dockerfile ARGs, install.sh);
# the Docker build passes its ARGs.  patches/ is made for libsidplayfp 3.1
# (src/sidemu.cpp, the same in 3.1.0 and 3.1.2).
RESIDFP_VER="${RESIDFP_VERSION:-1.3.0}"
RESIDFP_SHA="${RESIDFP_SHA256:-6de8880dcfc11b993107f71b538262f08ae07fd0e595297ce776f641b5435b38}"
LIBSID_VER="${LIBSIDPLAYFP_VERSION:-3.1.2}"
LIBSID_SHA="${LIBSIDPLAYFP_SHA256:-6d16c20e523ac4d3e385531dafe247a830b59bcb4eb73a557f15cf4e7ae6da84}"

dest="${1:?usage: build.sh DEST_DIR [SOURCE_DIR]}"
srcdir="${2:-}"
here="$(cd "$(dirname "$0")" && pwd)"
cxx="${CXX:-c++}"
jobs="$( (nproc || sysctl -n hw.ncpu) 2>/dev/null || echo 2)"

work="$(mktemp -d "${TMPDIR:-/tmp}/sidmix.XXXXXX")"
trap 'rm -rf "$work"' EXIT

sha256() { if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1"; else shasum -a 256 "$1"; fi; }

# fetch <name> <version> <sha256>: the release tarball, verified, unpacked in $work/<name>
fetch() {
  tgz="$work/$1.tar.gz"
  if [ -n "$srcdir" ] && [ -f "$srcdir/$1-$2.tar.gz" ]; then
    cp "$srcdir/$1-$2.tar.gz" "$tgz"
  else
    curl -sfL --max-time 300 \
      "https://github.com/libsidplayfp/$1/releases/download/v$2/$1-$2.tar.gz" -o "$tgz"
  fi
  got="$(sha256 "$tgz" | cut -d' ' -f1)"
  if [ "$got" != "$3" ]; then
    echo "build.sh: $1-$2.tar.gz: SHA-256 $got, expected $3" >&2
    exit 1
  fi
  mkdir -p "$work/$1"
  tar xzf "$tgz" -C "$work/$1" --strip-components=1
}

fetch libresidfp "$RESIDFP_VER" "$RESIDFP_SHA"
fetch libsidplayfp "$LIBSID_VER" "$LIBSID_SHA"
for p in "$here"/patches/*.patch; do
  [ -f "$p" ] || continue
  (cd "$work/libsidplayfp" && patch -p1 --no-backup-if-mismatch < "$p" >/dev/null)
done

prefix="$work/prefix"
( cd "$work/libresidfp" \
  && ./configure --prefix="$prefix" --disable-shared --enable-static --quiet \
  && make -j"$jobs" >/dev/null && make install >/dev/null )
( cd "$work/libsidplayfp" \
  && PKG_CONFIG_PATH="$prefix/lib/pkgconfig" ./configure --prefix="$prefix" \
       --disable-shared --enable-static --without-usbsid --without-exsid --quiet \
  && make -j"$jobs" >/dev/null && make install >/dev/null )

# (libsidplayfp's Libs.private: libresidfp and the thread library)
libs="$(PKG_CONFIG_PATH="$prefix/lib/pkgconfig" pkg-config --static --libs libsidplayfp 2>/dev/null \
        || echo "-L$prefix/lib -lsidplayfp -lresidfp -lpthread")"
# (-DNDEBUG as sidplayfp's own build.  Before sidplayfp 3.2.3 its mixer
# divided a signed sample by an unsigned volume in a fade, failing the
# mixer's 16-bit assert for every negative sample; the mixer here is 3.2.3's)
# shellcheck disable=SC2086
"$cxx" -O2 -std=c++17 -DNDEBUG -I"$prefix/include" -I"$here" \
  "$here/sidmix.cpp" "$here/mixer.cpp" $libs -o "$work/sidmix"

mkdir -p "$dest"
install -m 0755 "$work/sidmix" "$dest/sidmix"
"$dest/sidmix" --version
