# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The ZX Spectrum / SAM Coupé modules zxtune123 plays on a chip other than
one AY (``api/deep_ay.py`` has those, and the TurboSound pairs) for a Logic
Pro project: an ``export_deep`` family.

* E-Tracker (``.cop``, the SAM Coupé's SAA1099, six voices).  zxtune123's
  mixer has no hold on the SAA's voices (every ``zxtune.sound.mixer.N.*``
  at 0 renders the same bytes — measured), so a voice is the module
  rewritten with the five others at full attenuation, their notes, noise
  and envelopes left as they are (``core/daw/etracker.mute``), played by
  the same zxtune123 with the play's command (``stream._render_psf``).
  The six add up to the play's render sample for sample (measured on three
  real modules); each export renders them first and measures their sum
  against the play's render (``_SUM_MAX_DB`` / ``_WORST_MAX_DB``, else the
  full mix).  The notes are the module's own (``etracker.notes``).

The FM modules (TFM Music Maker ``.tfe`` / ``.tf0``, TurboFM ``.tfc`` /
``.tfd``: two YM2203s) are left to their full mix: zxtune123's mixer has
no hold on their voices either (every level 0: the same bytes — measured
on a TurboFM dump written for it, the same settings silencing an AY
module), and no real file of them was at hand to prove a rewrite on.  So
are the digital ZX formats (Chip Tracker, Sample Tracker, Digital Studio,
SQ Digital Tracker, Digital Music Maker, Extreme Tracker, ProDigi
Tracker): no file of them was at hand at all.
"""
from __future__ import annotations

import asyncio
import logging
import shutil
from fractions import Fraction
from pathlib import Path

from soniqboom.api import export_audio as ex
from soniqboom.api import export_deep
from soniqboom.core.daw import etracker

log = logging.getLogger(__name__)

KEY = "zx"
_EXTS = frozenset({".cop"})
_TYPES = frozenset({"COP"})          # (zxtune123's type of an E-Tracker module)
_ONE = 4                             # bytes of a frame of zxtune's render (stereo, 16-bit)
_TRIES = 3                           # (zxtune123 now and then ends a render of nothing: again)
_STEP = 7                            # (the voices' sum against the mix: every 7th sample)
_SUM_MAX_DB = -40.0                  # the six voices' sum against the mix: no worse than this …
_WORST_MAX_DB = -25.0                # … nor this in its worst second (measured: sample for sample)
_NOTE_SUM = ("The voices, each the module with the five others silent, add up to the full mix "
             "but for a difference {db:.0f} dB below it (in its worst second {worst:.0f} dB below).")


def _field(track, name: str):
    return track.get(name) if isinstance(track, dict) else getattr(track, name, None)


def _real_ext(track) -> str:
    """The suffix of the tune's own file (an archive member's)."""
    p = str(_field(track, "path") or "")
    return Path(p.split("::")[-1]).suffix.lower()


def claims(track, ext: str) -> bool:
    from soniqboom.api import stream as _s
    if ext == _s._ZX_ROUTE:
        return _real_ext(track) in _EXTS
    return ext in _EXTS


class _Zx(export_deep.Deep):
    key = KEY
    unit = "voice"
    what = "instrument"
    sound_notes = True              # (notes that can't be read: from the voices' sound)

    def __init__(self, exp, ref, work: Path, binary: str, mod: "etracker.Module") -> None:
        self.exp, self.ref, self.work, self.binary, self.mod = exp, ref, work, binary, mod
        self.names = list(etracker.NAMES)
        self.engine: "list[tuple[str, str]]" = []
        self.note = ""
        self.with_notes = True
        self.stems: "dict[int, Path]" = {}     # (``render_all``'s, for ``stem``)

    async def render_all(self) -> "tuple[float, float] | None":
        """Every voice alone, rendered (kept for ``stem``), and the six added
        up against the play's render — ``(dB, worst second's dB)`` of the
        difference (``deep_psx._measure``).  None: a render or the mix
        unreadable."""
        from array import array
        from soniqboom.api import deep_psx
        mix = await asyncio.to_thread(deep_psx._read_wav, self.ref.wav)
        if mix is None or not mix[0]:
            return None
        diff = array("d", (-x for x in mix[0][::_STEP]))
        for v in range(len(self.names)):
            out = self.work / f"stem{v}.wav"
            await self._render_voice(v, out)

            def take(out=out) -> bool:
                got = deep_psx._read_wav(out)
                if got is None or got[1:] != mix[1:]:
                    return False
                for i, x in enumerate(got[0][::_STEP][:len(diff)]):
                    diff[i] += x
                return True
            if not await asyncio.to_thread(take):
                return None
            self.stems[v] = out
        return await asyncio.to_thread(deep_psx._measure, mix[0][::_STEP], diff,
                                       mix[2] * mix[1] // _STEP)

    async def stem(self, v: int, out: Path, report) -> bool:
        from soniqboom.core.silence import wav_audible
        f = self.stems.pop(v, None)
        if f is None:
            await self._render_voice(v, out, report)
        else:
            await asyncio.to_thread(shutil.move, str(f), str(out))
        report(1.0)
        if await asyncio.to_thread(wav_audible, out) is False:
            await asyncio.to_thread(lambda: out.unlink(missing_ok=True))
            return False
        return True

    async def _render_voice(self, v: int, out: Path, report=None) -> None:
        """Voice ``v`` alone into ``out``, as the play renders the module."""
        from soniqboom.api import stream as _s
        if report is not None:
            report(0.1)
        src = self.work / f"v{v}.cop"
        await asyncio.to_thread(lambda: src.write_bytes(etracker.mute(self.mod, v)))
        # (the play's command: ``stream._render_psf``; cut a second past the render)
        cmd = [self.binary, "--silent", "--wav", f"filename={out}", str(src)]
        cap = (self.ref.frames + self.ref.rate) * _ONE
        try:
            for _ in range(_TRIES):
                await asyncio.to_thread(lambda: out.unlink(missing_ok=True))   # (zxtune won't overwrite)
                async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
                    capped = await _s._run_zxtune_to_cap(cmd, out, cap, kind="SAM Coupé",
                                                         wall_s=600)
                if capped:
                    await asyncio.to_thread(_s._cap_and_fade_wav, out, cap, 0.0)
                if await asyncio.to_thread(_s._render_has_audio, out):
                    break
            else:
                raise OSError("zxtune123 rendered nothing of the voice")
        finally:
            await asyncio.to_thread(lambda: src.unlink(missing_ok=True))

    async def timeline(self, rate: int, frames: int) -> "dict | None":
        from soniqboom.core.daw import sidnotes
        if not self.with_notes:
            return None
        ref = self.ref
        notes = await asyncio.to_thread(lambda: etracker.notes(
            self.mod, rate=ref.rate, frames_total=ref.frames, scale=Fraction(rate, ref.rate)))
        if not any(notes.ons):
            return None
        return {"grid": sidnotes.grid(rate, frames), "notes": notes, "markers": [], "free": True,
                "channel_names": [], "inst_labels": etracker.labels()}

    async def close(self) -> None:
        await asyncio.to_thread(shutil.rmtree, self.work, True)


def _zx_conf_moves_saa() -> bool:
    """Does the zxtune configuration the play reads set the SAA's clock (its
    pitch: the notes' keys would be off)?  Blocking."""
    from soniqboom.api import deep_ay
    return "zxtune.core.saa.clockrate" in deep_ay._zx_conf()


