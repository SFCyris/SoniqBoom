# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A Sharp X68000 MDX song (with its PDX samples) for a Logic Pro project:
an ``export_deep`` family.

The render that plays is ``mdxrender -r 44100 -l LOOPS -m CAP -f FADE`` of
the song (``stream._render_mdx``: MXDRV + X68Sound).  A channel is the same
command with ``-M`` (mdxrender 1.2): the song plays exactly as in the mix —
every channel sequenced, every register written when it is — and X68Sound
leaves the other channels' outputs out of its mix, so the channels add up
to the render that plays (to within X68Sound's rounding: 50 to 57 dB under
the mix on the songs measured).  One more run of the play's command, with
``-n``, logs the YM2151 writes, the MXDRV voices keyed and the PCM samples
started, at their frames (``core/daw/mdx.py``): the notes.

The instruments (``instruments``): each FM patch and PDX sample the notes
use, played alone by the same mdxrender with the play's options from a song
of its own (``mdx.fm_song``: the patch's registers as MXDRV wrote them for a
note of that key and velocity, written by y commands; ``mdx.pcm_song``: the
sample at the rate the song plays it and the volume of each velocity), cut
at the frames its log says each take is keyed in.  Only when every
instrument has such a recipe — a sample the song plays at more than one
rate has none: its notes don't say which — is the Instruments project the
song's own instruments (``tl["fm"]``); else the recordings of each channel.

