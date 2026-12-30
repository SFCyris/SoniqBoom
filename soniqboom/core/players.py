# SPDX-FileCopyrightText: 2026 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Players kept at this release's versions, without ``install.sh``.

An upgrade (``core/updater``, a ``git pull``, a new ZIP) brings new SoniqBoom
code but not the programs ``install.sh`` builds or installs beside it.  A
native install (release ZIP or git clone — Docker images bring their own)
therefore checks them itself, ``START_DELAY_S`` after every start: the NEW
version does it, so the version that ran the upgrade needn't know how.

* ``NATIVE`` — the players built from ``soniqboom/native/<dir>/build.sh``.
  One that is missing, or doesn't state the version this release pins (its
  ``--version``; the pins are the Dockerfile's ``ARG`` lines and the sources'
  ``#define``, as install.sh reads them), is built in the background into
  ``<data>/players/bin`` — no administrator rights — and used only once it
  has started there and stated that version.  ``activate`` puts that folder
  first on PATH.  The copies install.sh installed are never touched: a
  rolled-back upgrade finds its own players.  A copy here is removed once
  install.sh's is the pinned one again.
* ``SYSTEM`` — players that come from Homebrew, or on Linux are built by
  install.sh as root.  macOS: an installed formula older than the minimum
  install.sh asks for is upgraded with Homebrew, which needs no password.
  Linux — and sidplayfp, or one that is missing: named in the status, with
  ``bash install.sh``.

Each check's outcome is in ``status()`` (Settings › About) and
``<data>/players/state.json``.  A failed build is kept there and tried again
by a start at least ``RETRY_AFTER_S`` later, by the first start of a release
with another pin, and by ``POST /api/admin/update/players``.  ``"players_auto":
false`` in SoniqBoom.conf checks and reports only.  Offline mode builds only
what needs no download.  While one ran that has since been replaced, its
renders are dropped from the conversion cache (``_after_update``): they were
made by the old player under this version's cache keys.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from soniqboom.core import forksafe, netpolicy
from soniqboom.core import update_check as uc

log = logging.getLogger(__name__)

START_DELAY_S = 45.0                    # out of a start's way (and of an upgrade's health check)
RETRY_AFTER_S = 24 * 3600.0             # a failed build is tried again by a start this much later
BUILD_TIMEOUT_S = 45 * 60.0             # Furnace on a Raspberry Pi takes a good part of an hour
PROBE_TIMEOUT_S = 20.0
GENTLE_S = 5.0                          # how long an interrupted Homebrew may tidy up
MACOS = sys.platform == "darwin"
_STARTED = time.time()


# ── What there is ───────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Native:
    """A player ``soniqboom/native/<dir>/build.sh`` builds."""
    key: str                            # the program's name
    label: str                          # what it plays, for the status
    dir: str
    source: str = ""                    # the file with the version #define ("": see ``stamp``)
    define: str = ""
    stamp: str = ""                     # what --version states; {v} the #define, {ARG} a pin, {ARG:12} its start
    args: tuple = ()                    # the Dockerfile ARGs its build.sh reads
    tools: tuple = ()                   # programs the build runs, beside a C compiler
    brew: tuple = ()                    # (program or file, formula): build needs, on macOS
    setting: str = ""                   # the settings attribute naming another binary
    downloads: bool = True


