# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Farbrausch V2 songs (``.v2m``) for a Logic Pro project (``export_deep``).

zxtune123 plays a V2M song and has no switch to play one channel of it.
Its file is the MIDI stream the V2 synthesizer plays (``core/daw/v2m``),
so a channel alone is the song's own file with every other channel's note
velocities 0 — tempo, globals, patches and speech byte for byte — played by
the same zxtune123 the same way (``stream._render_psf``: ``--silent --wav``,
to the song's end).  The notes are the file's own, with their programs,
controllers and pitch bends; each channel and program gets a Sampler
instrument recorded key by key from a V2M of that program alone
(``v2m.sampling_file`` on ``core/daw/patches``' plan), and the song is
saved as a MIDI file in its own tempo.

The channels share the synth's voices and its global effects (reverb,
delay, compressor on the sum): a channel played alone sounds as in the
tune, but its waveform is not the tune's to the sample (``NOTE``)."""
from __future__ import annotations

import asyncio
import logging
import struct
from pathlib import Path

from soniqboom.api.export_deep import Deep

log = logging.getLogger(__name__)

KEY = "v2m"
SYNTH = "V2 synthesizer"            # (the About text says "as the <synth> plays them")
NOTE = ("The V2 synthesizer shares its voices and its reverb, delay and compressor among the "
        "channels: a channel played alone sounds as it does in the tune, as loud (the tracks "
        "together are within 1 dB of the full mix), but its waveform is not the one in the full "
        "mix to the sample, so the tracks don't add up to it exactly.")


def claims(track, ext: str) -> bool:
    return ext == ".v2m"


class V2MDeep(Deep):
    key = KEY
    unit = "channel"
    what = "program"
    note = NOTE

    def __init__(self, exp, ref, song, binary: str, chans: "list[int]"):
        self.exp, self.ref, self.song, self.binary, self.chans = exp, ref, song, binary, chans
        self.work = exp.work / KEY
        self.names = [f"Channel {ch + 1:02d}" for ch in chans]
        self.engine = [("Tracks", "each channel played alone by the same engine: the song's own "
                                  "file with the other channels' notes silenced")]

    async def _render(self, blob: bytes, name: str, out: Path, *, seconds: float,
                      kind: str, report=None) -> None:
        """``blob`` (a V2M) rendered by zxtune123 into ``out`` as the play
        renders a V2M song."""
        from soniqboom.api import export_audio as ex
        from soniqboom.api import stream as _s
        src = self.work / f"{name}.v2m"
        cmd = [self.binary, "--silent", "--wav", f"filename={out}", str(src)]
        watch = None
        try:
            await asyncio.to_thread(src.write_bytes, blob)
            await asyncio.to_thread(lambda: out.unlink(missing_ok=True))   # (zxtune won't overwrite)
            if report:
                watch = asyncio.create_task(ex._grow_watch(out, int(self.ref.frames) * 4, report))
            async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
                await _s._await_renderer(cmd, out, timeout=max(600.0, seconds), kind=kind,
                                         require_audio=False)
        finally:
            if watch:
                watch.cancel()
            await asyncio.to_thread(lambda: src.unlink(missing_ok=True))
        if not await asyncio.to_thread(out.is_file):
            raise RuntimeError(f"zxtune123 rendered nothing of {name}")

    async def stem(self, v: int, out: Path, report) -> bool:
        from soniqboom.core import silence
        from soniqboom.core.daw import v2m
        ch = self.chans[v]
        await self._render(v2m.write(self.song, keep={ch}), f"ch{ch:02d}", out,
                           seconds=self.ref.frames / 44100.0, kind="V2M", report=report)
        report(1.0)
        if await asyncio.to_thread(silence.wav_audible, out) is False:
            await asyncio.to_thread(lambda: out.unlink(missing_ok=True))
            return False
        return True

    async def midi_kit(self, rate: int) -> "dict | None":
        """The song's notes as MIDI tracks — one per channel and program —
        with a Sampler instrument each and the MIDI file, as
        ``export_daw._gm_kit`` makes a game MIDI song's."""
        from soniqboom.api import export_daw as daw
        from soniqboom.core.daw import exs, logic, patches, v2m
        song = self.song

        def read():
            tracks = v2m.midi_tracks(song, v2m.ticks_1920(song))
            found = patches.parts(960, tracks, seconds_per_tick=1.0 / 1920, general=False)
            for p in found:
                p.takes = v2m.align(p.takes, patches.TAIL)   # (on the sampling file's ticks, apart)
                if p.drums:                             # (a V2M's channel 10 is no drum channel)
                    p.drums = False
                    p.name = patches._name(p.channel, p.program, False, False)
            states = {ch: v2m.usual_state(song, ch) for ch in {p.channel for p in found}}
            return found, states
        found, states = await asyncio.to_thread(read)
        if not found:
            return None
        found.sort(key=lambda p: -len(p.notes))
        dropped = max(0, len(found) - logic.MAX_MIDI_TRACKS)
        found = sorted(found[:logic.MAX_MIDI_TRACKS], key=lambda p: (p.channel, p.program))
        out: dict = {"tracks": [], "extra": [], "instruments": 0, "synth": SYNTH,
                     "general": False, "own": True, "tempo": True,
                     "notes": sum(len(p.notes) for p in found), "dropped": dropped}
        # (voice → its channel's note starts, 1/1920 s: the export cuts the
        # channel's track there — ``export_daw._cut_at``)
        out["cuts"] = {v: sorted({n[0] for p in found if p.channel == ch for n in p.notes})
                       for v, ch in enumerate(self.chans)}
        seen: "set[str]" = set()
        budget = daw._GM_SAMPLING_S
        jobs = []
        for i, p in enumerate(found):
            name = daw._ascii_name(p.name, daw._INST_NAME)
            n, base = 2, name
            while name.lower() in seen:
                name, n = f"{base[:daw._INST_NAME - len(str(n)) - 1].rstrip()} {n}", n + 1
            seen.add(name.lower())
            out["tracks"].append((name, p.notes))
            length = p.takes[-1][2] + p.takes[-1][3] + patches.TAIL if p.takes else 0.0
            if not p.takes or length > budget:
                continue                                 # (its notes alone)
            budget -= length
            jobs.append((i, p, name, length))

        done = [0]

        async def record(i, p, name, length) -> "tuple[str, Path, Path] | None":
            wav = self.work / f"{i:03d}.wav"
            try:
                blob = v2m.sampling_file(song, p.channel, p.program,
                                         states[p.channel][p.program], p.takes, patches.TAIL)
                # (one of the exports' render slots each: ``export_audio._export_sem``)
                async with daw.ex._export_sem():
                    await self._render(blob, f"{i:03d}", wav, seconds=length, kind="Instrument")
                done[0] += 1
                if self.progress is not None:
                    self.progress(done[0] / len(jobs))

                def cut():
                    off, dlen, r, bits, ch, _e = logic._wav_layout(wav)
                    fb = ch * bits // 8
                    with open(wav, "rb") as fh:
                        zs = patches.zones(p, fh, off, fb, dlen // fb, r)
                    if not zs:
                        return None
                    smp = exs.Sample(f"{name}.wav", "", off, dlen // fb, r, bits, ch,
                                     wav.stat().st_size)
                    return exs.build(name, [smp], [
                        exs.Zone(f"{z.key:03d}-{z.vel_hi:03d}", z.key, z.vel_lo, z.vel_hi, 0,
                                 z.start, z.frames, z.lo, z.hi, False) for z in zs])
                inst_blob = await asyncio.to_thread(cut)
            except asyncio.CancelledError:
                raise
            except Exception as e:                       # noqa: BLE001 — its notes stay
                log.info("export %s: no instrument for %s (%s)", self.exp.id, name, e)
                inst_blob = None
            if inst_blob is None:
                await asyncio.to_thread(lambda: wav.unlink(missing_ok=True))
                return None
            inst = self.work / f"{i:03d}.exs"
            await asyncio.to_thread(inst.write_bytes, inst_blob)
            return name, inst, wav

        # (the recordings side by side: the exports' render slots bound them)
        for got in await asyncio.gather(*(record(*j) for j in jobs)):
            if got:
                name, inst, wav = got
                out["extra"] += [(f"Sampler Instruments/{name}.exs", inst),
                                 (f"Sampler Instruments/Samples/{name}.wav", wav)]
                out["instruments"] += 1
        mid = self.work / "song.mid"
        try:
            await asyncio.to_thread(lambda: mid.write_bytes(v2m.midi_file(song)))
        except (OSError, ValueError, struct.error) as e:    # (the tracks and instruments stay)
            log.info("export %s: no MIDI file (%s)", self.exp.id, e)
        else:
            out["extra"].append((f"{self.exp.base}.mid", mid))
        return out

    async def close(self) -> None:
        """Nothing to remove: the instruments and the MIDI file under
        ``exp.work`` are the ZIP's until the export goes, and every V2M
        written for a render is removed after it."""


async def prepare(exp, track, ref, src, rate: int) -> "V2MDeep | None":
    """The song ready for its channels: None for a tune other than the
    first (a V2M song is one), no zxtune123, or a file it can't read."""
    from soniqboom.api import stream as _s
    from soniqboom.core.daw import v2m
    if int(getattr(exp, "idx", 0) or 0) != 0:
        return None
    binary = _s._find_renderer(_s.settings.zxtune123_path, "zxtune123")
    if not binary:
        return None
    raw = await asyncio.to_thread(Path(src).read_bytes)
    try:
        song = await asyncio.to_thread(v2m.parse, raw)
    except ValueError as e:
        log.info("export %s: V2M not read (%s)", exp.id, e)
        return None
    chans = [ch for ch, c in enumerate(song.channels) if c.plays()]
    if not chans:
        return None
    d = V2MDeep(exp, ref, song, binary, chans)
    await asyncio.to_thread(d.work.mkdir, parents=True, exist_ok=True)
    return d
