#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

# SoniqBoom installer — macOS (Homebrew) and Linux (apt / dnf / pacman / zypper).
# Usage: bash install.sh
set -euo pipefail

BOLD=$(tput bold 2>/dev/null || true)
RESET=$(tput sgr0 2>/dev/null || true)
GREEN='\033[0;32m'; YELLOW='\033[1;33m'; RED='\033[0;31m'; NC='\033[0m'

info()    { echo -e "${GREEN}▶ $*${NC}"; }
warn()    { echo -e "${YELLOW}⚠ $*${NC}"; }
section() { echo -e "\n${BOLD}── $* ──${RESET}"; }
die()     { echo -e "${RED}✗ $*${NC}" >&2; exit 1; }

# ── Self-contained bundling (macOS) ──────────────────────────────────────────
# From-source renderers (zxtune123, sidplayfp) link Homebrew dylibs dynamically,
# so a later `brew upgrade` can orphan them (dyld "Symbol not found" / "Library
# not loaded").  These copy a binary's full non-system dylib closure next to it
# and repoint every reference to @loader_path, so it carries its own libs and no
# future upgrade can break it.  Call _bundle_selfcontained with errexit+nounset
# OFF (the array/otool/grep plumbing legitimately returns non-zero).
_deps_src(){  # <macho> -> absolute SOURCE paths of bundle-worthy deps (resolves @loader_path)
  local f="$1" dir; dir="$(cd "$(dirname "$f")" 2>/dev/null && pwd)"
  otool -L "$f" | awk '/\(compatibility version/{print $1}' | while read -r p; do
    case "$p" in
      /usr/lib/*|/System/*|"") ;;                          # system: skip
      @loader_path/*) echo "$dir/${p#@loader_path/}" ;;    # sibling: resolve to abs
      @rpath/*|@executable_path/*) ;;                       # unsupported: leak-check catches
      /*) echo "$p" ;;                                      # absolute non-system: include
    esac
  done
}
_bundle_selfcontained(){  # <src_binary> <dest_dir>; non-zero on leak/missing dep
  local src="$1" dest="$2" base; base="$(basename "$src")"
  mkdir -p "$dest"; cp "$src" "$dest/$base"; chmod u+w "$dest/$base"
  local -a todo closure=(); todo=($(_deps_src "$src"))
  while [ "${#todo[@]}" -gt 0 ]; do
    local dep="${todo[0]}"; todo=("${todo[@]:1}")
    case " ${closure[*]} " in *" $dep "*) continue;; esac
    [ -f "$dep" ] || { warn "  bundle: dep not found: $dep"; continue; }
    closure+=("$dep"); todo+=($(_deps_src "$dep"))
  done
  local dep b f p
  for dep in "${closure[@]}"; do                            # copy each in; clean @loader_path id
    b="$(basename "$dep")"; cp "$dep" "$dest/$b"; chmod u+w "$dest/$b"
    install_name_tool -id "@loader_path/$b" "$dest/$b" 2>/dev/null
  done
  for f in "$dest/$base" "$dest"/*.dylib; do                # repoint absolute non-system deps
    [ -e "$f" ] || continue
    for p in $(otool -L "$f" | awk '/\(compatibility version/{print $1}' | grep -E '^/' | grep -vE '^/usr/lib/|^/System/'); do
      install_name_tool -change "$p" "@loader_path/$(basename "$p")" "$f" 2>/dev/null
    done
  done
  for f in "$dest/$base" "$dest"/*.dylib; do codesign --force --sign - "$f" >/dev/null 2>&1; done
  local leak=""                                             # falsifiable self-containment check
  for f in "$dest"/*; do
    for p in $(otool -L "$f" | awk '/\(compatibility version/{print $1}'); do
      case "$p" in
        /usr/lib/*|/System/*|"") ;;
        @loader_path/*) [ -f "$dest/${p#@loader_path/}" ] || leak="$leak ${p}[missing]" ;;
        *) leak="$leak $p" ;;
      esac
    done
  done
  [ -z "${leak// /}" ] || { warn "  bundle: unbundled refs remain:$leak"; return 1; }
  return 0
}
_install_selfcontained(){  # <stage_dir> <dest_bin_dir>: install binary+dylibs, root-owned-safe
  local stage="$1" dest="$2" sudo="" f
  [ -w "$dest" ] || sudo="sudo"
  if [ -n "$sudo" ] && ! command -v sudo &>/dev/null; then
    warn "cannot write $dest — copy $stage/* there by hand"; return 1
  fi
  # (each old file removed first: a render running the old binary keeps its
  # own copy; overwriting a running binary or dylib in place can kill it)
  for f in "$stage"/*; do $sudo rm -f "$dest/$(basename "$f")"; done
  $sudo cp "$stage"/* "$dest/" || { warn "could not install to $dest"; return 1; }
}
_sid_pinned(){  # <sidplayfp>: is it the sidplayfp / libsidplayfp the pins name (SIDCLI_VER, LIBSID_VER)?
  local v; v="$("$1" --version 2>/dev/null)" || return 1
  printf '%s\n' "$v" | grep -q "^sidplayfp ${SIDCLI_VER:-?}\$" \
    && printf '%s\n' "$v" | grep -q "libsidplayfp ${LIBSID_VER:-?}\$"
}

# ── Renderer cleanup (--clean / --rebuild) ───────────────────────────────────
# Remove ONLY the renderers install.sh built from source (real files in the
# install prefix) + their bundled @loader_path dylib closure + the build-on-first-
# use helpers.  A Homebrew-managed player is a symlink into the Cellar — brew owns
# it, so we skip it (the operator uses `brew reinstall <name>`).  Call with
# errexit+nounset OFF (array/otool/grep plumbing).
_clean_bundled_siblings(){  # <binary> <dir>: rm the binary's transitive @loader_path dylibs
  command -v otool >/dev/null 2>&1 || return 0
  local bin="$1" dir="$2"
  local -a todo seen=()
  todo=($(otool -L "$bin" 2>/dev/null | awk '/\(compatibility version/{print $1}' | sed -n 's#^@loader_path/##p'))
  while [ "${#todo[@]}" -gt 0 ]; do
    local n="${todo[0]}"; todo=("${todo[@]:1}")
    case " ${seen[*]} " in *" $n "*) continue;; esac
    [ -f "$dir/$n" ] || continue
    seen+=("$n")
    todo+=($(otool -L "$dir/$n" 2>/dev/null | awk '/\(compatibility version/{print $1}' | sed -n 's#^@loader_path/##p' | grep -vFx "$n"))
  done
  local n; for n in "${seen[@]}"; do rm -f "$dir/$n"; done
}
_remove_listed(){  # <list> <name>: remove the /usr/local files a staged install listed, then the directories it made (lines ending in /), once empty
  local s="" f d
  [ "$(id -u)" = 0 ] || ! command -v sudo >/dev/null 2>&1 || s=sudo
  while IFS= read -r f; do
    case "$f" in */) ;; /usr/local/*) $s rm -f "$f" 2>/dev/null || true ;; esac
  done <"$1"
  # (deepest first; a directory something else put a file in stays)
  { grep '^/usr/local/.*/$' "$1" || true; } | sort -r | while IFS= read -r d; do
    $s rmdir "$d" 2>/dev/null || true
  done
  for d in "/usr/local/lib/$2" "/usr/local/share/$2" "/usr/local/include/$2"; do
    [ -d "$d" ] && { $s find "$d" -depth -type d -empty -delete 2>/dev/null || true; }
  done
  return 0
}
_listed(){  # <file>: is it in one of install.sh's install lists?
  grep -qxF -- "$1" "$SB_LIB_PREFIX"/*.files 2>/dev/null
}
_kept(){  # <file>: keep this copy?  One outside /usr/local, or one install.sh's lists name
  [ -n "$1" ] || return 1
  case "$1" in /usr/local/*) _listed "$1" ;; *) return 0 ;; esac
}
_own(){  # <file>: is this installed copy one to keep?  Linux: _kept (an unlisted copy in /usr/local is rebuilt, which lists it); macOS: yes
  [ "$PLATFORM" != "linux" ] || _kept "$1"
}
_put_bin(){  # <file> <bin dir>: install a built binary there — Linux /usr/local/bin: staged, listed in $SB_LIB_PREFIX/<name>.files
  local n st; n="$(basename "$1")"
  if [ "$PLATFORM" = "linux" ] && [ "$2" = /usr/local/bin ]; then
    st="$(mktemp -d)"
    if mkdir -p "$st/stage/usr/local/bin" && install -m0755 "$1" "$st/stage/usr/local/bin/$n" \
        && _install_staged "$st/stage" "$n"; then
      rm -rf "$st"; return 0
    fi
    # (once the copy has begun: what it copied goes, so no half-listed install stays)
    [ ! -f "$st/stage.files" ] || _drop_listed "$st" "$n"
    rm -rf "$st"; return 1
  fi
  # (the old binary is removed, then the new one copied in)
  if [ -w "$2" ]; then rm -f "$2/$n" && cp "$1" "$2/$n"
  elif command -v sudo &>/dev/null; then sudo rm -f "$2/$n" && sudo cp "$1" "$2/$n"
  else return 1; fi
}
_clean_renderers(){
  local bindir removed=0 name bin f
  if [ "$(uname -s)" = "Linux" ]; then bindir=/usr/local/bin     # (install.sh's, Linuxbrew or not)
  else bindir="$(brew --prefix 2>/dev/null || echo /usr/local)/bin"; fi
  # (macOS: these come from Homebrew; Linux: removed below, only install.sh's own)
  if [ "$(uname -s)" != "Linux" ]; then
    for name in uade123 sc68 adplay fluidsynth lha; do
      if [ -L "$bindir/$name" ]; then
        case "$name" in lha) f=lhasa ;; fluidsynth) f=fluid-synth ;; uade123) f=uade ;; *) f="$name" ;; esac
        warn "  $name is Homebrew-managed (symlink) — skipping (use 'brew reinstall $f')"
      fi
    done
  fi
  local renderers="zxtune123 sidplayfp psgplay kssrender dsfrender milkyrender mlrender mdxrender \
              gt2reloc sunvoxrender furnace-headless xmprender sawteethrender soundmonrender \
              midirender sc68render oplvoices sidmix"
  # (macOS: by name, Homebrew's symlinks skipped; Linux: below, by the install lists)
  for name in $renderers; do
    bin="$bindir/$name"
    if [ "$(uname -s)" = "Linux" ]; then :
    elif [ -L "$bin" ]; then
      warn "  $name is Homebrew-managed (symlink) — skipping (use 'brew reinstall $name')"
    elif [ -f "$bin" ]; then
      _clean_bundled_siblings "$bin" "$bindir"
      { rm -f "$bin" 2>/dev/null || { command -v sudo >/dev/null 2>&1 && sudo rm -f "$bin"; }; } \
        && { info "  removed $name + bundled libs"; removed=$((removed + 1)); }
    fi
  done
  # Linux: only what install.sh installed — openmpt123, adplay and fluidsynth
  # whose library path is its own prefix; everything else (uade, sc68, lhasa,
  # libgme, the SID chain and the renderers above) by the files its install
  # list names; then the prefixes (libopenmpt, AdPlug, FluidSynth, uade's
  # helper libraries).  A same-named file in no list (an install.sh's from
  # before the lists — 2.5.0 put uade's helper libraries and headers in
  # /usr/local — or one of your own), or an openmpt123 / adplay / fluidsynth
  # linking other libraries, is left where it is, and named.  (An install run
  # rebuilds such a copy in /usr/local over it, which puts it in a list.)
  if [ "$(uname -s)" = "Linux" ]; then
    local own left=""
    for own in openmpt123:libopenmpt adplay:adplug fluidsynth:fluidsynth; do
      bin="/usr/local/bin/${own%%:*}"
      [ -f "$bin" ] && [ ! -L "$bin" ] || continue
      case "$(readelf -d "$bin" 2>/dev/null; env -u LD_LIBRARY_PATH ldd "$bin" 2>/dev/null)" in
        *"$SB_LIB_PREFIX/${own#*:}/"*)
          { rm -f "$bin" 2>/dev/null || { command -v sudo >/dev/null 2>&1 && sudo rm -f "$bin"; }; } \
            && { info "  removed ${own%%:*}"; removed=$((removed + 1)); } ;;
        *) left="$left $bin" ;;
      esac
    done
    for f in /usr/local/bin/uade123 /usr/local/bin/sc68 /usr/local/bin/lha /usr/local/lib/libgme.so.* \
             /usr/local/lib/libbencodetools.so /usr/local/lib/libzakalwe.so /usr/local/bin/bencat \
             /usr/local/include/bencodetools /usr/local/include/zakalwe \
             /usr/local/lib/libsidplayfp.* /usr/local/lib/libresidfp.* /usr/local/lib/libstilview.* \
             /usr/local/lib/pkgconfig/libsidplayfp.pc /usr/local/lib/pkgconfig/libresidfp.pc \
             /usr/local/lib/pkgconfig/libstilview.pc /usr/local/include/sidplayfp \
             /usr/local/include/residfp /usr/local/include/stilview /usr/local/bin/stilview \
             $(for name in $renderers; do echo "/usr/local/bin/$name"; done); do
      # (a directory: when it holds a file in no list)
      if [ -d "$f" ] && [ ! -L "$f" ]; then
        find "$f" ! -type d 2>/dev/null | { while IFS= read -r bin; do _listed "$bin" || exit 0; done; exit 1; } \
          && left="$left $f/"
      elif [ -e "$f" ] || [ -L "$f" ]; then
        _listed "$f" || left="$left $f"
      fi
    done
    for f in "$SB_LIB_PREFIX"/*.files; do
      [ -f "$f" ] || continue
      name="$(basename "$f" .files)"
      _remove_listed "$f" "$name" \
        && { info "  removed $name (the files its install list names)"; removed=$((removed + 1)); }
    done
    # (a directory one list made can hold another list's files: once more, now all are gone)
    { cat "$SB_LIB_PREFIX"/*.files 2>/dev/null || true; } | { grep '^/usr/local/.*/$' || true; } | sort -ru \
      | while IFS= read -r f; do rmdir "$f" 2>/dev/null || { command -v sudo >/dev/null 2>&1 && sudo rmdir "$f" 2>/dev/null; } || true; done
    [ -n "$left" ] && warn "  left (in no install list — an older install.sh's or your own; remove by hand if unwanted):$left"
    if [ -d "$SB_LIB_PREFIX" ]; then
      { rm -rf "$SB_LIB_PREFIX" 2>/dev/null || { command -v sudo >/dev/null 2>&1 && sudo rm -rf "$SB_LIB_PREFIX"; }; } \
        && info "  removed libopenmpt / AdPlug / FluidSynth / uade's libraries ($SB_LIB_PREFIX)"
    fi
    { /sbin/ldconfig || ldconfig || { command -v sudo >/dev/null 2>&1 && sudo ldconfig; }; } >/dev/null 2>&1
  fi
  # (the ones the server built for itself — soniqboom/core/players.py)
  if [ -d "$DATA_DIR/players/bin" ]; then
    rm -rf "$DATA_DIR/players/bin" "$DATA_DIR/players/state.json" \
      && { info "  removed the players SoniqBoom built ($DATA_DIR/players/bin)"; removed=$((removed + 1)); }
  fi
  for name in ym2wav hvl2wav; do
    if [ -f "$DATA_DIR/native/$name" ]; then
      rm -f "$DATA_DIR/native/$name" && { info "  removed $name (rebuilds on first play)"; removed=$((removed + 1)); }
    fi
  done
  info "cleaned $removed renderer artifact(s)"
}

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$SCRIPT_DIR/.venv"

# Linux: AdPlug and FluidSynth built by this script live in their own
# prefixes here (their binaries copied into /usr/local/bin), so no other
# program loads their libraries or headers.
SB_LIB_PREFIX="/usr/local/lib/soniqboom"

# _dockerfile_arg NAME — the Docker image's pin NAME (its `ARG NAME=` line).
_dockerfile_arg() { sed -n "s/^ARG $1=//p" "$SCRIPT_DIR/Dockerfile" 2>/dev/null | head -1; }
# The versions in the Docker image's download URLs (libgme, uade, sc68).
_libgme_version() { _dockerfile_arg LIBGME_URL | sed -n 's#.*/download/\([0-9][0-9.]*\)/libgme-.*#\1#p'; }
_uade_version()   { _dockerfile_arg UADE_URL   | sed -n 's#.*/uade-\([0-9][0-9.]*\)\.tar\..*#\1#p'; }
_sc68_version()   { _dockerfile_arg SC68_URL   | sed -n 's#.*/sc68-\([0-9][0-9.]*\)\.tar\..*#\1#p'; }

# ── Minimum versions (Homebrew) ──────────────────────────────────────────────
# A Homebrew formula older than the version the Docker image builds is
# upgraded with `brew upgrade <formula>` (Homebrew upgrades what that formula
# needs with it; never a blanket `brew upgrade`).  A formula Homebrew doesn't
# manage is left alone.  The same functions are in
# installer/Setup Dependencies.command (tests/test_licensing.py keeps the two
# identical).
# >>> brew-min-version (shared with installer/Setup Dependencies.command)
_ver_lt() {  # A B: is version A older than version B?  (numeric fields; a Homebrew _N revision is ignored)
  local a="${1%%_*}" b="${2%%_*}" i=0 x y
  local -a A B
  IFS=. read -r -a A <<< "$a"
  IFS=. read -r -a B <<< "$b"
  while [ "$i" -lt "${#A[@]}" ] || [ "$i" -lt "${#B[@]}" ]; do
    x="${A[$i]:-0}"; x="${x%%[!0-9]*}"; x="$((10#${x:-0}))"
    y="${B[$i]:-0}"; y="${y%%[!0-9]*}"; y="$((10#${y:-0}))"
    [ "$x" -lt "$y" ] && return 0
    [ "$x" -gt "$y" ] && return 1
    i=$((i + 1))
  done
  return 1
}
_brew_version() {  # FORMULA: the newest installed Homebrew version of FORMULA, or nothing
  local v best=""
  for v in $(brew list --versions "$1" 2>/dev/null | cut -d' ' -f2-); do
    if [ -z "$best" ] || _ver_lt "$best" "$v"; then best="$v"; fi
  done
  printf '%s' "$best"
}
_brew_at_least() {  # FORMULA MINIMUM: upgrade an installed FORMULA older than MINIMUM
  local f="$1" min="$2" have
  [ -n "$min" ] || return 0
  have="$(_brew_version "$f")"
  [ -n "$have" ] || return 0
  if ! _ver_lt "$have" "$min"; then
    info "$f $have (minimum $min)"
    return 0
  fi
  info "$f $have is older than $min — upgrading $f…"
  if ! brew upgrade "$f"; then
    warn "brew upgrade $f failed — $f stays at $have (SoniqBoom's Docker image uses $min)"
    return 0
  fi
  have="$(_brew_version "$f")"
  if [ -z "$have" ] || _ver_lt "$have" "$min"; then
    warn "$f is ${have:-not installed} — Homebrew has no $f $min yet (SoniqBoom's Docker image uses it): re-run later"
  else
    info "$f $have"
  fi
}
# <<< brew-min-version