async def prepare(exp, track, ref, src: Path, rate: int) -> "export_deep.Deep | None":
    from soniqboom.api import stream as _s
    from soniqboom.core import metadata
    binary = _s._find_renderer(_s.settings.zxtune123_path, "zxtune123")
    if not binary or exp.idx:
        return None                                     # (one tune a file)
    work = exp.work / KEY
    await asyncio.to_thread(work.mkdir, exist_ok=True)
    ok = False
    try:
        tune = work / "tune.cop"
        await asyncio.to_thread(shutil.copyfile, src, tune)
        info = await asyncio.to_thread(metadata.zxtune_info, tune, binary)
        if info.get("type") not in _TYPES:
            log.info("export %s: SAM Coupé module of type %r — the full mix", exp.id,
                     info.get("type"))
            return None
        raw = await asyncio.to_thread(tune.read_bytes)
        try:
            mod = etracker.parse(raw)
            await asyncio.to_thread(etracker.mute, mod, None)     # (one that can't be rewritten)
        except ValueError as e:
            log.info("export %s: %s — the full mix", exp.id, e)
            return None
        d = _Zx(exp, ref, work, binary, mod)
        # the notes are the module's where it lasts as long as the render (once
        # through: zxtune plays it so) and the play's SAA clock is zxtune's own
        length = etracker.frames(mod) * ref.rate / etracker.FPS
        if abs(length - ref.frames) > max(ref.rate, 0.01 * ref.frames):
            log.info("export %s: the E-Tracker module lasts %.1f s, the render %.1f s — no notes",
                     exp.id, length / ref.rate, ref.frames / ref.rate)
            d.with_notes = False
        elif await asyncio.to_thread(_zx_conf_moves_saa):
            d.with_notes = False
        got = await d.render_all()
        if got is None or got[0] > _SUM_MAX_DB or got[1] > _WORST_MAX_DB:
            log.info("export %s: E-Tracker voices against the mix %s — the full mix", exp.id,
                     "unreadable" if got is None else f"{got[0]:.1f} dB (worst second {got[1]:.1f} dB)")
            return None
        log.info("export %s: E-Tracker voices against the mix %.1f dB (worst second %.1f dB)",
                 exp.id, got[0], got[1])
        if got[0] > -120:
            d.note = _NOTE_SUM.format(db=-got[0], worst=-got[1])
        v, lib = await ex._tool_version("zxtune123", binary)
        d.engine = [("Tracks engine", ex._named("zxtune123", v, lib)
                     + " — the module played once per voice, the other voices at full "
                       "attenuation"),
                    ("Chip", "Philips SAA1099 (SAM Coupé)")]
        ok = True
        return d
    finally:
        if not ok:
            await asyncio.to_thread(shutil.rmtree, work, True)