NATIVE = (
    Native("psgplay", "Atari ST SNDH", "psgplay", stamp="{PSGPLAY_COMMIT:7}",
           args=("PSGPLAY_COMMIT",), tools=("git", "make"), setting="psgplay_path"),
    Native("kssrender", "MSX / Master System KSS and MGSDRV", "kssrender", "kssrender.c",
           "KSSRENDER_VERSION", "kssrender {v} (libkss {LIBKSS_COMMIT:12})",
           ("LIBKSS_COMMIT", "KSS_DRIVERS_COMMIT", "MGSDRV_H_SHA256"), ("git", "curl"),
           setting="kssrender_path"),
    Native("dsfrender", "Dreamcast DSF, Saturn SSF", "dsfrender", "dsfrender.c", "DSFRENDER_VERSION",
           "dsfrender {v} (Highly Theoretical {HT_COMMIT:12}, psflib {PSFLIB_COMMIT:12})",
           ("HT_COMMIT", "PSFLIB_COMMIT"), ("git", "patch"), setting="dsfrender_path"),
    Native("milkyrender", "early DSIK modules", "milkyrender", "milkyrender.cpp",
           "MILKYRENDER_VERSION", "milkyrender {v} (MilkyPlay {MILKYTRACKER_COMMIT:12})",
           ("MILKYTRACKER_COMMIT",), ("git", "c++"), setting="milkyrender_path"),
    Native("mlrender", "Musicline Editor", "mlrender", "mlrender.cpp", "MLRENDER_VERSION",
           "mlrender {v} (musicline_playback {DEVILBOX_COMMIT:12})",
           ("DEVILBOX_COMMIT",), ("git", "c++"), setting="mlrender_path"),
    Native("mdxrender", "X68000 MDX", "mdxrender", "mdxrender.cpp", "MDXRENDER_VERSION",
           "mdxrender {v} (portable_mdx {PORTABLE_MDX_COMMIT:12})",
           ("PORTABLE_MDX_COMMIT",), ("git", "patch", "c++"), setting="mdxrender_path"),
    # (states no version: ``_record`` / ``GT2RELOC_BEFORE``)
    Native("gt2reloc", "GoatTracker", "goattracker",
           args=("GOATTRACKER_VERSION", "GOATTRACKER_SHA256"),
           tools=("make", "c++", "curl", "unzip"), brew=(("sdl-config", "sdl12-compat"),),
           setting="gt2reloc_path"),
    Native("sunvoxrender", "SunVox", "sunvoxrender", "sunvoxrender.c", "SUNVOXRENDER_VERSION",
           "sunvoxrender {v} (SunVox Library {SUNVOX_LIB_VERSION})",
           ("SUNVOX_LIB_VERSION", "SUNVOX_LIB_SHA256"), ("make", "c++", "curl", "unzip"),
           setting="sunvoxrender_path"),
    Native("furnace-headless", "Furnace, FamiTracker and DefleMask", "furnace",
           stamp="Furnace version {furnace}", args=("FURNACE_COMMIT",),
           tools=("git", "cmake", "make", "c++"), brew=(("cmake", "cmake"),),
           setting="furnace_path"),
    Native("xmprender", "the modules libxmp plays", "xmprender", "xmprender.c", "XMPRENDER_VERSION",
           "xmprender {v} (libxmp {LIBXMP_VERSION})", ("LIBXMP_VERSION", "LIBXMP_SHA256"),
           ("cmake", "make", "curl"), (("cmake", "cmake"),), "xmprender_path"),
    Native("sawteethrender", "Sawteeth", "sawteethrender", "sawteethrender.c",
           "SAWTEETHRENDER_VERSION", "sawteethrender {v}", setting="sawteethrender_path",
           downloads=False),
    Native("soundmonrender", "SoundMon 1.0", "soundmonrender", "soundmonrender.c",
           "SOUNDMONRENDER_VERSION", "soundmonrender {v}", setting="soundmonrender_path",
           downloads=False),
    Native("oplvoices", "AdLib voices", "oplvoices", "oplvoices.cpp", "OPLVOICES_VERSION",
           "oplvoices {v} ({adplug})", tools=("c++", "pkg-config"), brew=(("pkg-config", "pkgconf"),),
           downloads=False),
    Native("sidmix", "C64 SID voices", "sidmix", "sidmix.cpp", "SIDMIX_VERSION",
           "sidmix {v} (libsidplayfp {LIBSIDPLAYFP_VERSION})",
           ("RESIDFP_VERSION", "RESIDFP_SHA256", "LIBSIDPLAYFP_VERSION", "LIBSIDPLAYFP_SHA256"),
           ("make", "patch", "c++", "curl")),
    Native("midirender", "game MIDI and the OPL3 / OPN2 / MT-32 synths", "midirender",
           "midirender.c", "MIDIRENDER_VERSION", "midirender {v} (libADLMIDI {ADLMIDI_VERSION}",
           ("ADLMIDI_VERSION", "ADLMIDI_SHA256", "OPNMIDI_VERSION", "OPNMIDI_SHA256",
            "MUNT_VERSION", "MUNT_SHA256"), ("cmake", "make", "patch", "c++", "curl"),
           (("cmake", "cmake"),), "midirender_path"),
    Native("sc68render", "Atari ST .sc68 voices", "sc68render", "sc68render.c",
           "SC68RENDER_VERSION", "sc68render {v} (sc68 2.2.1)", ("SC68_URL", "SC68_SHA256"),
           ("make", "curl"), (("share/automake-*/config.sub", "automake"),)),
)


@dataclass(frozen=True)
class System:
    """A player of Homebrew's, or that install.sh builds as root on Linux."""
    key: str                            # the program ("libgme": the library)
    label: str
    formula: str
    minimum: str                        # a Dockerfile ARG, "url:<ARG>" (the version in it) or a version
    setting: str = ""
    linux: bool = True                  # install.sh asks for the minimum on Linux too
    optional: bool = False              # missing is fine (SoniqBoom plays on without it)


SYSTEM = (
    System("openmpt123", "tracker modules", "libopenmpt", "LIBOPENMPT_VERSION",
           "openmpt123_path"),
    System("uade123", "Amiga formats", "uade", "url:UADE_URL", "uade123_path"),
    System("adplug", "AdLib / OPL (AdPlug)", "adplug", "ADPLUG_VERSION"),
    System("adplay", "AdLib / OPL", "adplay", "ADPLAY_VERSION", "adplay_path"),
    System("fluidsynth", "MIDI", "fluid-synth", "FLUIDSYNTH_VERSION", "fluidsynth_path"),
    System("libgme", "console chiptunes", "game-music-emu", "url:LIBGME_URL"),
    System("lha", "LHA archives", "lhasa", "LHASA_VERSION", optional=True),
    System("sc68", "Atari ST .sc68", "sc68", "url:SC68_URL", "sc68_path"),
    System("metaflac", "seek tables of FLACs from a share", "flac", "1.5.0", linux=False,
           optional=True),
)

# The GoatTracker release every install.sh built before the version it built
# was written down (its gt2reloc states none).
GT2RELOC_BEFORE = "2.77"


