# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A tracker module's channel stems cut at its notes: what the DAW session's
tracks hold.

Every channel's stem (a PCM WAV as long as the render) is cut at each of the
channel's note-ons — at the sample of the row's tick, or of a tick shortly
before it where a DAW's place for the row's own isn't sure; a note with no
such place has no cut and stays in the region before it
(``timeline.Grid.tick_at``).  A piece that isn't digital silence is a
*region* of that file — its trailing silence left off — placed at its
tick; played in place, the regions of a channel are its stem, sample for
sample.

The same pieces — but what sounds before a channel's first cut — are the
*zones* of Sampler instruments, one instrument per
channel × module instrument: a zone sits on the note's own key and is picked
by the note's velocity (1 … 127 — pieces that are the same audio share one),
so the MIDI notes keep their pitches and each still plays its own recording.
A key with more than 127 different recordings continues in a second
instrument ("… (part 2)").

``midi_parts`` are the same notes for a MIDI file on its own: real
velocities (the pattern's volume column) and lengths (to the channel's next
note or note-off).

Blocking; stdlib only.
"""
from __future__ import annotations

import bisect
import hashlib
from dataclasses import dataclass, field

from soniqboom.core.daw.logic import AudioTrack, Region
from soniqboom.core.daw.timeline import Grid, Notes

LAYERS = 127                    # velocities 1..127: recordings one key of one instrument holds
DEFAULT_VELOCITY = 100          # a note with no volume in its row


@dataclass(frozen=True)
class Zone:
    key: int
    velocity: int
    start: int                  # first frame in the channel's file
    frames: int


@dataclass
class Part:
    """One MIDI track of the project and its Sampler instrument."""
    name: str
    channel: int
    inst: int
    notes: "list[tuple[int, int, int, int]]" = field(default_factory=list)   # (tick, key, velocity, length)
    zones: "list[Zone]" = field(default_factory=list)


@dataclass
class Kit:
    audio: "list[AudioTrack]" = field(default_factory=list)
    parts: "list[Part]" = field(default_factory=list)
    midi_parts: "list[tuple[str, list[tuple[int, int, int, int]]]]" = field(default_factory=list)
    regions: int = 0
    notes: int = 0
    uncut: int = 0              # notes with no cut of their own (``Grid.tick_at``: no sure place)


def midi_key(note: int) -> int:
    """libopenmpt's note (61: middle C) as a MIDI key (60)."""
    return max(0, min(127, int(note) - 1))


def channel_label(c: int, name: str = "", width: int = 2) -> str:
    name = " ".join(str(name or "").split())
    return f"Ch{c + 1:0{width}d}" + (f" {name}" if name else "")


