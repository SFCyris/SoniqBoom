# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A Game Boy Advance GSF rip whose game plays its music with Nintendo's
MusicPlayer2000 engine ("Sappy", m4a) for a Logic Pro project: an
``export_deep`` family.

zxtune123 plays a GSF by running the game (the ROM, or a multiboot image
in RAM) and has no switch to play one track of it.  ``core/daw/mp2k``
finds the engine's song in the image and runs its tracks: a voice is a
track, or the tracks that share a PSG channel.  A voice alone is a copy of
the rip in which every other track that plays samples has its ``VOL``
arguments 0 and every PSG channel the voice doesn't play is switched off
the outputs (``mp2k.mute``), played by the same zxtune123 with the play's
own command and plan (``stream._render_psf``: ``--loop``, cut at length +
fade and faded, for a rip with a fade tag; else to its length).

Every render here is checked against the play's:

* the rip rewritten as one GSF (``mp2k.standalone``: libraries merged, its
  own tags) renders the play's render byte for byte, or there are no
  tracks;
* the rip with every voice muted (the console's start-up: on Nights a
  click in the first 0.27 s, the same in every render) is taken out of
  each voice, so a voice is silent but for its own notes;
* the voices added up are measured against the play's render minus that
  start-up, over the tune (every ``_STEP``-th frame) and in its worst
  second; past ``_RESIDUAL_MAX_DB`` / ``_WORST_MAX_DB`` there are no
  tracks.  The samples (DirectSound) add up to the mix but for the
  mixer's 8-bit rounding; a PSG note's waveform starts where the engine's code is in the frame when it
  writes the chip, which moves with the mixer's work — measured on
  Nights into Dreams: the tracks −28.8 dB under the mix, worst second
  −20.8 dB; its sample tracks alone, against the mix of them alone,
  −70.7 dB (3 LSB at most).  The rip with every voice muted must be silent
  after its first ``_STARTUP_MAX`` seconds (a track this doesn't mute
  would otherwise be lost from the voices and the measure alike).