# ── CLI options ──────────────────────────────────────────────────────────────
MODE=install
SLIM=0
SETUP_ARGS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --clean)   MODE=clean ;;
    --rebuild) MODE=rebuild ;;
    --slim)    SLIM=1 ;;
    --no-collections) SETUP_ARGS+=(--collections no) ;;
    --no-scene-info)  SETUP_ARGS+=(--scene-info no) ;;
    -h|--help)
      cat <<'EOF'
Usage: install.sh [--slim] [--no-collections] [--no-scene-info]
                  [--clean | --rebuild | --help]

  (no option)   Install/update SoniqBoom and its renderers (idempotent —
                already-present renderers are left as-is).
  --slim        Skip the slow zxtune123 build (~10-15 min on macOS).  These
                won't play: the PSF family — PSF, PSF2, USF, GSF, 2SF, NCSF, SSF
                (PlayStation / N64 / GBA / DS / Saturn rips; Dreamcast DSF rips
                play through dsfrender) — S98 and Farbrausch V2 (.v2m) files,
                the ZX Spectrum tracker modules (.pt3, .stc, .asc, …), MED 2-4
                modules and VGM files that use a chip other than the Sega PSG /
                YM2612.  Re-run without --slim to add them.
  --rebuild     Delete the from-source renderers, then run the install so they
                are rebuilt from scratch (combine with --slim to skip zxtune).
  --no-collections
                Don't add the online collections (Modland, HVSC, Aminet,
                scene.org) — without this flag you are asked once (default
                yes), about the ones not already there.
  --no-scene-info
                Don't set up the scene information (HVSC song lengths,
                Modland checksum list, UADE song database, Demozoo) — without
                this flag you are asked once (default yes), about the ones
                not already there.
                Both can be added later: soniqboom collections add,
                soniqboom scene-info add.
  --clean       Delete the from-source renderers and exit (no install).
  --help        Show this message.

