"""A Sampler loaded on a Logic project's MIDI tracks (``core/daw/logic.py``:
``add_samplers``, ``build(instruments=…)``) — what can be checked without
Logic: the seed records, where the inserts go, the strip's occupancy array,
the instrument's name fields, fresh instance ids, and that nothing else in
the project changes.  Whether Logic loads the Sampler is NOT checked here
(checked in Logic Pro 13 by the files it reads on opening: ``core/daw/logic.py``)."""
from __future__ import annotations

import struct

import pytest

from soniqboom.core.daw import logic, sampler_seed
from soniqboom.vendor.logicx import ProjectData

NOTES = [(0, 69, 100, 960), (960, 72, 100, 960)]
HDR = 0x24


def _u32(b, o):
    return struct.unpack_from("<I", b, o)[0]


def _u16(b, o):
    return struct.unpack_from("<H", b, o)[0]


def _project(tmp_path, name, n_midi, instruments=None, seed=7):
    out = tmp_path / f"{name}.logicx"
    midi = [logic.MidiTrack(f"Part {k}", NOTES) for k in range(1, n_midi + 1)]
    logic.build(out, rate=48000, files=[], audio=[], midi=midi, tempos=[(0, 120.0)], seed=seed,
                instruments=instruments)
    data = (out / "Alternatives" / "000" / "ProjectData").read_bytes()
    pd = ProjectData.parse(data)
    assert pd.serialize() == data
    return pd


def _strip_of(pd, k):
    ch = logic._track_channels(pd, True)[k - 1]
    iv = next(r for r in pd.records if r.tag == b"ivnE" and _u32(r.raw, 0x08) == ch)
    return iv, logic._strip(pd, iv)


def test_the_seed_is_three_schema_4_insert_records_with_blank_name_and_id():
    seed = logic._sampler_seed()
    assert [_u16(r, 0x12) for r in seed] == list(sampler_seed.SAMPLER_SLOTS) == [2, 7, 8]
    assert [_u16(r, HDR + 4) for r in seed] == [1, 7, 7]            # Sampler blob, 2 × Smart Controls
    for r in seed:
        assert r[:4] == b"UCuA" and _u16(r, 4) == 4 and _u32(r, 0x0C) == 0
        assert _u32(r, 0x1C) == len(r) - HDR and r[-16:] == bytes(16)
    s = seed[0]
    assert s[HDR + 0x78:HDR + 0x80] == b"Sampler\0" and s[HDR + 0x84:HDR + 0x88] == b"MELC"
    assert s[0xDC:0xE8] == b"MELCPMAS1MAS"                         # (then the second name field)
    for o in sampler_seed.SAMPLER_NAME_OFFS:
        assert s[o:o + sampler_seed.SAMPLER_NAME_FIELD] == bytes(sampler_seed.SAMPLER_NAME_FIELD)
        assert s[o + sampler_seed.SAMPLER_NAME_FIELD] != 0             # (the next field starts there)


def test_each_sampler_follows_its_own_strip_with_the_instruments_name(tmp_path):
    names = {1: "Bass.exs", 3: "Lead - 05 Square.exs"}
    pd = _project(tmp_path, "S", 3, names)
    ids = set()
    for k in (1, 2, 3):
        iv, oc = _strip_of(pd, k)
        strip = _u32(oc.raw, 0x0C) >> 16
        at = pd.records.index(oc)
        follow = []
        for r in pd.records[at + 1:]:
            if r.tag != b"UCuA":
                break
            follow.append(r)
        p = oc.raw[HDR:]
        if k not in names:
            assert follow == [] and len(p) == 169
            continue
        # the inserts right after the strip, theirs; the strip's array says slots 2, 7, 8
        assert [_u16(r.raw, 0x12) for r in follow] == [2, 7, 8]
        assert all(_u32(r.raw, 0x0C) >> 16 == strip for r in follow)
        assert len(p) == 169 + 9 * 4 and p[0x1A] == 9
        assert [_u32(p, 0x84 + 4 * i) for i in range(9)] == [0, 0, 1, 0, 0, 0, 0, 1, 1]
        assert p[0x56] == 1 and p[0x7B] == 2 and p[0x4E] & 0x04    # stereo
        assert iv.raw[0x74] == 1 and _u16(iv.raw, 0xB8) == 0x11F7
        nm = names[k].encode()
        for o in sampler_seed.SAMPLER_NAME_OFFS:
            assert follow[0].raw[o:o + len(nm) + 1] == nm + b"\0"
        ids |= {bytes(r.raw[-16:]) for r in follow}
    assert len(ids) == 6 and bytes(16) not in ids                  # (every insert its own id)
    assert all(u[8] & 0xC0 == 0x80 for u in ids)                    # (RFC 4122 variant, as Logic's)
    # no insert anywhere follows a strip that isn't its own (H1)
    last = None
    for r in pd.records:
        if r.tag == b"OCuA":
            last = _u32(r.raw, 0x0C) >> 16
        elif r.tag == b"UCuA":
            assert _u32(r.raw, 0x0C) >> 16 == last


