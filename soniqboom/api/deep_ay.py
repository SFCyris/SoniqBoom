# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Voices and notes of an AY-3-8910 / YM2149 tune for a Logic Pro project
(``export_deep``): ZX Spectrum tracker modules (zxtune123), Atari ST ``.ym``
register dumps (StSound's ym2wav) and SNDH files (psgplay).

Each voice of the chip (A, B, C) is a track, rendered alone by the engine
and with the options that play the tune:

* a ZX module: zxtune123 as it plays it, its mixer giving the two other
  voices no level (the chip itself plays all three, its shared noise and
  envelope as they are) — the three tracks add up to the render;
* a ``.ym``: ym2wav playing the file with the two other voices silent and
  their digidrums and SID voices left out (``aynotes.ym_mask``) — the three
  add up to the render;
* an SNDH file: psgplay with ``--psg-volume`` giving the two other voices no
  level.  That mix is psgplay's linear one; the play's is the chip's
  measured, non-linear one (its default ``--psg-mix=empiric``): the tracks
  are brought to the play's level and come close to it, not exactly (the
  About file says by how much).  A tune that sounds with the chip's three
  voices silent (an STE's DMA sound) is left to its full mix.

The notes (``aynotes.notes``) are read from the registers the player writes:
zxtune123's ``--convert mode=aydump`` of a module (none of a Pro Tracker 3
module: zxtune123 r5112 converts none of its type), a ``.ym``'s own frames.
An SNDH file's register writes can't be had here (psgplay's ``--trace``
needs its disassembler, which a clang build leaves out): its voices alone.
A ZX module whose zxtune configuration moves the chip's voices or clock is
left to its full mix.

A TurboSound module plays on two chips (six voices).  zxtune's mixer can't
tell them apart (``mixer.3`` mutes a voice on both chips at once,
``mixer.6`` changes nothing — measured), but its two-chip mix is each
chip's module played alone, at half its level (measured: what differs is
57-61 dB under the mix chip by chip, 53-58 dB the six voices added up).  So
a voice is the chip's own module (``aynotes.ts_split`` of a ``TS`` file,
``aynotes.pt3_ts_split`` of a Pro Tracker 3 module that holds both chips'
patterns) played as the play plays it, looped (a shorter module loops in
the pair, which lasts as long as the first) and cut where the render ends,
its mixer giving the chip's other voices no level, at half its level.  The
six are rendered in ``prepare`` and added up against the render, both
channels: a pair that doesn't line up is left to its full mix.  A Pro
Tracker 3 module with a second chip's patterns that zxtune plays on one
chip (its first chip's three voices alone add up to the render) has the
three voices of one.
"""
from __future__ import annotations

import array
import asyncio
import logging
import math
import re
import shutil
from fractions import Fraction
from pathlib import Path

from soniqboom.api import export_audio as ex
from soniqboom.api import export_deep
from soniqboom.core.daw import aynotes, sidnotes

log = logging.getLogger(__name__)

KEY = "ay"
NAMES = ["Voice A", "Voice B", "Voice C"]
TS_NAMES = [f"Chip {c} {v}" for c in (1, 2) for v in "ABC"]
_TS_GAIN = 0.5                  # each chip's level in zxtune's TurboSound mix (measured)
_TS_FIT_DB = -40.0              # the six added up must be this near the render (measured: -53 … -58)
# ZX Spectrum (and Amstrad CPC) modules of one AY chip zxtune123 plays: the
# suffixes (``metadata.ZX_FORMATS``) and zxtune's types of them.  The other
# ZX formats are not the AY's: digital (Chip Tracker, Sample Tracker,
# Digital Studio, SQ Digital Tracker, Digital Music Maker, Extreme Tracker,
# ProDigi Tracker), FM (TFM Music Maker, TurboFM) and SAA1099 (E-Tracker).
ZX_EXTS = frozenset({".pt3", ".pt2", ".pt1", ".stc", ".st1", ".st3", ".stp", ".asc", ".as0",
                     ".sqt", ".psc", ".psm", ".gtr", ".ftc", ".vtx", ".psg", ".ayc"})
ZX_TYPES = frozenset({"PT3", "PT2", "PT1", "STC", "ST1", "ST3", "STP", "ASC", "AS0", "SQT",
                      "PSC", "PSM", "GTR", "FTC", "VTX", "PSG", "AYC"})
_ZX_ONE = 4                     # bytes of a frame of zxtune's render (stereo, 16-bit)
_ZX_TRIES = 3                   # (zxtune123 now and then ends a render of nothing: again)
# zxtune options that move the voices against the registers, or their pitch
_ZX_MOVES = re.compile(r"^\s*zxtune\.core\.aym\.(layout|clockrate)\s*=", re.M)


def _field(track, name: str):
    return track.get(name) if isinstance(track, dict) else getattr(track, name, None)


def _real_ext(track) -> str:
    """The suffix of the tune's own file (an archive member's)."""
    p = str(_field(track, "path") or "")
    return Path(p.split("::")[-1]).suffix.lower()


def claims(track, ext: str) -> bool:
    from soniqboom.api import stream as _s
    from soniqboom.core.metadata import ZX_SHARED_EXTS
    if ext in (".ym", ".sndh"):
        return True
    if ext == _s._ZX_ROUTE:                             # (a ZX module of a shared suffix)
        return _real_ext(track) in ZX_EXTS
    # (a shared suffix routed by itself is the other engine's: uade's .stp / .sqt,
    # libopenmpt's .psm)
    return ext in ZX_EXTS and ext not in ZX_SHARED_EXTS


def _route(track) -> str:
    """"zx", "ym" or "sndh"."""
    ext = _real_ext(track)
    return "ym" if ext == ".ym" else "sndh" if ext == ".sndh" else "zx"


async def _render(cmd: "list[str]", out: Path, kind: str, timeout: float) -> None:
    from soniqboom.api import stream as _s
    await asyncio.to_thread(lambda: out.unlink(missing_ok=True))
    async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
        await _s._await_renderer(cmd, out, timeout=timeout, kind=kind, require_audio=False)


def _heard(path: Path) -> bool:
    """Does the voice's render sound?  A render that isn't there is a
    failure (OSError); one that can't be judged is kept.  Blocking."""
    from soniqboom.core.silence import wav_audible
    if not path.is_file():
        raise OSError(f"the voice's render is missing: {path.name}")
    return wav_audible(path) is not False


