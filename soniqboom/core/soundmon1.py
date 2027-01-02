# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""SoundMon 1.0 modules, played by ``soundmonrender``.

Brian Postma's SoundMon saved its modules with a mark at byte 26: "BPSM"
for version 1.0, "V.2" for 1.1 to 2.1 and "V.3" for 2.2.  uade's original
replayers (SoundMon 2.0, SoundMon 2.2) play the later two and refuse a 1.0
module; ``soundmonrender`` (``soniqboom/native/soundmonrender``: NostalgicPlayer's
SoundMon player, ported to C) plays it.  Only a module uade is given by its
name — a SoundMon name, ``song.bp`` / ``bp.song`` / ``sndmon.song`` … — and
whose content is a 1.0 module takes that route: the scan reads it with
``soundmonrender -i`` (``info``), and the uade route renders it with
``soundmonrender`` (``stream._render_uade``).  Every other SoundMon module
stays uade's.
"""
from __future__ import annotations

import contextlib
from pathlib import Path

FORMAT = "SoundMon 1.0"
RENDERER = "soundmonrender"
SETTING = "soundmonrender_path"
MAGIC = b"BPSM"
MAGIC_AT = 26
MAX_S = 1800                 # the longest render (then cut, with a fade)
FADE_MS = 8000
INFO_TIMEOUT_S = 30.0
# uade's SoundMon players (``eagleplayer.conf``): a name uade gives one of
# them is a SoundMon name.
UADE_PLAYERS = frozenset({"SoundMon2.0", "SoundMon2.2"})
# soundmonrender's render revision: bumped whenever what it renders for the
# same module changes.  Its renders are cached under uade's key (the uade
# route plays the module), whose revision (``conversion_cache._RENDER_REVS``)
# a change of soundmonrender's alone mustn't bump for every Amiga module:
# ``repair.drop_soundmon1_renders_once`` drops the cached renders of the
# SoundMon tracks once per revision instead.  Bump it together with
# soundmonrender.c's SOUNDMONRENDER_VERSION (install.sh's stamp: an installed
# older binary is then built again).
RENDER_REV = 1


def is_module(head: bytes) -> bool:
    """Does ``head`` (a file's first 30 bytes or more) start a SoundMon 1.0
    module — "BPSM" at byte 26?"""
    return head[MAGIC_AT:MAGIC_AT + len(MAGIC)] == MAGIC


def file_is_module(path: "Path | str") -> bool:
    """``is_module`` of the file ``path`` — unpacked first when it is XPK-SQSH
    or PowerPacker packed (``core.xpk``), as uade gets it; False when it
    can't be read or unpacked.  Blocking (reads 30 bytes; a packed file
    whole)."""
    from soniqboom.core import xpk
    try:
        with open(path, "rb") as fh:
            head = fh.read(MAGIC_AT + len(MAGIC))
        if xpk.xpk_method(head) is not None:
            head = xpk.unpack_file(Path(path))[:MAGIC_AT + len(MAGIC)]
        return is_module(head)
    except Exception:                                   # noqa: BLE001  (unreadable, damaged)
        return False


@contextlib.contextmanager
def _unpacked(path: "Path | str"):
    """``path`` — or, when it is packed (``core.xpk``), a temp copy unpacked
    in the render temp dir, removed afterwards — for soundmonrender, which
    reads unpacked modules only.  Blocking."""
    import shutil
    import tempfile
    from soniqboom.core import render_tmp, xpk
    try:
        with open(path, "rb") as fh:
            packed = xpk.xpk_method(fh.read(16)) is not None
    except OSError:
        packed = False
    if not packed:
        yield Path(path)
        return
    work = tempfile.mkdtemp(prefix="sbsm", dir=str(render_tmp.tmp_dir()))
    try:
        src = Path(work) / "m.bp"
        try:
            src.write_bytes(xpk.unpack_file(Path(path)))
        except Exception:                               # noqa: BLE001  (unreadable, damaged)
            src = Path(path)                # (soundmonrender says what is wrong)
        yield src
    finally:
        shutil.rmtree(work, ignore_errors=True)


def is_soundmon_name(name: str) -> bool:
    """Is ``name`` one uade gives a SoundMon player (``song.bp``,
    ``bp.song``, ``song.bp3``, ``sndmon.song``, the ``bp1`` / ``bp2``
    aliases …)?"""
    from soniqboom.core import uade_formats as _uade
    cls = _uade.classify(name)
    return bool(cls) and cls[0] in UADE_PLAYERS


def binary() -> "str | None":
    """The soundmonrender to run: the Settings → Renderers path, else the one
    on PATH; None when there is none."""
    from soniqboom.core.metadata import _find_atari_binary
    return _find_atari_binary(SETTING, RENDERER)


def render_args(subsong: int = 0) -> list[str]:
    """The options a module is measured and rendered with: tune ``subsong``
    (0-based) to its end, cut at ``MAX_S`` with a ``FADE_MS`` fade, 44.1 kHz
    — the same for ``info`` and the render, so the measure is the render's
    length."""
    return ["-m", str(MAX_S), "-f", str(FADE_MS), "-r", "44100", "-s", str(max(0, int(subsong)))]


def info(path: "Path | str", binary_path: "str | None" = None, subsong: int = 0,
         timeout: float = INFO_TIMEOUT_S) -> "dict[str, str]":
    """``soundmonrender -i`` of tune ``subsong`` of the module ``path``
    (unpacked first when it is packed): ``seconds`` (its render's length),
    ``title``, ``format``, ``subsongs``, ``positions`` and ``channels``;
    empty when soundmonrender isn't installed, can't load the module or
    times out.  Blocking (a short subprocess)."""
    from soniqboom.core.metadata import _run_info
    b = binary_path or binary()
    if not b:
        return {}
    with _unpacked(path) as src:
        return _run_info([b, "-i", *render_args(subsong), str(src)], timeout)


def extract(path: Path, track_id: str, inf: "dict[str, str]") -> dict:
    """The track record of a SoundMon 1.0 module from its ``info`` (read
    before — a module the scan reads by an archive path, ``…zip::member``,
    only ``{"seconds": "0"}``: the file name, and a length backfilled from
    the render; an archive member extracted to a temp file is read whole):
    an Amiga module like uade's (genre "Amiga", "Module"), its module name
    as the title, the length of its first tune's render, and its tunes when
    it has several (NostalgicPlayer's sub-songs: positions the first tune
    never reaches).
    The length is the current uade render revision's (``duration_rev``): the
    uade route renders it (``stream._render_uade``)."""
    from soniqboom.core.conversion_cache import _RENDER_REVS
    from soniqboom.core.metadata import _info_seconds, is_placeholder_title, title_from_filename
    name = Path(str(path).split("::")[-1]).name
    title = (inf.get("title") or "").strip()
    if not any(c.isalnum() for c in title) or is_placeholder_title(title):
        title = ""
    d: dict = {
        "id": track_id,
        "path": str(path),
        "format": FORMAT,
        "title": title or title_from_filename(name) or Path(name).stem,
        "duration": round(_info_seconds(inf), 2),
        "genre": ["Amiga", "Module"],
    }
    if d["duration"] > 0:
        d["duration_rev"] = int(_RENDER_REVS.get("uade", 0))
    try:
        tunes = int(inf.get("subsongs") or 1)
    except ValueError:
        tunes = 1
    if tunes > 1:
        d["subsongs"] = tunes
        d["subsong_base"] = 0         # (tune N is soundmonrender's -s N: no uade probe)
    return d


VU_TIMEOUT_S = 60


def vu_result(path: "Path | str", subsong: int = 0):
    """The per-channel levels of tune ``subsong`` of the SoundMon 1.0 module
    ``path`` (unpacked) as soundmonrender writes them (``-i -v``, with its
    render's options: the meter follows the render), made an Amiga sidecar
    as ``core/uade_vu.py`` makes uade's (docs/vu-cache-format.md): each
    frame's peaks scaled by the tune's loudest, the Paula sides 1 2 2 1, and
    ``floor(length * 30)`` frames — an ``openmpt_vu.VUResult`` of four
    channels; None without soundmonrender, when it fails, or for a silent
    tune.  Blocking (a short subprocess in a temp folder of the render temp
    dir)."""
    import shutil
    import tempfile
    from soniqboom.core import forksafe, openmpt_vu, render_tmp
    b = binary()
    if not b:
        return None
    work = tempfile.mkdtemp(prefix="sbsmvu", dir=str(render_tmp.tmp_dir()))
    try:
        vu = Path(work) / "s.vu"
        r = forksafe.run([b, "-i", "-v", str(vu), *render_args(subsong), str(path)],
                         capture_output=True, timeout=VU_TIMEOUT_S)
        if r.returncode != 0 or not vu.is_file():
            return None
        raw = vu.read_bytes()
        ch, rate, frames = openmpt_vu.parse_and_validate_vumr(raw, max_frames=MAX_S * 30 + 1)
        out = {}
        for line in (r.stdout or b"").decode("utf-8", "replace").splitlines():
            k, sep, v = line.partition("=")
            if sep:
                out[k.strip()] = v.strip()
        frames = min(frames, int(float(out.get("seconds") or 0) * rate + 1e-6))
        mono = raw[16 + ch:16 + ch + frames * ch]
        peak = max(mono, default=0)
        if ch != 4 or frames <= 0 or peak <= 0:
            return None
        if peak < 255:
            mono = mono.translate(bytes(min(255, v * 255 // peak) for v in range(256)))
        return openmpt_vu.VUResult(channels=ch, sample_rate=rate, frames=frames,
                                   mono=bytes(mono), pan=bytes((1, 2, 2, 1)))
    except Exception:                                   # noqa: BLE001
        return None
    finally:
        shutil.rmtree(work, ignore_errors=True)