def test_nothing_else_changes(tmp_path):
    bare = _project(tmp_path, "A", 2)
    pd = _project(tmp_path, "B", 2, {2: "x.exs"})
    _iv, oc = _strip_of(pd, 2)
    at = pd.records.index(oc)
    assert len(pd.records) == len(bare.records) + 3
    rest = pd.records[:at + 1] + pd.records[at + 4:]
    changed = [(a.tag, b.tag) for a, b in zip(bare.records, rest) if a.raw != b.raw]
    assert sorted(changed) == [(b"OCuA", b"OCuA"), (b"ivnE", b"ivnE")]


def test_the_variants_without_smart_controls_or_flags(tmp_path):
    out = tmp_path / "V.logicx"
    logic.build(out, rate=48000, files=[], audio=[], midi=[logic.MidiTrack("P", NOTES)], seed=3)
    pd = ProjectData.parse((out / "Alternatives/000/ProjectData").read_bytes())
    iv0 = bytes(_strip_of(pd, 1)[0].raw)
    logic.add_samplers(pd, {1: "x.exs"}, smart=False, flags=False)
    iv, oc = _strip_of(pd, 1)
    p = oc.raw[HDR:]
    at = pd.records.index(oc)
    assert pd.records[at + 1].tag == b"UCuA" and pd.records[at + 2].tag != b"UCuA"
    # (slot 2 alone: a 4-long array, as on Logic's own strips with Klopfgeist alone)
    assert len(p) == 169 + 4 * 4 and [_u32(p, 0x84 + 4 * i) for i in range(4)] == [0, 0, 1, 0]
    assert p[0x7B] == 1 and bytes(iv.raw) == iv0


def test_refusals(tmp_path):
    out = tmp_path / "R.logicx"
    logic.build(out, rate=48000, files=[], audio=[], midi=[logic.MidiTrack("P", NOTES)], seed=3)
    pd = ProjectData.parse((out / "Alternatives/000/ProjectData").read_bytes())
    with pytest.raises(ValueError):
        logic.add_samplers(pd, {2: "x.exs"})                          # no MIDI track 2
    with pytest.raises(ValueError):
        logic.add_samplers(pd, {1: "x" * (logic.SAMPLER_NAME_MAX - 3) + ".exs"})   # one byte too long
    with pytest.raises(ValueError):
        logic.add_samplers(pd, {1: "a/b.exs"})
    before = pd.serialize()
    with pytest.raises(ValueError):
        logic.add_samplers(pd, {1: "ok.exs", 2: "x.exs"})            # checked before any change
    assert pd.serialize() == before
    with pytest.raises(ValueError):
        logic.build(tmp_path / "N.logicx", rate=48000, files=[], audio=[logic.AudioTrack("A")],
                    instruments={1: "x.exs"})                        # no MIDI track
    logic.add_samplers(pd, {1: "x" * (logic.SAMPLER_NAME_MAX - 4) + ".exs"})      # the longest
    with pytest.raises(ValueError):
        logic.add_samplers(pd, {1: "y.exs"})                          # a second Sampler on it
