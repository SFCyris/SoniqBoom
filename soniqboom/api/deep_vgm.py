# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A VGM / VGZ that libgme can't play (an X68000's YM2151 and OKIM6258, a
PC-98's YM2608, an MSX's YM2413 or AY-3-8910 …) for a Logic Pro project:
an ``export_deep`` family.  (The VGMs libgme plays — SN76489 and YM2612 —
have libgme's voices and ``export_gme_notes.vgm_timeline``.)

zxtune123 plays such a file (``stream._render_zxtune_capped``) as the
register writes it holds.  It has no voice mutes, so — as for an S98 log
(``api/deep_s98.py``), whose chips these are — a voice is the file
rewritten with every other voice's key-ons cleared (``vgm.mute``) and
played by the same zxtune123 with the play's command and cut: the waits
are untouched, so every voice starts where the mix does and lasts as long.
The chips whose voices aren't told apart here (``vgm.others``: an
X68000's OKIM6258) are kept quiet in a voice's file by their own writes
(``vgm._SILENCE``: taking them out of the header changes how zxtune123
mixes the rest — measured) and play together as one track of their own,
every FM / PSG voice silent in it; a file with another such chip has the
full mix.  Each export renders every voice first and measures
their sum against the play's render (``_SUM_MAX_DB`` / ``_WORST_MAX_DB``,
else the full mix).

