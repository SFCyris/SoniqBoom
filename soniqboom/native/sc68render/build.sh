#!/bin/sh
# SPDX-FileCopyrightText: 2026 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Build sc68render (an .sc68 disk rendered by sc68 2.2.1's own libraries, with
# a voice mask and a YM register log) against the pinned sc68 2.2.1 release —
# the one the server's sc68 player is (Homebrew's on macOS, built from this
# same archive in the Docker image and by install.sh on Linux).
#
#   [LICENSE_DIR=dir] build.sh DEST_DIR [SC68_SRC]
#
# Installs DEST_DIR/sc68render (and, with LICENSE_DIR, sc68's COPYING and
# AUTHORS in its sc68/ folder).  SC68_SRC: the release archive or its
# unpacked folder; without it the archive is downloaded from SourceForge and
# checked against SC68_SHA256.  sc68's sources are NOT modified: its build
# gets the three fixes the Dockerfile's sc68 build makes (fresh config.guess /
# config.sub where automake has them; the six `#if @HAVE_*@` knobs its
# configure leaves unsubstituted; -O3 → -O1 and the CFLAGS a modern compiler
# needs), and only its static libraries are linked.  Needs make, a C compiler,
# zlib's headers and curl (or SC68_SRC).  Licences: README.md.
set -eu

SC68_URL="${SC68_URL:-https://downloads.sourceforge.net/project/sc68/sc68/2.2.1/sc68-2.2.1.tar.gz}"
SC68_SHA256="${SC68_SHA256:-d7371f0f406dc925debf50f64df1f0700e1d29a8502bb170883fc41cc733265f}"
dest="${1:?usage: build.sh DEST_DIR [SC68_SRC]}"
here="$(cd "$(dirname "$0")" && pwd)"
cc="${CC:-cc}"
jobs="${JOBS:-$( (nproc || sysctl -n hw.ncpu) 2>/dev/null || echo 2)}"

work="$(mktemp -d "${TMPDIR:-/tmp}/sc68render.XXXXXX")"
trap 'rm -rf "$work"' EXIT

_sha256() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1
  else shasum -a 256 "$1" | cut -d' ' -f1; fi
}

src="$work/sc68-2.2.1"
if [ -n "${2:-}" ] && [ -d "$2" ]; then
  cp -R "$2" "$src"
else
  tgz="${2:-}"
  if [ -z "$tgz" ]; then
    tgz="$work/sc68.tar.gz"
    curl -fsSL --max-time 300 -o "$tgz" "$SC68_URL"
  fi
  got="$(_sha256 "$tgz")"
  if [ "$got" != "$SC68_SHA256" ]; then
    echo "build.sh: $(basename "$tgz") has SHA-256 $got, expected $SC68_SHA256" >&2
    exit 1
  fi
  mkdir -p "$src"
  tar -xzf "$tgz" -C "$src" --strip-components=1
fi
[ -f "$src/api68/api68.c" ] && [ -f "$src/io68/ymemul.c" ] \
  || { echo "build.sh: $src is not the sc68 2.2.1 source" >&2; exit 1; }

cd "$src"
# 1. config.guess / config.sub of 2003 don't know aarch64 / arm64: automake's
for f in config.guess config.sub; do
  for d in /usr/share/automake-* /opt/homebrew/share/automake-* /usr/local/share/automake-*; do
    if [ -f "$d/$f" ]; then cp "$d/$f" "./$f"; break; fi
  done
done
build="$("$cc" -dumpmachine 2>/dev/null || true)"
case "$build" in arm64-apple-*) build="aarch64-apple-${build#arm64-apple-}" ;; esac
# 2. the knobs configure leaves as `#if @HAVE_…@`
sed -e 's/#if @HAVE_VSPRINTF@/#if 1/'  -e 's/#if @HAVE_VSNPRINTF@/#if 1/' \
    -e 's/#if @HAVE_GETENV@/#if 1/'     -e 's/#if @HAVE_ZLIB_H@/#if 1/' \
    -e 's/#if @HAVE_READLINE_READLINE_H@/#if 0/' \
    -e 's/#if @HAVE_READLINE_HISTORY_H@/#if 0/' config_platform68.h.in > "$work/cp.in"
cat "$work/cp.in" > config_platform68.h.in
# 3. a modern compiler's errors back to warnings (gcc 14: implicit
#    declarations, the allocator's pointer types; clang 15+: function pointer
#    types), static libraries only
cflags="-fcommon -w"
for flag in -Wno-implicit-function-declaration -Wno-error=incompatible-pointer-types \
            -Wno-incompatible-function-pointer-types -Wno-int-conversion; do
  if printf 'int main(void){return 0;}\n' | "$cc" -Werror=unknown-warning-option $flag \
       -x c -o /dev/null - >/dev/null 2>&1 \
     || printf 'int main(void){return 0;}\n' | "$cc" $flag -x c -o /dev/null - >/dev/null 2>&1; then
    cflags="$cflags $flag"
  fi
done
cfg_build=""
[ -n "$build" ] && cfg_build="--build=$build"
# shellcheck disable=SC2086
CC="$cc" CFLAGS="$cflags" ./configure --prefix="$work/prefix" $cfg_build \
  --disable-shared --enable-static >"$work/configure.log" 2>&1 \
  || { tail -30 "$work/configure.log" >&2; echo "build.sh: sc68's configure failed" >&2; exit 1; }
find . -name Makefile -exec sed -i.bak 's/-O3/-O1/g' {} +
for d in unice68 file68 emu68 io68 api68; do
  { make -C "$d" -j"$jobs" >>"$work/make.log" 2>&1 \
    || make -C "$d" -j1 >>"$work/make.log" 2>&1; } \
    || { tail -40 "$work/make.log" >&2; echo "build.sh: sc68's $d failed to build" >&2; exit 1; }
done
libs=""
for l in api68/libapi68.a io68/libio68.a emu68/libemu68.a file68/libfile68.a unice68/libunice68.a; do
  # (libtool keeps them in .libs/)
  a="$(dirname "$l")/.libs/$(basename "$l")"
  [ -f "$a" ] || a="$l"
  [ -f "$a" ] || { echo "build.sh: $l was not built" >&2; exit 1; }
  libs="$libs $src/$a"
done

# shellcheck disable=SC2086
"$cc" -O2 -fcommon -Wall -Wno-unused-function -DHAVE_CONFIG_H -I"$src" -I"$src/emu68" -I"$src/io68" -I"$src/file68" -I"$src/api68" \
  -c "$here/sc68render.c" -o "$work/sc68render.o"
# shellcheck disable=SC2086
"$cc" "$work/sc68render.o" $libs -lz -lm -o "$work/sc68render"

mkdir -p "$dest"
install -m 0755 "$work/sc68render" "$dest/sc68render"
if [ "${LICENSE_DIR:-}" ]; then
  mkdir -p "$LICENSE_DIR/sc68"
  cp "$src/COPYING" "$src/AUTHORS" "$LICENSE_DIR/sc68/"
fi
"$dest/sc68render" --version