An mdxrender older than 1.2 (no ``-M`` / ``-n``) leaves the project of the
mix, as does a song whose PDX file isn't among the tune's files (the play
itself refuses it).
"""
from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

from soniqboom.api import export_audio as ex
from soniqboom.api import deep_s98, export_deep
from soniqboom.core.daw import mdx

log = logging.getLogger(__name__)

KEY = "mdx"
MIN_VERSION = (1, 2)            # mdxrender's -M and -n


def claims(track, ext: str) -> bool:
    return ext == ".mdx"


def _version(v: str) -> "tuple[int, int]":
    m = re.match(r"(\d+)\.(\d+)", v or "")
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def _pdx(exp, src: Path) -> "tuple[bool, Path | None]":
    """``(named, file)``: does the song name a PDX file, and which of the
    tune's files is it (the name the song gives, in any letter case; else
    the one ``.pdx`` among them).  Blocking."""
    from soniqboom.core import metadata as _md
    with open(src, "rb") as fh:
        head = _md.mdx_header(fh.read(8192))
    want = (head[1] if head else "").lower()
    if not want:
        return False, None
    pdxs = [(n.rsplit("/", 1)[-1].lower(), p) for n, p in exp.sources
            if n.lower().endswith(".pdx")]
    for name, p in pdxs:
        if name == want:
            return True, p
    return True, (pdxs[0][1] if len(pdxs) == 1 else None)


class _Mdx(export_deep.Deep):
    sound_notes = True          # (should its own notes fail: read from the voices' sound)
    key = KEY
    unit = "channel"
    what = "instrument"
    note = ""

    def __init__(self, exp, ref, base: "list[str]", song: "list[str]", tl: mdx.Log,
                 timeout: float, src: "Path | None" = None, pdx: "Path | None" = None) -> None:
        self.exp, self.ref, self.base, self.song, self.log = exp, ref, base, song, tl
        self.timeout = timeout
        self.src, self.pdx = src, pdx
        self.work = exp.work / KEY
        self.names = mdx.names(tl)
        self.heard = mdx.keyed(tl)
        self.engine: "list[tuple[str, str]]" = []

    async def stem(self, v: int, out: Path, report) -> bool:
        from soniqboom.api import stream as _s
        from soniqboom.core.silence import wav_audible
        if v not in self.heard:
            return False                                # (no key-on all through: silent)
        cmd = self.base + ["-M", str(1 << v)] + self.song + [str(out)]
        report(0.1)
        async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
            await _s._await_renderer(cmd, out, timeout=self.timeout, kind="MDX",
                                     require_audio=False)
        report(1.0)
        if await asyncio.to_thread(wav_audible, out) is False:
            await asyncio.to_thread(lambda: out.unlink(missing_ok=True))
            return False
        return True

    async def timeline(self, rate: int, frames: int) -> "dict | None":
        from soniqboom.core.daw import sidnotes
        pats: "dict[int, object]" = {}
        smps: "dict[int, tuple[int, dict[int, int]]]" = {}
        notes, labels = await asyncio.to_thread(
            lambda: mdx.notes(self.log, rate=rate, frames=frames, patches=pats, samples=smps))
        if not any(notes.ons):
            return None
        raw = await asyncio.to_thread(self.src.read_bytes) if self.src is not None else b""
        rates = mdx.pcm_rates(raw) if smps else {}
        # (an instrument's song has the song's tracks: 9, or PCM8's 16)
        count = (mdx.tracks(raw) or (9, []))[0]
        # each instrument's recipe: an FM patch, or a sample at its one rate (a sample the
        # song plays at several: its notes don't say which)
        recipes: "dict[int, tuple]" = {i: ("fm", p) for i, p in pats.items()}
        for i, (sample, vols) in smps.items():
            r = rates.get(sample, set())
            if len(r) == 1 and self.pdx is not None and min(r) < len(mdx.PCM_RATES):
                recipes[i] = ("pcm", sample, min(r), vols)
        pcm8 = bool(smps) and mdx.pcm8_mode(raw)
        tl = {"grid": sidnotes.grid(rate, frames), "notes": notes, "markers": [], "free": True,
              "channel_names": [], "inst_labels": labels, "vol_max": 127,
              # (for ``instruments``)
              "mdx": {"recipes": recipes, "rate": rate, "frames": frames, "count": count, "pcm8": pcm8}}
        used = {n.inst for ons in notes.ons for n in ons}
        lost = sorted(labels[i] for i in used if i not in recipes)
        if lost:
            # (the SID-style recordings, a note's velocity picking one)
            log.info("export %s: MDX instruments not recorded alone: %s", self.exp.id, ", ".join(lost))
        elif await asyncio.to_thread(lambda: deep_s98.fits([self._plan(tl, i) for i in used])):
            # (About these files: "each alone as the YM2151 plays it")
            tl["fm"] = ("the YM2151" if not smps
                        else f"the X68000 (YM2151 and {'PCM8' if pcm8 else 'ADPCM'})")
        return tl

    @staticmethod
    def _plan(tl: dict, i: int):
        """Instrument ``i``'s takes (``s98.plan``): an FM patch's in whole
        milliseconds, a sample's in whole clocks of its song (15.6 ms)."""
        from soniqboom.core.daw import s98
        got = tl["mdx"]
        rec = got["recipes"][i]
        return s98.plan(tl["notes"], got["rate"], i, got["frames"], tl["inst_labels"][i],
                        rec[0] == "fm" and rec[1].drums,
                        per_s=1000 if rec[0] == "fm" else round(1 / mdx.clock_s(mdx.TB_PCM)))

    async def instruments(self, tl: dict, k, stopped) -> "list[tuple[str, Path]]":
        """The song's instruments as Sampler instruments one can play
        (``export_daw._opl_instruments``' shape): each recorded alone by the
        play's mdxrender, with the play's options, from a song of its own
        (``mdx.fm_song``: an FM patch's registers as the song writes them,
        key by key; ``mdx.pcm_song``: a PDX sample's notes at the song's rate
        and volumes), cut where its log says each take is keyed.  ``tl``:
        what ``timeline`` gave."""
        from soniqboom.api import export_daw
        from soniqboom.api import stream as _s
        from soniqboom.core.daw import exs, logic, patches, s98
        got = tl.get("mdx") or {}
        recipes = got.get("recipes") or {}
        count = got.get("count") or 9
        names, notes = tl["inst_labels"], tl["notes"]
        work = self.work / "inst"
        await asyncio.to_thread(lambda: work.mkdir(parents=True, exist_ok=True))
        used = sorted({n.inst for ons in notes.ons for n in ons})
        out: "list[tuple[str, Path]]" = []
        missing: "list[str]" = tl.setdefault("opl_missing", [])
        budget = export_daw._GM_SAMPLING_S
        self._takes: "dict[int, list]" = {}
        for n_done, i in enumerate(used):
            if stopped():
                break
            if callable(self.progress):
                self.progress(n_done / len(used))
            name = export_daw._ascii_name(names[i], 60)
            rec = recipes.get(i)
            if rec is None:
                missing.append(name)
                continue
            part = self._plan(tl, i)
            part.name = name
            length = part.takes[-1][2] + part.takes[-1][3] + patches.TAIL if part.takes else 0.0
            if not part.takes or length > budget:
                missing.append(name)
                continue
            budget -= length
            src, wav, txt = work / f"{i:03d}.mdx", work / f"{i:03d}.wav", work / f"{i:03d}.txt"
            blob = None
            try:
                if rec[0] == "fm":
                    ev, end = s98.take_events(rec[1], part.takes, patches.TAIL)
                    data = mdx.fm_song(ev, end, count)
                    song = [str(src)]
                else:
                    _w, sample, code, vols = rec
                    data = mdx.pcm_song(sample, code, part.takes, vols, patches.TAIL, count,
                                        pcm8=bool(got.get("pcm8")))
                    song = ["-p", str(self.pdx), str(src)]
                await asyncio.to_thread(src.write_bytes, data)
                cmd = list(self.base)
                cmd[cmd.index("-m") + 1] = str(max(int(cmd[cmd.index("-m") + 1]), int(length) + 10))
                cmd += ["-n", str(txt)] + song + [str(wav)]
                async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
                    await _s._await_renderer(cmd, wav, timeout=max(self.timeout, length + 60),
                                             kind="Instrument", require_audio=False)
                lg = await asyncio.to_thread(lambda: mdx.parse(txt.read_text("ascii", "replace")))
                at = (mdx.key_ons(lg, rec[1].channel) if rec[0] == "fm" else mdx.pcm_starts(lg))
                if len(at) != len(part.takes):
                    raise ValueError(f"{len(at)} takes keyed of {len(part.takes)}")
                # (each take where it is keyed: its frame in the render)
                part.takes = [(key, v, f / lg.rate, h) for (key, v, _t, h), f in zip(part.takes, at)]
                self._takes[i] = part.takes

                def cut(part=part, wav=wav, name=name):
                    off, dlen, r, bits, ch, _e = logic._wav_layout(wav)
                    fb = ch * bits // 8
                    with open(wav, "rb") as fh:
                        zs = patches.zones(part, fh, off, fb, dlen // fb, r)
                    if not zs:
                        return None
                    smp = exs.Sample(f"{name}.wav", "", off, dlen // fb, r, bits, ch, wav.stat().st_size)
                    return exs.build(name, [smp], [
                        exs.Zone(f"{z.key:03d}-{z.vel_hi:03d}", z.key, z.vel_lo, z.vel_hi, 0, z.start,
                                 z.frames, z.lo, z.hi, part.drums) for z in zs])
                blob = await asyncio.to_thread(cut)
            except asyncio.CancelledError:
                raise
            except Exception as e:                      # noqa: BLE001 — the others go on
                log.info("export %s: no instrument for %s (%s)", self.exp.id, name, e)
            finally:
                await asyncio.to_thread(lambda f=src: f.unlink(missing_ok=True))
                await asyncio.to_thread(lambda f=txt: f.unlink(missing_ok=True))
            if blob is None:
                await asyncio.to_thread(lambda f=wav: f.unlink(missing_ok=True))
                missing.append(name)
                continue
            inst = work / f"{i:03d}.exs"
            await asyncio.to_thread(inst.write_bytes, blob)
            out += [(f"Sampler Instruments/{name}.exs", inst),
                    (f"Sampler Instruments/Samples/{name}.wav", wav)]
        return out


async def prepare(exp, track, ref, src: Path, rate: int) -> "export_deep.Deep | None":
    from soniqboom.api import stream as _s
    from soniqboom.core import metadata as _md
    binary = _s._find_renderer(_s.settings.mdxrender_path, "mdxrender")
    if not binary or exp.idx:
        return None                                     # (an MDX file is one song)
    version, _lib = await ex._tool_version("mdxrender", binary)
    if _version(version) < MIN_VERSION:
        log.info("export %s: mdxrender %s has no channel mask (1.2 needed)", exp.id,
                 version or "of unknown version")
        return None
    named, pdx = await asyncio.to_thread(_pdx, exp, src)
    if named and pdx is None:
        return None                                     # (the play needs it too)
    work = exp.work / KEY
    await asyncio.to_thread(lambda: work.mkdir(exist_ok=True))
    # the play's command (``stream._render_mdx``)
    cap_s = _md.mdx_cap(await asyncio.to_thread(_md.mdx_info, src, binary))
    base = [binary, "-r", "44100", "-l", str(_md.MDX_LOOPS), "-m", str(cap_s),
            "-f", str(_s._MDX_FADE_MS)]
    song = (["-p", str(pdx)] if pdx is not None else []) + [str(src)]
    timeout = cap_s + 60
    notes_txt, notes_wav = work / "notes.txt", work / "notes.wav"
    try:
        async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
            await _s._await_renderer(base + ["-n", str(notes_txt)] + song + [str(notes_wav)],
                                     notes_wav, timeout=timeout, kind="MDX notes",
                                     require_audio=False)
        tl = await asyncio.to_thread(lambda: mdx.parse(notes_txt.read_text("ascii", "replace")))
    finally:
        await asyncio.to_thread(lambda: notes_wav.unlink(missing_ok=True))
        await asyncio.to_thread(lambda: notes_txt.unlink(missing_ok=True))
    d = _Mdx(exp, ref, base, song, tl, timeout, src, pdx)
    if not d.heard:
        return None
    d.engine = [("Tracks engine", ex._named("mdxrender", version)
                 + " (MXDRV + X68Sound) — the song played once per channel, the other "
                   "channels left out of X68Sound's mix"),
                ("Notes", "the YM2151 registers MXDRV writes and the PCM samples it starts")]
    return d