--clean/--rebuild affect ONLY the renderers install.sh builds from source —
zxtune123, sidplayfp, psgplay (+ their bundled libraries), kssrender, dsfrender,
milkyrender, mlrender, mdxrender, gt2reloc, sunvoxrender, furnace-headless,
xmprender, sawteethrender, soundmonrender, midirender, sc68render, the voice
tools oplvoices and sidmix, on Linux
also the SID chain's libraries (libresidfp, libsidplayfp), the source-built
uade123/sc68, openmpt123 (libopenmpt), adplay (AdPlug), fluidsynth, lha and
libgme, and the build-on-first-use ym2wav/hvl2wav.
On Linux, all of them except openmpt123, adplay and fluidsynth are removed by
the file lists their install writes (/usr/local/lib/soniqboom/*.files) — the
files they installed and nothing else — and openmpt123, adplay and fluidsynth
only when they link the libraries under /usr/local/lib/soniqboom.  A same-named
copy in no list is left and named (one of your own, or an older install.sh's,
such as the uade helper libraries and headers install.sh 2.5.0 put in
/usr/local); an install run builds the renderers over such a copy in
/usr/local, which puts them in a list.
Homebrew-managed players (macOS: the formulae fluid-synth, libopenmpt, adplay,
lhasa, sc68, uade) are left untouched; use `brew reinstall <formula>` to
rebuild those.
EOF
      exit 0 ;;
    *) warn "unknown option: $1 (try --help)" ;;
  esac
  shift
done

OS_KIND="$(uname -s)"
case "$OS_KIND" in
  Darwin) PLATFORM=macos ;;
  Linux)  PLATFORM=linux ;;
  *)      die "Unsupported platform: $OS_KIND.  SoniqBoom targets macOS and Linux." ;;
esac
info "Detected platform: ${PLATFORM}"

# Data dir (mirrors run.sh) — where the build-on-first-use helpers live.
if [ -n "${SONIQBOOM_DATA_DIR:-}" ]; then
  DATA_DIR="$SONIQBOOM_DATA_DIR"
elif [ "$PLATFORM" = "macos" ]; then
  DATA_DIR="$HOME/Library/Application Support/SoniqBoom"
else
  DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/soniqboom"
fi

# --clean / --rebuild: wipe the from-source renderers up front.  --clean stops
# here; --rebuild falls through into the normal install, which rebuilds them.
if [ "$MODE" = clean ] || [ "$MODE" = rebuild ]; then
  section "Removing from-source renderers (--$MODE)"
  set +eu; _clean_renderers; set -eu
  if [ "$MODE" = clean ]; then
    info "Clean complete.  Run './install.sh' (or './install.sh --rebuild') to rebuild."
    exit 0
  fi
fi

# ── Pre-flight: tools we assume are already present ──────────────────────────
# On Linux we build a couple of players from source (git clone + make), and git
# and curl are NOT pulled in by the package installs below — so check for them up
# front and fail with one clear message instead of a cryptic error deep in the
# run.  (On macOS these arrive with the Xcode Command Line Tools that Homebrew
# triggers, so we don't pre-check there.)
if [ "$PLATFORM" = "linux" ]; then
  _missing=""
  command -v curl >/dev/null 2>&1 || _missing="$_missing curl"
  command -v git  >/dev/null 2>&1 || _missing="$_missing git"
  if [ -n "$_missing" ]; then
    die "Missing required tool(s):$_missing — install them first (e.g. 'sudo apt install -y$_missing', or the dnf/pacman/zypper equivalent), then re-run  bash install.sh"
  fi
fi

PYTHON=""

# ─────────────────────────────────────────────────────────────────────────────
# macOS (Homebrew) install path
# ─────────────────────────────────────────────────────────────────────────────
if [ "$PLATFORM" = "macos" ]; then

  section "Homebrew"
  if ! command -v brew &>/dev/null; then
    info "Installing Homebrew…"
    /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
    # Probe both common brew installation prefixes so Intel and Apple Silicon
    # Macs are equally supported.
    if [ -x /opt/homebrew/bin/brew ]; then
      eval "$(/opt/homebrew/bin/brew shellenv)"
    elif [ -x /usr/local/bin/brew ]; then
      eval "$(/usr/local/bin/brew shellenv)"
    fi
  fi
  info "Homebrew $(brew --version | head -1)"

  section "Core dependencies (Homebrew)"

  if ! brew list python@3.12 &>/dev/null; then
    info "Installing python@3.12…"
    brew install python@3.12
  fi
  PYTHON="$(brew --prefix python@3.12)/bin/python3.12"
  info "Python: $($PYTHON --version)"

  # ffmpeg via Homebrew — we still install the system one because the rest of
  # the dependency tree (sidplayfp etc.) wants ffmpeg's libraries on PATH.
  # The bundled static ffmpeg is laid down by fetch_ffmpeg.py below as a
  # known-good fallback that SoniqBoom prefers at runtime if its DSD demuxer
  # set is more complete than the system build's.
  if ! command -v ffmpeg &>/dev/null; then
    info "Installing ffmpeg…"
    brew install ffmpeg
  fi
  info "ffmpeg (system): $(ffmpeg -version 2>&1 | head -1)"

  # sidplayfp (C64 SID) — built from source with the accurate reSIDfp engine.
  # Homebrew's libsidplayfp 3.x ships ONLY the lightweight `sidlite` engine
  # (reSIDfp was split into an external libresidfp that has no brew formula), and
  # a from-source binary linking Homebrew's rolling libsidplayfp gets orphaned by
  # the next `brew upgrade libsidplayfp` (dyld "Library not loaded").  So build the
  # whole chain — libresidfp → libsidplayfp(+reSIDfp) → sidplayfp CLI — into a
  # private prefix and bundle its dylib closure via @loader_path
  # (_bundle_selfcontained).  All three are GPL-2.0-or-later, used at arm's length
  # (subprocess) and built from upstream source, so SoniqBoom's AGPL-3.0 is
  # unaffected.  The --version probe re-heals a present-but-orphaned binary.
  # An older build of ours (a real file — not Homebrew's symlink) is rebuilt
  # at the pins: a pin bump reaches an existing install (security fixes).
  RESIDFP_VER="1.3.0"; RESIDFP_SHA="6de8880dcfc11b993107f71b538262f08ae07fd0e595297ce776f641b5435b38"
  LIBSID_VER="3.1.2";  LIBSID_SHA="6d16c20e523ac4d3e385531dafe247a830b59bcb4eb73a557f15cf4e7ae6da84"
  SIDCLI_VER="3.2.3";  SIDCLI_SHA="083a21a80e5da57a0cef15451f326ea3dbb4c28e0b453daefad0814070a1a440"
  _SID_BIN="$(command -v sidplayfp 2>/dev/null || true)"
  if [ -n "$_SID_BIN" ] && "$_SID_BIN" --version &>/dev/null \
      && { _sid_pinned "$_SID_BIN" || [ -L "$_SID_BIN" ]; }; then
    info "sidplayfp already installed: $_SID_BIN"
  else
    if [ -n "$_SID_BIN" ] && "$_SID_BIN" --version &>/dev/null; then
      info "sidplayfp at $_SID_BIN is not the pinned sidplayfp ${SIDCLI_VER} / libsidplayfp ${LIBSID_VER} — rebuilding"
    fi
    BREW_PREFIX="$(brew --prefix 2>/dev/null || true)"
    if [ -z "$BREW_PREFIX" ]; then
      warn "sidplayfp: brew unavailable — skipping (SID disabled)"
    else
      brew install pkgconf 2>/dev/null || true
      SID_TMP="$(mktemp -d)"; SID_PREFIX="$SID_TMP/prefix"; mkdir -p "$SID_PREFIX"
      SID_PKGCONF="$SID_PREFIX/lib/pkgconfig:$BREW_PREFIX/lib/pkgconfig"
      info "Building the accurate SID chain (libresidfp→libsidplayfp→sidplayfp, ~2-3 min)…"
      _sid_get(){  # <url> <sha256> <file>: download and verify (the same pins as the Linux build)
        curl -sfL "$1" -o "$SID_TMP/$3" \
          && echo "$2  $SID_TMP/$3" | shasum -a 256 -c - >/dev/null 2>&1
      }
      _sid_lib(){  # <url> <sha256> <subdir> <log>: fetch + verify + configure + make + make install
        _sid_get "$1" "$2" s.tgz && tar xzf "$SID_TMP/s.tgz" -C "$SID_TMP" \
          && ( cd "$SID_TMP/$3" && PKG_CONFIG_PATH="$SID_PKGCONF" ./configure --prefix="$SID_PREFIX" --quiet \
               && make -j"$(sysctl -n hw.ncpu)" && make install ) >"$SID_TMP/$4" 2>&1
      }
      if _sid_lib "https://github.com/libsidplayfp/libresidfp/releases/download/v${RESIDFP_VER}/libresidfp-${RESIDFP_VER}.tar.gz" "$RESIDFP_SHA" "libresidfp-${RESIDFP_VER}" "1_residfp.log" \
         && _sid_lib "https://github.com/libsidplayfp/libsidplayfp/releases/download/v${LIBSID_VER}/libsidplayfp-${LIBSID_VER}.tar.gz" "$LIBSID_SHA" "libsidplayfp-${LIBSID_VER}" "2_libsid.log" \
         && _sid_get "https://github.com/libsidplayfp/sidplayfp/releases/download/v${SIDCLI_VER}/sidplayfp-${SIDCLI_VER}.tar.gz" "$SIDCLI_SHA" cli.tgz \
         && tar xzf "$SID_TMP/cli.tgz" -C "$SID_TMP" \
         && ( cd "$SID_TMP/sidplayfp-${SIDCLI_VER}" && PKG_CONFIG_PATH="$SID_PKGCONF" ./configure --prefix="$SID_PREFIX" --quiet \
              && make -j"$(sysctl -n hw.ncpu)" ) >"$SID_TMP/3_cli.log" 2>&1; then
        SIDBIN="$(find "$SID_TMP/sidplayfp-${SIDCLI_VER}" -name sidplayfp -type f -perm -u+x -print -quit 2>/dev/null)"
        SID_STAGE="$SID_TMP/stage"
        if [ -n "$SIDBIN" ] && [ -x "$SIDBIN" ]; then
          set +eu; _bundle_selfcontained "$SIDBIN" "$SID_STAGE"; _sid_ok=$?; set -eu
          if [ "$_sid_ok" -eq 0 ] && "$SID_STAGE/sidplayfp" --version >/dev/null 2>&1; then
            _install_selfcontained "$SID_STAGE" "$BREW_PREFIX/bin" || true
          else
            warn "sidplayfp self-contained bundling failed — see $SID_TMP (SID disabled)"
          fi
        else
          warn "sidplayfp CLI build produced no binary — see $SID_TMP/3_cli.log (SID disabled)"
        fi
      else
        warn "sidplayfp chain build failed — see $SID_TMP/*.log (SID disabled)"
      fi
      # Clean up only on a verified-working install (keep logs for diagnosis otherwise).
      command -v sidplayfp &>/dev/null && sidplayfp --version &>/dev/null && rm -rf "$SID_TMP"
    fi
  fi
  info "sidplayfp: $(command -v sidplayfp || echo 'not found')"

  if ! command -v fluidsynth &>/dev/null; then
    info "Installing FluidSynth (MIDI synth)…"
    brew install fluid-synth
  fi
  info "fluidsynth: $(fluidsynth --version 2>&1 | head -1 || echo 'installed')"

  if ! command -v openmpt123 &>/dev/null; then
    info "Installing libopenmpt (tracker player)…"
    brew install libopenmpt
  fi
  info "openmpt123: $(command -v openmpt123 || echo 'not found')"

  # game-music-emu (libgme) — renders console chiptunes (NSF/SPC/GBS/VGM/AY/
  # KSS/SAP/…).  SoniqBoom binds the shared library directly via ctypes
  # (Homebrew ffmpeg has no libgme demuxer), so the library just needs to exist.
  if ! brew list game-music-emu &>/dev/null 2>&1; then
    info "Installing game-music-emu (console chiptune renderer)…"
    brew install game-music-emu || warn "game-music-emu install failed — NSF/SPC/etc. won't play"
  fi
  info "game-music-emu: $(brew list game-music-emu &>/dev/null 2>&1 && echo installed || echo 'not found — NSF/SPC/etc. disabled')"

  # uade (uade123) — renders AHX and other Amiga formats (Unix Amiga Delitracker
  # Emulator).  Neither openmpt123 nor ffmpeg decode AHX.
  if ! command -v uade123 &>/dev/null; then
    info "Installing uade (Amiga AHX renderer)…"
    brew install uade || warn "uade install failed — AHX (.ahx) won't play"
  fi
  info "uade123: $(command -v uade123 || echo 'not found — AHX disabled')"

  # adplay (AdPlug) — renders AdLib/OPL2 FM music: id/Apogee IMF (Wolfenstein
  # 3D, Commander Keen, …), ROL, CMF, D00, RAD, LucasArts LAA, Sierra SCI,
  # DOSBox DRO, …  Neither openmpt123 nor ffmpeg decode these.
  if ! command -v adplay &>/dev/null; then
    info "Installing adplay (AdPlug — AdLib/OPL renderer)…"
    brew install adplay || warn "adplay install failed — AdLib/OPL formats won't play"
  fi
  info "adplay: $(command -v adplay || echo 'not found — AdLib/OPL disabled')"

  # lhasa provides the reference ``lha`` CLI — a last resort for an LHA
  # archive the in-process readers (lhafile, then soniqboom/core/lha.py, which
  # reads every method) can't read.  Optional.
  if ! command -v lha &>/dev/null; then
    info "Installing lhasa (LHA/LZH archive decoder)…"
    brew install lhasa || warn "lhasa install failed — SoniqBoom's built-in LHA reader is used"
  fi
  info "lha (lhasa): $(command -v lha || echo 'not found — the built-in LHA reader is used')"

  # sc68 — native Atari ST .sc68 disks.  (SNDH uses psgplay, built from
  # source below for both platforms; .ym uses the bundled StSound engine.)
  if ! command -v sc68 &>/dev/null; then
    info "Installing sc68 (Atari ST .sc68 renderer)…"
    brew install sc68 || warn "sc68 install failed — .sc68 files won't play"
  fi
  info "sc68: $(command -v sc68 || echo 'not found — .sc68 disabled')"

  # flac's ``metaflac`` — a seek table for a FLAC copied from a network share.
  if ! command -v metaflac &>/dev/null; then
    info "Installing flac (metaflac)…"
    brew install flac || warn "flac install failed — FLACs copied from a network share get no seek table"
  fi
  info "metaflac: $(command -v metaflac || echo 'not found')"

  # The versions the Docker image builds (its pins; flac: Debian 13's 1.5.0).
  section "Minimum versions (Homebrew)"
  _brew_at_least adplug         "$(_dockerfile_arg ADPLUG_VERSION)"
  _brew_at_least adplay         "$(_dockerfile_arg ADPLAY_VERSION)"
  _brew_at_least fluid-synth    "$(_dockerfile_arg FLUIDSYNTH_VERSION)"
  _brew_at_least lhasa          "$(_dockerfile_arg LHASA_VERSION)"
  _brew_at_least game-music-emu "$(_libgme_version)"
  _brew_at_least libopenmpt     "$(_dockerfile_arg LIBOPENMPT_VERSION)"
  _brew_at_least uade           "$(_uade_version)"
  _brew_at_least sc68           "$(_sc68_version)"
  _brew_at_least flac           "1.5.0"

  section "Optional dependencies (informational)"
  for pkg in cmus cava; do
    if brew list "$pkg" &>/dev/null 2>&1; then
      info "$pkg detected (available for integration)"
    else
      warn "$pkg not installed — available via 'brew install $pkg' for extended features"
    fi
  done

# ─────────────────────────────────────────────────────────────────────────────
# Linux install path — detect a supported package manager and use it
# ─────────────────────────────────────────────────────────────────────────────
elif [ "$PLATFORM" = "linux" ]; then

  section "Linux package manager"
  if command -v apt-get &>/dev/null;  then PKG=apt
  elif command -v dnf     &>/dev/null;  then PKG=dnf
  elif command -v pacman  &>/dev/null;  then PKG=pacman
  elif command -v zypper  &>/dev/null;  then PKG=zypper
  else
    warn "No supported package manager (apt/dnf/pacman/zypper) found."
    warn "Install python3, ffmpeg, sidplayfp, fluidsynth, libopenmpt manually,"
    warn "then re-run this installer."
    PKG=none
  fi
  [ "$PKG" != "none" ] && info "Using ${PKG}"

  # Run package-manager install commands.  We do not require root: if the
  # operator is already root we run directly, otherwise we prefix with sudo
  # (and surface a clear hint if sudo isn't available).
  run_pkg() {
    if [ "$(id -u)" = "0" ]; then
      "$@"
    elif command -v sudo &>/dev/null; then
      sudo "$@"
    else
      die "These steps need root.  Either re-run with sudo, or install the deps manually:  $*"
    fi
  }

  NPROC="$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 2)"

  # Run a single command as root when we aren't already (used for `make install`
  # into /usr/local).  Unlike run_pkg this never dies — the caller treats a
  # failure as "renderer unavailable" and warns, matching the best-effort steps.
  # (umask 022: what it installs is readable by everyone — the user the
  # server runs as too — whatever the caller's umask)
  _root() {
    ( umask 022
      if [ "$(id -u)" = "0" ]; then "$@"
      elif command -v sudo &>/dev/null; then sudo "$@"
      else "$@"; fi )
  }

  # Install the toolchain a source build needs (best-effort; only pulled when we
  # actually fall back to compiling uade/sc68 because the distro doesn't ship
  # them).  Package names differ per manager; the set covers both builds.
  _ensure_build_deps() {
    case "$PKG" in
      apt)    run_pkg apt-get install -y --no-install-recommends \
                build-essential pkg-config libao-dev bzip2 automake zlib1g-dev || true ;;
      dnf)    run_pkg dnf install -y \
                gcc gcc-c++ make pkgconf-pkg-config libao-devel bzip2 automake zlib-devel which || true ;;
      pacman) run_pkg pacman -S --noconfirm --needed \
                base-devel libao bzip2 automake zlib which || true ;;
      zypper) run_pkg zypper --non-interactive install \
                gcc gcc-c++ make pkg-config libao-devel bzip2 automake zlib-devel which || true ;;
    esac
  }

  _have_cc() { command -v cc >/dev/null 2>&1 || command -v gcc >/dev/null 2>&1; }

  # ── libopenmpt, AdPlug / adplay, FluidSynth, lhasa, libgme, uade, sc68: ──
  # ── the Docker image's builds                                            ──
  # The upstream release archives at the Docker image's pins (its ARG lines,
  # SHA-256 checked), configured as the image configures them, with the
  # distribution's hardening flags where it has dpkg-buildflags.  libopenmpt,
  # AdPlug and FluidSynth go into their own prefixes under $SB_LIB_PREFIX
  # (openmpt123, adplay and fluidsynth copied into /usr/local/bin, the library
  # path recorded in them), lhasa's ``lha`` into /usr/local/bin, libgme into
  # /usr/local/lib, uade and sc68 into /usr/local (uade's two helper libraries
  # in $SB_LIB_PREFIX/uade).  Each is skipped when the pinned version is
  # already installed.  Every release archive is checked before anything is
  # built; a failed step stops that build, removes what it installed and falls
  # back to the distribution's package (where there is one), with a warning
  # and its log.
  ADPLUG_VERSION="$(_dockerfile_arg ADPLUG_VERSION)";         ADPLUG_SHA256="$(_dockerfile_arg ADPLUG_SHA256)"
  ADPLAY_VERSION="$(_dockerfile_arg ADPLAY_VERSION)";         ADPLAY_SHA256="$(_dockerfile_arg ADPLAY_SHA256)"
  FLUIDSYNTH_VERSION="$(_dockerfile_arg FLUIDSYNTH_VERSION)"; FLUIDSYNTH_SHA256="$(_dockerfile_arg FLUIDSYNTH_SHA256)"
  GCEM_COMMIT="$(_dockerfile_arg GCEM_COMMIT)";               GCEM_SHA256="$(_dockerfile_arg GCEM_SHA256)"
  LHASA_VERSION="$(_dockerfile_arg LHASA_VERSION)";           LHASA_SHA256="$(_dockerfile_arg LHASA_SHA256)"
  LIBGME_URL="$(_dockerfile_arg LIBGME_URL)";                 LIBGME_SHA256="$(_dockerfile_arg LIBGME_SHA256)"
  LIBGME_VERSION="$(_libgme_version)"
  LIBOPENMPT_VERSION="$(_dockerfile_arg LIBOPENMPT_VERSION)"; LIBOPENMPT_SHA256="$(_dockerfile_arg LIBOPENMPT_SHA256)"
  UADE_URL="$(_dockerfile_arg UADE_URL)";                     UADE_SHA256="$(_dockerfile_arg UADE_SHA256)"
  BENCODETOOLS_REF="$(_dockerfile_arg BENCODETOOLS_REF)";     LIBZAKALWE_REF="$(_dockerfile_arg LIBZAKALWE_REF)"
  BENCODETOOLS_COMMIT="$(_dockerfile_arg BENCODETOOLS_COMMIT)"; LIBZAKALWE_COMMIT="$(_dockerfile_arg LIBZAKALWE_COMMIT)"
  UADE_VERSION="$(_uade_version)"
  SC68_URL="$(_dockerfile_arg SC68_URL)";                     SC68_SHA256="$(_dockerfile_arg SC68_SHA256)"
  SC68_VERSION="$(_sc68_version)"
  ADPLUG_PREFIX="$SB_LIB_PREFIX/adplug"
  FLUIDSYNTH_PREFIX="$SB_LIB_PREFIX/fluidsynth"
  LIBOPENMPT_PREFIX="$SB_LIB_PREFIX/libopenmpt"
  UADE_PREFIX="$SB_LIB_PREFIX/uade"

  _pin_get() {   # <url> <sha256> <file>: download and verify
    curl -sfL --max-time 300 "$1" -o "$3" && echo "$2  $3" | sha256sum -c - >/dev/null 2>&1 \
      || { echo "download or SHA-256 check failed: $1"; return 1; }
  }
  _hardening() {   # export the distribution's hardening build flags (dpkg-buildflags), if it has them
    # (without it CFLAGS / CXXFLAGS stay unset: configure's own -O2 applies)
    if command -v dpkg-buildflags >/dev/null 2>&1; then
      eval "$(DEB_BUILD_MAINT_OPTIONS=hardening=+all dpkg-buildflags --export=sh)"
      export CFLAGS="${CFLAGS:-} ${CPPFLAGS:-}" CXXFLAGS="${CXXFLAGS:-} ${CPPFLAGS:-}"
    fi
    return 0
  }
  _pkg_each() {   # <package…>: install each on its own (a name the distribution lacks skips only itself)
    local p
    for p in "$@"; do
      case "$PKG" in
        apt)    run_pkg apt-get install -y --no-install-recommends "$p" ;;
        dnf)    run_pkg dnf install -y "$p" ;;
        pacman) run_pkg pacman -S --noconfirm --needed "$p" ;;
        zypper) run_pkg zypper --non-interactive install "$p" ;;
      esac >/dev/null 2>&1 || true
    done
  }
  _ensure_pin_build_deps() {   # the toolchain, CMake, bzip2 and the libbinio / libsndfile headers
    [ -n "${_PIN_DEPS_DONE:-}" ] && return 0
    _PIN_DEPS_DONE=1
    _ensure_build_deps
    case "$PKG" in
      apt)    _pkg_each cmake bzip2 dpkg-dev libbinio-dev libsndfile1-dev zlib1g-dev ;;
      dnf)    _pkg_each cmake bzip2 libbinio-devel libsndfile-devel zlib-devel ;;
      pacman) _pkg_each cmake bzip2 libbinio libsndfile zlib ;;
      zypper) _pkg_each cmake bzip2 libbinio-devel libsndfile-devel zlib-devel ;;
    esac
  }
  _ensure_openmpt_build_deps() {   # libopenmpt's mpg123 / Ogg / Vorbis headers, FLAC's for openmpt123
    _ensure_pin_build_deps
    case "$PKG" in
      apt)    _pkg_each libmpg123-dev libogg-dev libvorbis-dev libflac-dev ;;
      dnf)    _pkg_each mpg123-devel libogg-devel libvorbis-devel flac-devel ;;
      pacman) _pkg_each mpg123 libogg libvorbis flac ;;
      zypper) _pkg_each mpg123-devel libogg-devel libvorbis-devel flac-devel ;;
    esac
  }
  _rm_build() {   # <dir>: remove a build dir and its log (`make install` as root can leave root-owned files)
    rm -rf "$1" "$1.log" 2>/dev/null || _root rm -rf "$1" "$1.log" 2>/dev/null || true
  }
  _build_failed() {   # <dir>: show the end of a failed build's log, keep the log, remove the build dir
    if [ -s "$1.log" ]; then
      tail -n 5 "$1.log" | sed 's/^/    /' >&2
      echo "    (full log: $1.log)" >&2
    fi
    rm -rf "$1" 2>/dev/null || _root rm -rf "$1" 2>/dev/null || true
  }
  _drop_own() {   # <prefix> <binary>: remove a failed build's prefix, and /usr/local/bin/<binary> if it used it
    local l
    l="$(readelf -d "/usr/local/bin/$2" 2>/dev/null || true)"
    case "$l" in *"$1/"*) _root rm -f "/usr/local/bin/$2" ;; esac
    _root rm -rf "$1" 2>/dev/null || true
  }

  # (each output is read whole before it is searched: under pipefail a
  # grep -q that stops early could fail the check)
  _adplay_pinned() {   # <adplay>: adplay ADPLAY_VERSION on libadplug ADPLUG_VERSION?
    local v l
    [ -n "$1" ] && [ -x "$1" ] && [ -n "$ADPLAY_VERSION" ] && [ -n "$ADPLUG_VERSION" ] || return 1
    v="$("$1" --version 2>/dev/null)" || return 1
    l="$(env -u LD_LIBRARY_PATH ldd "$1" 2>/dev/null)" || return 1
    printf '%s\n' "$v" | grep -qx "AdPlay/UNIX ${ADPLAY_VERSION}" \
      && printf '%s\n' "$l" | grep -qF "libadplug-${ADPLUG_VERSION}.so"
  }
  # AdPlug (libadplug, shared) + adplay with only its file and null outputs.
  build_adplug_from_source() {
    local T; T="$(mktemp -d)"
    info "Building AdPlug ${ADPLUG_VERSION} + adplay ${ADPLAY_VERSION}…"
    if ( _hardening \
         && _pin_get "https://github.com/adplug/adplug/releases/download/adplug-${ADPLUG_VERSION}/adplug-${ADPLUG_VERSION}.tar.bz2" \
              "$ADPLUG_SHA256" "$T/adplug.tar.bz2" \
         && mkdir "$T/adplug" && tar xjf "$T/adplug.tar.bz2" -C "$T/adplug" --strip-components=1 \
         && cd "$T/adplug" \
         && ./configure --prefix="$ADPLUG_PREFIX" --disable-static \
         && { make -j"$NPROC" || make -j"$NPROC" || make -j1; } \
         && _root make install \
         && _pin_get "https://github.com/adplug/adplay-unix/releases/download/v${ADPLAY_VERSION}/adplay-${ADPLAY_VERSION}.tar.bz2" \
              "$ADPLAY_SHA256" "$T/adplay.tar.bz2" \
         && mkdir "$T/adplay" && tar xjf "$T/adplay.tar.bz2" -C "$T/adplay" --strip-components=1 \
         && cd "$T/adplay" \
         && PKG_CONFIG_PATH="$ADPLUG_PREFIX/lib/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}" \
              LDFLAGS="${LDFLAGS:-} -Wl,-rpath,$ADPLUG_PREFIX/lib" \
              ./configure --prefix=/usr/local --disable-output-oss --disable-output-esound \
                --disable-output-qsa --disable-output-sdl --disable-output-alsa --disable-output-ao \
         && { make -j"$NPROC" || make -j1; } \
         && _root install -m0755 src/adplay /usr/local/bin/adplay ) >"$T.log" 2>&1 \
       && _adplay_pinned /usr/local/bin/adplay; then
      _rm_build "$T"
      return 0
    fi
    _build_failed "$T"
    _drop_own "$ADPLUG_PREFIX" adplay     # (oplvoices then builds against the distribution's AdPlug)
    return 1
  }

  _fluidsynth_pinned() {   # <fluidsynth>: FluidSynth FLUIDSYNTH_VERSION?
    local v
    [ -n "$1" ] && [ -x "$1" ] && [ -n "$FLUIDSYNTH_VERSION" ] || return 1
    v="$(env -u LD_LIBRARY_PATH "$1" --version 2>/dev/null)" || return 1
    printf '%s\n' "$v" | grep -qx "FluidSynth runtime version ${FLUIDSYNTH_VERSION}"
  }
  # FluidSynth with the file writer (libsndfile) and OpenMP only, and GCE-Math
  # at the revision the FluidSynth release pins (cmake_admin/FindGCEM.cmake).
  build_fluidsynth_from_source() {
    local T; T="$(mktemp -d)"
    info "Building FluidSynth ${FLUIDSYNTH_VERSION} (a few minutes)…"
    if ( _hardening \
         && _pin_get "https://github.com/FluidSynth/fluidsynth/archive/refs/tags/v${FLUIDSYNTH_VERSION}.tar.gz" \
              "$FLUIDSYNTH_SHA256" "$T/fluidsynth.tar.gz" \
         && _pin_get "https://github.com/kthohr/gcem/archive/${GCEM_COMMIT}.zip" "$GCEM_SHA256" "$T/gcem.zip" \
         && mkdir "$T/fluidsynth" && tar xzf "$T/fluidsynth.tar.gz" -C "$T/fluidsynth" --strip-components=1 \
         && grep -q "GCEM_REVISION \"${GCEM_COMMIT}\"" "$T/fluidsynth/cmake_admin/FindGCEM.cmake" \
         && python3 -I -m zipfile -e "$T/gcem.zip" "$T/" \
         && cmake -S "$T/fluidsynth" -B "$T/fluidsynth/build" -DCMAKE_BUILD_TYPE=Release \
              -DCMAKE_INSTALL_PREFIX="$FLUIDSYNTH_PREFIX" -DCMAKE_INSTALL_LIBDIR=lib \
              -DCMAKE_INSTALL_RPATH="$FLUIDSYNTH_PREFIX/lib" \
              -DGCEM_INCLUDE_DIR="$T/gcem-${GCEM_COMMIT}/include" \
              -Denable-libsndfile=on -Denable-aufile=on -Denable-openmp=on \
              -Denable-alsa=off -Denable-jack=off -Denable-pulseaudio=off -Denable-pipewire=off \
              -Denable-sdl3=off -Denable-oss=off -Denable-portaudio=off -Denable-midishare=off \
              -Denable-dbus=off -Denable-systemd=off -Denable-readline=off -Denable-ladspa=off \
              -Denable-network=off -Denable-signalsmith=off \
         && { cmake --build "$T/fluidsynth/build" -j"$NPROC" || cmake --build "$T/fluidsynth/build" -j1; } \
         && _root cmake --install "$T/fluidsynth/build" \
         && _root install -m0755 "$FLUIDSYNTH_PREFIX/bin/fluidsynth" /usr/local/bin/fluidsynth ) >"$T.log" 2>&1 \
       && _fluidsynth_pinned /usr/local/bin/fluidsynth; then
      _rm_build "$T"
      return 0
    fi
    _build_failed "$T"
    _drop_own "$FLUIDSYNTH_PREFIX" fluidsynth
    return 1
  }

  _lha_pinned() {   # <lha>: lhasa LHASA_VERSION?  (lha without arguments exits 1)
    local v
    [ -n "$1" ] && [ -x "$1" ] && [ -n "$LHASA_VERSION" ] || return 1
    v="$("$1" 2>&1 </dev/null)" || true
    printf '%s\n' "$v" | sed -n 1p | grep -qF "Lhasa v${LHASA_VERSION} "
  }
  # lhasa's ``lha`` with liblhasa linked in (only ``lha`` is installed).
  build_lhasa_from_source() {
    local T; T="$(mktemp -d)"
    info "Building lhasa ${LHASA_VERSION}…"
    if ( _hardening \
         && _pin_get "https://github.com/fragglet/lhasa/releases/download/v${LHASA_VERSION}/lhasa-${LHASA_VERSION}.tar.gz" \
              "$LHASA_SHA256" "$T/lhasa.tar.gz" \
         && mkdir "$T/lhasa" && tar xzf "$T/lhasa.tar.gz" -C "$T/lhasa" --strip-components=1 \
         && cd "$T/lhasa" \
         && ./configure --prefix=/usr/local --disable-shared \
         && { make -j"$NPROC" || make -j1; } \
         && _lha_pinned src/lha \
         && mkdir -p "$T/stage/usr/local/bin" && install -m0755 src/lha "$T/stage/usr/local/bin/lha" \
         && : >"$T/.touched" \
         && _install_staged "$T/stage" lhasa ) >"$T.log" 2>&1 \
       && _lha_pinned /usr/local/bin/lha; then
      _rm_build "$T"
      return 0
    fi
    [ -e "$T/.touched" ] && _drop_listed "$T" lhasa
    _build_failed "$T"
    return 1
  }

  # libgme (shared, /usr/local/lib — soniqboom/core/gme_render.py loads it
  # from there before a distribution copy).
  build_libgme_from_source() {
    local T; T="$(mktemp -d)"
    info "Building libgme ${LIBGME_VERSION}…"
    if ( _pin_get "$LIBGME_URL" "$LIBGME_SHA256" "$T/libgme.tar.gz" \
         && mkdir "$T/libgme" && tar xzf "$T/libgme.tar.gz" -C "$T/libgme" --strip-components=1 \
         && cmake -S "$T/libgme" -B "$T/libgme/build" -DCMAKE_BUILD_TYPE=Release \
              -DCMAKE_INSTALL_PREFIX=/usr/local -DCMAKE_INSTALL_LIBDIR=lib \
              -DGME_BUILD_SHARED=ON -DGME_BUILD_STATIC=OFF \
              -DGME_BUILD_EXAMPLES=OFF -DGME_BUILD_TESTING=OFF \
         && cmake --build "$T/libgme/build" -j"$NPROC" \
         && DESTDIR="$T/stage" cmake --install "$T/libgme/build" \
         && [ -e "$T/stage/usr/local/lib/libgme.so.${LIBGME_VERSION}" ] \
         && : >"$T/.touched" \
         && _install_staged "$T/stage" libgme \
         && { _root ldconfig 2>/dev/null || true; } ) >"$T.log" 2>&1 \
       && [ -e "/usr/local/lib/libgme.so.${LIBGME_VERSION}" ]; then
      _rm_build "$T"
      return 0
    fi
    [ -e "$T/.touched" ] && _drop_listed "$T" libgme
    _build_failed "$T"
    return 1
  }

  # (tar, not cp: Debian's /usr/local/man is a symlink to share/man, which
  # --keep-directory-symlink keeps; --no-overwrite-dir leaves the mode of an
  # existing directory such as /usr/local/bin as it is; the copied files and
  # directories are made readable by everyone, whatever the build's umask)
  _copy_tree() {   # <dir> <dest>: copy the contents of dir into dest (as root)
    chmod -R u+rwX,go+rX "$1" \
      && ( cd "$1" && tar cf - . ) \
         | _root tar xf - -C "$2" --no-same-owner --no-overwrite-dir --keep-directory-symlink
  }
  # The list names the files and the directories the install made (those
  # ending in /); the files of the install it replaces are removed first.
  _install_staged() {   # <stage> <name>: copy a DESTDIR install's usr/local into /usr/local, listed in $SB_LIB_PREFIX/<name>.files
    local d
    { [ ! -f "$SB_LIB_PREFIX/$2.files" ] || _remove_listed "$SB_LIB_PREFIX/$2.files" "$2"; } \
      && { ( cd "$1/usr/local" && find . ! -type d | sed 's#^\./#/usr/local/#' ) \
           && ( cd "$1/usr/local" && find . -mindepth 1 -type d | sed 's#^\./##' ) | while IFS= read -r d; do
                [ -e "/usr/local/$d" ] || printf '/usr/local/%s/\n' "$d"
              done; } >"$1.files" \
      && _root mkdir -p "$SB_LIB_PREFIX" \
      && _copy_tree "$1/usr/local" /usr/local \
      && _root install -m0644 "$1.files" "$SB_LIB_PREFIX/$2.files"
  }
  _drop_listed() {   # <build dir> <name>: remove what a failed staged install copied, and the install before it
    [ -f "$1/stage.files" ] && _remove_listed "$1/stage.files" "$2"
    [ -f "$SB_LIB_PREFIX/$2.files" ] && _remove_listed "$SB_LIB_PREFIX/$2.files" "$2"
    _root rm -f "$SB_LIB_PREFIX/$2.files" 2>/dev/null || true
  }
  _links_ok() {   # <file>: every library it needs is found (LD_LIBRARY_PATH as given)
    local l
    l="$(ldd "$1" 2>/dev/null)" || return 1
    case "$l" in *"not found"*) return 1 ;; esac
  }
  _at_commit() {   # <git dir> <commit>: is the checkout that commit?  (a moved tag fails the build)
    local h
    h="$(git -C "$1" rev-parse HEAD)" || return 1
    [ "$h" = "$2" ] && return 0
    echo "$1: the tag is commit $h, not the pinned $2" >&2
    return 1
  }
  _rpath_only() {   # <dir> <file>…: does each file's library path (RUNPATH/RPATH) name <dir> and nothing else?
    local d="$1" f r; shift
    for f in "$@"; do
      r="$(readelf -d "$f" 2>/dev/null)" || return 1
      r="$(printf '%s\n' "$r" | sed -n 's/.*(R[UN]*PATH).*\[\(.*\)\]$/\1/p' | tr ':' '\n' | sort -u)"
      [ "$r" = "$d" ] || return 1
    done
  }

  # (LD_LIBRARY_PATH unset: one naming another libopenmpt doesn't make a good build look broken)
  _openmpt_pinned() {   # <openmpt123>: openmpt123 LIBOPENMPT_VERSION on the libopenmpt in LIBOPENMPT_PREFIX?
    local v l
    [ -n "$1" ] && [ -x "$1" ] && [ -n "$LIBOPENMPT_VERSION" ] || return 1
    v="$(env -u LD_LIBRARY_PATH "$1" --version 2>/dev/null)" || return 1
    l="$(env -u LD_LIBRARY_PATH ldd "$1" 2>/dev/null)" || return 1
    printf '%s\n' "$v" | sed -n 1p | grep -qF "openmpt123 v${LIBOPENMPT_VERSION}, libopenmpt ${LIBOPENMPT_VERSION}+" \
      && printf '%s\n' "$l" | grep -qF "libopenmpt.so.0 => $LIBOPENMPT_PREFIX/lib/libopenmpt.so.0"
  }
  # libopenmpt + openmpt123 with the Docker image's libraries (zlib, mpg123,
  # ogg, vorbis; openmpt123 writing WAV through libsndfile, and FLAC), without
  # its sound-card outputs (PortAudio, PulseAudio: SoniqBoom only writes
  # files), stripped.  soniqboom/core/openmpt_vu.py loads this libopenmpt
  # before a distribution copy, which other programs (ffmpeg) keep using.
  # Built and installed into a staging directory first: an installed
  # libopenmpt is replaced only once the new one has built (a failed build
  # after that removes it, so the distribution's package can take over).
  build_libopenmpt_from_source() {
    local T; T="$(mktemp -d)"
    info "Building libopenmpt ${LIBOPENMPT_VERSION} + openmpt123 (a few minutes)…"
    if ( _hardening \
         && _pin_get "https://lib.openmpt.org/files/libopenmpt/src/libopenmpt-${LIBOPENMPT_VERSION}+release.autotools.tar.gz" \
              "$LIBOPENMPT_SHA256" "$T/libopenmpt.tar.gz" \
         && mkdir "$T/libopenmpt" && tar xzf "$T/libopenmpt.tar.gz" -C "$T/libopenmpt" --strip-components=1 \
         && cd "$T/libopenmpt" \
         && LDFLAGS="${LDFLAGS:-} -Wl,-rpath,$LIBOPENMPT_PREFIX/lib" \
              ./configure --prefix="$LIBOPENMPT_PREFIX" --libdir="$LIBOPENMPT_PREFIX/lib" --disable-static \
                --disable-examples --disable-tests --disable-doxygen-doc \
                --with-zlib --with-mpg123 --with-ogg --with-vorbis --with-vorbisfile \
                --with-sndfile --with-flac --without-portaudio --without-pulseaudio \
                --without-portaudiocpp --without-sdl2 \
         && { make -j"$NPROC" || make -j"$NPROC" || make -j1; } \
         && make install DESTDIR="$T/stage" \
         && strip --strip-unneeded "$T/stage$LIBOPENMPT_PREFIX/bin/openmpt123" \
              "$T/stage$LIBOPENMPT_PREFIX"/lib/libopenmpt.so.0.* \
         && LD_LIBRARY_PATH="$T/stage$LIBOPENMPT_PREFIX/lib" "$T/stage$LIBOPENMPT_PREFIX/bin/openmpt123" --version \
         && : >"$T/.touched" \
         && _root rm -rf "$LIBOPENMPT_PREFIX" \
         && _root mkdir -p "$LIBOPENMPT_PREFIX" \
         && _copy_tree "$T/stage$LIBOPENMPT_PREFIX" "$LIBOPENMPT_PREFIX" \
         && _root install -m0755 "$LIBOPENMPT_PREFIX/bin/openmpt123" /usr/local/bin/openmpt123 ) >"$T.log" 2>&1 \
       && _openmpt_pinned /usr/local/bin/openmpt123; then
      _rm_build "$T"
      return 0
    fi
    if [ -e "$T/.touched" ]; then   # (openmpt123: the one whose library path is this prefix)
      case "$(readelf -d /usr/local/bin/openmpt123 2>/dev/null)" in
        *"$LIBOPENMPT_PREFIX/lib"*) _root rm -f /usr/local/bin/openmpt123 ;;
      esac
      _root rm -rf "$LIBOPENMPT_PREFIX" 2>/dev/null || true
    fi
    _build_failed "$T"
    return 1
  }

  _uade_pinned() {   # <uade123>: uade UADE_VERSION?
    local v
    [ -n "$1" ] && [ -x "$1" ] && [ -n "$UADE_VERSION" ] || return 1
    v="$("$1" --version 2>/dev/null)" || return 1
    printf '%s\n' "$v" | sed -n 1p | grep -qx "uade123 ${UADE_VERSION}"
  }
  # uade 3.05 as the Docker image builds it: bencodetools and libzakalwe at
  # the image's git refs (into $UADE_PREFIX, the path recorded in uade123 and
  # its m68k engine uadecore), then uade --without-write-audio (no SDL2 / GL
  # scope tool, whose installer needs Python's removed distutils; WAV comes
  # from libao inside uade123).  Everything is built and installed into the
  # build directory first (the helper libraries under "$T/h$UADE_PREFIX", uade
  # under "$T/stage"); uade links them there by -L, its library path names
  # only "$UADE_PREFIX/lib".  The installed copy is replaced only once the new
  # one runs; a failure after that removes this uade (its prefix and listed
  # files), so the distribution's package can take over.
  build_uade_from_source() {
    local T H; T="$(mktemp -d)"; H="$T/h$UADE_PREFIX"
    info "Building uade ${UADE_VERSION} (bencodetools ${BENCODETOOLS_REF}, libzakalwe ${LIBZAKALWE_REF})…"
    if ( _pin_get "$UADE_URL" "$UADE_SHA256" "$T/uade.tar.bz2" \
         && git -c advice.detachedHead=false clone -q --depth 1 --branch "$BENCODETOOLS_REF" \
              https://gitlab.com/heikkiorsila/bencodetools.git "$T/bt" \
         && _at_commit "$T/bt" "$BENCODETOOLS_COMMIT" \
         && git -c advice.detachedHead=false clone -q --depth 1 --branch "$LIBZAKALWE_REF" \
              https://gitlab.com/hors/libzakalwe.git "$T/lz" \
         && _at_commit "$T/lz" "$LIBZAKALWE_COMMIT" \
         && mkdir "$T/uade" && tar xjf "$T/uade.tar.bz2" -C "$T/uade" --strip-components=1 \
         && cd "$T/bt" \
         && ./configure --prefix="$UADE_PREFIX" --lib-path="$UADE_PREFIX/lib" --package-prefix="$T/h" --without-python \
         && { make -j"$NPROC" || make -j"$NPROC" || make -j1; } \
         && make install \
         && cd "$T/lz" && ./configure \
         && { make CC=cc || make CC=cc || make -j1 CC=cc; } \
         && mkdir -p "$H/lib" && make install PREFIX="$H" CC=cc \
         && cd "$T/uade" \
         && CFLAGS="-I$H/include" LDFLAGS="-L$H/lib" ./configure --prefix=/usr/local \
              --libzakalwe-prefix="$UADE_PREFIX" --bencode-tools-prefix="$UADE_PREFIX" \
              --without-uadefs --without-write-audio \
         && { make -j"$NPROC" || make -j"$NPROC" || make -j1; } \
         && make install DESTDIR="$T/stage" \
         && LD_LIBRARY_PATH="$H/lib" _uade_pinned "$T/stage/usr/local/bin/uade123" \
         && LD_LIBRARY_PATH="$H/lib" _links_ok "$T/stage/usr/local/lib/uade/uadecore" \
         && _rpath_only "$UADE_PREFIX/lib" "$T/stage/usr/local/bin/uade123" "$T/stage/usr/local/lib/uade/uadecore" \
         && : >"$T/.touched" \
         && _root rm -rf "$UADE_PREFIX" \
         && _root mkdir -p "$UADE_PREFIX" \
         && _copy_tree "$H" "$UADE_PREFIX" \
         && _install_staged "$T/stage" uade \
         && { _root ldconfig 2>/dev/null || true; } ) >"$T.log" 2>&1 \
       && _uade_pinned /usr/local/bin/uade123 && _links_ok /usr/local/lib/uade/uadecore; then
      _rm_build "$T"
      return 0
    fi
    if [ -e "$T/.touched" ]; then
      _drop_listed "$T" uade
      _root rm -rf "$UADE_PREFIX" 2>/dev/null || true
    fi
    _build_failed "$T"
    return 1
  }

  _sc68_pinned() {   # <sc68>: sc68 SC68_VERSION?
    local v
    [ -n "$1" ] && [ -x "$1" ] && [ -n "$SC68_VERSION" ] || return 1
    v="$("$1" --version 2>/dev/null)" || return 1
    printf '%s\n' "$v" | sed -n 1p | grep -qx "sc68 version ${SC68_VERSION}"
  }
  # sc68 2.2.1 with the Docker image's three fixes for a current toolchain:
  # automake's config.guess / config.sub and an explicit --build; the six
  # `#if @HAVE_*@` lines its configure leaves unsubstituted, hardcoded; the
  # image's CFLAGS and -O3 → -O1 (emu68 has -O3 undefined behaviour); and
  # -std=gnu17 (GCC 15 and newer default to C23, where its function pointers
  # declared without parameters take none).  Into /usr/local (the library
  # path recorded in sc68) through a staging directory, incl. its
  # share/sc68/Replay m68k drivers; a failure once the copy has begun
  # removes this sc68, so the distribution's package can take over.
  build_sc68_from_source() {
    local T a; T="$(mktemp -d)"
    info "Building sc68 ${SC68_VERSION}…"
    if ( _pin_get "$SC68_URL" "$SC68_SHA256" "$T/sc68.tar.gz" \
         && a="$(ls -d /usr/share/automake-*/ 2>/dev/null | sort -V | tail -n 1)" && [ -n "$a" ] \
         && mkdir "$T/sc68" && tar xzf "$T/sc68.tar.gz" -C "$T/sc68" --strip-components=1 \
         && cd "$T/sc68" \
         && cp "${a}config.guess" ./config.guess && cp "${a}config.sub" ./config.sub \
         && sed -i -e 's/#if @HAVE_VSPRINTF@/#if 1/'  -e 's/#if @HAVE_VSNPRINTF@/#if 1/' \
                   -e 's/#if @HAVE_GETENV@/#if 1/'     -e 's/#if @HAVE_ZLIB_H@/#if 1/' \
                   -e 's/#if @HAVE_READLINE_READLINE_H@/#if 0/' \
                   -e 's/#if @HAVE_READLINE_HISTORY_H@/#if 0/' config_platform68.h.in \
         && CFLAGS="-std=gnu17 -fcommon -Wno-implicit-function-declaration -Wno-error=incompatible-pointer-types" \
              ./configure --prefix=/usr/local --build="$(cc -dumpmachine 2>/dev/null || gcc -dumpmachine)" \
         && find . -name Makefile -exec sed -i 's/-O3/-O1/g' {} + \
         && { make -j"$NPROC" || make -j"$NPROC" || make -j1; } \
         && make install DESTDIR="$T/stage" \
         && LD_LIBRARY_PATH="$T/stage/usr/local/lib" _sc68_pinned "$T/stage/usr/local/bin/sc68" \
         && : >"$T/.touched" \
         && _install_staged "$T/stage" sc68 \
         && { _root ldconfig 2>/dev/null || true; } ) >"$T.log" 2>&1 \
       && _sc68_pinned /usr/local/bin/sc68; then
      _rm_build "$T"
      return 0
    fi
    [ -e "$T/.touched" ] && _drop_listed "$T" sc68
    _build_failed "$T"
    return 1
  }

  _path_first() {   # <binary>: warn when another <binary> on PATH comes before /usr/local/bin's
    local found; found="$(command -v "$1" 2>/dev/null || true)"
    if [ -n "$found" ] && ! [ "$found" -ef "/usr/local/bin/$1" ]; then   # (-ef: Fedora's /usr/local/sbin is /usr/local/bin)
      warn "$1 at $found comes before /usr/local/bin/$1 on PATH — put /usr/local/bin first"
    fi
  }

  if [ "$PKG" = "apt" ]; then
    section "Installing system dependencies (apt)"
    run_pkg apt-get update -qq
    # python3-venv is the bit Debian splits out.
    # python3-dev + build-essential: some pinned deps (e.g. lhafile) ship no
    # prebuilt aarch64/musl wheel and compile a C extension at install time,
    # which needs Python.h (python3-dev) and a C toolchain (build-essential).
    # Debian/Ubuntu split these out of the base python3, so without them the
    # ``pip install`` fails with ``fatal error: Python.h: No such file`` — the
    # Fedora (python3-devel) and macOS (framework Python) paths ship them already.
    run_pkg apt-get install -y --no-install-recommends \
      python3 python3-venv python3-pip python3-dev build-essential pkg-config ffmpeg \
      curl ca-certificates xz-utils
    # sidplayfp ships in some recent Debian/Ubuntu repos as ``sidplayfp``,
    # but the package name varies — try a few before falling back to source.
    if ! command -v sidplayfp &>/dev/null; then
      if apt-cache show sidplayfp &>/dev/null 2>&1; then
        run_pkg apt-get install -y --no-install-recommends sidplayfp || true
      fi
    fi
  elif [ "$PKG" = "dnf" ]; then
    section "Installing system dependencies (dnf)"
    run_pkg dnf install -y \
      python3 python3-virtualenv python3-pip python3-devel gcc gcc-c++ make pkgconf-pkg-config ffmpeg \
      libopenmpt \
      sidplayfp \
      curl ca-certificates xz || true
  elif [ "$PKG" = "pacman" ]; then
    section "Installing system dependencies (pacman)"
    run_pkg pacman -S --noconfirm --needed \
      python python-virtualenv python-pip gcc make pkgconf ffmpeg \
      libopenmpt \
      sidplayfp \
      curl ca-certificates xz || true
  elif [ "$PKG" = "zypper" ]; then
    section "Installing system dependencies (zypper)"
    run_pkg zypper --non-interactive install \
      python3 python3-virtualenv python3-pip python3-devel gcc gcc-c++ make pkg-config ffmpeg \
      libopenmpt0 \
      sidplayfp \
      curl ca-certificates xz || true
  fi

  # libopenmpt / openmpt123 (tracker modules; SoniqBoom runs the openmpt123
  # binary and loads the library through ctypes).  Fallback: the distribution's
  # packages — several split the CLI from the library (Fedora: ``openmpt123``
  # vs ``libopenmpt``; openSUSE: ``openmpt123`` vs ``libopenmpt0``), Arch's
  # ``libopenmpt`` bundles it.
  if [ "$PKG" != "none" ]; then
    section "libopenmpt ${LIBOPENMPT_VERSION:-?} / openmpt123 (tracker modules)"
    if _openmpt_pinned "$(command -v openmpt123 2>/dev/null)" || _openmpt_pinned /usr/local/bin/openmpt123; then
      info "openmpt123 / libopenmpt ${LIBOPENMPT_VERSION} already installed"
    elif [ -n "$LIBOPENMPT_VERSION" ] && [ -n "$LIBOPENMPT_SHA256" ] && _ensure_openmpt_build_deps \
        && _have_cc && build_libopenmpt_from_source; then
      info "openmpt123: /usr/local/bin/openmpt123 (libopenmpt ${LIBOPENMPT_VERSION}, $LIBOPENMPT_PREFIX/lib)"
    else
      warn "libopenmpt ${LIBOPENMPT_VERSION:-?} not built (failed, or no compiler / pin) — using the distribution's openmpt123 / libopenmpt (re-run install.sh to retry)"
      if ! command -v openmpt123 &>/dev/null; then
        case "$PKG" in
          apt)    run_pkg apt-get install -y --no-install-recommends openmpt123 || true ;;
          dnf)    run_pkg dnf install -y openmpt123 libopenmpt || true ;;
          zypper) run_pkg zypper --non-interactive install openmpt123 libopenmpt0 || true ;;
          pacman) run_pkg pacman -S --noconfirm --needed libopenmpt || true ;;
        esac
      fi
    fi
    if _openmpt_pinned /usr/local/bin/openmpt123; then _path_first openmpt123; fi
  fi

  # flac's ``metaflac`` — a seek table for a FLAC copied from a network share.
  # Best-effort and isolated.
  if [ "$PKG" != "none" ] && ! command -v metaflac &>/dev/null; then
    _pkg_each flac
  fi
  info "metaflac:         $(command -v metaflac || echo 'not found — FLACs copied from a network share get no seek table')"

  # adplay (AdPlug) — AdLib/OPL2 FM: id/Apogee IMF, Westwood ADL, ROL, CMF,
  # D00, RAD, …  Fallback: Debian/Ubuntu ship the player in ``adplay``; other
  # distros vary.
  if [ "$PKG" != "none" ]; then
    section "AdPlug ${ADPLUG_VERSION:-?} / adplay ${ADPLAY_VERSION:-?} (AdLib / OPL)"
    if _adplay_pinned "$(command -v adplay 2>/dev/null)" || _adplay_pinned /usr/local/bin/adplay; then
      info "adplay ${ADPLAY_VERSION} (AdPlug ${ADPLUG_VERSION}) already installed"
    elif [ -n "$ADPLUG_SHA256" ] && [ -n "$ADPLAY_SHA256" ] && _ensure_pin_build_deps \
        && _have_cc && build_adplug_from_source; then
      info "adplay: /usr/local/bin/adplay (AdPlug ${ADPLUG_VERSION})"
    else
      warn "AdPlug ${ADPLUG_VERSION:-?} / adplay ${ADPLAY_VERSION:-?} not built (failed, or no compiler / pin) — using the distribution's adplay (re-run install.sh to retry)"
      if ! command -v adplay &>/dev/null; then
        case "$PKG" in
          apt)    run_pkg apt-get install -y --no-install-recommends adplay || true ;;
          dnf)    run_pkg dnf install -y adplay || true ;;
          pacman) run_pkg pacman -S --noconfirm --needed adplay || true ;;
          zypper) run_pkg zypper --non-interactive install adplay || true ;;
        esac
      fi
    fi
    if _adplay_pinned /usr/local/bin/adplay; then _path_first adplay; fi
  fi

  # FluidSynth (MIDI on a SoundFont).
  if [ "$PKG" != "none" ]; then
    section "FluidSynth ${FLUIDSYNTH_VERSION:-?} (MIDI)"
    if _fluidsynth_pinned "$(command -v fluidsynth 2>/dev/null)" || _fluidsynth_pinned /usr/local/bin/fluidsynth; then
      info "FluidSynth ${FLUIDSYNTH_VERSION} already installed"
    elif [ -n "$FLUIDSYNTH_SHA256" ] && [ -n "$GCEM_SHA256" ] && _ensure_pin_build_deps \
        && _have_cc && build_fluidsynth_from_source; then
      info "fluidsynth: /usr/local/bin/fluidsynth (${FLUIDSYNTH_VERSION})"
    else
      warn "FluidSynth ${FLUIDSYNTH_VERSION:-?} not built (failed, or no compiler / pin) — using the distribution's fluidsynth (re-run install.sh to retry)"
      if ! command -v fluidsynth &>/dev/null; then
        case "$PKG" in
          apt)    run_pkg apt-get install -y --no-install-recommends fluidsynth libfluidsynth3 || true ;;
          dnf)    run_pkg dnf install -y fluidsynth || true ;;
          pacman) run_pkg pacman -S --noconfirm --needed fluidsynth || true ;;
          zypper) run_pkg zypper --non-interactive install fluidsynth || true ;;
        esac
      fi
    fi
    if _fluidsynth_pinned /usr/local/bin/fluidsynth; then _path_first fluidsynth; fi
  fi

  # LHA archives: the reference ``lha`` CLI (from lhasa), a last resort for an
  # archive the in-process readers can't read.
  if [ "$PKG" != "none" ]; then
    section "lhasa ${LHASA_VERSION:-?} (LHA archives)"
    # (in /usr/local only a copy in install.sh's lists; an unlisted one is rebuilt over)
    if { _p="$(command -v lha 2>/dev/null)"; _lha_pinned "$_p" && _kept "$_p"; } \
        || { _lha_pinned /usr/local/bin/lha && _listed /usr/local/bin/lha; }; then
      info "lha (lhasa ${LHASA_VERSION}) already installed"
    elif [ -n "$LHASA_SHA256" ] && _ensure_pin_build_deps && _have_cc && build_lhasa_from_source; then
      info "lha: /usr/local/bin/lha (lhasa ${LHASA_VERSION})"
    else
      warn "lhasa ${LHASA_VERSION:-?} not built (failed, or no compiler / pin) — using the distribution's lhasa (re-run install.sh to retry)"
      if ! command -v lha &>/dev/null; then
        case "$PKG" in
          apt)    run_pkg apt-get install -y --no-install-recommends lhasa || true ;;
          dnf)    run_pkg dnf install -y lhasa || true ;;
          zypper) run_pkg zypper --non-interactive install lhasa || true ;;
          pacman) warn "lhasa is in the AUR — optional: SoniqBoom's built-in LHA reader reads every method" ;;
        esac
      fi
    fi
    if _lha_pinned /usr/local/bin/lha; then _path_first lha; fi
  fi

  # libgme (console-chiptune renderer; SoniqBoom binds it via ctypes — see
  # soniqboom/core/gme_render.py).  Fallback: the distribution's package (its
  # name varies per distro).
  if [ "$PKG" != "none" ]; then
    section "libgme ${LIBGME_VERSION:-?} (console chiptunes)"
    if [ -n "$LIBGME_VERSION" ] && _listed "/usr/local/lib/libgme.so.${LIBGME_VERSION}" \
        && [ -e "/usr/local/lib/libgme.so.${LIBGME_VERSION}" ]; then
      info "libgme ${LIBGME_VERSION} already installed"
    elif [ -n "$LIBGME_VERSION" ] && [ -n "$LIBGME_SHA256" ] && _ensure_pin_build_deps \
        && _have_cc && build_libgme_from_source; then
      info "libgme: /usr/local/lib/libgme.so.${LIBGME_VERSION}"
    else
      warn "libgme ${LIBGME_VERSION:-?} not built (failed, or no compiler / pin) — using the distribution's libgme (re-run install.sh to retry)"
      case "$PKG" in
        apt)    run_pkg apt-get install -y --no-install-recommends libgme0 || true ;;
        dnf)    run_pkg dnf install -y game-music-emu || true ;;
        pacman) run_pkg pacman -S --noconfirm --needed libgme || true ;;
        zypper) run_pkg zypper --non-interactive install libgme || true ;;
      esac
    fi
  fi

  # uade123 — AHX + Amiga "exotica" (TFMX, Future Composer, David Whittaker,
  # Rob Hubbard, Hippel, …).  Not in Debian/Ubuntu's archive; the fallback is
  # the package of a distribution that has one.
  if [ "$PKG" != "none" ]; then
    section "uade ${UADE_VERSION:-?} (AHX / Amiga exotica)"
    # (in /usr/local only a copy in install.sh's lists; an unlisted one is rebuilt over)
    if { _p="$(command -v uade123 2>/dev/null)"; _uade_pinned "$_p" && _kept "$_p"; } \
        || { _uade_pinned /usr/local/bin/uade123 && _listed /usr/local/bin/uade123; }; then
      info "uade ${UADE_VERSION} already installed"
    elif [ -n "$UADE_VERSION" ] && [ -n "$UADE_SHA256" ] && [ -n "$BENCODETOOLS_REF" ] && [ -n "$LIBZAKALWE_REF" ] \
        && [ -n "$BENCODETOOLS_COMMIT" ] && [ -n "$LIBZAKALWE_COMMIT" ] \
        && _ensure_pin_build_deps && _have_cc && build_uade_from_source; then
      info "uade123: /usr/local/bin/uade123 (uade ${UADE_VERSION})"
    else
      warn "uade ${UADE_VERSION:-?} not built (failed, or no compiler / pin) — using the distribution's uade where it has one (re-run install.sh to retry)"
      if ! command -v uade123 &>/dev/null; then
        case "$PKG" in
          dnf)    run_pkg dnf install -y uade || true ;;
          pacman) run_pkg pacman -S --noconfirm --needed uade || true ;;
          zypper) run_pkg zypper --non-interactive install uade || true ;;
        esac
      fi
    fi
    if _uade_pinned /usr/local/bin/uade123; then _path_first uade123; fi
  fi
  info "uade123:          $(command -v uade123 || echo 'not found — AHX / Amiga exotica disabled')"

  PYTHON="$(command -v python3 || true)"
  [ -z "$PYTHON" ] && die "python3 not found after install.  Aborting."
  info "Python: $($PYTHON --version)"
  info "ffmpeg (system): $(ffmpeg -version 2>&1 | head -1 || echo 'not installed')"
  info "fluidsynth:       $(command -v fluidsynth || echo 'not found — MIDI rendering disabled')"
  info "openmpt123:       $(command -v openmpt123 || echo 'not found — tracker rendering disabled')"
  info "lha (lhasa):      $(command -v lha        || echo 'not found — the built-in LHA reader is used')"

  # sc68 — native Atari ST .sc68 disks.  Fallback: the package of a
  # distribution that has one.
  if [ "$PKG" != "none" ]; then
    section "sc68 ${SC68_VERSION:-?} (Atari ST .sc68)"
    # (in /usr/local only a copy in install.sh's lists; an unlisted one is rebuilt over)
    if { _p="$(command -v sc68 2>/dev/null)"; _sc68_pinned "$_p" && _kept "$_p"; } \
        || { _sc68_pinned /usr/local/bin/sc68 && _listed /usr/local/bin/sc68; }; then
      info "sc68 ${SC68_VERSION} already installed"
    elif [ -n "$SC68_VERSION" ] && [ -n "$SC68_SHA256" ] && _ensure_pin_build_deps && _have_cc \
        && build_sc68_from_source; then
      info "sc68: /usr/local/bin/sc68 (${SC68_VERSION})"
    else
      warn "sc68 ${SC68_VERSION:-?} not built (failed, or no compiler / pin) — using the distribution's sc68 where it has one (re-run install.sh to retry)"
      if ! command -v sc68 &>/dev/null; then
        case "$PKG" in
          dnf)    run_pkg dnf install -y sc68 || true ;;
          zypper) run_pkg zypper --non-interactive install sc68 || true ;;
        esac
      fi
    fi
    if _sc68_pinned /usr/local/bin/sc68; then _path_first sc68; fi
  fi
  info "sc68:             $(command -v sc68       || echo 'not found — .sc68 disabled')"