# ── The pins (as install.sh reads them) ─────────────────────────────────────

def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def pins(root: Path) -> dict[str, str]:
    """The Dockerfile's ``ARG NAME=value`` lines (the first of each name) and
    ``furnace``, the version install.sh looks for in Furnace's --version."""
    out: dict[str, str] = {}
    for m in re.finditer(r"^ARG ([A-Za-z0-9_]+)=(.*)$", _read(root / "Dockerfile"), re.M):
        out.setdefault(m.group(1), m.group(2).strip())
    m = re.search(r'"Furnace version ([0-9.]+)"', _read(root / "install.sh"))
    if m:
        out["furnace"] = m.group(1)
    return out


def wanted_stamp(p: Native, root: Path, pin: dict[str, str]) -> str:
    """What ``p``'s ``--version`` has to state ("": it can't be told — a pin
    is missing — and the player is left alone).  gt2reloc: the GoatTracker
    version ``_record`` keeps."""
    if p.key == "gt2reloc":
        return pin.get("GOATTRACKER_VERSION", "")
    val = dict(pin)
    if p.define:
        m = re.search(rf'^#define {p.define} "([^"]*)"',
                      _read(root / "soniqboom" / "native" / p.dir / p.source), re.M)
        if not m:
            return ""
        val["v"] = m.group(1)
    missing = False

    def sub(m) -> str:
        nonlocal missing
        got = val.get(m.group(1), "")
        missing |= not got
        return got[:int(m.group(2))] if m.group(2) else got
    text = re.sub(r"\{(\w+)(?::(\d+))?\}", sub, p.stamp)
    return "" if missing else text


def minimum(s: System, pin: dict[str, str]) -> str:
    """The oldest version of ``s`` install.sh accepts ("" unknown)."""
    if s.minimum.startswith("url:"):
        name = pin.get(s.minimum[4:], "").rsplit("/", 1)[-1]
        m = re.search(r"-(\d[0-9.]*\d)", name)
        return m.group(1) if m else ""
    return s.minimum if s.minimum[:1].isdigit() else pin.get(s.minimum, "")


def _num(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", (v or "").split("_")[0]))


def older(have: str, want: str) -> bool:
    """Is version ``have`` older than ``want``?  Numeric fields, a missing
    one is 0; Homebrew's ``_1`` revision ignored (install.sh's _ver_lt)."""
    a, b = _num(have), _num(want)
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) < b + (0,) * (n - len(b))


# ── Folders, PATH, state ────────────────────────────────────────────────────

def folder() -> Path:
    from soniqboom.config import get_data_dir
    return Path(get_data_dir()) / "players"


def bin_dir() -> Path:
    return folder() / "bin"


def applies() -> bool:
    """A native install: a release ZIP or a git clone (a Docker image and the
    Mac app bring their players)."""
    return uc.install_type() in ("zip", "git")


def _split_path() -> list[str]:
    own = str(bin_dir())
    return [d for d in os.environ.get("PATH", os.defpath).split(os.pathsep) if d and d != own]


def activate() -> None:
    """The players built here come first on PATH (every renderer lookup, and
    what the server starts); on macOS Homebrew's folder comes last when it is
    missing (launchd's PATH lacks it).  Safe to call again: a restart keeps
    its PATH."""
    if applies():
        dirs = _split_path()
        brew = _brew()
        if brew and str(Path(brew).parent) not in dirs:
            dirs.append(str(Path(brew).parent))
        os.environ["PATH"] = os.pathsep.join([str(bin_dir()), *dirs])
        _sweep_temp()


def _sweep_temp() -> None:
    """Remove the build folders of a server that was killed (this user's,
    older than any build may take)."""
    for d in Path(tempfile.gettempdir()).glob("sbplayer*"):
        try:
            st = d.lstat()
            if d.is_dir() and not d.is_symlink() and st.st_uid == os.getuid() \
                    and time.time() - st.st_mtime > BUILD_TIMEOUT_S:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            continue


def _brew() -> "str | None":
    """Homebrew's program (macOS), also when a service's PATH lacks it."""
    if not MACOS:
        return None
    return shutil.which("brew") or next(
        (b for b in ("/opt/homebrew/bin/brew", "/usr/local/bin/brew") if os.access(b, os.X_OK)), None)


def _tool_path() -> str:
    """The PATH a build runs with: the server's without the players built
    here, then Homebrew's folder and the usual ones."""
    dirs = _split_path()
    brew = _brew()
    for d in ([str(Path(brew).parent)] if brew else []) + ["/usr/local/bin", "/usr/bin", "/bin",
                                                           "/usr/sbin", "/sbin"]:
        if d not in dirs:
            dirs.append(d)
    return os.pathsep.join(dirs)