async def _gather(*coros) -> None:
    """Run the renders side by side; where one fails, the others are stopped
    (their processes killed) before the failure is raised."""
    async def one(c) -> None:
        async with ex._export_sem():                    # (one of the exports' render slots each)
            await c
    tasks = [asyncio.ensure_future(one(c)) for c in coros]
    try:
        await asyncio.gather(*tasks)
    except BaseException:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


class _Ay(export_deep.Deep):
    key = KEY
    unit = "voice"
    what = "sound"
    sound_notes = True              # (a PT3's, an SNDH's: no register dump — read from the voices)

    def __init__(self, exp, ref, route: str, work: Path) -> None:
        self.exp, self.ref, self.route, self.work = exp, ref, route, work
        self.names = list(NAMES)
        self.engine: "list[tuple[str, str]]" = []
        self.note = ""
        self.frames: "list[bytes] | None" = None     # the chip's registers, a frame each
        self.fx: "list[dict] | None" = None          # (a .ym's effects)
        self.clock = aynotes.CLOCK_ZX
        self.fps: "int | float" = aynotes.FPS
        self.binary = ""
        self.tune: "Path | None" = None              # (the copy of the file the renders read)
        self.conf = ""                               # (ZX: the play's zxtune configuration)
        self.ym: "tuple[bytes, aynotes.Ym] | None" = None
        self.gain = 1.0
        self.ready: "dict[int, Path]" = {}           # voices rendered in ``prepare``
        self.chips: "list[Path]" = []                # (TurboSound: each chip's own module)
        self.frames2: "list[bytes] | None" = None    # (TurboSound: the second chip's registers)

    # ── the voices ──
    async def stem(self, v: int, out: Path, report) -> bool:
        report(0.1)
        made = self.ready.pop(v, None)
        if made is not None:
            await asyncio.to_thread(shutil.move, made, out)
        elif self.route == "zx":
            await self._zx_stem(v, out)
        elif self.route == "ym":
            await self._ym_stem(v, out)
        else:
            return False                                # (SNDH: a voice found silent)
        if self.route == "sndh" or self.chips:
            await self._level(out)
        heard = await asyncio.to_thread(_heard, out)
        if not heard:
            await asyncio.to_thread(lambda: out.unlink(missing_ok=True))
        report(1.0)
        return heard

    async def _zx_stem(self, v: int, out: Path) -> None:
        """Voice ``v`` alone (TurboSound: chip ``v // 3``'s voice ``v % 3``,
        its own module looped — ``_level`` halves it)."""
        from soniqboom.api import stream as _s
        conf = self.work / f"solo{v}.conf"
        tune, loop = (self.chips[v // 3], ["--loop"]) if self.chips else (self.tune, [])
        mute = "".join(f"zxtune.sound.mixer.3.{o}_{side}=0\n"
                       for o in range(3) if o != v % 3 for side in (0, 1))
        await asyncio.to_thread(conf.write_text, self.conf + mute, "utf-8")
        cmd = [self.binary, "--silent", *loop, "--config", str(conf), "--wav",
               f"filename={out}", str(tune)]
        cap = (self.ref.frames + self.ref.rate) * _ZX_ONE
        for _ in range(_ZX_TRIES):
            # (zxtune won't overwrite a file)
            await asyncio.to_thread(lambda: out.unlink(missing_ok=True))
            async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
                capped = await _s._run_zxtune_to_cap(cmd, out, cap, kind="ZX Spectrum",
                                                     wall_s=600)
            if capped:
                await asyncio.to_thread(_s._cap_and_fade_wav, out, cap, 0.0)
            if await asyncio.to_thread(_s._render_has_audio, out):
                return
        raise OSError("zxtune123 rendered nothing of the voice")

    async def _ym_stem(self, v: int, out: Path) -> None:
        raw, ym = self.ym
        masked = self.work / f"voice{v}.ym"
        await asyncio.to_thread(lambda: masked.write_bytes(aynotes.ym_mask(raw, ym, v)))
        try:
            await _render([self.binary, str(masked), str(out)], out, "YM", 300)
        finally:
            await asyncio.to_thread(lambda: masked.unlink(missing_ok=True))

    async def _level(self, out: Path) -> None:
        """The voice brought to the play's level (``gain``: an SNDH's fit, a
        TurboSound chip's half)."""
        from soniqboom.api import stream as _s
        if abs(self.gain - 1.0) < 1e-6:
            return
        solo = out.with_name(out.stem + ".solo.wav")
        await asyncio.to_thread(shutil.move, out, solo)
        try:
            cmd = [_s.settings.ffmpeg_path or "ffmpeg", "-hide_banner", "-loglevel", "error",
                   "-nostdin", "-y", "-i", str(solo), "-af", f"volume={self.gain:.6f}",
                   "-c:a", "pcm_f32le", "-fflags", "+bitexact", "-flags:a", "+bitexact",
                   "-f", "wav", str(out)]
            await _render(cmd, out, "Export", 300)
        finally:
            await asyncio.to_thread(lambda: solo.unlink(missing_ok=True))

    # ── the notes ──
    async def timeline(self, rate: int, frames: int) -> "dict | None":
        if not self.frames:
            return None
        ref = self.ref
        starts = None
        if self.route == "ym":
            fps = self.ym[1].rate
            starts = lambda i: aynotes.ym2wav_start(i, ref.rate, fps)     # noqa: E731

        def read():
            return aynotes.notes(self.frames, clock=self.clock, fps=self.fps, rate=ref.rate,
                                 frames_total=ref.frames, scale=Fraction(rate, ref.rate),
                                 fx=self.fx, starts=starts)
        notes = await asyncio.to_thread(read)
        if self.chips:
            # (TurboSound: the second chip's three voices after the first's)
            def read2():
                return aynotes.notes(self.frames2, clock=self.clock, fps=self.fps, rate=ref.rate,
                                     frames_total=ref.frames, scale=Fraction(rate, ref.rate))
            two = await asyncio.to_thread(read2)
            notes = type(notes)(len(TS_NAMES), notes.ons + two.ons, notes.offs + two.offs)
        if not any(notes.ons):
            return None
        return {"grid": sidnotes.grid(rate, frames), "notes": notes, "markers": [], "free": True,
                "channel_names": [], "inst_labels": list(aynotes.KINDS)}

    async def close(self) -> None:
        await asyncio.to_thread(shutil.rmtree, self.work, True)


def _zx_conf() -> str:
    """The zxtune123 configuration the play reads (none given, it reads the
    working folder's ``zxtune.conf``, else the home's ``.zxtune/zxtune.conf``):
    a ``--config`` file is read instead of it, so a voice's own starts with
    it.  Blocking."""
    for p in (Path.cwd() / "zxtune.conf", Path.home() / ".zxtune" / "zxtune.conf"):
        try:
            if p.is_file():
                return p.read_text("utf-8", "replace").rstrip("\n") + "\n"
        except OSError:
            continue
    return ""


def _vtx_head(raw: bytes) -> "tuple[int, int] | None":
    """``(clock, frames a second)`` of a VTX file's header, None where it
    isn't one."""
    if len(raw) < 16 or raw[:2].lower() not in (b"ay", b"ym"):
        return None
    clock = int.from_bytes(raw[5:9], "little")
    fps = raw[9]
    return (clock, fps) if 100000 <= clock <= 4000000 and 10 <= fps <= 200 else None


def _fit2(mix: Path, parts: "list[Path]", gain: float) -> float:
    """What the parts at ``gain`` leave of the mix, in dB under it: the worse
    of its two channels (a ZX render's voice C is right).  Blocking."""
    return max(_fit(mix, parts, gain, ch)[1] for ch in (0, 1))


def _fits(frames: int, fps: float, ref) -> bool:
    """Do ``frames`` chip frames last as long as the render (within a second
    or 1 %)?  A dump of another length isn't the play's."""
    secs = frames / fps
    rsecs = ref.frames / ref.rate
    return abs(secs - rsecs) <= max(1.0, 0.01 * rsecs)


async def _aydump(binary: str, tune: Path, out: Path) -> "list[bytes]":
    """The registers the player of the module ``tune`` writes, a frame each
    (zxtune123's ``aydump``; none of a Pro Tracker 3 module: zxtune converts
    none — "convert impossibility" — and exits 0 writing nothing)."""
    from soniqboom.api import stream as _s
    try:
        cmd = [binary, "--silent", "--convert", f"mode=aydump,filename={out}", str(tune)]
        cap = int(_s._ZX_MAX_S * 200 * aynotes.REGS)
        async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
            await _s._run_zxtune_to_cap(cmd, out, cap, kind="ZX Spectrum", wall_s=600)
        data = await asyncio.to_thread(lambda: out.read_bytes() if out.exists() else b"")
    finally:
        await asyncio.to_thread(lambda: out.unlink(missing_ok=True))
    return aynotes.read_aydump(data) if data else []


async def _prepare_zx(d: _Ay, exp, track, ref, src: Path) -> bool:
    from soniqboom.api import stream as _s
    from soniqboom.core import metadata
    binary = _s._find_renderer(_s.settings.zxtune123_path, "zxtune123")
    if not binary:
        return False
    d.conf = await asyncio.to_thread(_zx_conf)
    if _ZX_MOVES.search(d.conf):
        log.info("export %s: zxtune.conf moves the AY's voices or clock — the full mix", exp.id)
        return False
    tune = d.work / ("tune" + (_real_ext(track) or ".bin"))    # (a plain name zxtune reads)
    await asyncio.to_thread(shutil.copyfile, src, tune)
    info = await asyncio.to_thread(metadata.zxtune_info, tune, binary)
    kind = info.get("type")
    d.binary, d.tune = binary, tune
    v, lib = await ex._tool_version("zxtune123", binary)
    if kind == "TS":
        return await _prepare_ts(d, exp, ref, kind, ex._named("zxtune123", v, lib)) == "ts"
    if kind not in ZX_TYPES:
        log.info("export %s: ZX module of type %r — the full mix", exp.id, kind)
        return False                                    # (a digital / FM / SAA module …)
    if kind == "PT3":
        got = await _prepare_ts(d, exp, ref, kind, ex._named("zxtune123", v, lib))
        if got != "one":
            return got == "ts"                          # (two chips, or a pair not lined up)
    try:
        frames = await _aydump(binary, tune, d.work / "regs.aydump")
        if frames:
            raw = await asyncio.to_thread(src.read_bytes)
            head = _vtx_head(raw) if kind == "VTX" else None
            d.clock, d.fps = (head if head else
                              (aynotes.CLOCK_CPC if kind == "AYC" else aynotes.CLOCK_ZX,
                               aynotes.FPS))
            if _fits(len(frames), d.fps, ref):
                d.frames = frames
            else:
                log.info("export %s: the ZX dump lasts %.1f s, the render %.1f s — no notes",
                         exp.id, len(frames) / d.fps, ref.frames / ref.rate)
    except asyncio.CancelledError:
        raise
    except Exception as e:                              # noqa: BLE001 — the voices alone
        log.info("export %s: no ZX notes (%s: %s)", exp.id, type(e).__name__, e)
    d.engine = [("Tracks engine", ex._named("zxtune123", v, lib)
                 + " — the module played as it plays, its mixer giving one voice at a time")]
    return True


async def _prepare_ts(d: _Ay, exp, ref, kind: str, engine: str) -> str:
    """A TurboSound module's six voices (``kind`` "TS": zxtune's pair of
    modules; "PT3": a Pro Tracker 3 module, which may hold both chips'
    patterns).  The six are rendered here and added up against the render
    (both channels).  "ts": they line up (``d`` made ready); "one": a Pro
    Tracker 3 module of one chip — no second chip's patterns, or zxtune
    plays it on one (the first chip's three voices alone add up to the
    render); "mix": the full mix (a pair that doesn't line up)."""
    from soniqboom.core import metadata
    raw = await asyncio.to_thread(d.tune.read_bytes)
    try:
        two = aynotes.ts_split(raw) if kind == "TS" else aynotes.pt3_ts_split(raw)
    except ValueError:
        two = None                                      # (a Pro Tracker 3 module of one chip)
    if two is None:
        if kind == "TS":
            log.info("export %s: TurboSound module not split — the full mix", exp.id)
            return "mix"
        return "one"
    chips = [d.work / f"chip{c + 1}.bin" for c in range(2)]
    for c, part in zip(chips, two):
        await asyncio.to_thread(c.write_bytes, part)
    kinds = [(await asyncio.to_thread(metadata.zxtune_info, c, d.binary)).get("type")
             for c in chips]
    if any(k not in ZX_TYPES for k in kinds):
        if kind == "TS":
            log.info("export %s: TurboSound chips of types %r — the full mix", exp.id, kinds)
        for c in chips:
            await asyncio.to_thread(lambda c=c: c.unlink(missing_ok=True))
        return "mix" if kind == "TS" else "one"     # (a PT3's second chip's patterns not there)
    d.chips = chips
    outs = [d.work / f"pre{v}.wav" for v in range(len(TS_NAMES))]
    try:
        await _gather(*(d._zx_stem(v, outs[v]) for v in range(len(TS_NAMES))))
        left = await asyncio.to_thread(_fit2, ref.wav, outs, _TS_GAIN)
        # (a Pro Tracker 3 module zxtune plays on one chip: the first's three alone)
        one = (await asyncio.to_thread(_fit2, ref.wav, outs[:3], 1.0)
               if kind == "PT3" and left > _TS_FIT_DB else 0.0)
    except asyncio.CancelledError:
        raise
    except Exception as e:                              # noqa: BLE001 — not lined up
        log.info("export %s: TurboSound voices not made (%s: %s)", exp.id, type(e).__name__, e)
        left = one = 0.0
    if left > _TS_FIT_DB:
        d.chips = []
        for f in outs + chips:
            await asyncio.to_thread(lambda f=f: f.unlink(missing_ok=True))
        if one <= _TS_FIT_DB:
            return "one"
        log.info("export %s: TurboSound voices %.1f dB from the render — the full mix",
                 exp.id, left)
        return "mix"
    d.ready = dict(enumerate(outs))
    d.names = list(TS_NAMES)
    d.gain = _TS_GAIN
    d.note = (f"zxtune123 mixes the two chips itself: the six tracks, each chip's voice at half "
              f"its level, differ from the full mix by a sound {-left:.0f} dB quieter than it.")
    # the notes: each chip's registers, where zxtune dumps them (no Pro Tracker
    # 3 module's) and both last as long as the pair (a longer second module is
    # cut where the first ends; a shorter one loops in the pair, its dump not)
    try:
        regs = [await _aydump(d.binary, c, d.work / f"chip{i + 1}.aydump")
                for i, c in enumerate(chips)] if "PT3" not in kinds else []
        rsecs = ref.frames / ref.rate
        if (len(regs) == 2 and _fits(len(regs[0]), aynotes.FPS, ref)
                and len(regs[1]) / aynotes.FPS >= rsecs - max(1.0, 0.01 * rsecs)):
            d.frames, d.frames2 = regs
    except asyncio.CancelledError:
        raise
    except Exception as e:                              # noqa: BLE001 — the voices alone
        log.info("export %s: no TurboSound notes (%s: %s)", exp.id, type(e).__name__, e)
    d.engine = [("Tracks engine", engine + " — each of the two chips' modules played alone, "
                 "looped, its mixer giving one voice at a time, at half its level"),
                ("Chips", "2 × AY-3-8910 (TurboSound)")]
    return "ts"


def _ym_raw(src: Path) -> bytes:
    """A ``.ym``'s unpacked file (most are an LHA archive of it).  Blocking."""
    raw = src.read_bytes()
    if raw[:2] == b"YM":
        return raw
    from soniqboom.core import archive
    lf = archive.open_lha(src)
    try:
        names = lf.namelist()
        if not names:
            raise ValueError("an empty LHA archive")
        return lf.read(names[0])
    finally:
        close = getattr(lf, "close", None)
        if close:
            close()


async def _prepare_ym(d: _Ay, exp, track, ref, src: Path) -> bool:
    from soniqboom.api import stream as _s
    binary = await _s._ensure_ym2wav()
    if not binary:
        return False
    raw = await asyncio.to_thread(_ym_raw, src)
    try:
        ym = aynotes.ym_parse(raw)
    except ValueError as e:
        log.info("export %s: %s — the full mix", exp.id, e)
        return False                                    # (YM-Tracker, digi-mix)
    d.ym, d.binary = (raw, ym), str(binary)
    frames, fx = await asyncio.to_thread(aynotes.ym_frames, raw, ym)
    d.clock, d.fps = ym.clock, ym.rate
    if _fits(len(frames), ym.rate, ref):
        d.frames, d.fx = frames, fx
    d.engine = [("Tracks engine", "StSound ym2wav — the file played with one voice heard at a "
                                  "time (the others' volume 0)")]
    if await asyncio.to_thread(aynotes.ym_buzzer, raw, ym):
        # (its sync buzzer takes its envelope's shape from a voice that may be
        # silent in another's track: how far the three then are from the mix)
        outs = [d.work / f"pre{v}.wav" for v in range(3)]
        await _gather(*(d._ym_stem(v, outs[v]) for v in range(3)))
        d.ready = dict(enumerate(outs))
        try:
            _g, left = await asyncio.to_thread(_fit, ref.wav, outs, 1.0)
        except (OSError, ValueError):
            left = 0.0                                  # (a render that can't be read here)
        d.note = ("The tune's sync buzzer restarts the envelope the three voices share, its shape "
                  "written on one voice: a track without that voice may hear another shape"
                  + (f". Added up, the tracks differ from the full mix by a sound {-left:.0f} dB "
                     "quieter than it." if left < -1 else "."))
    return True


def _pcm_ch0(path: Path, step: int, channel: int = 0) -> "array.array":
    """Every ``step``-th frame's first channel (``channel``: that one) of a
    16-bit PCM WAV.  Blocking."""
    from soniqboom.core.silence import wav_layout
    lay = wav_layout(path)
    if lay is None or lay[0] != 1 or lay[2] != 16:
        raise ValueError(f"not a 16-bit PCM WAV: {path.name}")
    _tag, channels, _bits, off, length = lay
    with open(path, "rb") as fh:
        fh.seek(off)
        a = array.array("h")
        a.frombytes(fh.read(length - length % 2))
    return a[min(channel, channels - 1)::channels * step]


def _fit(mix: Path, parts: "list[Path]", gain: "float | None" = None,
         channel: int = 0) -> "tuple[float, float]":
    """``(gain, residual dB)``: the gain that brings the parts' sum nearest
    the mix (least squares, the DC left out; ``gain``: that one instead) and
    what is left of the mix then, in dB under it.  On every 16th frame of the
    first channel (``channel``: that one): a level, not a sample's.
    Blocking."""
    m = _pcm_ch0(mix, 16, channel)
    ss = [_pcm_ch0(p, 16, channel) for p in parts]
    n = min([len(m)] + [len(s) for s in ss])
    if n < 100 or not ss:
        return 1.0, 0.0
    s = [sum(t) for t in zip(*(x[:n] for x in ss))]
    mm = sum(m[:n]) / n
    sm = sum(s) / n
    mv = [x - mm for x in m[:n]]
    sv = [x - sm for x in s]
    s2 = sum(b * b for b in sv)
    m2 = sum(a * a for a in mv)
    if s2 <= 0 or m2 <= 0:
        return 1.0, 0.0
    g = gain if gain is not None else sum(a * b for a, b in zip(mv, sv)) / s2
    left = sum((a - g * b) ** 2 for a, b in zip(mv, sv))
    return g, 10 * math.log10(max(left, 1e-9) / m2)


async def _prepare_sndh(d: _Ay, exp, track, ref, src: Path) -> bool:
    from soniqboom.api import stream as _s
    binary = _s._find_renderer(_s.settings.psgplay_path, "psgplay")
    if not binary:
        return False
    tune = d.work / "tune.sndh"
    await asyncio.to_thread(shutil.copyfile, src, tune)
    # (the play's command — ``stream._render_sndh``)
    default_track, times, count = await asyncio.to_thread(_s._sndh_info, tune)
    t = _s.sid_wire_tune(exp.idx, default_track, count)
    secs = times.get(t, 0)
    length = min(secs if secs > 0 else _s._ATARI_DEFAULT_S, 3600)

    def cmd(out: Path, *extra: str) -> "list[str]":
        return [binary, "-t", str(t), "-f", "44100", f"--length={_s._secs_arg(length)}",
                *extra, "-o", str(out), str(tune)]
    timeout = max(60, length + 60)
    # a tune that sounds with the chip's three voices silent plays more than
    # them (an STE's DMA sound): its full mix
    none = d.work / "none.wav"
    await _render(cmd(none, "--psg-volume=0:0:0"), none, "SNDH", timeout)
    if await asyncio.to_thread(_heard, none):
        log.info("export %s: SNDH sound beyond the PSG's voices — the full mix", exp.id)
        return False
    await asyncio.to_thread(lambda: none.unlink(missing_ok=True))
    mix = d.work / "mix.wav"
    solos = [d.work / f"solo{v}.wav" for v in range(3)]
    await _gather(_render(cmd(mix), mix, "SNDH", timeout),
                  *(_render(cmd(solos[v], "--psg-volume=" + ":".join(
                      "1" if o == v else "0" for o in range(3))), solos[v], "SNDH", timeout)
                    for v in range(3)))
    heard = [v for v in range(3) if await asyncio.to_thread(_heard, solos[v])]
    d.ready = {v: solos[v] for v in heard}
    gain, left = await asyncio.to_thread(_fit, mix, [solos[v] for v in heard])
    await asyncio.to_thread(lambda: mix.unlink(missing_ok=True))
    d.gain = gain if 0.25 <= gain <= 4.0 else 1.0
    d.note = ("The Atari ST's sound chip mixes its three voices non-linearly; each track is "
              "psgplay's render of one voice alone, brought to the full mix's level"
              + (f". Added up they are not the full mix exactly: what differs is {-left:.0f} dB "
                 "quieter than it." if left < -1 else "."))
    v, lib = await ex._tool_version("psgplay", binary)
    d.engine = [("Tracks engine", ex._named("psgplay", v, lib)
                 + " — one voice at a time (--psg-volume), its linear mix")]
    return True


async def prepare(exp, track, ref, src: Path, rate: int) -> "export_deep.Deep | None":
    route = _route(track)
    if route != "sndh" and exp.idx:
        return None                                     # (one tune a file)
    work = exp.work / KEY
    await asyncio.to_thread(work.mkdir, exist_ok=True)
    d = _Ay(exp, ref, route, work)
    ok = False
    try:
        if route == "zx":
            ok = await _prepare_zx(d, exp, track, ref, src)
        elif route == "ym":
            ok = await _prepare_ym(d, exp, track, ref, src)
        else:
            ok = await _prepare_sndh(d, exp, track, ref, src)
    finally:
        if not ok:
            await d.close()
    return d if ok else None