fi

# ─────────────────────────────────────────────────────────────────────────────
# sidplayfp (C64 SID) on Linux — the accurate chain, built from pinned source
# ─────────────────────────────────────────────────────────────────────────────
# Distribution packages carry an older libsidplayfp (Debian 13: 2.12) that plays
# RSID tunes nearly silent.  Build libresidfp → libsidplayfp → sidplayfp at the
# versions the Docker image uses (same SHA-256 pins) into /usr/local, with the
# library path recorded in the binaries (rpath), unless a sidplayfp with
# libsidplayfp 3.1 or newer is already installed.  A distribution sidplayfp
# installed above stays as the fallback if the build fails.
if [ "$PLATFORM" = "linux" ]; then
  section "sidplayfp (C64 SID)"
  RESIDFP_VER="1.3.0"; RESIDFP_SHA="6de8880dcfc11b993107f71b538262f08ae07fd0e595297ce776f641b5435b38"
  LIBSID_VER="3.1.2";  LIBSID_SHA="6d16c20e523ac4d3e385531dafe247a830b59bcb4eb73a557f15cf4e7ae6da84"
  SIDCLI_VER="3.2.3";  SIDCLI_SHA="083a21a80e5da57a0cef15451f326ea3dbb4c28e0b453daefad0814070a1a440"
  _sid_ok() {   # <binary>: runs, linked against libsidplayfp ≥ 3.1
    [ -n "$1" ] && [ -x "$1" ] \
      && "$1" --version 2>/dev/null | grep -Eq 'libsidplayfp ([4-9]|[1-9][0-9]+)\.|libsidplayfp 3\.([1-9][0-9]*)\.'
  }
  # (our own build — /usr/local/bin — older than the pins is rebuilt: a pin
  # bump reaches an existing install; a distribution sidplayfp ≥ 3.1 stays)
  # (an unlisted one there — an older install.sh's — is rebuilt too, which lists it)
  if [ -e /usr/local/bin/sidplayfp ] && ! _listed /usr/local/bin/sidplayfp; then
    info "sidplayfp at /usr/local/bin is in no install list — rebuilding it"
    _SID_REBUILD=1
  elif [ -x /usr/local/bin/sidplayfp ] && ! _sid_pinned /usr/local/bin/sidplayfp; then
    info "sidplayfp at /usr/local/bin is not the pinned sidplayfp ${SIDCLI_VER} / libsidplayfp ${LIBSID_VER} — rebuilding"
    _SID_REBUILD=1
  fi
  if [ -z "${_SID_REBUILD:-}" ] && _sid_ok "$(command -v sidplayfp 2>/dev/null)"; then
    info "sidplayfp already installed: $(command -v sidplayfp) ($(sidplayfp --version 2>/dev/null | grep -o 'libsidplayfp [0-9.]*'))"
  elif [ -z "${_SID_REBUILD:-}" ] && _sid_ok /usr/local/bin/sidplayfp; then
    info "sidplayfp already installed: /usr/local/bin/sidplayfp"
    warn "sidplayfp at $(command -v sidplayfp) comes before /usr/local/bin/sidplayfp on PATH — put /usr/local/bin first"
  else
    SID_DEST="/usr/local"
    SID_SUDO=""
    if [ ! -w "$SID_DEST/lib" ] || [ ! -w "$SID_DEST/bin" ]; then
      command -v sudo >/dev/null 2>&1 && SID_SUDO="sudo"
    fi
    SID_TMP="$(mktemp -d)"
    SID_JOBS="$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 2)"
    SID_PC="$SID_DEST/lib/pkgconfig"
    SID_LDFLAGS="-Wl,-rpath,$SID_DEST/lib"
    _sid_fetch() {   # <project> <version> <sha256>: download, verify, unpack
      curl -sfL --max-time 300 "https://github.com/libsidplayfp/$1/releases/download/v$2/$1-$2.tar.gz" \
          -o "$SID_TMP/$1.tar.gz" \
        && echo "$3  $SID_TMP/$1.tar.gz" | sha256sum -c - >/dev/null 2>&1 \
        && tar xzf "$SID_TMP/$1.tar.gz" -C "$SID_TMP"
    }
    # (installed through a staging directory, listed in $SB_LIB_PREFIX/<project>.files)
    _sid_build() {   # <dir> <log> <configure args…>: configure, make, install
      local dir="$1" log="$2"; shift 2
      ( cd "$SID_TMP/$dir" \
          && PKG_CONFIG_PATH="$SID_PC" LDFLAGS="$SID_LDFLAGS" ./configure --prefix="$SID_DEST" --quiet "$@" \
          && make -j"$SID_JOBS" && make install DESTDIR="$SID_TMP/stage-$dir" \
          && _install_staged "$SID_TMP/stage-$dir" "${dir%-*}" ) >"$SID_TMP/$log" 2>&1
    }
    info "Building the accurate SID chain (libresidfp → libsidplayfp → sidplayfp, a few minutes)…"
    if _sid_fetch libresidfp "$RESIDFP_VER" "$RESIDFP_SHA" \
        && _sid_build "libresidfp-$RESIDFP_VER" 1_residfp.log --disable-static \
        && _sid_fetch libsidplayfp "$LIBSID_VER" "$LIBSID_SHA" \
        && _sid_build "libsidplayfp-$LIBSID_VER" 2_libsidplayfp.log --disable-static --without-usbsid --without-exsid \
        && _sid_fetch sidplayfp "$SIDCLI_VER" "$SIDCLI_SHA" \
        && _sid_build "sidplayfp-$SIDCLI_VER" 3_sidplayfp.log; then
      { $SID_SUDO /sbin/ldconfig || $SID_SUDO ldconfig; } >/dev/null 2>&1 || true
      hash -r
      if [ "$(command -v sidplayfp)" != "$SID_DEST/bin/sidplayfp" ]; then
        warn "sidplayfp at $(command -v sidplayfp) comes before $SID_DEST/bin/sidplayfp on PATH — put $SID_DEST/bin first"
      fi
      if "$SID_DEST/bin/sidplayfp" --version >/dev/null 2>&1; then
        info "sidplayfp: $SID_DEST/bin/sidplayfp ($("$SID_DEST/bin/sidplayfp" --version 2>/dev/null | grep -o 'libsidplayfp [0-9.]*'))"
        rm -rf "$SID_TMP" 2>/dev/null || $SID_SUDO rm -rf "$SID_TMP" 2>/dev/null || true
      else
        warn "the built sidplayfp doesn't start — see $SID_TMP/*.log"
      fi
    else
      warn "sidplayfp download or build failed — see $SID_TMP (re-run install.sh to retry)"
      if command -v sidplayfp >/dev/null 2>&1; then
        warn "using $(command -v sidplayfp) meanwhile — RSID tunes may play nearly silent with it"
      else
        warn "no sidplayfp — C64 SID files won't play"
      fi
    fi
  fi