def load_state() -> dict:
    try:
        got = json.loads((folder() / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        got = None
    got = got if isinstance(got, dict) else {}
    return {k: got[k] if isinstance(got.get(k), dict) else {} for k in ("built", "failed", "since")}


def _save_state(state: dict) -> None:
    folder().mkdir(parents=True, exist_ok=True)
    tmp = folder() / "state.json.new"
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    os.replace(tmp, folder() / "state.json")


def _record(kind: str, key: str, value: "dict | None", drop: str = "") -> None:
    state = load_state()
    if value is None:
        state[kind].pop(key, None)
    else:
        state[kind][key] = value
    if drop:
        state[drop].pop(key, None)
    _save_state(state)


def auto_enabled() -> bool:
    """``players_auto`` in SoniqBoom.conf — on unless set off."""
    from soniqboom.config import _conf_flag
    return _conf_flag("players_auto", True)


# ── Looking ─────────────────────────────────────────────────────────────────

def _run(cmd: list[str], timeout: float = PROBE_TIMEOUT_S, env: "dict | None" = None):
    """``(exit status or None, its output)`` — None: it didn't start (a
    missing library, too) or didn't end."""
    import subprocess
    try:
        r = forksafe.run(cmd, capture_output=True, timeout=timeout, env=env,
                         stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None, ""
    text = ((r.stdout or b"") + b"\n" + (r.stderr or b"")).decode("utf-8", "replace")
    return (None if r.returncode < 0 else r.returncode), text


def version_text(binary: str) -> "str | None":
    """What ``binary --version`` prints (None: it doesn't start), run with a
    home folder of its own (Furnace writes one)."""
    home = tempfile.mkdtemp(prefix="sbplayer")
    try:
        env = {k: v for k, v in os.environ.items() if k != "XDG_CONFIG_HOME"}
        env.update(HOME=home, CFFIXED_USER_HOME=home)
        rc, text = _run([binary, "--version"], env=env)
    finally:
        shutil.rmtree(home, ignore_errors=True)
    # (127: a Linux binary whose shared library is missing)
    return None if rc is None or rc == 127 else re.sub(r"\x1b\[[0-9;]*m", "", text)


def _gt2_system_version() -> str:
    """The GoatTracker version of install.sh's gt2reloc (it writes it down)."""
    return _read(folder() / "gt2reloc.version").strip() or GT2RELOC_BEFORE


def _is_current(p: Native, binary: "str | None", want: str, version: str) -> bool:
    """Does ``binary`` start and state ``want``?  gt2reloc states nothing:
    ``version`` is the one written down for it."""
    if not binary:
        return False
    text = version_text(binary)
    if text is None:
        return False
    return version == want if p.key == "gt2reloc" else want in text


def _build_env() -> dict[str, str]:
    """The environment of a build: the server's without SoniqBoom's own
    settings (a password among them), with ``_tool_path``."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("SONIQBOOM_")}
    env["PATH"] = _tool_path()
    return env


def _adplug_env() -> dict[str, str]:
    """The pkg-config environment of oplvoices' build and stamp: install.sh's
    own AdPlug first (Linux)."""
    env = _build_env()
    if not MACOS:
        pc = "/usr/local/lib/soniqboom/adplug/lib/pkgconfig"
        env["PKG_CONFIG_PATH"] = os.pathsep.join(
            x for x in (pc, os.environ.get("PKG_CONFIG_PATH", "")) if x)
    return env


def _pkg_config(*args: str) -> str:
    env = _adplug_env()
    tool = shutil.which("pkg-config", path=env["PATH"])
    if not tool:
        return ""
    rc, text = _run([tool, *args], env=env)
    return text.strip() if rc == 0 else ""


def missing_tools(p: Native) -> list[str]:
    """The programs ``p``'s build needs and this machine lacks.  macOS: the
    names in /usr/bin exist without the Command Line Tools and would open
    their install dialog, so the tools themselves are asked for."""
    path = _tool_path()
    out = []
    clt = True
    if MACOS:
        rc, _ = _run(["/usr/bin/xcode-select", "-p"])
        clt = rc == 0
        if not clt:
            out.append("the Command Line Tools (xcode-select --install)")
    names = [t for t in ("cc", *p.tools)
             if clt or t not in ("cc", "c++", "make", "git", "patch")]
    if not MACOS:
        return out + [t for t in names if not shutil.which(t, path=path)]
    return out + [t for t in names if not shutil.which(t, path=path)
                  and not (_brew() and any(t == need for need, _ in p.brew))]


def _brew_versions() -> "dict[str, str] | None":
    """The newest installed version of every Homebrew formula (None: no
    Homebrew, or it didn't answer)."""
    brew = _brew()
    if not brew:
        return None
    rc, text = _run([brew, "list", "--formula", "--versions"], timeout=90,
                    env=dict(os.environ, PATH=_tool_path(), HOMEBREW_NO_AUTO_UPDATE="1"))
    if rc != 0:
        return None
    out = {}
    for ln in text.splitlines():
        parts = ln.split()
        if len(parts) >= 2:
            out[parts[0]] = max(parts[1:], key=_num)
    return out


def _system_version(s: System) -> str:
    """The version of the ``s`` the server uses ("": it states none);
    raises LookupError when there is none."""
    if s.key == "libgme":
        from soniqboom.core import gme_render
        if not gme_render.is_available():
            raise LookupError
        return gme_render.lib_version() or ""
    if s.key == "adplug":                               # (a library: adplay's own row has the player)
        env = _adplug_env()
        if not shutil.which("pkg-config", path=env["PATH"]):
            return ""
        got = _pkg_config("--modversion", "adplug")
        if not got:
            raise LookupError
        return got
    binary = shutil.which(s.key, path=os.pathsep.join(_split_path()))
    if not binary:
        raise LookupError
    if s.key == "lha":                                  # (states it without arguments, exit 1)
        m = re.search(r"Lhasa v(\d[0-9.]*)", _run([binary])[1])
        return m.group(1) if m else ""
    from soniqboom.api.admin import renderer_version
    return renderer_version(s.key, version_text(binary) or "")[0]


def _sid_manual(root: Path) -> "dict | None":
    """sidplayfp's entry when it is older than install.sh's pins or missing
    (its rules: a build of its own is at the pins, a package's has
    libsidplayfp 3.1 or newer — on macOS, Homebrew's is a link)."""
    if _configured("sidplayfp_path"):
        return None
    text = _read(root / "install.sh")
    cli = re.search(r'\bSIDCLI_VER="([0-9.]+)"', text)
    lib = re.search(r'\bLIBSID_VER="([0-9.]+)"', text)
    if not cli or not lib:
        return None
    entry = {"key": "sidplayfp", "label": "C64 SID", "have": "", "want": cli.group(1)}
    binary = shutil.which("sidplayfp", path=os.pathsep.join(_split_path()))
    out = version_text(binary) if binary else None
    if out is None:
        return entry
    got_cli = re.search(r"(?<!lib)sidplayfp\s+v?(\d[0-9.]*)", out)
    got_lib = re.search(r"libsidplayfp\s+v?(\d[0-9.]*)", out)
    have, have_lib = (m.group(1).rstrip(".") if m else "" for m in (got_cli, got_lib))
    ours = not os.path.islink(binary) if MACOS else binary.startswith("/usr/local/")
    fine = ((have, have_lib) == (cli.group(1), lib.group(1)) if ours
            else MACOS or bool(have_lib) and not older(have_lib, "3.1"))
    return None if fine else {**entry, "have": have}


def _configured(attr: str) -> bool:
    """Does a renderer setting name a binary of the admin's own?"""
    from soniqboom.config import settings
    val = getattr(settings, attr, "") if attr else ""
    return bool(val) and Path(val).is_file()


def _broken(program: str, path: str) -> bool:
    """Is ``program`` installed but doesn't start (a library it needs is
    gone)?"""
    binary = shutil.which(program, path=path)
    return bool(binary) and version_text(binary) is None


def look(root: "Path | None" = None, tidy: bool = True) -> dict:
    """What isn't at this release's version (blocking):
    ``{"build": [(Native, stamp, have)], "brew": [(System, have, want)],
    "manual": [{…}]}``.  ``tidy`` (the caller holds the lock): removes a copy
    built here that install.sh's own makes unneeded."""
    root = root or uc.APP_ROOT
    pin = pins(root)
    state = load_state()
    path = os.pathsep.join(_split_path())
    build, brew, manual = [], [], []
    formulas = _brew_versions() if MACOS else None
    if formulas is None and _brew():
        manual.append({"key": "Homebrew", "label": "its players couldn't be checked",
                       "have": "no answer", "want": ""})
    # zxtune123: install.sh keeps any copy that starts, and ``--slim`` leaves it out.
    if not _configured("zxtune123_path") and _broken("zxtune123", path):
        manual.append({"key": "zxtune123", "label": "PlayStation, N64, GBA and other console rips",
                       "have": "doesn't start", "want": ""})
    for s in SYSTEM:
        want = minimum(s, pin)
        if not want or _configured(s.setting):
            continue
        if formulas is not None:
            have = formulas.get(s.formula, "")
            if not have and shutil.which(s.key, path=path):
                continue                                # (not Homebrew's: the user's own)
        elif not s.linux or MACOS:
            continue
        else:
            try:
                have = _system_version(s)
            except LookupError:
                have = ""
            else:
                if not have:
                    continue                            # (states no version)
        if s.key not in ("adplug", "libgme", "lha") and _broken(s.key, path):
            manual.append({"key": s.key, "label": s.label, "have": "doesn't start", "want": ""})
            continue
        if (have and not older(have, want)) or (not have and s.optional):
            continue
        if have and formulas is not None:
            brew.append((s, have, want))
        else:
            manual.append({"key": s.key, "label": s.label, "have": have, "want": want})
    sid = _sid_manual(root)
    if sid:
        manual.append(sid)
    pin["adplug"] = _pkg_config("--modversion", "adplug")
    no_pkg_config = not shutil.which("pkg-config", path=_tool_path())
    for p in NATIVE:
        if p.key == "oplvoices" and no_pkg_config:      # (its AdPlug can't be asked for: any will do)
            want = wanted_stamp(p, root, {**pin, "adplug": "\0"}).partition("\0")[0]
        else:
            want = wanted_stamp(p, root, pin)
        if not want or _configured(p.setting):
            continue
        if p.key == "sc68render" and not shutil.which("sc68", path=path):
            continue                                    # (as install.sh: only beside sc68)
        if not (root / "soniqboom" / "native" / p.dir / "build.sh").is_file():
            continue
        own = bin_dir() / p.key
        system = shutil.which(p.key, path=path)
        rec = state["built"].get(p.key) or {}
        if _is_current(p, system, want, _gt2_system_version()):
            if not tidy:
                continue
            if own.exists():
                own.unlink(missing_ok=True)
                _record("built", p.key, None)
            if p.key in state["failed"]:
                _record("failed", p.key, None)
            continue
        if own.is_file() and _is_current(p, str(own), want, str(rec.get("stamp") or "")):
            continue
        build.append((p, want, "older" if (system or own.is_file()) else ""))
    return {"build": build, "brew": brew, "manual": manual}


# ── Doing ───────────────────────────────────────────────────────────────────

class BuildError(Exception):
    """Why a player couldn't be brought up to date (shown to admins)."""


async def _spawn_logged(cmd: list[str], env: dict, log_path: Path, timeout: float,
                        gently: bool = False) -> int:
    """Run ``cmd`` at low priority, its output in ``log_path``; ends with
    this task (its whole process group; ``gently``: asked to first, as Ctrl-C
    does — Homebrew then undoes a half-made link)."""
    nice = shutil.which("nice", path="/usr/bin:/bin")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "wb") as out:
        proc = await forksafe.spawn(*([nice, "-n", "10"] if nice else []), *cmd, env=env,
                                    stdin=asyncio.subprocess.DEVNULL, stdout=out, stderr=out)
    try:
        return await asyncio.wait_for(proc.wait(), timeout)
    except asyncio.TimeoutError:
        raise BuildError(f"it took longer than {int(timeout // 60)} minutes")
    finally:
        if proc.returncode is None:
            try:
                if gently:
                    proc.send_signal(signal.SIGINT)
                    try:
                        await asyncio.wait_for(proc.wait(), GENTLE_S)
                    except asyncio.TimeoutError:
                        pass
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
            except ProcessLookupError:
                pass


def _last_line(path: Path) -> str:
    """The end of a build's log that says why, for the status."""
    lines = [ln.strip() for ln in _read(path)[-20000:].splitlines() if ln.strip()]
    err = [ln for ln in lines if re.search(r"error|not found|No such file|failed|mismatch", ln, re.I)]
    return (err or lines or ["no output"])[-1][:200]


def _jobs() -> int:
    return max(1, (os.cpu_count() or 2) // 2)


async def _brew_do(verb: str, formula: str) -> None:
    brew = _brew()
    if not brew:
        raise BuildError("Homebrew isn't installed")
    log_path = folder() / "log" / f"brew-{formula}.log"
    # (no cleanup: the version before stays installed beside the new one)
    env = {**_build_env(), "HOMEBREW_NO_ENV_HINTS": "1", "NONINTERACTIVE": "1",
           "HOMEBREW_NO_INSTALL_CLEANUP": "1"}
    if await _spawn_logged([brew, verb, "--formula", formula], env, log_path, BUILD_TIMEOUT_S,
                           gently=True):
        raise BuildError(f"brew {verb} {formula}: {_last_line(log_path)}")


async def _brew_needs(p: Native) -> None:
    """macOS: the Homebrew formulas ``p``'s build needs, as install.sh."""
    brew = _brew()
    if not brew:
        return
    prefix = Path(brew).parent.parent
    for need, formula in p.brew:
        have = (any(prefix.glob(need)) if "/" in need
                else shutil.which(need, path=_tool_path()) is not None)
        if not have:
            await _brew_do("install", formula)


async def build(p: Native, want: str, root: "Path | None" = None) -> None:
    """Build ``p``, start it, and put it in ``bin_dir()``; ``BuildError``
    says why not (whatever was there stays)."""
    root = root or uc.APP_ROOT
    lacks = await asyncio.to_thread(missing_tools, p)
    if lacks:
        raise BuildError("this computer lacks " + ", ".join(lacks))
    await _brew_needs(p)
    pin = pins(root)
    # (the system's temp folder: a build under "Application Support" would
    # trip over the space)
    work = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="sbplayer"))
    log_path = folder() / "log" / f"{p.key}.log"
    try:
        env = _adplug_env() if p.key == "oplvoices" else _build_env()
        env.update({a: pin[a] for a in p.args if pin.get(a)})
        env.update(TMPDIR=str(work), JOBS=str(_jobs()), GIT_TERMINAL_PROMPT="0")
        for k in ("LICENSE_DIR", "SELFTEST_DIR", "DESTDIR"):
            env.pop(k, None)
        if p.key == "oplvoices" and not MACOS:
            lib = "/usr/local/lib/soniqboom/adplug/lib"
            if await asyncio.to_thread(_pkg_config, "--variable=libdir", "adplug") == lib:
                env["ADPLUG_CFLAGS"] = await asyncio.to_thread(_pkg_config, "--cflags", "adplug")
                env["ADPLUG_LIBS"] = (await asyncio.to_thread(_pkg_config, "--libs", "adplug")
                                      + f" -Wl,-rpath,{lib}")
        script = root / "soniqboom" / "native" / p.dir / "build.sh"
        if await _spawn_logged(["/bin/sh", str(script), str(work / "out")], env, log_path,
                               BUILD_TIMEOUT_S):
            raise BuildError(_last_line(log_path))
        await asyncio.to_thread(_put, p, work / "out" / p.key, want)
    finally:
        await asyncio.to_thread(shutil.rmtree, work, True)


def _put(p: Native, made: Path, want: str) -> None:
    """``made`` into ``bin_dir()``, once a copy there has started and stated
    ``want`` (a rename: a running render keeps the program it has)."""
    if not made.is_file():
        raise BuildError("the build made no program")
    bin_dir().mkdir(parents=True, exist_ok=True)
    new = bin_dir() / f".{p.key}.new"
    try:
        shutil.copyfile(made, new)
        new.chmod(0o755)
        text = version_text(str(new))
        if text is None:
            raise BuildError("the new program doesn't start")
        if p.key != "gt2reloc" and want not in text:
            raise BuildError(f"the new program doesn't state “{want}”")
        os.replace(new, bin_dir() / p.key)
    finally:
        new.unlink(missing_ok=True)
    _record("built", p.key, {"stamp": want, "at": int(time.time())}, drop="failed")


# ── The check ───────────────────────────────────────────────────────────────

_status: dict = {}
_task: "asyncio.Task | None" = None
_lock = threading.Lock()


def status() -> dict:
    """For Settings › About: ``state`` ("none": not a native install;
    "waiting" to be checked, "checking", "updating", "done", "stopped" (a
    restart or an upgrade came first), "error" with ``error``), ``current``
    (what is being updated), ``updated`` / ``failed`` / ``manual`` lists of this
    start's check, ``pending`` (what a check that may only look found)."""
    if not applies():
        return {"state": "none"}
    with _lock:
        out = json.loads(json.dumps(_status))
    return {"state": "waiting", "current": None, "updated": [], "failed": [], "manual": [],
            "pending": [], **out, "auto": auto_enabled()}


def needs_admin(st: "dict | None" = None) -> bool:
    """Did the last check leave something for ``bash install.sh`` (or, with
    the switch off, for the button)?"""
    st = st or status()
    return st.get("state") == "done" and bool(st["failed"] or st["manual"] or st["pending"])


async def _tell(**fields) -> None:
    with _lock:
        _status.update(fields)
    try:
        from soniqboom.api.library import broadcast_admins
        await broadcast_admins({"event": "players_update", "players": status()})
    except Exception:                                   # noqa: BLE001
        log.debug("players: status not sent", exc_info=True)


def running() -> bool:
    return _task is not None and not _task.done()


def busy() -> bool:
    """Is a check at work (not merely due after the start)?"""
    return running() and _status.get("state") in ("checking", "updating")


def _wait_failed(key: str, want: str, now: float) -> "str | None":
    """The kept reason of a build that failed for this ``want`` less than
    ``RETRY_AFTER_S`` ago (None: try)."""
    f = load_state()["failed"].get(key) or {}
    if f.get("stamp") == want and 0 <= now - float(f.get("at") or 0) < RETRY_AFTER_S:
        return str(f.get("error") or "the build failed")
    return None


OFFLINE = "offline mode is on"
NO_NEWER = "Homebrew has no"


def _install_helps(why: str) -> bool:
    """Would ``bash install.sh`` do better than the check did?"""
    return why != OFFLINE and not why.startswith(NO_NEWER)


async def _each(jobs: list, act: bool, force: bool, manual: list, updated: list, failed: list,
                pending: list, root: "Path | None") -> None:
    """Bring each of ``jobs`` — (key, label, wanted, had, System | Native) —
    up to date, filing it under ``updated``, ``failed`` or ``pending``."""
    for key, label, want, have, item in jobs:
        brew = isinstance(item, System)
        entry = {"key": key, "label": label, "have": have}
        if not act:
            pending.append(entry)
            continue
        why = None if force else await asyncio.to_thread(_wait_failed, key, want, time.time())
        if why is None and netpolicy.offline() and (brew or item.downloads):
            why = OFFLINE
        if why is not None:
            failed.append({**entry, "error": why, "install": _install_helps(why)})
            continue
        await _tell(state="updating", current=entry, updated=updated, failed=failed, manual=manual)
        log.info("players: updating %s (%s)", key, want)
        t0 = time.monotonic()
        try:
            if brew:
                await _brew_do("upgrade", item.formula)
                now = (await asyncio.to_thread(_brew_versions) or {}).get(item.formula, "")
                if not now or older(now, want):
                    raise BuildError(f"{NO_NEWER} {item.formula} {want} yet")
                if key not in ("adplug", "libgme", "lha") and await asyncio.to_thread(
                        _broken, key, _tool_path()):
                    raise BuildError(f"Homebrew's {item.formula} {now} doesn't start")
                await asyncio.to_thread(_record, "failed", key, None)
            else:
                await build(item, want, root)
            updated.append(entry)
            log.info("players: %s updated in %.0f s", key, time.monotonic() - t0)
        except (BuildError, OSError) as exc:
            failed.append({**entry, "error": str(exc), "install": _install_helps(str(exc))})
            await asyncio.to_thread(_record, "failed", key,
                                    {"stamp": want, "at": int(time.time()), "error": str(exc)})
            log.warning("players: %s couldn't be updated: %s", key, exc)


async def run_check(*, force: bool = False, root: "Path | None" = None) -> dict:
    """Look, then bring up to date what can be (``force``: also what the
    switch or a recent failure would leave).  Returns ``status()``."""
    from soniqboom.core.updater import _FileLock
    try:
        folder().mkdir(parents=True, exist_ok=True)
        flock = _FileLock(folder() / "run.lock")
        mine = flock.acquire()
    except OSError as exc:
        await _tell(state="error", error=f"the folder {folder()} can't be written: {exc.strerror}")
        return status()
    if not mine:                                        # (another server on this data folder)
        return status()
    updated: list = []
    failed: list = []
    pending: list = []
    try:
        await _tell(state="checking", error="", current=None, updated=[], failed=[], manual=[], pending=[])
        found = await asyncio.to_thread(look, root)
        since = await asyncio.to_thread(_since, found["build"], found["brew"])
        act = force or auto_enabled()
        manual = found["manual"]
        await _each([(s.key, s.label, w, h, s) for s, h, w in found["brew"]],
                    act, force, manual, updated, failed, pending, root)
        if updated:                                     # (what is built on them, too)
            found = await asyncio.to_thread(look, root)
        await _each([(p.key, p.label, w, h, p) for p, w, h in found["build"]],
                    act, force, manual, updated, failed, pending, root)
        await _tell(state="done", current=None, updated=updated, failed=failed, manual=manual,
                    pending=pending, checked=int(time.time()))
        if manual:
            log.info("players: older than this release's: %s — run bash install.sh",
                     ", ".join(m["key"] for m in manual))
    except asyncio.CancelledError:
        with _lock:
            _status.update(state="stopped", current=None, updated=updated, failed=failed)
        raise
    except Exception as exc:                            # noqa: BLE001
        log.exception("players: the check failed")
        await _tell(state="error", error=str(exc)[:200] or type(exc).__name__, current=None,
                    updated=updated, failed=failed)
    finally:
        flock.release()
    if updated:
        await _after_update([since[u["key"]] for u in updated if u["have"] and u["key"] in since])
    return status()


def _since(build: list, brew: list) -> dict[str, float]:
    """When a server of a release first ran with each outdated player
    (``state.json`` ``since``, by the version wanted): its renders from then
    on are the old player's.  Forgets the players that are current."""
    state = load_state()
    want = {p.key: w for p, w, h in build if h} | {s.key: w for s, _h, w in brew}
    kept = {k: v for k, v in state["since"].items() if isinstance(v, dict) and want.get(k) == v.get("stamp")}
    new = {k: kept.get(k) or {"stamp": w, "at": _STARTED} for k, w in want.items()}
    if new != state["since"]:
        state["since"] = new
        _save_state(state)
    return {k: float(v["at"]) for k, v in new.items()}


async def _after_update(since: list) -> None:
    """New players: what the old ones rendered (``since``: from when) is
    dropped, what they couldn't play is tried again."""
    try:
        if since:
            from soniqboom.core import conversion_cache
            n = await asyncio.to_thread(conversion_cache.drop_since, min(since))
            if n:
                log.info("players: %d conversions made with the old players dropped", n)
    except Exception:                                   # noqa: BLE001
        log.warning("players: the old players' conversions weren't dropped", exc_info=True)
    try:
        from soniqboom.api import voices
        voices._OPL_SERVES.clear()                      # (asked once per path)
        from soniqboom.core import unplayable
        await unplayable.sweep_stale()
    except Exception:                                   # noqa: BLE001
        log.debug("players: marks not looked at again", exc_info=True)


def start(*, delay: float = 0.0, force: bool = False) -> "asyncio.Task | None":
    """Start a check in the background (None: one runs, an upgrade does, or
    this install isn't checked)."""
    global _task
    from soniqboom.core import updater
    if busy() or not applies() or updater.is_running():
        return None
    if running():                                       # (due after the start: now instead)
        _task.cancel()

    async def _go() -> None:
        try:
            if delay:
                await asyncio.sleep(delay)
            await run_check(force=force)
        except asyncio.CancelledError:
            raise
        except Exception:                               # noqa: BLE001
            log.exception("players: the check failed")
    _task = asyncio.create_task(_go(), name="players_check")
    return _task


async def stop() -> None:
    """End a running check — the build it is at, too (a shutdown, an upgrade
    about to swap the sources).  The next start looks again."""
    t = _task
    if t is not None and not t.done():
        t.cancel()
        await asyncio.wait([t], timeout=GENTLE_S + 3)


def report() -> None:
    """What isn't at this version's, one line each (install.sh's last words)."""
    if not applies():
        return
    found = look(tidy=False)                            # (the server's lock isn't held)
    built = [f"{p.key} ({p.label})" for p, _w, _h in found["build"]] \
        + [f"{s.key} ({s.label})" for s, _h, _w in found["brew"]]
    if built:
        print("  Missing or outdated: " + ", ".join(built))
        print("  SoniqBoom tries these again by itself after its next start "
              "(Settings › About › Players)." if auto_enabled() else
              "  Settings › About › Players tries them again.")
    for m in found["manual"]:
        print(f"  {m['key']} ({m['label']}): {m['have'] or 'not installed'}"
              + (f", this version uses {m['want']}" if m["want"] else "")
              + " — see the warnings above")


if __name__ == "__main__":
    report()
