# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A Logic Pro project (``.logicx``) of audio and MIDI tracks, written with
the vendored LogicProFormatWriter (``soniqboom/vendor/logicx``, MIT — a
reverse-engineered writer built on Logic Pro 12.0.1 sessions; projects open
in Logic Pro 12 and later).

``build`` makes the bundle's folder: audio tracks whose regions are
stretches of the project's audio files (several regions may play parts of
one file: a channel's stem, cut at its notes), software-instrument tracks
with one MIDI region each, the tempo map, 4/4 and markers.  Each audio file
is copied into ``Media/Audio Files`` with the waveform overview Logic keeps
in it.  No instrument is loaded on the MIDI tracks unless ``instruments``
names Sampler instruments for them (``add_samplers``;
internal/DAW-EXPORT-RESEARCH.md §11–12).

Region positions are ticks (960 per quarter note) from bar 1.  Blocking,
stdlib only; call from a worker thread.
"""
from __future__ import annotations

import os
import plistlib
import re
import shutil
import struct
import sys
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from soniqboom.core.daw import sampler_seed as _seed
from soniqboom.vendor.logicx import alac as _alac
from soniqboom.vendor.logicx import projectdata as _pd
from soniqboom.vendor.logicx.projectdata import IdGen, ProjectData, Record



def _seed_dir() -> Path:
    """The writer's seed data: beside its code (a source install), else next
    to a frozen app's executable (``<exe>/data/logicx``, or under
    ``Contents/Resources``) — like ``game_titles._find_bundled_dir``."""
    own = Path(_pd.__file__).resolve().parent / "data"
    if own.is_dir():
        return own
    exe_dir = Path(sys.executable).resolve().parent
    for cand in (exe_dir / "data" / "logicx", exe_dir.parent / "Resources" / "data" / "logicx"):
        if cand.is_dir():
            return cand
    return own


_pd._SEED_DIR = _seed_dir()

MAX_TRACKS = 240                # (an arrange position is one byte in a region's placement)
MAX_MIDI_TRACKS = 64            # software-instrument strips the writer's base holds
MAX_REGIONS = 12000             # audio regions a project is given: each is a file of its own
RATES = tuple(ProjectData.SR_GNOS)          # the project rates the writer knows: 44100, 48000
_OVERVIEW_BIN = 256             # frames per overview value pair


class TooManyTracks(ValueError):
    pass


class Stopped(Exception):
    """``build`` was told to stop (``should_stop``)."""


@dataclass(frozen=True)
class AudioFile:
    name: str                   # its name in Media/Audio Files (ASCII, unique; ".wav" or ".caf")
    path: Path                  # a PCM WAV of 16 or 24 bits — or an Apple Lossless ".caf" of one
    frames: int
    rate: int
    bits: int
    channels: int

    @property
    def lossless(self) -> bool:
        """An Apple Lossless file in a CAF container (copied as it is)."""
        return self.name.lower().endswith(".caf")


@dataclass(frozen=True)
class Region:
    file: int                   # index into the files
    tick: int
    start: int                  # first frame of the file it plays
    frames: int
    name: str = ""


@dataclass
class AudioTrack:
    name: str
    regions: "list[Region]" = field(default_factory=list)


@dataclass
class MidiTrack:
    name: str
    notes: "list[tuple[int, int, int, int]]" = field(default_factory=list)   # (tick, key, velocity, length)


def _ascii(s: str, limit: int) -> str:
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", str(s or ""))
    s = s.encode("ascii", "replace").decode("ascii").replace("?", "_")
    return re.sub(r"\s+", " ", s).strip()[:limit].strip() or "-"


def _u32(b, o: int) -> int:
    return struct.unpack_from("<I", b, o)[0]


# ── audio files: the copy in the bundle, with Logic's overview chunk ─────────

def _wav_layout(path: Path) -> "tuple[int, int, int, int, int, int]":
    """``(data offset, data bytes, rate, bits, channels, riff end)`` of a PCM WAV."""
    with open(path, "rb") as fh:
        head = fh.read(12)
        if head[:4] != b"RIFF" or head[8:12] != b"WAVE":
            raise ValueError(f"not a WAV: {path.name}")
        fmt = None
        at = 12
        while True:
            h = fh.read(8)
            if len(h) < 8:
                raise ValueError(f"no audio in {path.name}")
            cid, size = h[:4], _u32(h, 4)
            if cid == b"fmt ":
                raw = fh.read(min(size, 40))
                fmt = list(struct.unpack_from("<HHIIHH", raw))
                if fmt[0] == 0xFFFE and len(raw) >= 26:      # (WAVE_FORMAT_EXTENSIBLE: its sub-format)
                    fmt[0] = struct.unpack_from("<H", raw, 24)[0]
                fh.seek(at + 8 + size + (size & 1))
            elif cid == b"data":
                if fmt is None or fmt[0] != 1 or fmt[5] not in (16, 24):
                    raise ValueError(f"not 16 / 24-bit PCM: {path.name}")
                return at + 8, size, fmt[2], fmt[5], fmt[1], at + 8 + size + (size & 1)
            else:
                fh.seek(at + 8 + size + (size & 1))
            at += 8 + size + (size & 1)


def _overview(fh, data_off: int, frames: int, bits: int, channels: int) -> bytes:
    """Logic's ``LGWV`` chunk body after its frame count and checksum: a
    signed-byte ``(min, max)`` of every 256 frames (all channels together)."""
    import array
    bps = bits // 8
    step = _OVERVIEW_BIN * channels              # samples per value pair
    out = bytearray()
    fh.seek(data_off)
    left = frames * channels
    while left > 0:
        n = min(4096 * step, left)
        raw = fh.read(n * bps)
        if len(raw) < n * bps:
            raw = raw + bytes(n * bps - len(raw))
        if bps == 2:
            a = array.array("h")
            a.frombytes(raw)
            if sys.byteorder == "big":
                a.byteswap()
            shift = 8
        else:
            # (a 24-bit sample as the top three bytes of an int32: its value × 256)
            buf = bytearray(n * 4)
            buf[1::4], buf[2::4], buf[3::4] = raw[0::3], raw[1::3], raw[2::3]
            a = array.array("i")
            a.frombytes(bytes(buf))
            if sys.byteorder == "big":
                a.byteswap()
            shift = 24
        div = 1 << shift
        for b0 in range(0, n, step):
            sl = a[b0:b0 + step]
            mn, mx = min(sl), max(sl)
            # (truncated toward zero, as Logic's own overviews are)
            out += struct.pack("<bb", max(-128, min(127, int(mn / div))),
                               max(-128, min(127, int(mx / div))))
        left -= n
    return bytes(out)


def _copy_with_overview(src: AudioFile, dst: Path, should_stop=None, *, start: int = 0,
                        frames: "int | None" = None, layout=None) -> int:
    """``src``'s file — or ``frames`` frames of it from frame ``start`` — into
    ``dst`` with an ``LGWV`` chunk at its end (so Logic doesn't rewrite it
    when the project opens); its size in bytes."""
    data_off, data_len, rate, bits, channels, _end = layout or _wav_layout(src.path)
    have = data_len // (channels * bits // 8)
    if frames is None:
        frames = have - start
    if start < 0 or frames < 1 or start + frames > have:
        raise ValueError(f"no such part of {src.path.name}: {start} + {frames} of {have}")
    data_off += start * (channels * bits // 8)
    data_len = frames * (channels * bits // 8)
    with open(src.path, "rb") as fh:
        fh.seek(data_off)
        peaks_at = fh.tell()
        with open(dst, "wb") as out:
            block = channels * bits // 8
            fmt = struct.pack("<HHIIHH", 1, channels, rate, rate * block, block, bits)
            bins = (frames + _OVERVIEW_BIN - 1) // _OVERVIEW_BIN
            lgwv_len = 8 + 2 * bins
            riff = 4 + (8 + 16) + (8 + data_len + (data_len & 1)) + (8 + lgwv_len)
            out.write(b"RIFF" + struct.pack("<I", riff) + b"WAVE" + b"fmt " + struct.pack("<I", 16)
                      + fmt + b"data" + struct.pack("<I", data_len))
            left = data_len
            while left > 0:
                if should_stop is not None and should_stop():
                    raise Stopped()
                chunk = fh.read(min(1 << 20, left))
                if not chunk:
                    raise ValueError(f"short audio file: {src.path.name}")
                out.write(chunk)
                left -= len(chunk)
            if data_len & 1:
                out.write(b"\0")
            peaks = _overview(fh, peaks_at, frames, bits, channels)
            # (the value Logic writes for the format where the writer knows it;
            # otherwise Logic makes the overview again — the size stays)
            check = _pd._LGWV_FMT_CHECKSUM.get((rate, channels, bits))
            if check is None:
                check = zlib.crc32(peaks) & 0xFFFFFFFF
            out.write(b"LGWV" + struct.pack("<III", lgwv_len, frames, check) + peaks)
            return out.tell()


# ── the project ─────────────────────────────────────────────────────────────

def _tracks(pd: ProjectData, n_audio: int, n_midi: int, seed) -> "tuple[dict, dict, int]":
    """Make the tracks; ``({audio ordinal: arrange position}, {midi ordinal:
    (arrange position, channel)}, tracks added to the base's)``."""
    ids = IdGen(seed)
    if n_midi == 0:
        have = _pd._audio_track_count(pd)
        for _ in range(max(0, n_audio - have)):
            _pd.activate_audio_track(pd, ids=ids, drummer=True)
        return ({k: k for k in range(1, n_audio + 1)}, {}, max(0, n_audio - have))
    infra = _pd._baked_infra()
    add_a, add_m = max(0, n_audio - 1), max(0, n_midi - 1)
    _pd._grow_pool_if_needed(pd, add_a + add_m, ids)
    _pd.synthesize_av_tracks(pd, instruments=add_m, audio=add_a,
                             inst_infra=infra["instrument_infra"] if add_m else None,
                             audio_infra=infra["audio_infra"] if add_a else None,
                             ids=ids, drummer=True, stereo=True)
    return (_pd._audio_track_arrange_positions(pd), _pd._instrument_arrange_positions(pd),
            add_a + add_m)


def _strip(pd: ProjectData, iv: Record) -> "Record | None":
    """A channel's strip (``OCuA``): the one whose UUID — its last 16 bytes
    in schema 6, after any insert array — is the channel's."""
    u = _pd._ivne_uuid(iv.raw)
    return next((r for r in pd.records if r.tag == b"OCuA" and len(r.raw) >= 0xCD
                 and r.raw[-16:] == u), None)


def _track_channels(pd: ProjectData, instrument: bool) -> "list[int]":
    """The environment channels of the audio (or the software-instrument)
    tracks, in the order ``build`` gives them their tracks."""
    out = []
    for r in pd.records:
        if r.tag == b"karT" and len(r.raw) == 93 and _u32(r.raw, 0x08) == 0x040000:
            ch = _u32(r.raw, _pd.KART_CHAN)
            if ch == _pd.KART_MASTER_CHAN:
                continue
            iv = next((x for x in pd.records if x.tag == b"ivnE" and _u32(x.raw, 0x08) == ch), None)
            oc = _strip(pd, iv) if iv is not None else None
            if oc is not None and (oc.raw[0x70:0x72] == _pd.INST_OCUA_CFG) == instrument:
                out.append(ch)
    return out if instrument else sorted(out)


def _name_tracks(pd: ProjectData, audio: "list[AudioTrack]", midi: "list[MidiTrack]") -> None:
    """Every track's name, by its channel (the base's own tracks too).  Last:
    a name resizes its record."""
    for group, tracks in ((_track_channels(pd, False), audio), (_track_channels(pd, True), midi)):
        for ch, t in zip(group, tracks):
            iv = next(r for r in pd.records if r.tag == b"ivnE" and _u32(r.raw, 0x08) == ch)
            iv.raw = _pd._set_ivne_name(iv.raw, _ascii(t.name, 60))


def _shots(files: "list[AudioFile]", audio: "list[AudioTrack]"):
    """Every region as a file of its own: ``(files, audio, cuts)`` — ``cuts``
    per new file ``(source file, first frame)``.  A region that is a whole
    file, the file's only one, keeps that file; any other is cut out of its
    file ("Ch01 0001.wav" …).

    Logic takes a project whose every audio file has ONE region, the whole
    file, placed once (what the format's writer was checked with).  Several
    regions cut from one file — as Logic itself writes them — it drops when
    a project made here opens (Logic Pro 13.0, 2026-12-04): the tracks come
    up empty."""
    uses: "dict[int, int]" = {}
    for t in audio:
        for r in t.regions:
            uses[r.file] = uses.get(r.file, 0) + 1
    out_files: "list[AudioFile]" = []
    cuts: "list[tuple[AudioFile, int]]" = []
    count: "dict[int, int]" = {}
    names = {f.name.lower() for f in files}
    out_audio = []
    for t in audio:
        regions = []
        for r in t.regions:
            f = files[r.file]
            if uses[r.file] == 1 and r.start == 0 and r.frames == f.frames:
                name = f.name
            else:
                if f.lossless:
                    raise ValueError(f"{f.name}: a part of an Apple Lossless file can't be cut out")
                stem = f.name[:-4]
                while True:
                    count[r.file] = n = count.get(r.file, 0) + 1
                    name = f"{stem} {n:04d}.wav"
                    if name.lower() not in names:
                        break
                names.add(name.lower())
            out_files.append(AudioFile(name, f.path, r.frames, f.rate, f.bits, f.channels))
            cuts.append((f, r.start))
            regions.append(Region(len(out_files) - 1, r.tick, 0, r.frames, r.name))
        out_audio.append(AudioTrack(t.name, regions))
    return out_files, out_audio, cuts


def _place_audio(pd: ProjectData, files: "list[AudioFile]", sizes: "list[int]",
                 audio: "list[AudioTrack]", apos: dict) -> None:
    """The audio files and their regions: per file its ``lFuA``, its one
    region (the whole file) and that region's placement on a track."""
    arp = _pd._baked_infra()["audio_region_proto"]
    proto = {tag: bytes(raw) for tag, raw in arp["group"]}
    proto_ev = bytes(arp["event"])
    cls = ProjectData
    placed: "dict[int, tuple[int, Region]]" = {}
    for ti, t in enumerate(audio, start=1):
        for r in t.regions:
            if r.file in placed or r.start != 0 or r.frames != files[r.file].frames:
                raise ValueError(f"{files[r.file].name}: not one region of the whole file")
            placed[r.file] = (apos[ti], r)
    clones, events = [], []
    for i, f in enumerate(files):
        # (written as a WAV's reference; an Apple Lossless file's is that with the
        # writer's six changes — its size field is then the decoded audio's)
        wav_name = f.name[:-4] + ".wav" if f.lossless else f.name
        lf = bytearray(cls._set_lfua_filename(proto[b"lFuA"], wav_name))
        struct.pack_into("<I", lf, 0x08, i * 0x40000)
        cls._patch_lfua_evaw(lf, frames=f.frames, rate=f.rate, bits=f.bits, channels=f.channels,
                             file_size=sizes[i])
        cls._set_lfua_relpath(lf)
        clones.append(Record(b"lFuA", _alac.wav_lfua_to_caf(bytes(lf)) if f.lossless
                             else bytes(lf)))
        pos, r = placed.get(i, (None, None))
        b = bytearray(proto[b"gRuA"])
        struct.pack_into("<I", b, 0x08, i * 0x40000)
        u = cls.GRUA_UUID_OFF
        b[u:u + 16] = os.urandom(4) + b[u + 4:u + 8] + os.urandom(8)
        struct.pack_into("<I", b, 0x24 + cls.GRUA_SAMPLELEN_OFF, f.frames)
        name = _ascii((r.name if r is not None and r.name else "") or Path(f.name).stem, 30)
        clones.append(Record(b"gRuA", cls._patch_grua_name(bytes(b), name)))
        if r is None:
            continue
        ev = bytearray(proto_ev)
        struct.pack_into("<I", ev, cls.PLACEMENT_POS_OFF, cls.AUDIO_REGION_ORIGIN + r.tick)
        ev[cls.PLACEMENT_TRACK_OFF] = pos
        struct.pack_into("<I", ev, cls.PLACEMENT_LINK_OFF, i * 4)
        events.append((r.tick, pos, bytes(ev)))
    ins = next((j for j, r in enumerate(pd.records) if r.tag == b"Styl"),
               next((j for j, r in enumerate(pd.records) if r.tag == b"OgnS"), len(pd.records)))
    pd.records[ins:ins] = clones
    qi = cls._arrange_audio_evsq(pd.records)
    if qi is None:
        raise ValueError("the project base has no arrange sequence")
    raw = pd.records[qi].raw
    body = raw[_pd.REC_HEADER_SIZE:_pd.REC_HEADER_SIZE + _u32(raw, _pd.REC_SIZE_OFF)]
    if cls._first_audio_event_off(body) is not None:
        raise ValueError("the project base already holds audio regions")
    # (in the files' order — track by track, each in time order — as the
    # format's writer puts them and the one project seen in Logic had them)
    new = b"".join(e for _t, _p, e in events) + bytes(body)
    head = bytearray(raw[:_pd.REC_HEADER_SIZE])
    struct.pack_into("<I", head, _pd.REC_SIZE_OFF, len(new))
    pd.records[qi].raw = bytes(head) + new
    pd.records = [r for r in pd.records
                  if not (r.tag == b"MneG" and _u32(r.raw, 8) >= 0x40000)]


# ── a Sampler on a MIDI track ───────────────────────────────────────────────
# What it rests on, read in Logic's own files (lx2-sampler, 2026-12-05):
# * an insert is a ``UCuA`` record keyed (owning strip, slot), and its strip's
#   ``OCuA`` has an occupancy array (a u32 per slot) at payload +0x84;
# * each ``UCuA`` directly FOLLOWS its strip's ``OCuA``, and carries an
#   instance id of its own — a Sampler record placed elsewhere, or with a
#   copied id, leaves the Instrument slot empty;
# * the Sampler stores only the instrument's FILE NAME; Logic finds it in its
#   Sampler Instruments folders and in the project's own
#   ``Media/Sampler Instruments`` (its audio beside it) — not beside the
#   project.
# Checked in Logic Pro 13.0 by what it READS when a project made here opens:
# every instrument and every sample file of the Instruments projects of a
# game MIDI song (13 / 13), a KLM song (9 / 9), a SID (3 / 3) and a tracker
# module (16 instruments, 4 samples).  The Instrument slots themselves have
# not been looked at, nor the tracks heard; Logic 12 is untried.

SAMPLER_NAME_MAX = _seed.SAMPLER_NAME_FIELD - 1     # bytes of an instrument file name
_SAMPLER_FLAG_IVNE = 0x74             # ivnE: 1 on the channel of a strip with an instrument
_SAMPLER_CFG_IVNE = 0xB8              # ivnE u16: 0x1222 → 0x11f7 when Logic loaded the Sampler
REC_HEADER = _pd.REC_HEADER_SIZE


def _sampler_seed() -> "list[bytes]":
    import base64
    blob = zlib.decompress(base64.b64decode("".join(_seed.SEED)))
    out, at = [], 0
    while at < len(blob):
        n = _u32(blob, at)
        out.append(blob[at + 4:at + 4 + n])
        at += 4 + n
    return out


def _grow_strip(raw: bytes, slots: "tuple[int, ...]", stereo: bool = True) -> bytes:
    """An instrument strip (schema 6, no inserts yet) with ``slots`` taken,
    as Logic left the donor's: the occupancy array — as long as Logic makes
    it: 9 for slots 2, 7, 8; 4 for slot 2 alone (its own strips with
    Klopfgeist alone) — and (``stereo``) set to stereo, the Sampler's output."""
    p = bytearray(raw[REC_HEADER:])
    if len(p) != 169:
        raise ValueError(f"the strip has inserts already ({len(p)} bytes)")
    n = max(slots) + (1 if len(slots) > 1 else 2)
    p[0x84:0x84] = struct.pack(f"<{n}I", *[1 if i in slots else 0 for i in range(n)])
    p[0x1A] = n                       # the array's length
    p[0x2A] = 3                       # (Logic's value on its instrument strips, schema 6)
    if stereo:
        p[0x4E] |= 0x04               # stereo …
        p[0x50] |= 0x08
        p[0x56] = 1
        p[0x7B] = 2                   # … two channels
    out = bytearray(raw[:REC_HEADER]) + p
    struct.pack_into("<I", out, _pd.REC_SIZE_OFF, len(p))
    return bytes(out)


def _sampler_record(tpl: bytes, strip: int, version: int, exs_name: str, uuid: bytes) -> bytes:
    b = bytearray(tpl)
    struct.pack_into("<H", b, 4, version)
    struct.pack_into("<I", b, 0x0C, strip << 16)
    if _u32(b, REC_HEADER + 4) & 0xFFFF == 1:          # (the Sampler itself: its instrument)
        nm = exs_name.encode("utf-8")
        for o in _seed.SAMPLER_NAME_OFFS:
            b[o:o + _seed.SAMPLER_NAME_FIELD] = nm + b"\0" * (_seed.SAMPLER_NAME_FIELD - len(nm))
    b[-16:] = uuid
    return bytes(b)


def add_samplers(pd: ProjectData, instruments: "dict[int, str]", *, smart: bool = True,
                 flags: bool = True, ids=None) -> None:
    """A Sampler loaded with an instrument on MIDI tracks: ``instruments`` is
    ``{MIDI track (1-based): instrument file name}`` (``"Bass.exs"``, at most
    ``SAMPLER_NAME_MAX`` bytes; only ASCII names seen in Logic's files).
    ``smart``: with the Smart Controls records Logic adds with a Sampler;
    ``flags``: with the channel's byte and word and the strip's stereo bytes
    as Logic left them.  Every entry is checked before anything changes
    (``ValueError``)."""
    seed = _sampler_seed()
    if not smart:
        seed = seed[:1]
    slots = tuple(_seed.SAMPLER_SLOTS[:len(seed)])
    have = [r for r in pd.records if r.tag == b"UCuA"]
    version = struct.unpack_from("<H", have[0].raw, 4)[0] if have else 4
    if version != 4:
        raise ValueError(f"insert records of schema {version}: the seed is schema 4 (the writer's)")
    # (a minted instance id in the shape of the file's own: its time-mid/hi words)
    era = bytes(have[0].raw[-12:-8]) if have else b"\x5d\x66\x11\xf1"
    ids = ids or IdGen()
    chans = _track_channels(pd, True)
    todo = []
    for k, exs_name in sorted(instruments.items()):
        if not 1 <= k <= len(chans):
            raise ValueError(f"no MIDI track {k}")
        if not exs_name or len(exs_name.encode("utf-8")) > SAMPLER_NAME_MAX or "/" in exs_name:
            raise ValueError(f"not an instrument file name a Sampler holds: {exs_name!r}")
        iv = next(r for r in pd.records if r.tag == b"ivnE" and _u32(r.raw, 0x08) == chans[k - 1])
        oc = _strip(pd, iv)
        if oc is None:
            raise ValueError(f"MIDI track {k} has no channel strip")
        at = next(i for i, r in enumerate(pd.records) if r is oc) + 1
        if len(oc.raw) != REC_HEADER + 169 or (at < len(pd.records) and pd.records[at].tag == b"UCuA"):
            raise ValueError(f"MIDI track {k}'s strip has inserts already")
        todo.append((iv, oc, exs_name))
    for iv, oc, exs_name in todo:
        strip = _u32(oc.raw, 0x0C) >> 16
        oc.raw = _grow_strip(oc.raw, slots, stereo=flags)
        if flags:
            x = bytearray(iv.raw)
            x[_SAMPLER_FLAG_IVNE] = 1
            struct.pack_into("<H", x, _SAMPLER_CFG_IVNE, 0x11F7)
            iv.raw = bytes(x)
        # (right after the strip: where Logic writes a strip's inserts)
        at = next(i for i, r in enumerate(pd.records) if r is oc) + 1
        pd.records[at:at] = [Record(b"UCuA", _sampler_record(t, strip, version, exs_name,
                                                             ids.time_low() + era + _node(ids)))
                             for t in seed]


def _node(ids) -> bytes:
    """A UUID's last 8 bytes, with the RFC 4122 variant bits Logic's own have."""
    n = bytearray(ids.node())
    n[0] = (n[0] & 0x3F) | 0x80
    return bytes(n)


def build(out: Path, *, rate: int, files: "list[AudioFile]", audio: "list[AudioTrack]",
          midi: "list[MidiTrack]" = (), tempos: "list[tuple[int, float]]" = (),
          markers: "list[tuple[int, str]]" = (), seed=None,
          should_stop=None, instruments: "dict[int, str] | None" = None,
          ) -> "list[tuple[str, Path]]":
    """Write the project into folder ``out`` (named ``….logicx``; it must not
    exist).  ``tempos``: ``(tick, BPM)``, the first at tick 0.  Answers the
    bundle's files as ``(path inside the bundle, file)``.  ``should_stop()``
    true: ``Stopped`` (the caller removes ``out``).  More tracks than a
    project holds: ``TooManyTracks`` (``MAX_TRACKS`` in all,
    ``MAX_MIDI_TRACKS`` of them MIDI).  ``instruments``: ``{MIDI track
    (1-based): Sampler instrument file name}`` — a Sampler loaded with it on
    those tracks (``add_samplers``)."""
    out = Path(out)
    midi = list(midi)
    if rate not in RATES:
        raise ValueError(f"a Logic project at {rate} Hz can't be written")
    if not audio and not midi:
        raise ValueError("no tracks")
    if instruments and not midi:
        raise ValueError("instruments for no MIDI track")
    if len(audio) + len(midi) > MAX_TRACKS or len(midi) > MAX_MIDI_TRACKS:
        raise TooManyTracks(f"{len(audio)} audio and {len(midi)} MIDI tracks")
    if sum(len(t.regions) for t in audio) > MAX_REGIONS:
        raise TooManyTracks(f"{sum(len(t.regions) for t in audio)} audio regions")
    for f in files:
        if f.rate != rate:
            raise ValueError(f"{f.name}: {f.rate} Hz in a {rate} Hz project")
    n_audio = max(1, len(audio))            # (the base's own audio track stays, empty, with none)
    seed_name = (_pd._audio_seed_for(n_audio) if not midi else "mixed_base")
    pd, base_files = _pd._resolve_base(None, seed_name)
    apos, ipos, added = _tracks(pd, n_audio, len(midi), seed)

    # every region a file of its own (``_shots``)
    files, audio, cuts = _shots(files, audio)
    media = out / "Media" / "Audio Files"
    media.mkdir(parents=True)
    sizes = []
    layouts: dict = {}
    for f, (src, start) in zip(files, cuts):
        if should_stop is not None and should_stop():
            raise Stopped()
        if f.lossless:
            shutil.copyfile(f.path, media / f.name)
            sizes.append((media / f.name).stat().st_size)
        else:
            lay = layouts.get(src.path)
            if lay is None:
                lay = layouts[src.path] = _wav_layout(src.path)
            sizes.append(_copy_with_overview(f, media / f.name, should_stop, start=start,
                                             frames=f.frames, layout=lay))
    if files and any(t.regions for t in audio):
        _place_audio(pd, files, sizes, audio, apos)
    if midi:
        specs = [(k, sorted(t.notes), 0, _ascii(t.name, 30)) for k, t in enumerate(midi, start=1)
                 if t.notes]
        if specs:
            _pd.synthesize_midi_regions(pd, specs, prototype=_pd._baked_infra()["midi_region_proto"])
    if midi:
        _name_tracks(pd, audio or [AudioTrack("Audio 1")], midi)
        if instruments:
            add_samplers(pd, instruments,
                         ids=IdGen(None if seed is None else f"{seed} samplers"))
    else:
        for k, t in enumerate(audio, start=1):
            _pd.set_track_stereo(pd, k, True)
        for k, t in enumerate(audio, start=1):          # (names last: they resize records)
            _pd.set_track_name(pd, k, _ascii(t.name, 60))
    pd.set_project_sample_rate(rate)
    tempos = list(tempos) or [(0, 120.0)]
    pd.set_tempo_map([(int(t), float(b)) for t, b in tempos], ppq=960)
    pd.set_meter_map([(0, 4, 4)], ppq=960)
    if markers:
        pd.set_markers([(int(t), _ascii(txt, 60)) for t, txt in markers], ppq=960)
    data = pd.serialize()
    if ProjectData.parse(data).serialize() != data:
        raise RuntimeError("the project's data doesn't read back")
    alt = out / "Alternatives" / "000"
    alt.mkdir(parents=True)
    (alt / "ProjectData").write_bytes(data)
    md = plistlib.loads(base_files["Alternatives/000/MetaData.plist"])
    md["AudioFiles"] = [f"Audio Files/{f.name}" for f in files]
    md["NumberOfTracks"] = int(md.get("NumberOfTracks", 1)) + int(added)
    md["SampleRate"] = int(rate)
    md["BeatsPerMinute"] = float(tempos[0][1])
    (alt / "MetaData.plist").write_bytes(plistlib.dumps(md, fmt=plistlib.FMT_BINARY))
    pi = base_files.get("Resources/ProjectInformation.plist")
    if pi:
        (out / "Resources").mkdir(parents=True, exist_ok=True)
        (out / "Resources" / "ProjectInformation.plist").write_bytes(pi)
    return sorted((str(p.relative_to(out)).replace(os.sep, "/"), p)
                  for p in out.rglob("*") if p.is_file())