The notes are the tracks' own (``mp2k.play``: 24 ticks a quarter, the
engine's tempo counter run per video frame), placed where they sound: the
voices' first sounds against their first notes give zxtune's start-up and
the engine's lag (a sample sounds a frame after the PSG — the mixer fills
the next buffer).  Each track × program is a MIDI track with a Sampler
instrument made from the ROM itself: its DirectSound samples bit for bit
(8-bit PCM, their loops, their rate at key 60 → the root key, a keysplit's
key ranges, a drum kit's key per drum), the PSG voices made (a square of
the voice's duty, the wave voice's table, the noise register).
"""
from __future__ import annotations

import array
import asyncio
import logging
import math
import operator
import os
import shutil
import struct
import sys
from pathlib import Path

from soniqboom.api import export_audio as ex
from soniqboom.api import export_deep

log = logging.getLogger(__name__)

KEY = "gsf"
EXTS = (".gsf", ".minigsf")
SYNTH = "Game Boy Advance's MusicPlayer2000 engine"
_RESIDUAL_MAX_DB = -20.0        # the voices added up must be this close to the mix,
_WORST_MAX_DB = -15.0           # and in every second of it that isn't near silence
_STARTUP_MAX = 1.0              # s: the rip with every voice muted is silent after this
_STEP = 7                       # (the measure reads every 7th frame)
_QUIET_SECOND = 0.01            # (a second under 1 % of the tune's level isn't judged)
_PSG_LEAD = 0.019               # s a PSG note sounds before a sample of the same frame
_OFFSET_MAX = 2.0               # s: a lag past this is no lag (not measured)
_DEFAULT_LAG = (0.0727, 0.0537)  # (sample, PSG): Nights into Dreams' — where none is measured
_FILE_MAX = 64 << 20            # a GSF or library past this isn't read
_WAV_HEAD = 44
_CHUNK = 1 << 16

_NOTE_VOICE = ("A voice is one of the song's tracks — or the tracks that share one of the Game "
               "Boy's PSG channels (they cut one another's notes) — played alone by the same "
               "engine: the rip with the other tracks' volume 0.")
_NOTE_TRACK = ("A voice is one of the song's tracks, played alone by the same engine: the rip "
               "with the other tracks' volume 0.")
_NOTE_EXACT = " Added together the tracks are the full mix."
_NOTE_SUM = (" Added together the tracks are the full mix but for a difference {db:.0f} dB below "
             "it (in its worst second {worst:.0f} dB below)")
_NOTE_WHY_PSG = (": a PSG note's waveform starts where the game's code is when it writes the "
                 "chip, which moves a little with what else plays.")
_NOTE_WHY_DS = (": the engine mixes its samples in 8 bits, and rounds.")
_NOTE_REVERB = " The engine's reverb is in each track, its own."
_NOTE_CLICK = " The console's start-up sound (its first {s:.2f} s) is in no track."
_NOTE_PSG_INST = (" The Sampler instruments of the PSG voices are made from their settings — a "
                  "square of the voice's duty, the wave voice's own table, the noise register — "
                  "without the chip's volume envelope; the noise's pitch isn't the chip's.")


def note_text(psg: bool, db: float, worst: float, reverb: bool, startup: float) -> str:
    """About these files' sentence on the voices: what one is, how close
    they add up to the mix (``db``, ``worst``: the measure, negative)."""
    out = _NOTE_VOICE if psg else _NOTE_TRACK
    if db <= -90:
        out += _NOTE_EXACT
    else:
        out += _NOTE_SUM.format(db=-db, worst=-worst) + (_NOTE_WHY_PSG if psg else _NOTE_WHY_DS)
    if reverb:
        out += _NOTE_REVERB
    if startup > 0:
        out += _NOTE_CLICK.format(s=startup)
    if psg:
        out += _NOTE_PSG_INST
    return out


def claims(track, ext: str) -> bool:
    return ext in EXTS


# ── the rip ─────────────────────────────────────────────────────────────────────

def _libs(folder: Path):
    """A library reader for ``mp2k.load``: the library's name as the rip
    writes it, relative to its folder — its folders as written, its file
    name in any case, or a file of that name beside the rip (as
    ``stream._psf_lib_present`` finds it)."""
    root = folder.resolve()

    def read(name: str) -> bytes:
        rel = name.replace("\\", "/").strip("/")
        sub, _, base = rel.rpartition("/")
        for where in ((folder / sub) if sub else folder, folder):
            try:
                names = os.listdir(where)
            except OSError:
                continue
            for n in names:
                if n.lower() == base.lower():
                    p = (where / n).resolve()
                    if root not in p.parents or not p.is_file():
                        continue
                    if p.stat().st_size > _FILE_MAX:
                        raise ValueError(f"library {name} is too big")
                    return p.read_bytes()
        raise OSError(f"library {name} not found")
    return read


# ── WAV audio as numbers (no numpy in the server) ───────────────────────────────

def _read_pcm(path: Path) -> "tuple[bytes, array.array, bytes]":
    """``(the bytes before the audio, its samples, the bytes after it)`` of a
    16-bit PCM WAV (zxtune123 writes a tag chunk after the audio where it
    plays a rip to its end)."""
    from soniqboom.core.silence import wav_layout
    lay = wav_layout(path)
    if lay is None or lay[0] != 1 or lay[2] != 16:
        raise ValueError(f"{path.name}: not a 16-bit PCM WAV")
    _tag, _ch, _bits, off, length = lay
    raw = path.read_bytes()
    length -= length % 2
    pcm = array.array("h")
    pcm.frombytes(raw[off:off + length])
    if sys.byteorder != "little":
        pcm.byteswap()
    return raw[:off], pcm, raw[off + length:]


def _write_pcm(path: Path, head: bytes, pcm: array.array, tail: bytes = b"") -> None:
    out = array.array("h", pcm)
    if sys.byteorder != "little":
        out.byteswap()
    path.write_bytes(head + out.tobytes() + tail)


def _nonzero_chunks(pcm: array.array):
    """The ``(start, stop)`` sample ranges, ``_CHUNK`` long, holding a
    sample that isn't 0."""
    zero = bytes(2 * _CHUNK)
    raw = pcm.tobytes()
    for a in range(0, len(pcm), _CHUNK):
        b = min(len(pcm), a + _CHUNK)
        if raw[2 * a:2 * b] != zero[:2 * (b - a)]:
            yield a, b