def _pieces(fh, data_off: int, frame_bytes: int, frames: int, cuts: "list[int]"):
    """``(start, frames kept, digest)`` of each stretch between ``cuts``
    (ascending, the first 0), None for one that is digital silence."""
    out = []
    for i, start in enumerate(cuts):
        end = cuts[i + 1] if i + 1 < len(cuts) else frames
        if end <= start:
            out.append(None)
            continue
        fh.seek(data_off + start * frame_bytes)
        pcm = fh.read((end - start) * frame_bytes).rstrip(b"\0")
        if not pcm:
            out.append(None)
            continue
        kept = -(-len(pcm) // frame_bytes)                   # (whole frames)
        out.append((start, kept, hashlib.blake2b(pcm, digest_size=16).digest()))
    return out


def build(*, grid: Grid, notes: Notes, stems: "dict[int, tuple[int, object, int, int]]",
          channel_names: "list[str]", inst_labels: "list[str]", frames: int,
          per_instrument: bool = False, should_stop=None,
          labels: "list[str] | None" = None, vol_max: int = 64) -> Kit:
    """``stems``: per channel heard ``(file index, open binary file, data
    offset, bytes per frame)`` of its stem (a channel that is silent has
    none: left out everywhere).  ``inst_labels``: "03 Bass" per module
    instrument (0-based index).  ``per_instrument``: an audio track per
    channel × instrument instead of per channel.  ``labels``: the channels'
    whole names ("Voice 1"), instead of "Ch01 <name>".  ``vol_max``: a
    note's ``vol`` at full level (a module's volume column: 64; 127: the
    velocity itself)."""
    kit = Kit()
    cw = max(2, len(str(notes.channels)))

    def label(i: int) -> str:
        return inst_labels[i] if 0 <= i < len(inst_labels) else f"{i + 1:02d}"

    end_tick = grid.end_tick
    for c in range(notes.channels):
        if should_stop is not None and should_stop():
            break
        ons = notes.ons[c]
        cname = (labels[c] if labels is not None and c < len(labels)
                 else channel_label(c, channel_names[c] if c < len(channel_names) else "", cw))
        # the channel's notes, each at its tick (a later note at the same tick replaces the earlier)
        at: "dict[int, tuple[int, object]]" = {}
        # (a row's own tick: the MIDI file's — one note a key of an instrument:
        # two of a chip's drums that share a channel, and a chord a sequence
        # plays on one track, sound together)
        own: "dict[tuple[int, int, int], object]" = {}
        for n in ons:
            cut = grid.tick_at(n.frame)
            if cut is None:                              # (no sure place: it stays in the region before)
                kit.uncut += 1
            else:
                at[cut[0]] = (cut[1], n)
            own[(grid.nominal_tick(n.frame), n.inst, n.note)] = n
        ticks = sorted(at)
        offs = sorted(grid.nominal_tick(f) for f in notes.offs[c])

        stem = stems.get(c)
        if stems and stem is None:
            continue                                     # (a silent channel: left out everywhere)
        # ── the MIDI file's parts: real velocities and lengths, each note on its row's tick ──
        by_inst: "dict[int, list]" = {}
        mkeys = sorted(own)
        later = sorted({t for t, _i, _k in mkeys})
        for tick, inst, key in mkeys:
            n = own[(tick, inst, key)]
            j = bisect.bisect_right(later, tick)
            nxt = later[j] if j < len(later) else end_tick
            oi = bisect.bisect_right(offs, tick)
            off = offs[oi] if oi < len(offs) else nxt
            length = max(1, min(nxt, off) - tick)
            vel = DEFAULT_VELOCITY if n.vol < 0 else max(1, min(127, round(n.vol * 127 / vol_max)))
            by_inst.setdefault(n.inst, []).append((tick, midi_key(n.note), vel, length))
        for i in sorted(by_inst):
            kit.midi_parts.append((f"{cname} - {label(i)}", by_inst[i]))
            kit.notes += len(by_inst[i])

        if stem is None:
            continue
        fidx, fh, data_off, fb = stem
        if not ons:
            # (a channel that sounds without a note read of it — a chip's
            # rhythm channel the others bleed into: its render as one region)
            (whole,) = _pieces(fh, data_off, fb, frames, [0])
            if whole is not None:
                kit.audio.append(AudioTrack(cname, [Region(fidx, 0, 0, whole[1], "")]))
                kit.regions += 1
            continue
        cuts = [at[t][0] for t in ticks]
        lead = not cuts or cuts[0] > 0
        pieces = _pieces(fh, data_off, fb, frames, ([0] if lead else []) + cuts)
        # (what sounds before the channel's first cut — rare — goes with its first note's instrument)
        owners = ([(0, ons[0])] if lead else []) + [(t, at[t][1]) for t in ticks]

        tracks: "dict[int, AudioTrack]" = {}
        parts: "dict[tuple[int, int], Part]" = {}
        layers: "dict[tuple[int, int], dict[bytes, int]]" = {}     # (inst, key) → digest → index
        for k, piece in enumerate(pieces):
            if piece is None:
                continue
            start, kept, digest = piece
            tick, n = owners[k]
            key = midi_key(n.note)
            tkey = n.inst if per_instrument else -1
            trk = tracks.get(tkey)
            if trk is None:
                trk = tracks[tkey] = AudioTrack(f"{cname} - {label(n.inst)}" if per_instrument else cname)
            trk.regions.append(Region(fidx, tick, start, kept, label(n.inst)))
            kit.regions += 1
            if lead and k == 0:
                # (what sounds before the first cut is a region, not a note: a
                # chip voice's idle sound, a module's notes that have no cut)
                continue
            seen = layers.setdefault((n.inst, key), {})
            idx = seen.get(digest)
            new = idx is None
            if new:
                idx = seen[digest] = len(seen)
            pno, vel = divmod(idx, LAYERS)
            part = parts.get((n.inst, pno))
            if part is None:
                part = parts[(n.inst, pno)] = Part(
                    f"{cname} - {label(n.inst)}" + (f" (part {pno + 1})" if pno else ""), c, n.inst)
            if new:
                part.zones.append(Zone(key, vel + 1, start, kept))
            nxt_tick = owners[k + 1][0] if k + 1 < len(owners) else end_tick
            part.notes.append((tick, key, vel + 1, max(1, nxt_tick - tick)))
        kit.audio += [tracks[k] for k in sorted(tracks)]
        kit.parts += [parts[k] for k in sorted(parts)]
    return kit
