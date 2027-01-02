# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Delta Packer modules: packed Delta Music 2.0 songs.

A Delta Packer module (``.dp``, from demos — Tronic's) holds a Delta Music
2.0 song without the player code a Delta Music 2.0 module starts with, its
tables cut to what the song uses.  uade plays it with its own player for the
format ("Tronic": ``dp``, ``trc``, ``tro``, ``tronic``) — the packer's replayer,
the sound SoniqBoom serves — but that player reports the song's end as its
last block starts, ~1.5–2 s early.  ``to_dm2`` rebuilds the Delta Music 2.0
module the packed one came from, so ``dm2_length`` can step its sequencer to
the true end (where every voice starts its track list over); the render is
then run with the player's own end ignored and stopped there
(``uade_formats.player_args``, ``stream._render_uade_tune``) — as for a Delta
Music 2.0 module.  The rebuilt module is never played: uade's Delta Music 2.0
player runs the module's own player code, which a packed module doesn't have.

``identify`` and ``to_dm2`` are a port of NostalgicPlayer's Delta Packer
converter (``Source/Agents/ModuleConverters/ModuleConverter/Formats/
DeltaPackerFormat.cs``, v3.6.0, by Oliver Ickler), with its ``StreamHelper``
reading rules: a copy past the end of the file is cut short (``CopyData``),
a waveform is filled up with zeros to 256 bytes (``CopyDataForceLength``):

    MIT License

    Copyright (c) 2023 Thomas Neumann

    Permission is hereby granted, free of charge, to any person obtaining a
    copy of this software and associated documentation files (the "Software"),
    to deal in the Software without restriction, including without limitation
    the rights to use, copy, modify, merge, publish, distribute, sublicense,
    and/or sell copies of the Software, and to permit persons to whom the
    Software is furnished to do so, subject to the following conditions:

    The above copyright notice and this permission notice shall be included in
    all copies or substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
    IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
    FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
    AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
    LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
    OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
    THE SOFTWARE.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass

FORMAT_NAME = "Delta Packer"
# Delta Music 2.0's layout (``dm2_length``): the player code up to the start
# speed at 0xBBB and the ".FNL" mark at 0xBC6; 64 arpeggio tables of 16 bytes;
# 128 instrument offsets; waveforms of 256 bytes.
_SPEED_AT = 0xBBB
_MARK_AT = 0xBC6
_START_SPEED = 5          # (the packed module has none: the packer's player's, and
                          # 100 of the 114 Delta Music 2.0 modules on Modland)
_ARPEGGIOS = 64 * 16
_INSTRUMENT = 88
_MAX_INSTRUMENTS = 127
_WAVEFORM = 256
_BLOCK = 64               # 16 rows of 4 bytes
_SAMPLE_OFFSETS = 8 * 4


@dataclass
class _Layout:
    track_bytes: int
    arpeggio_at: int
    arpeggio_bytes: int
    instrument_offsets: "list[int]"
    instrument_at: int
    instrument_bytes: int
    waveform_offsets: "list[int]"
    waveform_at: int
    block_bytes: int
    block_at: int
    sample_at: int


def _u16(b: bytes, at: int) -> int:
    """A big-endian 16-bit value; 0 past the end (``ModuleStream``)."""
    return struct.unpack_from(">H", b, at)[0] if at + 2 <= len(b) else 0


def _u32(b: bytes, at: int) -> int:
    return struct.unpack_from(">I", b, at)[0] if at + 4 <= len(b) else 0


def _layout(raw: bytes) -> "_Layout | None":
    """The packed module's parts (``Identify``), or None when ``raw`` is no
    Delta Packer module."""
    size = len(raw)
    if size < 16:
        return None
    # The track lists: per voice its restart position and its list's length
    # in bytes (two bytes a position).
    track_bytes = 0
    for v in range(4):
        restart, length = _u16(raw, v * 4), _u16(raw, v * 4 + 2)
        if length == 0 or length & 1 or restart & 1 or restart >= length:
            return None
        track_bytes += length
    # The arpeggio tables up to the last one used.
    at = 16 + track_bytes
    arpeggio_bytes = _u16(raw, at)
    if arpeggio_bytes == 0 or arpeggio_bytes % 16 or arpeggio_bytes > _ARPEGGIOS:
        return None
    arpeggio_at = at + 2
    # The instrument offsets; the last is the highest.
    at = arpeggio_at + arpeggio_bytes
    count = _u16(raw, at)
    if count == 0 or count & 1 or count > _MAX_INSTRUMENTS * 2:
        return None
    at += 2
    if at + count > size:
        return None
    instrument_offsets = list(struct.unpack_from(f">{count // 2}H", raw, at))
    last = instrument_offsets[-1]
    if last > _MAX_INSTRUMENTS * _INSTRUMENT:
        return None
    if any(o % _INSTRUMENT or o > last for o in instrument_offsets):
        return None
    instrument_at = at + count
    instrument_bytes = last + _INSTRUMENT
    # The waveforms: offsets into the waveform data (the packer's player
    # needs at least one).
    at = instrument_at + instrument_bytes
    count = _u16(raw, at)
    if count == 0 or count & 1:
        return None
    at += 2
    if at + count + 2 > size:
        return None
    waveform_offsets = list(struct.unpack_from(f">{count // 2}H", raw, at))
    at += count
    waveform_bytes = _u16(raw, at)
    if any(o & 1 or o > waveform_bytes for o in waveform_offsets):
        return None
    waveform_at = at + 2
    # The blocks, then the offsets of the 8 samples.
    at = waveform_at + waveform_bytes
    block_bytes = _u32(raw, at)
    if block_bytes == 0 or block_bytes % _BLOCK:
        return None
    block_at = at + 4
    sample_at = block_at + block_bytes
    if sample_at + _SAMPLE_OFFSETS > size:
        return None
    # Every position of the track lists names a block the module holds.
    blocks = block_bytes // _BLOCK
    if any(raw[16 + i] >= blocks for i in range(0, track_bytes, 2)):
        return None
    return _Layout(track_bytes, arpeggio_at, arpeggio_bytes, instrument_offsets,
                   instrument_at, instrument_bytes, waveform_offsets, waveform_at,
                   block_bytes, block_at, sample_at)


def identify(raw: bytes) -> bool:
    """Is ``raw`` a Delta Packer module?"""
    return _layout(raw) is not None


def to_dm2(raw: bytes) -> bytes:
    """The Delta Music 2.0 module ``raw`` (a Delta Packer module) was packed
    from — with no player code (zeros), the start speed 5.  ``ValueError``
    for anything else."""
    lay = _layout(raw)
    if lay is None:
        raise ValueError("not a Delta Packer module")
    out = bytearray(_MARK_AT)
    out[_SPEED_AT] = _START_SPEED
    out += b".FNL"
    # The arpeggio tables, filled up with empty ones.
    out += raw[lay.arpeggio_at:lay.arpeggio_at + lay.arpeggio_bytes]
    out += bytes(_ARPEGGIOS - lay.arpeggio_bytes)
    # The track lists, stored the same way.
    out += raw[0:16 + lay.track_bytes]
    # The blocks.
    out += struct.pack(">I", lay.block_bytes)
    out += raw[lay.block_at:lay.block_at + lay.block_bytes]
    # 127 instrument offsets and the end mark (the instruments' length) —
    # every unused one is the end mark.
    out += struct.pack(f">{len(lay.instrument_offsets)}H", *lay.instrument_offsets)
    out += struct.pack(">H", lay.instrument_bytes) * (128 - len(lay.instrument_offsets))
    out += raw[lay.instrument_at:lay.instrument_at + lay.instrument_bytes]
    # The waveforms, 256 bytes each — what follows a waveform's place in the
    # packed module (its player plays them from there), zeros past the end.
    out += struct.pack(">I", len(lay.waveform_offsets) * _WAVEFORM)
    for o in lay.waveform_offsets:
        w = raw[lay.waveform_at + o:lay.waveform_at + o + _WAVEFORM]
        out += w + bytes(_WAVEFORM - len(w))
    # 64 bytes the player skips, then the sample offsets and the sample data.
    out += bytes(64)
    out += raw[lay.sample_at:]
    return bytes(out)