fi

# ─────────────────────────────────────────────────────────────────────────────
# psgplay (Atari ST SNDH renderer) — both platforms, built from source
# ─────────────────────────────────────────────────────────────────────────────
# No package manager ships psgplay.  Plain C, no dependencies, ~10 s build.
# Pinned to a verified commit (rendered 10/10 SNDH test files, including
# every file the 2003-era sc68 CLI rejects, and reads unaligned FRMS / TIME
# length tags).  A psgplay of another commit is rebuilt.  The .ym renderer
# needs no step here — the BSD StSound engine is vendored and compiled on
# first use.
section "psgplay (Atari ST SNDH)"
PSGPLAY_COMMIT="6f1c39ffdacd4e568893c634033a571b2a34a01a"
if command -v psgplay &>/dev/null && _own "$(command -v psgplay)" \
    && psgplay --version 2>/dev/null | grep -q "${PSGPLAY_COMMIT:0:7}"; then
  info "psgplay already installed: $(command -v psgplay)"
else
  if [ "$PLATFORM" = "macos" ] && command -v brew &>/dev/null; then
    PSG_DEST="$(brew --prefix)/bin"
  else
    PSG_DEST="/usr/local/bin"
  fi
  # A psgplay elsewhere on PATH (an older build) would shadow the new one.
  if command -v psgplay &>/dev/null && [ "$(command -v psgplay)" != "$PSG_DEST/psgplay" ]; then
    warn "psgplay at $(command -v psgplay) is not the pinned build; installing it to $PSG_DEST"
  fi
  PSG_TMP="$(mktemp -d)"
  if git clone -q https://github.com/frno7/psgplay.git "$PSG_TMP/psgplay" \
      && git -C "$PSG_TMP/psgplay" checkout -q "$PSGPLAY_COMMIT" \
      && git -C "$PSG_TMP/psgplay" submodule update -q --init --recursive \
      && make -C "$PSG_TMP/psgplay" -j"$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 2)" psgplay >/dev/null 2>&1 \
      && [ -x "$PSG_TMP/psgplay/psgplay" ]; then
    if [ "$PLATFORM" = "linux" ] && [ "$PSG_DEST" = /usr/local/bin ]; then
      _put_bin "$PSG_TMP/psgplay/psgplay" "$PSG_DEST" || true
    elif [ -w "$PSG_DEST" ]; then
      cp "$PSG_TMP/psgplay/psgplay" "$PSG_DEST/psgplay"
    elif command -v sudo &>/dev/null; then
      sudo cp "$PSG_TMP/psgplay/psgplay" "$PSG_DEST/psgplay"
    fi
  fi
  rm -rf "$PSG_TMP"
  if command -v psgplay &>/dev/null || [ -x "$PSG_DEST/psgplay" ]; then
    info "psgplay: $(command -v psgplay || echo "$PSG_DEST/psgplay")"
  else
    warn "psgplay build failed — Atari ST SNDH files won't play (re-run install.sh to retry)"
  fi