The notes are read from the same writes (``vgm.notes``: the S98 readers);
the other chips' track has a note where one of their DAC streams starts a
sample (``vgm.stream_notes``: an X68000's ADPCM drums), an instrument per
sample.  The instruments: an FM patch, an SSG / PSG sound … recorded alone
by zxtune123 as ``deep_s98`` records an S98 log's (``s98.sampling``, a log
on a chip of the tune's type and clock); a streamed sample cut from the
other chips' own track, its longest note.  Only when every instrument the
notes use has one is the Instruments project the tune's own instruments
(``tl["fm"]``).
"""
from __future__ import annotations

import asyncio
import logging
import shutil
from array import array
from pathlib import Path

from soniqboom.api import deep_s98
from soniqboom.api import export_audio as ex
from soniqboom.api import export_deep
from soniqboom.core.daw import vgm

log = logging.getLogger(__name__)

KEY = "vgm"
_EXTS = frozenset({".vgm", ".vgz"})
_TRIES = 3                  # (zxtune123 now and then ends a render of nothing: again)
_STEP = 7                   # (the voices' sum against the mix: every 7th sample)
_SUM_MAX_DB = -30.0         # the voices' sum against the mix: no worse than this …
_WORST_MAX_DB = -15.0       # … nor this in its worst second
_MERGE = 32                 # (``vgm.notes``' moment: 0.7 ms — the levels a driver sets just after a key-on)
_CUT_MAX_S = 4.0            # a streamed sample's instrument: its longest note, at most this long
_NOTE_SUM = ("The voices, each the file with the others' key-ons cleared, add up to the full "
             "mix but for a difference {db:.0f} dB below it (in its worst second {worst:.0f} "
             "dB below).")
_NOTE_CSM = ("This tune uses the YM2151's CSM mode, which sounds all eight FM channels at "
             "once: that sound is in each of their tracks.")


def claims(track, ext: str) -> bool:
    return ext in _EXTS


class _Vgm(deep_s98._S98):
    key = KEY

    def __init__(self, exp, ref, v: "vgm.Vgm", chans: "list[vgm.Channel]", rest: str,
                 binary: str) -> None:
        self.exp, self.ref, self.v, self.binary = exp, ref, v, binary
        self.chans = chans                  # the voices of the chips with an S98 kind
        self.rest = rest                    # the other chips' track: its name ("" none)
        self.work = exp.work / KEY
        self.names = [c.name for c in chans] + ([rest] if rest else [])
        self.engine: "list[tuple[str, str]]" = []
        self.note = ""
        self.fm = "the chip"
        self.stems: "dict[int, Path]" = {}  # (``render_all``'s, for ``stem``)
        self.rest_wav: "Path | None" = None  # (the other chips' track, kept for their instruments)

    # ── the voices ──────────────────────────────────────────────────────────

    def _blob(self, v: int) -> bytes:
        if v < len(self.chans):
            return vgm.mute(self.v, self.chans[v], others_on=False)
        return vgm.mute(self.v, None, others_on=True)

    async def _render(self, v: int, out: Path) -> None:
        """Voice ``v`` alone into ``out``, as the play renders the file —
        its cap and fade (``stream._render_zxtune_capped``)."""
        from soniqboom.api import stream as _s
        from soniqboom.core import gme_render
        src = self.work / f"v{v:02d}.vgm"
        blob = await asyncio.to_thread(self._blob, v)
        await asyncio.to_thread(src.write_bytes, blob)
        cap = _s._zxtune_cap_s(gme_render.vgm_seconds(blob)) * 44100 * 4
        cmd = [self.binary, "--silent", "--wav", f"filename={out}", str(src)]
        try:
            for _ in range(_TRIES):
                await asyncio.to_thread(lambda: out.unlink(missing_ok=True))   # (zxtune won't overwrite)
                async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
                    capped = await _s._run_zxtune_to_cap(cmd, out, cap, kind="VGM", wall_s=600)
                if capped or await asyncio.to_thread(_s._render_has_audio, out):
                    break
            if capped:
                await asyncio.to_thread(_s._cap_and_fade_wav, out, cap, _s._ZXTUNE_FADE_S)
        finally:
            await asyncio.to_thread(lambda: src.unlink(missing_ok=True))

    async def render_all(self) -> "tuple[float, float] | None":
        """Every voice alone, rendered (kept for ``stem``), and all of them
        added up against the play's render — ``(dB, worst second's dB)`` of
        the difference (``deep_psx._measure``).  None: a render or the mix
        unreadable."""
        from soniqboom.api import deep_psx
        mix = await asyncio.to_thread(deep_psx._read_wav, self.ref.wav)
        if mix is None or not mix[0]:
            return None
        diff = array("d", (-x for x in mix[0][::_STEP]))
        for v in range(len(self.names)):
            out = self.work / f"stem{v:02d}.wav"
            await self._render(v, out)

            def take(out=out) -> "bool | None":
                got = deep_psx._read_wav(out)
                if got is None or got[1:] != mix[1:]:
                    return None
                a = got[0]
                if not a or max(max(a), -min(a)) == 0:
                    return False                        # (a voice that never sounds)
                for i, x in enumerate(a[::_STEP][:len(diff)]):
                    diff[i] += x
                return True
            ok = await asyncio.to_thread(take)
            if ok is None:
                return None
            if ok:
                self.stems[v] = out
            else:
                await asyncio.to_thread(lambda f=out: f.unlink(missing_ok=True))
        return await asyncio.to_thread(deep_psx._measure, mix[0][::_STEP], diff,
                                       mix[2] * mix[1] // _STEP)

    def keep_heard(self) -> None:
        """Only the voices that sound are tracks (``render_all``'s stems)."""
        keep = sorted(self.stems)
        rest = len(self.chans)
        self.stems = {i: self.stems[v] for i, v in enumerate(keep)}
        if self.rest and rest in keep:
            self.rest_wav = self.work / "rest.wav"
            shutil.copyfile(self.stems[keep.index(rest)], self.rest_wav)
        else:
            self.rest = ""
        self.chans = [self.chans[v] for v in keep if v < rest]
        self.names = [c.name for c in self.chans] + ([self.rest] if self.rest else [])

    async def stem(self, v: int, out: Path, report) -> bool:
        f = self.stems.pop(v, None)
        report(1.0)
        if f is None:
            return False
        await asyncio.to_thread(shutil.move, str(f), str(out))
        return True

    # ── the notes ───────────────────────────────────────────────────────────

    async def timeline(self, rate: int, frames: int) -> "dict | None":
        from soniqboom.core.daw import s98, sidnotes, timeline
        pats: "dict[int, s98.FmPatch]" = {}

        def read():
            notes, labels, _samples = vgm.notes(self.v, [[c] for c in self.chans], rate=rate,
                                                frames=frames, streams=False, patches=pats,
                                                merge=_MERGE)
            ons, offs, labels = list(notes.ons), list(notes.offs), list(labels)
            cut: "set[int]" = set()
            if self.rest:
                got, names = vgm.stream_notes(self.v, rate=rate, frames=frames)
                base = len(labels)
                labels += names
                cut = {base + k for k in range(len(names))}
                ons.append([timeline.Note(a, 61, base + k, 100) for a, _b, k in got])
                offs.append(sorted(b for _a, b, _k in got))
            return (timeline.Notes(len(ons), ons, offs), labels, cut,
                    got if self.rest else [], min(cut) if cut else 0)
        notes, labels, cut, streamed, base = await asyncio.to_thread(read)
        if not any(notes.ons):
            return None
        tl = {"grid": sidnotes.grid(rate, frames), "notes": notes, "markers": [], "free": True,
              "channel_names": [], "inst_labels": labels, "vol_max": 127,
              # (for ``instruments``)
              "s98": {"patches": pats, "rate": rate, "frames": frames},
              # (a streamed note's instrument is ``base`` + its sample: ``vgm.stream_notes``')
              "vgm_cut": {"insts": cut, "notes": streamed, "rate": rate, "base": base}}
        used = {n.inst for ons in notes.ons for n in ons}
        lost = sorted(labels[i] for i in used if i not in pats and i not in cut)
        if lost:
            log.info("export %s: VGM instruments not recorded alone: %s", self.exp.id, ", ".join(lost))
        elif await asyncio.to_thread(lambda: deep_s98.fits(
                [s98.plan(notes, rate, i, frames, labels[i], pats[i].drums)
                 for i in used if i in pats])):
            tl["fm"] = self.fm
            if cut:
                tl["cut_note"] = (f"The {self.rest} samples are each cut from the {self.rest} "
                                  f"track: one sound, up to {_CUT_MAX_S:g} seconds, at every key.")
        return tl

    # ── the instruments ─────────────────────────────────────────────────────

    SAMPLING_SUFFIX = ".vgm"

    def sampling(self, p, takes, tail: float) -> bytes:
        """An instrument's recording as a VGM with the tune's own header
        (``vgm.s98_sampling``): zxtune123 mixes it as it mixes the tune's
        voices, so it is as loud as their tracks (from an S98 log of its own
        the X68000's YM2151 came out 6 dB louder than its tracks)."""
        return vgm.s98_sampling(self.v, p, takes, tail)

    async def instruments(self, tl: dict, k, stopped) -> "list[tuple[str, Path]]":
        """The FM / PSG instruments recorded alone (``deep_s98``'s), and each
        streamed sample cut from the other chips' track."""
        from soniqboom.api import export_daw
        from soniqboom.core.daw import timeline
        got = tl.get("vgm_cut") or {}
        cut = got.get("insts") or set()
        notes = tl["notes"]
        if cut:
            # (``deep_s98`` records the FM / PSG instruments: the notes without the streamed ones)
            tl_fm = dict(tl, notes=timeline.Notes(notes.channels,
                                                  [[n for n in ons if n.inst not in cut]
                                                   for ons in notes.ons], notes.offs))
            out = await super().instruments(tl_fm, k, stopped)
            missing = tl.setdefault("opl_missing", [])
            missing += [m for m in tl_fm.get("opl_missing", []) if m not in missing]
        else:
            out = await super().instruments(tl, k, stopped)
            missing = tl.setdefault("opl_missing", [])
        if not cut or self.rest_wav is None:
            return out
        used = sorted({n.inst for ons in notes.ons for n in ons if n.inst in cut})
        work = self.work / "inst"
        await asyncio.to_thread(lambda: work.mkdir(exist_ok=True))
        for i in used:
            if stopped():
                break
            name = export_daw._ascii_name(tl["inst_labels"][i], 60)
            wav, inst = work / f"s{i:03d}.wav", work / f"s{i:03d}.exs"
            blob = await asyncio.to_thread(_cut, self.rest_wav, got["notes"], got["rate"],
                                           i - got["base"], name, wav)
            if blob is None:
                missing.append(name)
                continue
            await asyncio.to_thread(inst.write_bytes, blob)
            out += [(f"Sampler Instruments/{name}.exs", inst),
                    (f"Sampler Instruments/Samples/{name}.wav", wav)]
        return out


def _cut(src: Path, streamed: "list[tuple[int, int, int]]", rate: int, inst: int, name: str,
         wav: Path) -> "bytes | None":
    """Streamed sample ``inst`` (``vgm.stream_notes``' own number) as a
    Sampler instrument: its longest note
    (to its end, at most ``_CUT_MAX_S``) cut from the other chips' track
    ``src`` — one zone at C4, the sample as it was played.  None where it's
    silent.  Blocking."""
    import struct
    from soniqboom.core.daw import exs, logic, patches
    off, dlen, r, bits, ch, _e = logic._wav_layout(src)
    fb = ch * bits // 8
    best = (0, 0)
    for a, b, k in streamed:
        if k != inst:
            continue
        start = round(a * r / rate)
        span = min(round((b - a) * r / rate), int(_CUT_MAX_S * r), dlen // fb - start)
        if span > best[0]:
            best = (span, start)
    span, start = best
    if span <= 0:
        return None
    with open(src, "rb") as fh:
        fh.seek(off + start * fb)
        pcm = fh.read(span * fb)
    pcm = pcm.rstrip(b"\0")
    pcm = pcm[:len(pcm) - len(pcm) % fb]
    if not pcm:
        return None
    n = len(pcm) // fb
    head = (b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVE" + b"fmt "
            + struct.pack("<IHHIIHH", 16, 1, ch, r, r * fb, fb, bits) + b"data"
            + struct.pack("<I", len(pcm)))
    with open(wav, "wb") as fh:
        fh.write(head + pcm)
    zone = exs.Zone("060", 60, 1, 127, 0, 0, n, max(0, 60 - patches.STRETCH),
                    min(127, 60 + patches.STRETCH), True)
    return exs.build(name, [exs.Sample(f"{name}.wav", "", len(head), n, r, bits, ch,
                                       wav.stat().st_size)], [zone])


async def prepare(exp, track, ref, src: Path, rate: int) -> "export_deep.Deep | None":
    from soniqboom.api import stream as _s
    from soniqboom.core import gme_render
    from soniqboom.core import metadata as _md
    binary = _s._find_renderer(_s.settings.zxtune123_path, "zxtune123")
    if not binary or exp.idx:
        return None                                     # (a VGM file is one tune)

    def read() -> "vgm.Vgm | None":
        if src.stat().st_size > _md._ZXTUNE_FILE_MAX:
            return None
        raw = src.read_bytes()
        if not gme_render.vgm_bytes_need_other_engine(raw[:64 * 1024]):
            return None                                 # (libgme's: its own voices)
        return vgm.read(raw)
    try:
        v = await asyncio.to_thread(read)
    except ValueError as e:
        log.info("export %s: %s — the full mix", exp.id, e)
        return None
    if v is None:
        return None
    chans = vgm.channels(v)
    rest = vgm.others(v)
    if not chans:
        return None                                     # (no chip whose voices are told apart here)
    if not vgm.silenceable(v):
        log.info("export %s: VGM chips that can't be silenced (%s) — the full mix", exp.id,
                 ", ".join(c.label for c in rest if c.name not in vgm._SILENCE))
        return None
    names: "list[str]" = []
    for c in rest:
        if c.label not in names:
            names.append(c.label)
    from soniqboom.api import export_daw
    # (its own renders — a WAV per voice and the rest, as long as the tune —
    # before the project's: room for both, reserved)
    if not await export_daw._room(exp, ref, 2 * (len(chans) + 1)):
        log.info("export %s: not enough free space for the VGM's voices", exp.id)
        return None
    work = exp.work / KEY
    await asyncio.to_thread(lambda: work.mkdir(exist_ok=True))
    ok = False
    try:
        d = _Vgm(exp, ref, v, chans, " and ".join(names), binary)
        got = await d.render_all()
        if got is None or got[0] > _SUM_MAX_DB or got[1] > _WORST_MAX_DB:
            log.info("export %s: VGM voices against the mix %s — the full mix", exp.id,
                     "unreadable" if got is None else f"{got[0]:.1f} dB (worst second {got[1]:.1f} dB)")
            return None
        log.info("export %s: VGM voices against the mix %.1f dB (worst second %.1f dB)",
                 exp.id, got[0], got[1])
        await asyncio.to_thread(d.keep_heard)
        if not d.names:
            return None
        if got[0] > -120:
            d.note = _NOTE_SUM.format(db=-got[0], worst=-got[1])
        if await asyncio.to_thread(vgm.opm_csm, v):
            d.note = (d.note + " " + _NOTE_CSM).strip()
        ver, _lib = await ex._tool_version("zxtune123", binary)
        chips = ", ".join(c.label for c in v.chips)
        d.engine = [("Tracks engine", ex._named("zxtune123", ver)
                     + " — the VGM played once per voice, the other voices' key-ons cleared"
                     + (f"; {d.rest} together on a track of their own" if d.rest else "")),
                    ("Chips", chips)]
        kinds = list(dict.fromkeys(c.name for c in v.chips if c.kind is not None))
        d.fm = f"the {kinds[0]}" if len(kinds) == 1 else f"its chip ({' or '.join(kinds)})"
        ok = True
        return d
    finally:
        if not ok:
            await asyncio.to_thread(shutil.rmtree, work, True)
