# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Oktalyzer modules cut short (GitHub #49).

An Oktalyzer module is an IFF-style list of chunks after its ``OKTASONG``
magic: ``CMOD`` (channel split flags), ``SAMP`` (36 sample headers of 32
bytes), ``SPEE``, ``SLEN`` (the pattern count), ``PLEN``, ``PATT`` (the
order list), then one ``PBOD`` per pattern and one ``SBOD`` per sample with
data.  Some copies in circulation are cut off part-way (Modland's
``Oktalyzer/_unknown/freestyle.okta`` keeps a third of the 130,580 bytes its
chunks state; ``Mohr/1 love night dub.okta`` stops at 385,024 bytes, in its
15th sample).  uade's Oktalyzer player runs off the end of such a module
into memory it never should touch and never starts playing: ``uade123 -g``
and a render both run until they are killed (verified with uade 3.05 on
macOS and Linux).  libopenmpt plays the same file, the missing parts silent.

``damage`` tells such a file: how many of the samples and patterns its
headers list are not (wholly) in it.  The scan reads one that is cut with
libopenmpt (``metadata.extract``) and plays it with libopenmpt
(``stream._render_ident``): badged ``partial`` when some sample data is
there, ``corrupt`` — nothing to play — when none is.
"""
from __future__ import annotations

import io
import os
import struct
from dataclasses import dataclass

MAGIC = b"OKTASONG"
# The chunks of an Oktalyzer song: anything else where a chunk header should
# be (an IFF pad byte, junk) and the walk stops — it can't tell then.
_IDS = (b"CMOD", b"SAMP", b"SPEE", b"SLEN", b"PLEN", b"PATT", b"PBOD", b"SBOD")
# How the badge of a cut module begins (``Cut.detail``): what a track's
# record says once the scan, or a play, found it cut (``record_cut``).
DETAIL_PREFIX = "incomplete module"


def named(name: str) -> bool:
    """Is ``name`` one uade plays with its Oktalyzer player (``x.okta``,
    ``okta.x``)?  Name only."""
    from soniqboom.core import uade_formats
    cls = uade_formats.classify(name)
    return cls is not None and cls[0] == "Oktalyzer"


@dataclass(frozen=True)
class Cut:
    """How an Oktalyzer module is cut short: of the ``samples`` with data
    its headers list, ``samples_missing`` have none of it in the file and
    ``samples_cut`` only a part; of its ``patterns``, ``patterns_missing``
    are not in it and ``patterns_cut`` only in part."""
    samples: int
    samples_missing: int
    samples_cut: int
    patterns: int
    patterns_missing: int
    patterns_cut: int

    @property
    def silent(self) -> bool:
        """No sample data at all is in the file: nothing plays."""
        return self.samples_missing >= self.samples

    def detail(self) -> str:
        """The badge's words ("incomplete module: 12 of its 13 samples are
        missing, 1 sample is incomplete")."""
        if self.silent:
            return f"{DETAIL_PREFIX}: none of its samples are in the file"
        parts = []
        for n, of, what in ((self.samples_missing, self.samples, "samples"),
                            (self.patterns_missing, self.patterns, "patterns")):
            if n:
                parts.append(f"{n} of its {of} {what} {'is' if n == 1 else 'are'} missing")
        for n, what in ((self.samples_cut, "sample"), (self.patterns_cut, "pattern")):
            if n:
                parts.append(f"{n} {what}{'' if n == 1 else 's'} "
                             f"{'is' if n == 1 else 'are'} incomplete")
        return f"{DETAIL_PREFIX}: " + ", ".join(parts)


def record_cut(track) -> bool:
    """Does the track's record say its file is an Oktalyzer module cut short
    (the scan's badge, or the one a play put on it — ``Cut.detail``)?
    Record fields only, no file IO."""
    if track is None:
        return False
    get = track.get if isinstance(track, dict) else (lambda k: getattr(track, k, None))
    return (get("format") == "Oktalyzer" and get("defect") in ("partial", "corrupt")
            and str(get("defect_detail") or "").startswith(DETAIL_PREFIX))


def damage(data: bytes) -> "Cut | None":
    """``Cut`` for the Oktalyzer module ``data`` (the whole file) when a
    sample or a pattern its headers list has no chunk in it (or none of one)
    — what uade's Oktalyzer player never starts on, wherever the file ends
    (verified with uade 3.05: the report's files, cut part-way, and modules
    that end where a chunk does with one left out — even one the song never
    plays).  The chunk a cut runs through is counted incomplete.  None for a
    file with every chunk (one cut only inside its last, which uade plays),
    and for anything else (no magic, no song headers, something other than
    a song chunk where a chunk header should be).  Pure."""
    return _walk(io.BytesIO(data), len(data))


def file_damage(path) -> "Cut | None":
    """``damage`` of the file at ``path`` — its chunk headers read with
    seeks (a few hundred bytes, whatever its size); None when it can't be
    read.  Blocking."""
    try:
        with open(path, "rb") as fh:
            return _walk(fh, os.fstat(fh.fileno()).st_size)
    except OSError:
        return None


def _walk(fh, total: int) -> "Cut | None":
    if fh.read(8) != MAGIC:
        return None
    pos = 8
    heads: dict = {}
    pbod: list = []       # (stated size, bytes of it in the file)
    sbod: list = []
    for _ in range(4096):                # (an Oktalyzer song has at most ~100 chunks)
        if pos + 8 > total:
            break
        fh.seek(pos)
        hdr = fh.read(8)
        if len(hdr) < 8:
            break
        cid, n = hdr[:4], struct.unpack(">I", hdr[4:])[0]
        if cid not in _IDS:
            return None                  # (not a chunk header: can't tell)
        have = max(0, min(n, total - pos - 8))
        if cid == b"PBOD":
            pbod.append((n, have))
        elif cid == b"SBOD":
            sbod.append((n, have))
        elif cid in (b"SAMP", b"SLEN"):
            heads[cid] = fh.read(min(n, 4096))
        pos += 8 + n
    samp, slen = heads.get(b"SAMP"), heads.get(b"SLEN")
    if samp is None or slen is None or len(slen) < 2:
        return None                      # (not the chunks of a song: not ours to judge)
    lengths = [struct.unpack(">I", samp[i * 32 + 20:i * 32 + 24])[0]
               for i in range(len(samp) // 32)]
    with_data = sum(1 for n in lengths if n)
    n_patterns = struct.unpack(">H", slen[:2])[0]
    # (a chunk with a part of its data counts as cut, one with none of it as
    # missing — as one that isn't there at all)
    cut_s = sum(1 for n, have in sbod if 0 < have < n)
    cut_p = sum(1 for n, have in pbod if 0 < have < n)
    gone_s = max(0, with_data - len(sbod)) + sum(1 for n, have in sbod if n and not have)
    gone_p = max(0, n_patterns - len(pbod)) + sum(1 for n, have in pbod if n and not have)
    if not (gone_s or gone_p):
        return None
    gone_s = min(gone_s, with_data)
    gone_p = min(gone_p, n_patterns)
    return Cut(samples=with_data, samples_missing=gone_s,
               samples_cut=min(cut_s, with_data - gone_s),
               patterns=n_patterns, patterns_missing=gone_p,
               patterns_cut=min(cut_p, n_patterns - gone_p))

