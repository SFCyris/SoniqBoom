#!/bin/sh
# SPDX-FileCopyrightText: 2026 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Build soundmonrender (SoundMon modules → WAV, a port of NostalgicPlayer's
# SoundMon player).
#
#   [LICENSE_DIR=dir] build.sh DEST_DIR
#
# Installs DEST_DIR/soundmonrender (and, with LICENSE_DIR, NostalgicPlayer's
# licence as NostalgicPlayer-LICENSE).  soundmonrender.c is one C99 file
# using libc and libm only; nothing is downloaded.  Needs a C compiler.
# Licences: soniqboom/native/soundmonrender/README.md.
set -eu

dest="${1:?usage: build.sh DEST_DIR}"
here="$(cd "$(dirname "$0")" && pwd)"
cc="${CC:-cc}"

work="$(mktemp -d "${TMPDIR:-/tmp}/soundmonrender.XXXXXX")"
trap 'rm -rf "$work"' EXIT

# -ffp-contract=off: no fused multiply-adds in the LED filter (one rounding
# per operation, the same render on every platform).
"$cc" -O2 -std=c99 -ffp-contract=off "$here/soundmonrender.c" -lm -o "$work/soundmonrender"

mkdir -p "$dest"
install -m 0755 "$work/soundmonrender" "$dest/soundmonrender"
if [ "${LICENSE_DIR:-}" ]; then
  mkdir -p "$LICENSE_DIR"
  cp "$here/NostalgicPlayer-LICENSE" "$LICENSE_DIR/NostalgicPlayer-LICENSE"
fi
"$dest/soundmonrender" --version