fi

# ─────────────────────────────────────────────────────────────────────────────
# kssrender (MSX / Sega Master System KSS) — both platforms, built from source
# ─────────────────────────────────────────────────────────────────────────────
# Our own small renderer on libkss (soniqboom/native/kssrender), pinned to the
# commit the Docker image builds.  Plain C (needs git and a C compiler), a few
# seconds.  Without it KSS plays through libgme, which leaves out the MSX FM
# chips (MSX-MUSIC / MSX-AUDIO).  A kssrender of another version or libkss
# commit is rebuilt.
section "kssrender (MSX / Master System KSS)"
LIBKSS_COMMIT="$(sed -n 's/^ARG LIBKSS_COMMIT=//p' "$SCRIPT_DIR/Dockerfile" 2>/dev/null | head -1)"
if [ -z "$LIBKSS_COMMIT" ]; then   # (no Dockerfile: build.sh's own pin)
  LIBKSS_COMMIT="$(sed -n 's/^LIBKSS_COMMIT="\${LIBKSS_COMMIT:-\([0-9a-f]*\)}"$/\1/p' \
    "$SCRIPT_DIR/soniqboom/native/kssrender/build.sh" | head -1)"
fi
KSS_VERSION="$(sed -n 's/^#define KSSRENDER_VERSION "\([^"]*\)".*/\1/p' \
  "$SCRIPT_DIR/soniqboom/native/kssrender/kssrender.c" | head -1)"
KSS_BUILT=0
if [ -n "$LIBKSS_COMMIT" ] && [ -n "$KSS_VERSION" ] && command -v kssrender &>/dev/null \
    && _own "$(command -v kssrender)" \
    && kssrender --version 2>/dev/null \
       | grep -qF "kssrender $KSS_VERSION (libkss ${LIBKSS_COMMIT:0:12})"; then
  info "kssrender already installed: $(command -v kssrender)"
else
  if [ "$PLATFORM" = "macos" ] && command -v brew &>/dev/null; then
    KSS_DEST="$(brew --prefix)/bin"
  else
    KSS_DEST="/usr/local/bin"
  fi
  KSS_TMP="$(mktemp -d)"
  # (MGSDRV's header at the Dockerfile's pins; build.sh's own without one)
  KSS_DRIVERS_COMMIT="$(sed -n 's/^ARG KSS_DRIVERS_COMMIT=//p' "$SCRIPT_DIR/Dockerfile" 2>/dev/null | head -1)"
  MGSDRV_H_SHA256="$(sed -n 's/^ARG MGSDRV_H_SHA256=//p' "$SCRIPT_DIR/Dockerfile" 2>/dev/null | head -1)"
  # (env, not a bare assignment prefix: an assignment that comes out of an
  # expansion would be run as the command)
  if env LIBKSS_COMMIT="$LIBKSS_COMMIT" \
      ${KSS_DRIVERS_COMMIT:+"KSS_DRIVERS_COMMIT=$KSS_DRIVERS_COMMIT"} \
      ${MGSDRV_H_SHA256:+"MGSDRV_H_SHA256=$MGSDRV_H_SHA256"} \
      sh "$SCRIPT_DIR/soniqboom/native/kssrender/build.sh" "$KSS_TMP" >"$KSS_TMP.log" 2>&1 \
      && [ -x "$KSS_TMP/kssrender" ]; then
    _put_bin "$KSS_TMP/kssrender" "$KSS_DEST" && KSS_BUILT=1
  fi
  if [ "$KSS_BUILT" != 1 ] && [ -s "$KSS_TMP.log" ]; then
    tail -n 5 "$KSS_TMP.log" | sed 's/^/    /' >&2
  fi
  rm -rf "$KSS_TMP" "$KSS_TMP.log"
  if [ "$KSS_BUILT" = 1 ]; then
    info "kssrender: $KSS_DEST/kssrender"
  elif command -v kssrender &>/dev/null; then
    warn "kssrender build failed — the kssrender already installed ($(command -v kssrender)) stays"
  else
    warn "kssrender build failed — KSS files play through libgme (without the MSX FM chips); MGSDRV songs don't play"
  fi
fi

# ─────────────────────────────────────────────────────────────────────────────
# dsfrender (Sega Dreamcast / Naomi DSF, Saturn SSF) — both platforms, built from source
# ─────────────────────────────────────────────────────────────────────────────
# Our own small renderer on Highly Theoretical + psflib
# (soniqboom/native/dsfrender), pinned to the commits the Docker image builds.
# Plain C (needs git, a C compiler and zlib's headers), about three minutes
# (the Saturn's 68000 core, since 1.4).  Without it Dreamcast DSF rips play
# through zxtune123 (Saturn SSF rips play through zxtune123 either way;
# dsfrender gives them their Logic instruments).  A dsfrender of another
# version or other commits is rebuilt.
section "dsfrender (Dreamcast / Naomi DSF, Saturn SSF)"
_dsf_pin() {   # _dsf_pin NAME — the Dockerfile's ARG, else build.sh's own default
  local v
  v="$(sed -n "s/^ARG $1=//p" "$SCRIPT_DIR/Dockerfile" 2>/dev/null | head -1)"
  [ -n "$v" ] || v="$(sed -n "s/^$1=\"\${$1:-\([0-9a-f]*\)}\"$/\1/p" \
    "$SCRIPT_DIR/soniqboom/native/dsfrender/build.sh" | head -1)"
  printf '%s' "$v"
}
HT_COMMIT="$(_dsf_pin HT_COMMIT)"
PSFLIB_COMMIT="$(_dsf_pin PSFLIB_COMMIT)"
DSF_VERSION="$(sed -n 's/^#define DSFRENDER_VERSION "\([^"]*\)".*/\1/p' \
  "$SCRIPT_DIR/soniqboom/native/dsfrender/dsfrender.c" | head -1)"
DSF_BUILT=0
if [ -n "$HT_COMMIT" ] && [ -n "$PSFLIB_COMMIT" ] && [ -n "$DSF_VERSION" ] \
    && command -v dsfrender &>/dev/null \
    && _own "$(command -v dsfrender)" \
    && dsfrender --version 2>/dev/null | grep -qF \
       "dsfrender $DSF_VERSION (Highly Theoretical ${HT_COMMIT:0:12}, psflib ${PSFLIB_COMMIT:0:12})"; then
  info "dsfrender already installed: $(command -v dsfrender)"
else
  if [ "$PLATFORM" = "macos" ] && command -v brew &>/dev/null; then
    DSF_DEST="$(brew --prefix)/bin"
  else
    DSF_DEST="/usr/local/bin"
  fi
  # (Linux: zlib's headers come with the source-build toolchain)
  if [ "$PLATFORM" = "linux" ] && type _ensure_build_deps &>/dev/null \
      && ! printf '#include <zlib.h>\n' | cc -E -x c - >/dev/null 2>&1; then
    _ensure_build_deps
  fi
  DSF_TMP="$(mktemp -d)"
  if HT_COMMIT="$HT_COMMIT" PSFLIB_COMMIT="$PSFLIB_COMMIT" \
      sh "$SCRIPT_DIR/soniqboom/native/dsfrender/build.sh" "$DSF_TMP" >"$DSF_TMP.log" 2>&1 \
      && [ -x "$DSF_TMP/dsfrender" ]; then
    _put_bin "$DSF_TMP/dsfrender" "$DSF_DEST" && DSF_BUILT=1
  fi
  if [ "$DSF_BUILT" != 1 ] && [ -s "$DSF_TMP.log" ]; then
    tail -n 5 "$DSF_TMP.log" | sed 's/^/    /' >&2
  fi
  rm -rf "$DSF_TMP" "$DSF_TMP.log"
  if [ "$DSF_BUILT" = 1 ]; then
    info "dsfrender: $DSF_DEST/dsfrender"
  elif command -v dsfrender &>/dev/null; then
    warn "dsfrender build failed — the dsfrender already installed ($(command -v dsfrender)) stays"
  else
    warn "dsfrender build failed — Dreamcast DSF rips play through zxtune123"
  fi
fi

# ─────────────────────────────────────────────────────────────────────────────
# milkyrender (early DSIK "DSM\x10" modules) — both platforms, built from source
# ─────────────────────────────────────────────────────────────────────────────
# Our own small renderer on MilkyPlay, MilkyTracker's playback library
# (soniqboom/native/milkyrender), pinned to the commit the Docker image builds.
# C++ (needs git and a C++20 compiler), a few seconds.  Without it early DSIK
# modules don't play (a RIFF DSMF .dsm plays through libopenmpt either way).
# A milkyrender of another version or MilkyTracker commit is rebuilt.
section "milkyrender (early DSIK modules)"
MILKYTRACKER_COMMIT="$(sed -n 's/^ARG MILKYTRACKER_COMMIT=//p' "$SCRIPT_DIR/Dockerfile" 2>/dev/null | head -1)"
if [ -z "$MILKYTRACKER_COMMIT" ]; then   # (no Dockerfile: build.sh's own pin)
  MILKYTRACKER_COMMIT="$(sed -n 's/^MILKYTRACKER_COMMIT="\${MILKYTRACKER_COMMIT:-\([0-9a-f]*\)}"$/\1/p' \
    "$SCRIPT_DIR/soniqboom/native/milkyrender/build.sh" | head -1)"
fi
MILKY_VERSION="$(sed -n 's/^#define MILKYRENDER_VERSION "\([^"]*\)".*/\1/p' \
  "$SCRIPT_DIR/soniqboom/native/milkyrender/milkyrender.cpp" | head -1)"
MILKY_BUILT=0
if [ -n "$MILKYTRACKER_COMMIT" ] && [ -n "$MILKY_VERSION" ] && command -v milkyrender &>/dev/null \
    && _own "$(command -v milkyrender)" \
    && milkyrender --version 2>/dev/null \
       | grep -qF "milkyrender $MILKY_VERSION (MilkyPlay ${MILKYTRACKER_COMMIT:0:12})"; then
  info "milkyrender already installed: $(command -v milkyrender)"
else
  if [ "$PLATFORM" = "macos" ] && command -v brew &>/dev/null; then
    MILKY_DEST="$(brew --prefix)/bin"
  else
    MILKY_DEST="/usr/local/bin"
  fi
  # (Linux: a C++ compiler comes with the source-build toolchain)
  if [ "$PLATFORM" = "linux" ] && type _ensure_build_deps &>/dev/null \
      && ! command -v "${CXX:-c++}" &>/dev/null; then
    _ensure_build_deps
  fi
  MILKY_TMP="$(mktemp -d)"
  if MILKYTRACKER_COMMIT="$MILKYTRACKER_COMMIT" sh "$SCRIPT_DIR/soniqboom/native/milkyrender/build.sh" "$MILKY_TMP" >"$MILKY_TMP.log" 2>&1 \
      && [ -x "$MILKY_TMP/milkyrender" ]; then
    _put_bin "$MILKY_TMP/milkyrender" "$MILKY_DEST" && MILKY_BUILT=1
  fi
  if [ "$MILKY_BUILT" != 1 ] && [ -s "$MILKY_TMP.log" ]; then
    tail -n 5 "$MILKY_TMP.log" | sed 's/^/    /' >&2
  fi
  rm -rf "$MILKY_TMP" "$MILKY_TMP.log"
  if [ "$MILKY_BUILT" = 1 ]; then
    info "milkyrender: $MILKY_DEST/milkyrender"
  elif command -v milkyrender &>/dev/null; then
    warn "milkyrender build failed — the milkyrender already installed ($(command -v milkyrender)) stays"
  else
    warn "milkyrender build failed — early DSIK (.dsm) modules won't play"
  fi
fi

# ─────────────────────────────────────────────────────────────────────────────
# mlrender (Musicline Editor) — both platforms, built from source
# ─────────────────────────────────────────────────────────────────────────────
# Our own small renderer on musicline_playback, the C++ port of the Musicline
# Editor 1.16 replayer (soniqboom/native/mlrender), fetched from DEViLBOX at
# the commit the Docker image builds — only the port's replayer sources.
# Needs git and a C++20 compiler, a few seconds.  uade123 still plays Musicline
# Editor modules; mlrender plays the tunes uade renders only as silence.  An
# mlrender of another version or commit is rebuilt.
section "mlrender (Musicline Editor)"
DEVILBOX_COMMIT="$(sed -n 's/^ARG DEVILBOX_COMMIT=//p' "$SCRIPT_DIR/Dockerfile" 2>/dev/null | head -1)"
if [ -z "$DEVILBOX_COMMIT" ]; then   # (no Dockerfile: build.sh's own pin)
  DEVILBOX_COMMIT="$(sed -n 's/^DEVILBOX_COMMIT="\${DEVILBOX_COMMIT:-\([0-9a-f]*\)}"$/\1/p' \
    "$SCRIPT_DIR/soniqboom/native/mlrender/build.sh" | head -1)"
fi
ML_VERSION="$(sed -n 's/^#define MLRENDER_VERSION "\([^"]*\)".*/\1/p' \
  "$SCRIPT_DIR/soniqboom/native/mlrender/mlrender.cpp" | head -1)"
ML_BUILT=0
if [ -n "$DEVILBOX_COMMIT" ] && [ -n "$ML_VERSION" ] && command -v mlrender &>/dev/null \
    && _own "$(command -v mlrender)" \
    && mlrender --version 2>/dev/null \
       | grep -qF "mlrender $ML_VERSION (musicline_playback ${DEVILBOX_COMMIT:0:12})"; then
  info "mlrender already installed: $(command -v mlrender)"
else
  if [ "$PLATFORM" = "macos" ] && command -v brew &>/dev/null; then
    ML_DEST="$(brew --prefix)/bin"
  else
    ML_DEST="/usr/local/bin"
  fi
  # (Linux: a C++ compiler comes with the source-build toolchain)
  if [ "$PLATFORM" = "linux" ] && type _ensure_build_deps &>/dev/null \
      && ! command -v "${CXX:-c++}" &>/dev/null; then
    _ensure_build_deps
  fi
  ML_TMP="$(mktemp -d)"
  if DEVILBOX_COMMIT="$DEVILBOX_COMMIT" sh "$SCRIPT_DIR/soniqboom/native/mlrender/build.sh" "$ML_TMP" >"$ML_TMP.log" 2>&1 \
      && [ -x "$ML_TMP/mlrender" ]; then
    _put_bin "$ML_TMP/mlrender" "$ML_DEST" && ML_BUILT=1
  fi
  if [ "$ML_BUILT" != 1 ] && [ -s "$ML_TMP.log" ]; then
    tail -n 5 "$ML_TMP.log" | sed 's/^/    /' >&2
  fi
  rm -rf "$ML_TMP" "$ML_TMP.log"
  if [ "$ML_BUILT" = 1 ]; then
    info "mlrender: $ML_DEST/mlrender"
  elif command -v mlrender &>/dev/null; then
    warn "mlrender build failed — the mlrender already installed ($(command -v mlrender)) stays"
  else
    warn "mlrender build failed — Musicline Editor tunes uade renders only as silence don't play"
  fi
fi

# ─────────────────────────────────────────────────────────────────────────────
# mdxrender (Sharp X68000 MDX) — both platforms, built from source
# ─────────────────────────────────────────────────────────────────────────────
# Our own small renderer on portable_mdx (soniqboom/native/mdxrender): the
# MXDRV driver with the X68Sound OPM + ADPCM emulation, fetched at the commit
# the Docker image builds, X68Sound with the channel-mask patch in patches/
# (MXDRV's files unmodified).  Needs git, patch and a C / C++11 compiler, a
# few seconds.  Without it MDX songs don't play.  An mdxrender of
# another version or commit is rebuilt.
section "mdxrender (X68000 MDX)"
PORTABLE_MDX_COMMIT="$(sed -n 's/^ARG PORTABLE_MDX_COMMIT=//p' "$SCRIPT_DIR/Dockerfile" 2>/dev/null | head -1)"
if [ -z "$PORTABLE_MDX_COMMIT" ]; then   # (no Dockerfile: build.sh's own pin)
  PORTABLE_MDX_COMMIT="$(sed -n 's/^PORTABLE_MDX_COMMIT="\${PORTABLE_MDX_COMMIT:-\([0-9a-f]*\)}"$/\1/p' \
    "$SCRIPT_DIR/soniqboom/native/mdxrender/build.sh" | head -1)"
fi
MDX_VERSION="$(sed -n 's/^#define MDXRENDER_VERSION "\([^"]*\)".*/\1/p' \
  "$SCRIPT_DIR/soniqboom/native/mdxrender/mdxrender.cpp" | head -1)"
MDX_BUILT=0
if [ -n "$PORTABLE_MDX_COMMIT" ] && [ -n "$MDX_VERSION" ] && command -v mdxrender &>/dev/null \
    && _own "$(command -v mdxrender)" \
    && mdxrender --version 2>/dev/null \
       | grep -qF "mdxrender $MDX_VERSION (portable_mdx ${PORTABLE_MDX_COMMIT:0:12})"; then
  info "mdxrender already installed: $(command -v mdxrender)"
else
  if [ "$PLATFORM" = "macos" ] && command -v brew &>/dev/null; then
    MDX_DEST="$(brew --prefix)/bin"
  else
    MDX_DEST="/usr/local/bin"
  fi
  # (Linux: a C++ compiler comes with the source-build toolchain)
  if [ "$PLATFORM" = "linux" ] && type _ensure_build_deps &>/dev/null \
      && ! command -v "${CXX:-c++}" &>/dev/null; then
    _ensure_build_deps
  fi
  MDX_TMP="$(mktemp -d)"
  if PORTABLE_MDX_COMMIT="$PORTABLE_MDX_COMMIT" sh "$SCRIPT_DIR/soniqboom/native/mdxrender/build.sh" "$MDX_TMP" >"$MDX_TMP.log" 2>&1 \
      && [ -x "$MDX_TMP/mdxrender" ]; then
    _put_bin "$MDX_TMP/mdxrender" "$MDX_DEST" && MDX_BUILT=1
  fi
  if [ "$MDX_BUILT" != 1 ] && [ -s "$MDX_TMP.log" ]; then
    tail -n 5 "$MDX_TMP.log" | sed 's/^/    /' >&2
  fi
  rm -rf "$MDX_TMP" "$MDX_TMP.log"
  if [ "$MDX_BUILT" = 1 ]; then
    info "mdxrender: $MDX_DEST/mdxrender"
  elif command -v mdxrender &>/dev/null; then
    warn "mdxrender build failed — the mdxrender already installed ($(command -v mdxrender)) stays"
  else
    warn "mdxrender build failed — MDX songs don't play"
  fi
fi

# ─────────────────────────────────────────────────────────────────────────────
# gt2reloc (GoatTracker 2), sunvoxrender (SunVox), furnace-headless
# (FamiTracker) — both platforms, built from source
# ─────────────────────────────────────────────────────────────────────────────
# At the versions the Docker image builds (its ARGs; each build.sh's own pin
# without a Dockerfile), unmodified: GoatTracker's packer (it converts a song
# to a SID tune sidplayfp plays — SDL 1.2's headers to build, no SDL linked),
# the SunVox Library (its release archive holds the source; ALSA / JACK
# headers on Linux) and Furnace's headless player (CMake, ~1 minute).  One
# whose --version doesn't state the pinned version is rebuilt; gt2reloc
# states none: the version built is written to <data>/players/gt2reloc.version
# (none written: 2.77, what every install.sh before built).

# _install_native WHAT BINARY STAMP BUILD_SH [VAR=VALUE …] — build BINARY with
# BUILD_SH (the VARs in its environment) and copy it into the bin dir, unless
# the BINARY on PATH prints STAMP for --version (with a temp HOME: Furnace
# writes a config folder there); an empty STAMP keeps any BINARY on PATH.
_install_native() {
  local what="$1" bin="$2" stamp="$3" build="$4" dest tmp home built=0
  _NATIVE_BUILT=0
  shift 4
  if command -v "$bin" &>/dev/null && _own "$(command -v "$bin")"; then
    home="$(mktemp -d)"
    if [ -z "$stamp" ] || env -u XDG_CONFIG_HOME HOME="$home" CFFIXED_USER_HOME="$home" \
        "$bin" --version 2>/dev/null \
        | grep -qF "$stamp"; then
      rm -rf "$home"
      info "$bin already installed: $(command -v "$bin")"
      return 0
    fi
    rm -rf "$home"
  fi
  if [ "$PLATFORM" = "macos" ] && command -v brew &>/dev/null; then
    dest="$(brew --prefix)/bin"
  else
    dest="/usr/local/bin"
  fi
  tmp="$(mktemp -d)"
  if env "$@" sh "$build" "$tmp" >"$tmp.log" 2>&1 && [ -x "$tmp/$bin" ]; then
    _put_bin "$tmp/$bin" "$dest" && built=1
  fi
  if [ "$built" != 1 ] && [ -s "$tmp.log" ]; then
    tail -n 5 "$tmp.log" | sed 's/^/    /' >&2
  fi
  rm -rf "$tmp" "$tmp.log"
  _NATIVE_BUILT="$built"
  if [ "$built" = 1 ]; then
    info "$bin: $dest/$bin"
  elif command -v "$bin" &>/dev/null; then
    warn "$bin build failed — the $bin already installed ($(command -v "$bin")) stays"
  else
    warn "$bin build failed — $what don't play"
  fi
}

section "gt2reloc / sunvoxrender / furnace-headless / xmprender / sawteethrender / soundmonrender (GoatTracker, SunVox, FamiTracker, DefleMask, libxmp, Sawteeth, SoundMon 1.0)"
# Their build needs: SDL 1.2's headers (gt2reloc), CMake (Furnace, libxmp), unzip; on
# Linux also ALSA / JACK headers (SunVox Library) and zlib's.  Best-effort.
if [ "$PLATFORM" = "macos" ] && command -v brew &>/dev/null; then
  command -v sdl-config &>/dev/null || brew install sdl12-compat \
    || warn "sdl12-compat install failed — gt2reloc (GoatTracker) can't be built"
  command -v cmake &>/dev/null || brew install cmake \
    || warn "cmake install failed — Furnace (FamiTracker) and xmprender (libxmp) can't be built"
elif [ "$PLATFORM" = "linux" ] && [ "${PKG:-none}" != "none" ]; then
  type _ensure_build_deps &>/dev/null && _ensure_build_deps
  case "$PKG" in
    apt)    run_pkg apt-get install -y --no-install-recommends unzip cmake zlib1g-dev \
              libasound2-dev libjack-jackd2-dev || true
            run_pkg apt-get install -y --no-install-recommends libsdl1.2-compat-dev \
              || run_pkg apt-get install -y --no-install-recommends libsdl1.2-dev || true ;;
    dnf)    run_pkg dnf install -y unzip cmake zlib-devel alsa-lib-devel \
              jack-audio-connection-kit-devel sdl12-compat-devel || true ;;
    pacman) run_pkg pacman -S --noconfirm --needed unzip cmake zlib alsa-lib jack2 \
              sdl12-compat || true ;;
    zypper) run_pkg zypper --non-interactive install unzip cmake zlib-devel alsa-devel \
              libjack-devel sdl12_compat-devel || true ;;
  esac
fi
GOATTRACKER_VERSION="$(_dockerfile_arg GOATTRACKER_VERSION)"
_GT2_HAVE="$(cat "$DATA_DIR/players/gt2reloc.version" 2>/dev/null || echo 2.77)"
_GT2_STAMP=""       # (keeps the one installed)
if [ -n "$GOATTRACKER_VERSION" ] && [ "$_GT2_HAVE" != "$GOATTRACKER_VERSION" ]; then
  _GT2_STAMP="GoatTracker $GOATTRACKER_VERSION, not $_GT2_HAVE"     # (never printed: rebuilt)
fi
_install_native "GoatTracker songs" gt2reloc "$_GT2_STAMP" \
  "$SCRIPT_DIR/soniqboom/native/goattracker/build.sh" \
  GOATTRACKER_VERSION="$GOATTRACKER_VERSION" \
  GOATTRACKER_SHA256="$(_dockerfile_arg GOATTRACKER_SHA256)"
if [ "$_NATIVE_BUILT" = 1 ] && [ -n "$GOATTRACKER_VERSION" ]; then
  { mkdir -p "$DATA_DIR/players" && echo "$GOATTRACKER_VERSION" >"$DATA_DIR/players/gt2reloc.version"; } \
    || warn "couldn't write $DATA_DIR/players/gt2reloc.version"
fi
SUNVOX_LIB_VERSION="$(_dockerfile_arg SUNVOX_LIB_VERSION)"
SUNVOX_STAMP="$(sed -n 's/^#define SUNVOXRENDER_VERSION "\([^"]*\)".*/\1/p' \
  "$SCRIPT_DIR/soniqboom/native/sunvoxrender/sunvoxrender.c" | head -1)"
_install_native "SunVox projects" sunvoxrender \
  "sunvoxrender ${SUNVOX_STAMP:-1.3} (SunVox Library ${SUNVOX_LIB_VERSION:-2.1.4d})" \
  "$SCRIPT_DIR/soniqboom/native/sunvoxrender/build.sh" \
  SUNVOX_LIB_VERSION="${SUNVOX_LIB_VERSION:-2.1.4d}" \
  SUNVOX_LIB_SHA256="$(_dockerfile_arg SUNVOX_LIB_SHA256)"
_install_native "FamiTracker modules" furnace-headless "Furnace version 0.6.8.3" \
  "$SCRIPT_DIR/soniqboom/native/furnace/build.sh" \
  FURNACE_COMMIT="$(_dockerfile_arg FURNACE_COMMIT)"

# xmprender — the modules only libxmp plays (Archimedes Tracker, Coconizer,
# FlexTrax, Funktracker, Liquid Tracker, Megatracker, packed Amiga modules):
# libxmp at the Docker image's pinned release, built with CMake.
LIBXMP_VERSION="$(_dockerfile_arg LIBXMP_VERSION)"
XMP_VERSION="$(sed -n 's/^#define XMPRENDER_VERSION "\([^"]*\)".*/\1/p' \
  "$SCRIPT_DIR/soniqboom/native/xmprender/xmprender.c" | head -1)"
_install_native "the libxmp modules (Archimedes Tracker, Funktracker, packed Amiga modules …)" \
  xmprender "xmprender ${XMP_VERSION:-1.0} (libxmp ${LIBXMP_VERSION:-4.7.4})" \
  "$SCRIPT_DIR/soniqboom/native/xmprender/build.sh" \
  LIBXMP_VERSION="${LIBXMP_VERSION:-4.7.4}" LIBXMP_SHA256="$(_dockerfile_arg LIBXMP_SHA256)"

# sawteethrender — Sawteeth songs: NostalgicPlayer's Sawteeth player ported to
# C (soniqboom/native/sawteethrender), compiled from the source here.
SAWTEETH_STAMP="$(sed -n 's/^#define SAWTEETHRENDER_VERSION "\([^"]*\)".*/\1/p' \
  "$SCRIPT_DIR/soniqboom/native/sawteethrender/sawteethrender.c" | head -1)"
_install_native "Sawteeth songs" sawteethrender "sawteethrender ${SAWTEETH_STAMP:-1.1}" \
  "$SCRIPT_DIR/soniqboom/native/sawteethrender/build.sh"

# soundmonrender — SoundMon 1.0 modules, which uade refuses: NostalgicPlayer's
# SoundMon player ported to C (soniqboom/native/soundmonrender), compiled from
# the source here.
SOUNDMON_STAMP="$(sed -n 's/^#define SOUNDMONRENDER_VERSION "\([^"]*\)".*/\1/p' \
  "$SCRIPT_DIR/soniqboom/native/soundmonrender/soundmonrender.c" | head -1)"
_install_native "SoundMon 1.0 modules" soundmonrender "soundmonrender ${SOUNDMON_STAMP:-1.0}" \
  "$SCRIPT_DIR/soniqboom/native/soundmonrender/build.sh"

# oplvoices — the per-channel meters and the voice mixer (mute / solo, scopes)
# of AdLib / OPL tunes: AdPlug's player through its Nuked OPL3 core
# (soniqboom/native/oplvoices), compiled here against libadplug (Homebrew
# adplug; on Linux the AdPlug built above, else Debian / Ubuntu
# libadplug-dev).  Without it AdLib tunes still play.
OPLVOICES_ENV=()
if [ "$PLATFORM" != "macos" ]; then
  # (the AdPlug built above first; its library path recorded in oplvoices)
  export PKG_CONFIG_PATH="$SB_LIB_PREFIX/adplug/lib/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"
  if command -v apt-get &>/dev/null && ! pkg-config --exists adplug 2>/dev/null \
      && { [ "$(id -u)" = "0" ] || command -v sudo &>/dev/null; }; then
    run_pkg apt-get install -y --no-install-recommends libadplug-dev libbinio-dev || true
  fi
  if [ "$(pkg-config --variable=libdir adplug 2>/dev/null)" = "$SB_LIB_PREFIX/adplug/lib" ]; then
    OPLVOICES_ENV=("ADPLUG_CFLAGS=$(pkg-config --cflags adplug)"
                   "ADPLUG_LIBS=$(pkg-config --libs adplug) -Wl,-rpath,$SB_LIB_PREFIX/adplug/lib")
  fi
fi
OPLVOICES_STAMP="$(sed -n 's/^#define OPLVOICES_VERSION "\([^"]*\)".*/\1/p' \
  "$SCRIPT_DIR/soniqboom/native/oplvoices/oplvoices.cpp" | head -1)"
# (the stamp names the AdPlug it was built against: a new AdPlug rebuilds it)
_install_native "AdLib / OPL per-channel meters" oplvoices \
  "oplvoices ${OPLVOICES_STAMP:-1.0} ($(pkg-config --modversion adplug 2>/dev/null))" \
  "$SCRIPT_DIR/soniqboom/native/oplvoices/build.sh" "${OPLVOICES_ENV[@]+"${OPLVOICES_ENV[@]}"}"

# sidmix — a C64 SID tune's Mute / Solo mix from where the tune plays, at once
# (soniqboom/native/sidmix): its own static copy of libresidfp + libsidplayfp at
# the Docker image's pins (SHA-256 checked; libsidplayfp with the patch in
# patches/), so it never breaks with a library update.  Without it Mute / Solo
# render from the tune's start (seconds into a tune, seconds of waiting).
SIDMIX_STAMP="$(sed -n 's/^#define SIDMIX_VERSION "\([^"]*\)".*/\1/p' \
  "$SCRIPT_DIR/soniqboom/native/sidmix/sidmix.cpp" | head -1)"
# (the stamp names the libsidplayfp it links: a pin bump rebuilds it)
_install_native "instant SID Mute / Solo mixes" sidmix \
  "sidmix ${SIDMIX_STAMP:-1.2} (libsidplayfp $(_dockerfile_arg LIBSIDPLAYFP_VERSION))" \
  "$SCRIPT_DIR/soniqboom/native/sidmix/build.sh" \
  RESIDFP_VERSION="$(_dockerfile_arg RESIDFP_VERSION)" RESIDFP_SHA256="$(_dockerfile_arg RESIDFP_SHA256)" \
  LIBSIDPLAYFP_VERSION="$(_dockerfile_arg LIBSIDPLAYFP_VERSION)" \
  LIBSIDPLAYFP_SHA256="$(_dockerfile_arg LIBSIDPLAYFP_SHA256)"

# midirender — MIDI-family songs on an OPL3 or OPN2 FM synth (libADLMIDI /
# libOPNMIDI) or an MT-32 (libmt32emu, munt — with the user's own ROMs, set
# in Settings), and the game MIDI formats (XMI, DMX MUS, HMI / HMP, GMF): the
# three libraries at the Docker image's pinned releases (SHA-256 checked),
# built with CMake (libADLMIDI with the patch in its patches/ folder).  Needs
# a C++14 compiler and patch.
MIDIRENDER_STAMP="$(sed -n 's/^#define MIDIRENDER_VERSION "\([^"]*\)".*/\1/p' \
  "$SCRIPT_DIR/soniqboom/native/midirender/midirender.c" | head -1)"
ADLMIDI_VERSION="$(_dockerfile_arg ADLMIDI_VERSION)"
_install_native "XMI / MUS / HMI songs and the OPL3 / OPN2 / MT-32 MIDI synths" midirender \
  "midirender ${MIDIRENDER_STAMP:-1.0} (libADLMIDI ${ADLMIDI_VERSION:-1.6.2.1}" \
  "$SCRIPT_DIR/soniqboom/native/midirender/build.sh" \
  ADLMIDI_VERSION="${ADLMIDI_VERSION:-1.6.2.1}" ADLMIDI_SHA256="$(_dockerfile_arg ADLMIDI_SHA256)" \
  OPNMIDI_VERSION="$(_dockerfile_arg OPNMIDI_VERSION)" OPNMIDI_SHA256="$(_dockerfile_arg OPNMIDI_SHA256)" \
  MUNT_VERSION="$(_dockerfile_arg MUNT_VERSION)" MUNT_SHA256="$(_dockerfile_arg MUNT_SHA256)"

# sc68render — an Atari ST .sc68 tune's voices and YM register log for the
# Logic export (soniqboom/native/sc68render): sc68 2.2.1's own libraries, from
# the Docker image's pinned release archive (SHA-256 checked) with the same
# three build fixes, linked into one binary.  Needs make, a C compiler and
# zlib's headers, and automake's config.guess / config.sub (the archive's of
# 2003 know no arm64).  Without it a .sc68 Logic export holds the full mix only.
if command -v sc68 &>/dev/null; then
  if [ "$PLATFORM" = "macos" ] && command -v brew &>/dev/null \
      && ! ls "$(brew --prefix)"/share/automake-*/config.sub &>/dev/null; then
    brew install automake || warn "automake install failed — sc68render can't be built"
  fi
  SC68RENDER_STAMP="$(sed -n 's/^#define SC68RENDER_VERSION "\([^"]*\)".*/\1/p' \
    "$SCRIPT_DIR/soniqboom/native/sc68render/sc68render.c" | head -1)"
  _install_native "the separate voices of .sc68 Logic exports" sc68render \
    "sc68render ${SC68RENDER_STAMP:-1.0} (sc68 2.2.1)" \
    "$SCRIPT_DIR/soniqboom/native/sc68render/build.sh" \
    SC68_URL="$(_dockerfile_arg SC68_URL)" SC68_SHA256="$(_dockerfile_arg SC68_SHA256)"
fi

# ─────────────────────────────────────────────────────────────────────────────
# zxtune123 (PSF console-music family: PSF/PSF2/USF/GSF/2SF/SSF/DSF/NCSF;
# S98 FM dumps, Farbrausch V2 songs)
# ─────────────────────────────────────────────────────────────────────────────
# The only cross-format CLI bundling the reference cores (Highly Experimental,
# Highly Theoretical, lazyusf2, mGBA, vio2sf).  Linux: official prebuilt from
# storage.zxtune.ru.  macOS: built from a pinned revision (r5112, verified
# build 2026-10-09, arm64) with two small compat patches for modern clang.
# OPTIONAL — skips gracefully; SoniqBoom 501s PSF files with a clear hint.
section "zxtune123 (console music rips — optional)"
ZXTUNE_REV="c94a1d16da4386457a3a6a39a7c3e021669b1c1e"   # r5112
# Official Linux prebuilts (storage.zxtune.ru) ship for BOTH x86_64 and arm64.
case "$(uname -m)" in
  x86_64)        ZXARCH="x86_64" ;;
  aarch64|arm64) ZXARCH="arm64"  ;;
  *)             ZXARCH="" ;;
esac
ZXTUNE_LINUX_URL="https://storage.zxtune.ru/builds/public/r5112/linux/${ZXARCH}/zxtune_r5112_linux_${ZXARCH}.tar.gz"
if command -v zxtune123 &>/dev/null && _own "$(command -v zxtune123)" && zxtune123 --version &>/dev/null; then
  info "zxtune123 already installed: $(command -v zxtune123)"
elif [ "$SLIM" = "1" ]; then
  info "--slim: skipping zxtune123 — the PSF family (PSF, PSF2, USF, GSF, 2SF, NCSF, SSF; Dreamcast DSF plays through dsfrender), S98 and V2M files, the ZX Spectrum tracker modules, MED 2-4 modules and VGM files using chips other than the Sega PSG / YM2612 won't play.  Re-run without --slim to add them."
elif [ "$PLATFORM" = "linux" ] && [ -n "$ZXARCH" ]; then
  ZX_TMP="$(mktemp -d)"
  if curl -sfL --max-time 300 "$ZXTUNE_LINUX_URL" -o "$ZX_TMP/zx.tar.gz" \
      && tar xzf "$ZX_TMP/zx.tar.gz" -C "$ZX_TMP" \
      && ZXBIN="$(find "$ZX_TMP" -name zxtune123 -type f | head -1)" \
      && [ -n "$ZXBIN" ]; then
    _put_bin "$ZXBIN" /usr/local/bin || true
  fi
  rm -rf "$ZX_TMP"
  info "zxtune123: $(command -v zxtune123 || echo 'not installed — PSF/USF/GSF/… disabled')"
elif [ "$PLATFORM" = "macos" ]; then
  warn "Building zxtune123 from source (one-time, ~10-15 min; needs boost)…"
  brew list boost &>/dev/null || brew install boost || true
  ZX_TMP="$(mktemp -d)"
  # Capture brew paths defensively — a failed `brew install boost` or `brew --prefix`
  # must skip this OPTIONAL section, not abort the whole installer (set -e).
  BREW_BOOST="$(brew --prefix boost 2>/dev/null || true)"
  BREW_PREFIX="$(brew --prefix 2>/dev/null || true)"
  if [ -z "$BREW_BOOST" ] || [ -z "$BREW_PREFIX" ]; then
    warn "zxtune123: boost/brew unavailable — skipping (PSF/USF/GSF/… disabled)"
    rm -rf "$ZX_TMP"
  elif git clone -q https://github.com/vitamin-caig/zxtune.git "$ZX_TMP/zxtune" \
      && git -C "$ZX_TMP/zxtune" checkout -q "$ZXTUNE_REV"; then
    ( cd "$ZX_TMP/zxtune" \
      && sed -i '' 's/if (!subLocation\.unique())/if (subLocation.use_count() != 1)/; s/if (!Subdata\.unique())/if (Subdata.use_count() != 1)/' src/core/plugins/archives/raw_supp.cpp \
      && sed -i '' 's/#    define FMT_CONSTEVAL consteval/#    define FMT_CONSTEVAL/' 3rdparty/fmt/include/fmt/core.h \
      && env CPATH="$BREW_BOOST/include" LIBRARY_PATH="$BREW_BOOST/lib" \
         make system.zlib=1 platform=darwin -C apps/zxtune123 -j"$(sysctl -n hw.ncpu)" ) \
      >"$ZX_TMP/build.log" 2>&1 || true
    ZXBIN="$ZX_TMP/zxtune/bin/darwin/release/zxtune123"
    if [ -x "$ZXBIN" ]; then
      # Make the build self-contained so a later `brew upgrade boost` can't orphan
      # it (boost 1.92 relocated program_options::arg into detail:: — renaming the
      # exported symbol — and every earlier build stopped loading).  boost is
      # BSL-1.0 and these are the user's own local dylibs, so bundling is fine.
      # errexit/nounset off around the bundler (its otool/grep plumbing returns 1).
      STAGE="$ZX_TMP/stage"
      set +eu; _bundle_selfcontained "$ZXBIN" "$STAGE"; _ok=$?; set -eu
      if [ "$_ok" -eq 0 ] && "$STAGE/zxtune123" --version >/dev/null 2>&1; then
        _install_selfcontained "$STAGE" "$BREW_PREFIX/bin" || true
      else
        warn "zxtune123 self-contained bundling failed — see $ZX_TMP/build.log (PSF/USF/GSF/… disabled)"
      fi
    else
      warn "zxtune123 build failed — see $ZX_TMP/build.log"
    fi
  fi
  # Keep the temp tree (and build.log) on failure; clean up only on a verified-
  # working install (mirrors sidplayfp — a rebuild-over-orphan failure keeps its log).
  command -v zxtune123 &>/dev/null && zxtune123 --version &>/dev/null && rm -rf "$ZX_TMP"
  info "zxtune123: $(command -v zxtune123 || echo 'build failed — PSF/USF/GSF/… disabled (re-run install.sh to retry)')"
else
  warn "zxtune123: no prebuilt for this platform — PSF-family formats disabled"
fi

# ─────────────────────────────────────────────────────────────────────────────
# Python virtualenv (both platforms)
# ─────────────────────────────────────────────────────────────────────────────
section "Python virtual environment"
if [ ! -d "$VENV" ]; then
  info "Creating virtualenv at $VENV"
  "$PYTHON" -m venv "$VENV"
fi
PIP="$VENV/bin/pip"

info "Installing Python dependencies…"
"$PIP" install --upgrade pip -q
"$PIP" install -r "$SCRIPT_DIR/requirements.txt" -q
info "Dependencies installed"

# Install soniqboom package itself.  Use the macos extras only on macOS
# (pulls pyobjc / rumps for the menubar); plain install on Linux.  (Without
# setuptools' "Editable installation." note, printed for every editable install.)
section "SoniqBoom package"
if [ "$PLATFORM" = "macos" ]; then
  PYTHONWARNINGS="ignore:Editable installation" "$PIP" install -e "$SCRIPT_DIR[macos]" -q
else
  PYTHONWARNINGS="ignore:Editable installation" "$PIP" install -e "$SCRIPT_DIR" -q
fi

# ─────────────────────────────────────────────────────────────────────────────
# Bundled static ffmpeg
# ─────────────────────────────────────────────────────────────────────────────
# This always lays down a known-good static ffmpeg with full DSD demuxer
# coverage into the user data dir, even if the system ffmpeg is fine — at
# runtime SoniqBoom prefers whichever has all the demuxers it needs (dsf,
# iff, wsd).  The download is idempotent: re-running install.sh is cheap.
section "Bundled static ffmpeg"
if [ -f "$SCRIPT_DIR/scripts/fetch_ffmpeg.py" ]; then
  if "$VENV/bin/python" "$SCRIPT_DIR/scripts/fetch_ffmpeg.py"; then
    info "Bundled ffmpeg ready (run 'soniqboom fetch-ffmpeg --force' anytime to refresh)"
  else
    warn "Bundled ffmpeg download failed — SoniqBoom will fall back to the system ffmpeg."
    warn "Re-run later with:  $VENV/bin/soniqboom fetch-ffmpeg"
  fi
else
  warn "scripts/fetch_ffmpeg.py not found — skipping bundled ffmpeg.  DSD playback"
  warn "will use whatever the system ffmpeg provides."
fi

# ─────────────────────────────────────────────────────────────────────────────
# First-run admin account
# ─────────────────────────────────────────────────────────────────────────────
# The web UI keeps registration LOCKED until at least one admin exists (so an
# anonymous LAN visitor can't make themselves admin), which means a fresh
# install needs the admin bootstrapped from the trusted local terminal.  Do it
# now, while we still own this TTY.  ``--ensure-admin`` prompts for a username +
# password only when NO admin exists yet, and is a silent no-op once one does —
# so re-running install.sh never re-prompts.  The CLI self-detects a
# non-interactive install (piped / CI: no TTY) and prints a hint instead of
# hanging.  You can re-run this any time with:  bash setup-admin.sh
# An admin that already exists is mentioned here (--ensure-admin stays silent
# for run.sh, which calls it on every start).
section "Admin account"
SETADM="$VENV/bin/soniqboom-setadm"
if [ -x "$SETADM" ]; then
  ADMINS="$("$VENV/bin/python" -c "from soniqboom.config import get_data_dir; from soniqboom.core.users import UserStore; print(', '.join(u.username for u in UserStore(get_data_dir()).list_users() if u.role == 'admin' and u.enabled))" 2>/dev/null || true)"
  if [ -n "$ADMINS" ]; then
    info "An admin account already exists ($ADMINS) — left as is."
    echo "  To add another admin or reset a password:  bash setup-admin.sh"
  fi
  "$SETADM" --ensure-admin || true
else
  warn "soniqboom-setadm not found — create an admin later with:  bash setup-admin.sh"
fi

# ─────────────────────────────────────────────────────────────────────────────
# Online collections and scene information
# ─────────────────────────────────────────────────────────────────────────────
# Asked once (an update too, from a terminal); what is already there — a
# collection on, or held by a root folder of the library — is mentioned and
# left as is.  The answers are requests the server applies.  No terminal
# (piped / CI): yes on a new install, nothing on an update, unless
# --no-collections / --no-scene-info.
section "Online collections and scene information"
"$VENV/bin/soniqboom" first-run-setup "${SETUP_ARGS[@]+"${SETUP_ARGS[@]}"}" \
  || warn "Not set up — add them later with:  $VENV/bin/soniqboom collections add  /  scene-info add"

# ─────────────────────────────────────────────────────────────────────────────
# Versions — one line per player / tool, as found on PATH (a renderers.*_path
# setting in SoniqBoom.conf takes precedence over these at runtime)
# ─────────────────────────────────────────────────────────────────────────────
# _tool_version BIN — BIN's version text, or nothing.  Run with no stdin, a
# temp HOME (CFFIXED_USER_HOME too, on macOS) and no XDG_CONFIG_HOME: Furnace
# writes a config folder into its home.
_tool_version() {
  local bin="$1" home out esc=$'\033'
  home="$(mktemp -d)"
  # (|| true: under pipefail a tool's own exit status — lha's without an
  # archive, for one — mustn't end the install)
  case "$bin" in
    lha)    out="$(env HOME="$home" lha </dev/null 2>&1 | head -1 | sed 's/ command line.*//')" \
              || true ;;
    ffmpeg) out="$(ffmpeg -version </dev/null 2>&1 | head -1 | sed 's/ Copyright.*//')" || true ;;
    *)      out="$(env -u XDG_CONFIG_HOME HOME="$home" CFFIXED_USER_HOME="$home" "$bin" --version \
                    </dev/null 2>&1 | sed "s/${esc}\[[0-9;]*m//g" \
                    | grep -v -e '^Warning' -e '^\[[a-z]*\]' -e '^[[:space:]]*$' | head -2)" || true
            case "$bin" in   # (sidplayfp: its library's version is on the 2nd line)
              sidplayfp) out="$(printf '%s\n' "$out" | sed -n '1p') ($(printf '%s\n' "$out" \
                           | grep -o 'libsidplayfp [0-9.]*' | head -1))" ;;
              *)         out="$(printf '%s\n' "$out" | head -1)" ;;
            esac ;;
  esac
  rm -rf "$home"
  printf '%s' "$out" | sed 's/ (OpenMPT .*//; s/[[:space:]]*$//; s/\.$//' | cut -c1-90 || true
}
section "Versions"
_ver_line() { printf '  %-18s %s\n' "$1" "$2"; }
_ver_line "python" "$("$VENV/bin/python" --version 2>&1)"
for _bin in ffmpeg sidplayfp fluidsynth openmpt123 uade123 adplay lha metaflac sc68 psgplay \
    kssrender dsfrender milkyrender mlrender mdxrender gt2reloc sunvoxrender \
    furnace-headless xmprender sawteethrender soundmonrender midirender zxtune123; do
  if ! command -v "$_bin" &>/dev/null; then
    _ver_line "$_bin" "not installed"
  elif [ "$_bin" = gt2reloc ]; then
    _ver_line "$_bin" "prints no version — this script builds GoatTracker $(_dockerfile_arg GOATTRACKER_VERSION)  $(command -v gt2reloc)"
  else
    _ver_line "$_bin" "$(_tool_version "$_bin")  $(command -v "$_bin")"
  fi
done
_GME_VER="$(PKG_CONFIG_PATH="/usr/local/lib/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}" \
  pkg-config --modversion libgme 2>/dev/null \
  || { command -v brew &>/dev/null && brew list --versions game-music-emu 2>/dev/null | awk '{print $2}'; } \
  || dpkg-query -W -f '${Version}' libgme0 2>/dev/null)" || true
_ver_line "game-music-emu" "${_GME_VER:-not found}"
if [ -x "$DATA_DIR/bin/ffmpeg" ]; then
  _ver_line "ffmpeg (bundled)" "$("$DATA_DIR/bin/ffmpeg" -version </dev/null 2>&1 | head -1 | sed 's/ Copyright.*//')"
else
  _ver_line "ffmpeg (bundled)" "not installed"
fi

# (the players that didn't build, or are older than this version's pins)
( cd "$SCRIPT_DIR" && "$VENV/bin/python" -m soniqboom.core.players 2>/dev/null ) || true

# What this run installed outside Python (system packages, native renderers),
# as a digest: the in-app upgrade compares a release's with it to say when a
# new release needs this script again (soniqboom/core/install_inputs.py).
"$VENV/bin/python" -I "$SCRIPT_DIR/soniqboom/core/install_inputs.py" "$SCRIPT_DIR" \
  > "$VENV/soniqboom-install-inputs" 2>/dev/null || rm -f "$VENV/soniqboom-install-inputs"

# ─────────────────────────────────────────────────────────────────────────────
# Done
# ─────────────────────────────────────────────────────────────────────────────
section "Installation complete"
echo ""
echo -e "${GREEN}${BOLD}SoniqBoom installed successfully!${RESET}"
echo ""
echo "  Start SoniqBoom:  bash run.sh"
echo "  Or directly:      $VENV/bin/soniqboom"
echo "  Browser UI:       http://127.0.0.1:8080"
echo "  Manage admin:     bash setup-admin.sh   (create / reset the admin account)"
echo "  Add collections:  $VENV/bin/soniqboom collections add   (Modland, HVSC, Aminet, scene.org)"
echo "  Add scene info:   $VENV/bin/soniqboom scene-info add    (HVSC, Modland, UADE song database, Demozoo)"
echo ""
if [ "$PLATFORM" = "macos" ]; then
  echo "  Config:           ~/Library/Application Support/SoniqBoom/SoniqBoom.conf"
  echo "  Data:             ~/Library/Application Support/SoniqBoom/"
else
  echo "  Config:           \${XDG_DATA_HOME:-~/.local/share}/soniqboom/SoniqBoom.conf"
  echo "  Data:             \${XDG_DATA_HOME:-~/.local/share}/soniqboom/"
fi
echo ""

# If no admin exists yet (e.g. the first-run prompt was skipped on a
# non-interactive install), say so loudly — otherwise the user meets a locked
# sign-in page with no hint how to proceed.
if [ -x "$SETADM" ] && ! "$VENV/bin/python" -c "import sys; from soniqboom.config import get_data_dir; from soniqboom.core.users import UserStore; sys.exit(0 if UserStore(get_data_dir()).has_any_admin() else 1)" >/dev/null 2>&1; then
  echo -e "  ${YELLOW}${BOLD}No admin account yet${RESET} — create one before you can sign in:"
  echo -e "      ${BOLD}bash setup-admin.sh -user <name> -passwd '<password>'${RESET}"
  echo ""
fi
