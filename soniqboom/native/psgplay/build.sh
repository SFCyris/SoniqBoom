#!/bin/sh
# SPDX-FileCopyrightText: 2026 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Build psgplay (Atari ST SNDH → WAV) at a pinned commit, unmodified, as
# install.sh and the Docker image do (their PSGPLAY_COMMIT; core/players.py
# passes the Dockerfile's).
#
#   build.sh DEST_DIR
#
# Installs DEST_DIR/psgplay.  Needs git, make and a C compiler.  The checkout
# is read-only for the submodules' own pins (git submodule update).
set -eu

PSGPLAY_COMMIT="${PSGPLAY_COMMIT:-6f1c39ffdacd4e568893c634033a571b2a34a01a}"

dest="${1:?usage: build.sh DEST_DIR}"
jobs="${JOBS:-$( (nproc || sysctl -n hw.ncpu) 2>/dev/null || echo 2)}"
work="$(mktemp -d "${TMPDIR:-/tmp}/psgplay.XXXXXX")"
trap 'rm -rf "$work"' EXIT

git clone -q https://github.com/frno7/psgplay.git "$work/psgplay"
git -C "$work/psgplay" checkout -q "$PSGPLAY_COMMIT"
git -C "$work/psgplay" submodule update -q --init --recursive
make -C "$work/psgplay" -j"$jobs" psgplay
mkdir -p "$dest"
cp "$work/psgplay/psgplay" "$dest/psgplay"
chmod 755 "$dest/psgplay"
"$dest/psgplay" --version