def _minus(pcm: array.array, base: array.array) -> None:
    """``pcm`` −= ``base`` where ``base`` isn't 0, in 16 bits (saturated)."""
    for a, b in _nonzero_chunks(base):
        for i in range(a, min(b, len(pcm))):
            if base[i]:
                v = pcm[i] - base[i]
                pcm[i] = 32767 if v > 32767 else -32768 if v < -32768 else v


def _onset(pcm: array.array) -> "int | None":
    """The first sample that isn't 0 (an index into the interleaved samples)."""
    for a, b in _nonzero_chunks(pcm):
        for i in range(a, b):
            if pcm[i]:
                return i
    return None


def _last(pcm: array.array) -> "int | None":
    """The last sample that isn't 0."""
    end = None
    for a, b in _nonzero_chunks(pcm):
        end = (a, b)
    if end is None:
        return None
    return next(i for i in range(end[1] - 1, end[0] - 1, -1) if pcm[i])


def _db(num: float, den: float) -> float:
    return 10 * math.log10(num / den) if num > 0 and den > 0 else (-200.0 if den > 0 else 0.0)


def _measure(mix: array.array, base: array.array, stems: "list[array.array]",
             channels: int) -> "tuple[float, float]":
    """``(dB, worst second's dB)``: the stems added up against the mix minus
    ``base``, every ``_STEP``-th frame."""
    step = _STEP * channels
    n = min([len(mix)] + [len(s) for s in stems])
    cols = []
    for c in range(channels):
        m = mix[c:n:step]
        b = base[c:n:step]
        m = list(map(operator.sub, m, b))
        tot = [0] * len(m)
        for s in stems:
            tot = list(map(operator.add, tot, s[c:n:step]))
        cols.append((m, list(map(operator.sub, m, tot))))
    per = max(1, 44100 // _STEP)
    secs = []
    e_mix = e_res = 0
    for m, r in cols:
        for i, a in enumerate(range(0, len(m), per)):
            em = sum(map(operator.mul, m[a:a + per], m[a:a + per]))
            er = sum(map(operator.mul, r[a:a + per], r[a:a + per]))
            if i >= len(secs):
                secs.append([0, 0])
            secs[i][0] += em
            secs[i][1] += er
            e_mix += em
            e_res += er
    mean = e_mix / max(1, len(secs))
    judged = [_db(er, em) for em, er in secs if em > _QUIET_SECOND * mean]
    return _db(e_res, e_mix), max(judged) if judged else _db(e_res, e_mix)


# ── instruments ─────────────────────────────────────────────────────────────────

def _label(img, group: int, program: int) -> str:
    from soniqboom.core.daw import mp2k
    v = mp2k.voice(img, group, program)
    if v is None:
        return f"Program {program}"
    if v.kind == mp2k.DRUMS:
        return f"Drum kit {program}"
    if v.kind == mp2k.KEYSPLIT:
        return f"Keysplit {program}"
    if v.psg:
        return f"{mp2k.PSG_NAMES[v.kind]} {program}"
    return f"Sample {program}"


def _wav(pcm: bytes, rate: int) -> bytes:
    return (b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
            + b"data" + struct.pack("<I", len(pcm)) + pcm)


def instrument_files(img, group: int, program: int, name: str,
                     keys: "set[int]") -> "tuple[bytes, bytes, int] | None":
    """``(exs, wav, zones)``: program ``program`` as a Sampler instrument
    whose audio is one mono 16-bit WAV (``<name>.wav``) — its samples one
    after another, bit for bit (a sample's own rate set by the zone's root
    key and fine tune against the file's).  ``keys``: the keys the notes
    play (a sample played at its own rate whatever the key gets a zone per
    key played).  None where no part of it is read (``mp2k.instrument``)."""
    from soniqboom.core.daw import exs, mp2k
    zones = mp2k.instrument(img, group, program) or []
    parts: "dict[tuple, tuple[int, int, float, int | None]]" = {}   # → (start, frames, rate, loop)
    pcm = bytearray()
    rate = None
    out = []                           # (lo, hi, root, fine, part)
    for z in zones:
        if z.sample is not None:
            ident = ("ds", z.sample.addr)
            if ident not in parts:
                body = mp2k.pcm16(z.sample)
                parts[ident] = (len(pcm) // 2, len(body) // 2, z.sample.rate, z.sample.loop)
                pcm += body
            base = z.root
        else:
            made = mp2k.psg_wave(img, z.psg)
            if made is None:
                continue
            ident = ("psg", z.psg)
            if ident not in parts:
                parts[ident] = (len(pcm) // 2, len(made.pcm) // 2, float(made.rate), made.loop)
                pcm += made.pcm
            base = z.root + made.root - 60
        start, frames, r, loop = parts[ident]
        if rate is None:
            rate = max(1000, min(192000, round(r)))
        shift = 12 * math.log2(rate / r)
        if z.fixed and z.lo != z.hi:
            spans = [(k, k, k) for k in sorted(keys) if z.lo <= k <= z.hi]
        else:
            spans = [(z.lo, z.hi, base)]
        for lo, hi, root in spans:
            exact = root + shift
            ri = round(exact)
            if 0 <= ri <= 127:
                out.append((lo, hi, ri, round((ri - exact) * 100), ident))
    if not out or rate is None:
        return None
    wav = _wav(bytes(pcm), rate)
    smp = exs.Sample(f"{name}.wav", "", _WAV_HEAD, len(pcm) // 2, rate, 16, 1, len(wav))
    ez = []
    loops = []
    for lo, hi, ri, fine, ident in out:
        start, frames, _r, loop = parts[ident]
        ez.append(exs.Zone(f"{lo:03d}-{hi:03d}", ri, 0, 127, 0, start, frames,
                           lo if lo != ri else None, hi if hi != ri else None, False))
        loops.append((fine, None if loop is None else (start + loop, start + frames)))
    return _looped(exs.build(name, [smp], ez), loops), wav, len(ez)


def _looped(blob: bytes, zones: "list[tuple[int, tuple[int, int] | None]]") -> bytes:
    """``exs.build``'s instrument with each zone's fine tune (cents) and
    loop (first frame, end) set: the zone's bytes 2 (fine tune), 20…27
    (loop start, end) and 33 bit 0 (loop on) — ConvertWithMoss' EXS24 field
    map, as ``exs`` reads it."""
    out = bytearray(blob)
    i = z = 0
    while i + 84 <= len(out) and z < len(zones):
        typ = out[i + 3] & 0x7F
        size = struct.unpack_from("<I", out, i + 4)[0]
        if typ == 1:
            c = i + 84
            fine, loop = zones[z]
            out[c + 2] = max(-50, min(50, fine)) & 0xFF
            if loop is not None:
                struct.pack_into("<II", out, c + 20, *loop)
                out[c + 33] |= 1
            z += 1
        i += 84 + size
    return bytes(out)


# ── the family ──────────────────────────────────────────────────────────────────

class _Gsf(export_deep.Deep):
    key = KEY
    unit = "voice"
    what = "program"

    def __init__(self, exp, ref, work: Path, img, song, play, groups: "list[list[int]]",
                 files: "list[Path]", lag: "tuple[float, float]") -> None:
        from soniqboom.core.daw import mp2k
        self.exp, self.ref, self.work = exp, ref, work
        self.img, self.song, self.play = img, song, play
        self.groups, self.files, self.lag = groups, files, lag
        self.names = []
        for g in groups:
            chans = mp2k.psg_channels(play, g)
            name = (f"Track {g[0] + 1:02d}" if len(g) == 1
                    else "Tracks " + ", ".join(f"{t + 1:02d}" for t in g))
            if chans:
                name += " (" + ", ".join(mp2k.PSG_NAMES[c] for c in chans) + ")"
            self.names.append(name)
        self.engine: "list[tuple[str, str]]" = []

    async def stem(self, v: int, out: Path, report) -> bool:
        await asyncio.to_thread(os.replace, self.files[v], out)
        report(1.0)
        return True

    def _seconds(self, frame: float, psg: bool) -> float:
        from soniqboom.core.daw import mp2k
        return frame / mp2k.VBLANK_HZ + self.lag[1 if psg else 0]

    async def midi_kit(self, rate: int) -> "dict | None":
        """The tracks' notes as MIDI tracks — one per track and program —
        with a Sampler instrument each made from the ROM, and the MIDI file."""
        from soniqboom.api import export_daw as daw
        from soniqboom.core.daw import logic, mp2k, smf
        img, p = self.img, self.play

        last = self.ref.frames / self.ref.rate

        def build() -> dict:
            parts: "dict[tuple[int, int], list]" = {}
            for n in p.notes:
                if n.etype < 0 or n.velocity <= 0 or not n.length:
                    continue
                if self._seconds(n.frame, mp2k.is_psg(n.etype)) >= last:
                    continue
                parts.setdefault((n.track, n.program), []).append(n)
            found = sorted(parts.items(), key=lambda kv: -len(kv[1]))
            dropped = max(0, len(found) - logic.MAX_MIDI_TRACKS)
            found = sorted(found[:logic.MAX_MIDI_TRACKS])
            psg = any(mp2k.is_psg(n.etype) for _k, ns in found for n in ns)
            out: dict = {"tracks": [], "extra": [], "instruments": 0, "synth": SYNTH,
                         "general": False, "own": True, "tempo": True, "dropped": dropped,
                         "from": ("the ROM's own samples, with their root keys and loops"
                                  + ("; its PSG voices' (square waves, wave and noise) made from "
                                     "their settings, without the chip's volume envelope"
                                     if psg else "")),
                         "made": "its PSG voices'" if psg else "",
                         "notes": sum(len(ns) for _k, ns in found)}
            starts: "dict[int, set[int]]" = {}
            seen: "set[str]" = set()
            for (t, prog), ns in found:
                v = mp2k.voice(img, p.group, prog)
                drums = v is not None and v.kind == mp2k.DRUMS
                name = daw._ascii_name(f"Track {t + 1:02d} {_label(img, p.group, prog)}",
                                       daw._INST_NAME)
                base, k = name, 2
                while name.lower() in seen:
                    name, k = f"{base[:daw._INST_NAME - len(str(k)) - 1].rstrip()} {k}", k + 1
                seen.add(name.lower())
                notes = []
                for n in ns:
                    s = self._seconds(n.frame, mp2k.is_psg(n.etype))
                    if s >= last:
                        continue                         # (past the render's end)
                    end = min(last, self._seconds(mp2k.frame_of_tick(p, n.tick + n.length),
                                                  mp2k.is_psg(n.etype)))
                    tick = max(0, round(s * 1920))
                    key = n.key if drums else n.midi
                    notes.append((tick, key, max(1, min(127, n.velocity)),
                                  max(1, round(end * 1920) - tick)))
                    starts.setdefault(t, set()).add(tick)
                notes.sort()
                out["tracks"].append((name, notes))
                try:
                    got = instrument_files(img, p.group, prog, name, {x[1] for x in notes})
                except (ValueError, struct.error, IndexError) as e:     # (its notes stay)
                    log.info("export %s: no instrument for %s (%s)", self.exp.id, name, e)
                    got = None
                if got is not None:
                    blob, wav, _z = got
                    j = len(out["tracks"])
                    fi, fw = self.work / f"i{j:03d}.exs", self.work / f"i{j:03d}.wav"
                    fi.write_bytes(blob)
                    fw.write_bytes(wav)
                    out["extra"] += [(f"Sampler Instruments/{name}.exs", fi),
                                     (f"Sampler Instruments/Samples/{name}.wav", fw)]
                    out["instruments"] += 1
            out["cuts"] = {v: sorted(set().union(*(starts.get(t, set()) for t in g)))
                           for v, g in enumerate(self.groups)}
            mid = self.work / "song.mid"
            mid.write_bytes(smf.write(mp2k.PPQ, midi_tracks(img, p, self.song, lambda n: self._seconds(
                n.frame, mp2k.is_psg(n.etype)) < last)))
            out["extra"].append((f"{self.exp.base}.mid", mid))
            return out
        got = await asyncio.to_thread(build)
        return got if got["tracks"] else None

    async def close(self) -> None:
        """The voices' renders not taken (a stopped export) go; the
        instruments and the MIDI file stay the ZIP's until the export goes."""
        def rm():
            for f in self.files:
                f.unlink(missing_ok=True)
        await asyncio.to_thread(rm)


def midi_tracks(img, p, song, heard=None) -> "list[list[tuple]]":
    """The song as Standard MIDI File tracks at ``mp2k.PPQ`` a quarter: a
    tempo track (the engine's real tempo: its tempo counter runs per video
    frame, 59.73 a second, not 60 — from tick 0, where the engine's start
    tempo holds until the song's first ``TEMPO``), then a track per song
    track on its own channel — programs, volume, pan, modulation, pitch bend
    and its range, notes (a drum
    kit's at the key that picks the drum, as the MIDI tracks have them).
    ``heard(note)``: is the note in the render (None: every note)."""
    from soniqboom.core.daw import mp2k
    drums = {prog for prog in {n.program for n in p.notes}
             if (v := mp2k.voice(img, p.group, prog)) is not None and v.kind == mp2k.DRUMS}
    def meta(tick: int, per_frame: int) -> tuple:
        bpm = per_frame * mp2k.VBLANK_HZ / 60
        return (tick, 0xFF, 0x51, struct.pack(">I", round(60e6 / bpm))[1:])
    tempo = [(0, 0xFF, 0x03, b"MusicPlayer2000 song")]
    if not any(e.kind == mp2k.TEMPO and e.tick == 0 and e.value for e in p.events):
        tempo.append(meta(0, mp2k.TICK_DIV))            # (the engine's own until a TEMPO)
    for e in p.events:
        if e.kind == mp2k.TEMPO and e.value:
            tempo.append(meta(e.tick, 2 * e.value))
    out = [tempo]
    for t in range(len(song.tracks)):
        ch = t & 15
        evs: "list[tuple]" = [(0, 0xFF, 0x03, f"Track {t + 1:02d}".encode())]
        for e in p.events:
            if e.track != t:
                continue
            if e.kind == mp2k.VOICE:
                evs.append((e.tick, 0xC0 | ch, bytes([e.value & 0x7F])))
            elif e.kind == mp2k.VOL:
                evs.append((e.tick, 0xB0 | ch, bytes([7, e.value & 0x7F])))
            elif e.kind == mp2k.PAN:
                evs.append((e.tick, 0xB0 | ch, bytes([10, e.value & 0x7F])))
            elif e.kind == mp2k.MOD:
                evs.append((e.tick, 0xB0 | ch, bytes([1, e.value & 0x7F])))
            elif e.kind == mp2k.BENDR:                  # (RPN 0: the bend's range, semitones)
                evs += [(e.tick, 0xB0 | ch, bytes([101, 0])), (e.tick, 0xB0 | ch, bytes([100, 0])),
                        (e.tick, 0xB0 | ch, bytes([6, e.value & 0x7F]))]
            elif e.kind == mp2k.BEND:
                b = max(0, min(16383, ((e.value & 0x7F) - 64) * 128 + 8192))
                evs.append((e.tick, 0xE0 | ch, bytes([b & 0x7F, b >> 7])))
        offs = []
        for n in p.notes:
            if n.track != t or n.etype < 0 or n.velocity <= 0 or not n.length:
                continue
            if heard is not None and not heard(n):
                continue
            key = n.key if n.program in drums else n.midi
            evs.append((n.tick, 0x90 | ch, bytes([key, max(1, min(127, n.velocity))])))
            offs.append((n.tick + n.length, 0x80 | ch, bytes([key, 0])))
        out.append(sorted(evs + offs, key=lambda e: (e[0], 0 if e[1] & 0xF0 == 0x80 else 1)))
    return out


async def _render(binary: str, blob: bytes, gsf: Path, out: Path, plan: "tuple[float, float]",
                  report=None, frames: int = 0) -> None:
    """``blob`` (a GSF) rendered into ``out`` as the play renders a GSF
    (``stream._render_psf``)."""
    from soniqboom.api import stream as _s
    total, fade = plan
    loop = ["--loop"] if fade > 0 else []
    cmd = [binary, "--silent", *loop, "--wav", f"filename={out}", str(gsf)]
    watch = None
    try:
        await asyncio.to_thread(gsf.write_bytes, blob)
        await asyncio.to_thread(lambda: out.unlink(missing_ok=True))   # (zxtune won't overwrite)
        if report and frames:
            watch = asyncio.create_task(ex._grow_watch(out, frames * 4, report))
        async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
            if fade > 0:
                cap = int(round(total * 44100)) * 4
                if await _s._run_zxtune_to_cap(cmd, out, cap, kind="PSF", wall_s=600):
                    await asyncio.to_thread(_s._cap_and_fade_wav, out, cap, fade)
            else:
                await _s._await_renderer(cmd, out, timeout=600, kind="PSF", require_audio=False)
    finally:
        if watch:
            watch.cancel()
        await asyncio.to_thread(lambda: gsf.unlink(missing_ok=True))
    if not await asyncio.to_thread(out.is_file):
        raise OSError("zxtune123 rendered nothing")


def _same(a: Path, ref) -> bool:
    """Is the WAV ``a`` the render ``ref``, sample for sample?  Blocking."""
    from soniqboom.api import deep_dsf
    return deep_dsf._same_render(a, ref.wav, ref)


def _lags(play, groups, onsets: "list[int | None]") -> "tuple[float, float]":
    """``(sample, PSG)`` seconds from a note's video frame to its first
    sound: per voice its first sound against its first notes' frame, the
    least of the voices whose first notes are samples / hold a PSG note
    (which sounds first) — the other kind a frame's lag apart where only one
    is measured."""
    from soniqboom.core.daw import mp2k
    got: "dict[bool, list[float]]" = {False: [], True: []}
    for g, at in zip(groups, onsets):
        if at is None:
            continue
        heard = [n for n in play.notes if n.track in g and n.etype >= 0 and n.velocity > 0]
        if not heard:
            continue
        f = min(n.frame for n in heard)
        psg = any(mp2k.is_psg(n.etype) for n in heard if n.frame == f)   # (it sounds first)
        lag = at / 44100 - f / mp2k.VBLANK_HZ
        if 0.0 <= lag <= _OFFSET_MAX:
            got[psg].append(lag)
    ds = min(got[False]) if got[False] else None
    psg = min(got[True]) if got[True] else None
    if ds is None and psg is None:
        return _DEFAULT_LAG
    if ds is None:
        ds = psg + _PSG_LEAD
    if psg is None:
        psg = max(0.0, ds - _PSG_LEAD)
    return ds, psg


async def prepare(exp, track, ref, src: Path, rate: int) -> "export_deep.Deep | None":
    """The rip ready for its voices: None where it isn't an MP2K song this
    reads (another engine, a command it can't follow, no song found), a
    tune other than the first, no zxtune123, or renders that don't line up
    with the play's (logged with the numbers)."""
    from soniqboom.api import stream as _s
    from soniqboom.core.daw import mp2k
    if int(getattr(exp, "idx", 0) or 0) != 0:
        return None
    binary = _s._find_renderer(_s.settings.zxtune123_path, "zxtune123")
    if not binary:
        return None
    if (ref.channels, ref.rate, ref.bits, ref.tag) != (2, 44100, 16, 1):
        return None                                     # (zxtune123's own output, as cached)
    work = exp.work / KEY
    await asyncio.to_thread(lambda: work.mkdir(parents=True, exist_ok=True))

    def read():
        from soniqboom.api import deep_uade
        staged = deep_uade._stage(exp, work, src)
        if staged is None or staged.stat().st_size > _FILE_MAX:
            return None
        img = mp2k.load(staged.read_bytes(), _libs(staged.parent))
        song = mp2k.pick(img)
        if song is None:
            return None
        frames = int((ref.frames / ref.rate + 2) * mp2k.VBLANK_HZ)
        play = mp2k.play(img, song, frames)
        if play.unsupported:
            log.info("export %s: GSF song not followed (%s)", exp.id, play.unsupported)
            return None
        groups = mp2k.voices(play)
        masks = mp2k.pan_masks(img)
        blobs = [mp2k.standalone(img)]
        for keep in [[]] + groups:                      # (every voice muted, then each alone)
            d = mp2k.mute(img, play, set(keep), masks)
            if d is None or not groups:
                log.info("export %s: GSF voices can't be muted apart (pan masks %s)", exp.id,
                         "found" if masks else "not found")
                return None
            blobs.append(mp2k.standalone(img, d))
        return img, song, play, groups, blobs, staged
    try:
        got = await asyncio.to_thread(read)
    except (OSError, ValueError, struct.error, IndexError) as e:
        log.info("export %s: GSF not read (%s)", exp.id, e)
        got = None
    if got is None:
        await asyncio.to_thread(shutil.rmtree, work, True)
        return None
    img, song, play, groups, blobs, staged = got
    plan = await asyncio.to_thread(_s._psf_render_plan, staged)
    outs = [work / "whole.wav", work / "none.wav"] + [work / f"v{i:02d}.wav"
                                                       for i in range(len(groups))]
    ok = False
    try:
        # (side by side; one that fails stops the others)
        async with asyncio.TaskGroup() as tg:
            for b, o in zip(blobs, outs):
                tg.create_task(_render(binary, b, work / f"{o.stem}.gsf", o, plan))
        blobs.clear()                               # (the rewritten rips aren't needed now)
        if not await asyncio.to_thread(_same, outs[0], ref):
            log.info("export %s: the GSF rewritten doesn't render as the play does", exp.id)
            return None

        def line_up():
            _h, mix, _t = _read_pcm(outs[0])
            _h, base, _t = _read_pcm(outs[1])
            last = _last(base)
            startup = 0.0 if last is None else (last // 2 + 1) / 44100
            if startup > _STARTUP_MAX:
                # (the rip with every voice muted still sounds: a track this doesn't mute —
                # a voice type it doesn't read, notes before its first VOL — would be
                # taken out of the voices and the measure alike)
                return None, startup, _db(sum(x * x for x in base[2 * 44100 * int(_STARTUP_MAX)::_STEP]),
                                          sum(x * x for x in mix[2 * 44100 * int(_STARTUP_MAX)::_STEP]))
            stems, onsets = [], []
            for o in outs[2:]:
                head, pcm, tail = _read_pcm(o)
                _minus(pcm, base)
                at = _onset(pcm)
                onsets.append(None if at is None else at // 2)
                _write_pcm(o, head, pcm, tail)
                stems.append(pcm)
            db, worst = _measure(mix, base, stems, 2)
            return (db, worst, onsets), startup, None
        got_, startup, left = await asyncio.to_thread(line_up)
        if got_ is None:
            log.info("export %s: the GSF with every voice muted still sounds after %.1f s "
                     "(%.1f dB against the mix): no voices", exp.id, _STARTUP_MAX, left)
            return None
        db, worst, onsets = got_
        log.info("export %s: GSF voices against the mix %.1f dB (worst second %.1f dB)",
                 exp.id, db, worst)
        if db > _RESIDUAL_MAX_DB or worst > _WORST_MAX_DB:
            return None
        keep = [i for i, at in enumerate(onsets) if at is not None]
        if not keep:
            return None
        lag = _lags(play, groups, onsets)
        d = _Gsf(exp, ref, work, img, song, play, [groups[i] for i in keep],
                 [outs[2 + i] for i in keep], lag)
        psg = any(mp2k.is_psg(n.etype) for n in play.notes)
        d.note = note_text(psg, db, worst, bool(song.reverb & 0x80), startup)
        v, _lib = await ex._tool_version("zxtune123", binary)
        d.engine = [("Tracks engine", ex._named("zxtune123", v)
                     + " — the rip played once per voice, the other tracks' volume 0 and the "
                       "PSG channels the voice doesn't play switched off"),
                    ("Song", f"MusicPlayer2000, {len(song.tracks)} tracks ({song.how})")]
        ok = True
        return d
    finally:
        rm = outs[:2] + ([] if ok else outs[2:])
        await asyncio.to_thread(lambda: [o.unlink(missing_ok=True) for o in rm])
