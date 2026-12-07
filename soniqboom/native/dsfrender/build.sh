#!/bin/sh
# SPDX-FileCopyrightText: 2026 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Build dsfrender (Sega Dreamcast / Naomi DSF and Sega Saturn SSF → WAV)
# against a pinned Highly Theoretical and psflib.
#
#   [LICENSE_DIR=dir] build.sh DEST_DIR [HT_SOURCE_DIR PSFLIB_SOURCE_DIR]
#
# Installs DEST_DIR/dsfrender (and, with LICENSE_DIR, the licence files).
# Without the source folders, Highly Theoretical is cloned at HT_COMMIT and
# psflib at PSFLIB_COMMIT.  Of Highly Theoretical: sega.c, dcsound.c, yam.c,
# arm.c (the Dreamcast) and satsound.c with its default 68000 core, C68K
# (Core/c68k/c68k.c, c68kexec.c; GPL-2.0-or-later; C68K_NO_JUMP_TABLE: the
# opcode files are a switch's cases) for the Saturn — not Musashi
# (Core/m68k: "free for any non-commercial purpose") nor Starscream (x86
# assembly) — and of psflib only psflib.c.  yam.c's x86 `regparm`
# calling-convention attribute is compiled away (-D'regparm(n)='); C68K's
# fetch pointer is an integer type that satsound.c hands a pointer
# (-Wno-error=int-conversion: an error by default in clang 15+ and GCC 14+).
# C68K's opcode file takes a few minutes to compile.  Highly Theoretical's yam.c and yam.h
# get patches/*.patch (README.md, "Changes to Highly Theoretical"), on a copy
# when the source folders are the caller's.  Needs a C compiler, git, patch
# and zlib's headers.  Licences: soniqboom/native/dsfrender/README.md.
set -eu

HT_COMMIT="${HT_COMMIT:-2998a4bf550949cd2daee249e725a64462cf15e0}"
PSFLIB_COMMIT="${PSFLIB_COMMIT:-95509e0c6f13d769593bbf51a1b0e0efdc355ba1}"
dest="${1:?usage: build.sh DEST_DIR [HT_SOURCE_DIR PSFLIB_SOURCE_DIR]}"
here="$(cd "$(dirname "$0")" && pwd)"
cc="${CC:-cc}"

work="$(mktemp -d "${TMPDIR:-/tmp}/dsfrender.XXXXXX")"
trap 'rm -rf "$work"' EXIT

if [ "${2:-}" ]; then
  ht="$2"
  pl="${3:?usage: build.sh DEST_DIR [HT_SOURCE_DIR PSFLIB_SOURCE_DIR]}"
else
  ht="$work/Highly_Theoretical"
  pl="$work/psflib"
  git clone --quiet https://github.com/kode54/Highly_Theoretical.git "$ht"
  git -C "$ht" checkout --quiet "$HT_COMMIT"
  git clone --quiet https://github.com/kode54/psflib.git "$pl"
  git -C "$pl" checkout --quiet "$PSFLIB_COMMIT"
fi

# patches/*.patch, made for HT_COMMIT with LF line ends (the files have CRLF)
core="$work/Core"
mkdir -p "$core/c68k"
cp "$ht"/Core/*.c "$ht"/Core/*.h "$core/"
cp "$ht"/Core/c68k/*.c "$ht"/Core/c68k/*.h "$ht"/Core/c68k/*.inc "$core/c68k/"
for f in yam.c yam.h; do
  tr -d '\r' < "$core/$f" > "$core/$f.lf" && mv "$core/$f.lf" "$core/$f"
done
[ -f "$here/patches/highly-theoretical-instruments.patch" ] \
  || { echo "build.sh: patches/highly-theoretical-instruments.patch is missing" >&2; exit 1; }
# (-N: a source that has a patch already is an error, not a patch taken back
# out; -F0: the patch's lines as they are, no near match)
for p in "$here"/patches/*.patch; do
  (cd "$work" && patch -p1 -N -F0 --no-backup-if-mismatch < "$p" >/dev/null) \
    || { echo "build.sh: $(basename "$p") does not apply to Highly Theoretical $HT_COMMIT" >&2; exit 1; }
done
"$cc" -O2 -std=gnu99 -w -Wno-error=int-conversion \
  -DEMU_COMPILE -DEMU_LITTLE_ENDIAN -DHAVE_STDINT_H -DC68K_NO_JUMP_TABLE -D'regparm(n)=' \
  -DHT_COMMIT="\"$(echo "$HT_COMMIT" | cut -c1-12)\"" \
  -DPSFLIB_COMMIT="\"$(echo "$PSFLIB_COMMIT" | cut -c1-12)\"" \
  -I"$core" -I"$pl" \
  "$here/dsfrender.c" \
  "$core/sega.c" "$core/dcsound.c" "$core/yam.c" "$core/arm.c" \
  "$core/satsound.c" "$core/c68k/c68k.c" "$core/c68k/c68kexec.c" \
  "$pl/psflib.c" \
  -lz -lm -o "$work/dsfrender"

mkdir -p "$dest"
install -m 0755 "$work/dsfrender" "$dest/dsfrender"
# LICENSE_DIR: where Highly Theoretical's and psflib's licence files go.
if [ "${LICENSE_DIR:-}" ]; then
  mkdir -p "$LICENSE_DIR"
  cp "$ht/LICENSE.TXT" "$LICENSE_DIR/Highly_Theoretical-LICENSE.TXT"
  cp "$pl/LICENSE" "$LICENSE_DIR/psflib-LICENSE"
fi
"$dest/dsfrender" --version
