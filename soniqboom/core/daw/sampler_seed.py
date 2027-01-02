# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Logic's Sampler on an instrument channel strip, as Logic Pro 13.0 saved it
(one project, 2026-12-04: a Sampler with its default settings and an
instrument loaded; ``UCuA`` schema 5), brought to schema 4, the one the
project writer's seeds have (``core/daw/logic.py``: ``add_samplers``): the
version word, and the Sampler's 4 trailing zero bytes dropped — as Logic's
own Klopfgeist record differs between the two.  The u16 at record offset
0x70 keeps Logic 13's value (it is per Logic version on Klopfgeist: 0x6ff5
in schema 4, 0x790c in 12.2, 0x7a59 in 13.0; what Logic does with a
mismatch is unknown).

Three ``UCuA`` insert records — slot 2, the Sampler (its settings blob), and
slots 7 and 8, the Smart Controls Logic adds with it — each as a little-endian
u32 length and the record; zlib, base64.  In each: the owning strip (header
``0x0c``) 0, the instance UUID (the last 16 bytes) zero, and in the Sampler's
the instrument file's two name fields (``SAMPLER_NAME_OFFS``) blank: the
writer fills them in."""

SAMPLER_SLOTS = (2, 7, 8)
SAMPLER_NAME_OFFS = (0x32, 0xE8)     # record offsets of the two NUL-padded name fields
SAMPLER_NAME_FIELD = 62              # bytes in each (the name and at least one NUL)

SEED = (
    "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"
)
