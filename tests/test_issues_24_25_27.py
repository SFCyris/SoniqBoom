# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""GitHub #24 (format magic as a tracker title; Amiga prefix names), #25
(``artist:`` matched only a whole artist name) and #27 (VGM files using a chip
libgme can't play rendered silence)."""
from __future__ import annotations

import gzip
import shutil
import struct
import zipfile
from pathlib import Path

import pytest

from soniqboom.core import metadata, repair, scanner
from soniqboom.core.store import TrackStore


# ── #24 ─────────────────────────────────────────────────────────────────────

def _mmd(magic: bytes = b"MMD0", name: bytes = b"Dying Forest", exp_at: int = 0x40) -> bytes:
    raw = bytearray(0x200)
    raw[0:4] = magic
    struct.pack_into(">I", raw, 4, len(raw))           # file length: its top byte is 0
    if exp_at:
        struct.pack_into(">I", raw, 32, exp_at)
        if name and exp_at + 52 <= len(raw):                # else: a pointer past the end
            struct.pack_into(">II", raw, exp_at + 44, 0x100, len(name))
            raw[0x100:0x100 + len(name)] = name
    return bytes(raw)


@pytest.mark.parametrize("magic", [b"MMD0", b"MMD1", b"MMD2", b"MMD3"])
def test_an_octamed_title_is_its_song_name_never_the_magic(tmp_path, magic):
    p = tmp_path / "MED.Dying_Forest.med"
    p.write_bytes(_mmd(magic))
    assert metadata._extract_tracker(p, "x")["title"] == "Dying Forest"


@pytest.mark.parametrize("data", [_mmd(name=b""), _mmd(exp_at=0), _mmd(exp_at=0x1F0)])
def test_an_octamed_file_without_a_song_name_is_named_after_its_file(tmp_path, data):
    p = tmp_path / "MED.Dying_Forest.med"
    p.write_bytes(data)
    assert metadata._extract_tracker(p, "x")["title"] == "Dying_Forest"


@pytest.mark.parametrize("ext,head", [
    (".okt", b"OKTASONGCMOD\0\0\0\x08"), (".669", b"ifCool 669 song mess"),
    (".far", b"FAR\xfeFar Title"), (".gdm", b"GDM\xfeGdm Title"),
    (".ult", b"MAS_UTrack_V004Ult Title"), (".amf", b"ASYLUM Music Format V1.0"),
])
def test_format_magic_never_becomes_a_title(tmp_path, ext, head):
    p = tmp_path / f"tune{ext}"
    p.write_bytes(head.ljust(0x400, b"\0"))
    # (the file name, or — where libopenmpt opens the stub — the song name
    # in the format's title field: "MAS_UTrack_V004" + a 32-byte title)
    assert metadata._extract_tracker(p, "x")["title"] in (
        "tune", {".ult": "Ult Title"}.get(ext))


def test_a_stand_in_song_name_is_no_title(tmp_path):
    p = tmp_path / "MED.Dying_Forest.med"
    p.write_bytes(_mmd(name=b"<unnamed>"))
    assert metadata._extract_tracker(p, "x")["title"] == "Dying_Forest"
    for name in ("soul crystal - dying forest.mmd0", "MMD0.Dying_Forest"):
        d = metadata._extract_uade(Path("/m") / name, "x",
                                   {"modulename": "<no songtitle>", "playername": "MED"})
        assert d["title"] == {"MMD0.Dying_Forest": "Dying_Forest"}.get(
            name, "soul crystal - dying forest")
    d = metadata._extract_uade(Path("/m/mdat.acieed1"), "x", {"modulename": "Acid Song"})
    assert d["title"] == "Acid Song"
    d = metadata._extract_uade(Path("/m/mdat.acieed1"), "x", {})
    assert d["title"] == "acieed1"
    assert repair._has_bad_tracker_title({"path": "/m/x.mmd0", "title": "<no songtitle>"})


def test_an_stm_keeps_its_title_at_offset_0(tmp_path):
    p = tmp_path / "x.stm"
    p.write_bytes(b"Stm Title".ljust(20, b"\0") + b"!Scream!" + b"\0" * 0x400)
    assert metadata._extract_tracker(p, "x")["title"] == "Stm Title"


@pytest.mark.parametrize("name,want", [
    ("MED.Intro", "Intro"), ("med.Intro", "Intro"), ("MOD.Space_Debris", "Space_Debris"),
    ("mdat.acieed1", "acieed1"), ("MOD.Space_Debris.mod", "Space_Debris"),
    ("Intro.med", "Intro"), ("Intro.mod", "Intro"), ("Dr.Awesome.mod", "Dr.Awesome"),
    ("Fred.mod", "Fred"), ("ice.mod", "ice"), ("one.xm", "one"), ("Star.Wars.mod", "Star.Wars"),
    ("song.mp3", "song"), ("a.zip::SUB\\mdat.foo.mdat", "foo"),
    ("x.lha::MOD.Space.Debris.mod", "Space.Debris"), ("/music/it.was.fun.mp3", "it.was.fun"),
])
def test_title_from_filename(name, want):
    assert metadata.title_from_filename(name) == want


def test_an_archived_prefix_named_module_gets_a_clean_title(tmp_path):
    z = tmp_path / "pack.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("MED.Dying_Forest", _mmd(name=b""))
        zf.writestr("MOD.Space_Debris", b"\0" * 20 + b"\0" * 930 + bytes([1, 127])
                    + b"\0" * 128 + b"M.K." + b"\0" * 1024)     # (one order, one pattern)
    for member, want in (("MED.Dying_Forest.med", "Dying_Forest"),
                         ("MOD.Space_Debris.mod", "Space_Debris")):
        assert scanner._extract_from_zip(f"{z}::{member}", "t").title == want
    assert scanner._member_stem("pack.zip::MED.Dying_Forest.med") == "Dying_Forest"


# Prefix-named Amiga modules inside archives whose token is on the SUFFIX
# denylist (``di`` / ``md`` …: ``readme.md`` is no module, ``md.mercs`` is) —
# the follow-up report on #24: Pinball_Dreams.lha listed 0 playable members.
_PINBALL = ["Pinball_Dreams\\di.beatbox", "Pinball_Dreams\\di.ignition",
            "Pinball_Dreams\\di.menu", "Pinball_Dreams\\di.nightmare",
            "Pinball_Dreams\\di.steelwheels", "Pinball_Dreams\\di.title"]


def test_prefix_tokens_keep_the_suffix_denylisted_ones(monkeypatch):
    from soniqboom.core import uade_formats as u
    monkeypatch.setattr(u, "player_map", lambda: {
        "di": "PTK-Prowiz", "md": "MikeDavies", "mdat": "TFMX", "fc13": "FC",
        "smpl": "TFMX", "m&k.": "X", "mod": "PTK-Prowiz"})
    pre, suf = u.prefix_tokens(), u.new_suffix_tokens()
    assert {"di", "md", "mdat", "fc13", "mod"} <= set(pre)
    assert "smpl" not in pre and "m&k." not in pre        # companion / dotted
    assert "di" not in suf and "md" not in suf            # foo.di / readme.md stay out
    assert {"mdat", "fc13"} <= set(suf) and "mod" not in suf


def _needs_uade_prefix(*toks):
    from soniqboom.core import uade_formats as u
    missing = [t for t in toks if t not in u.player_map()]
    return pytest.mark.skipif(bool(missing), reason=f"no eagleplayer.conf token {missing}")


@_needs_uade_prefix("di", "md", "ma")
def test_an_archive_of_suffix_denylisted_prefix_modules_lists_every_one(tmp_path):
    from soniqboom.core import archive
    z = tmp_path / "Pinball_Dreams.zip"
    with zipfile.ZipFile(z, "w") as zf:
        for m in _PINBALL + ["Game\\md.mercs", "Game\\ma.thanatos"]:
            zf.writestr(m, b"\0" * 64)
        for m in ("Pinball_Dreams\\readme.md", "Pinball_Dreams\\notes.di",
                  "Game\\list.ma", "Game\\smpl.title"):
            zf.writestr(m, b"text")
    real = set(archive._members(z).values())
    assert real == set(_PINBALL) | {"Game\\md.mercs", "Game\\ma.thanatos"}
    for disp in archive._members(z):
        assert metadata.is_supported_music_name(disp)
        assert metadata.title_from_filename(disp) in {
            "beatbox", "ignition", "menu", "nightmare", "steelwheels", "title",
            "mercs", "thanatos"}


@_needs_uade_prefix("di", "md", "mdat")
def test_uade_gets_the_member_name_without_its_routing_extension():
    from soniqboom.api import stream
    assert stream._uade_member_real_name("di.title.di") == "di.title"
    assert stream._uade_member_real_name("md.mercs.md") == "md.mercs"
    assert stream._uade_member_real_name("mdat.acieed1.mdat") == "mdat.acieed1"
    assert stream._uade_member_real_name("di.title") == "di.title"
    assert stream._uade_member_real_name("readme.md") is None


def test_the_metadata_repair_finds_the_magic_titles():
    assert repair._has_bad_tracker_title({"path": "/m/MED.x.med", "title": "MMD0"})
    assert repair._has_bad_tracker_title({"path": "/m/x.oct", "title": "MMD2"})
    assert not repair._has_bad_tracker_title({"path": "/m/x.med", "title": "Dying Forest"})
    assert repair._has_bad_tracker_title({"path": "/m/x.hvl", "title": "HVL"})
    assert ".oct" in repair.TRACKER_LIKE_EXTS and ".med" in repair.TRACKER_LIKE_EXTS


# ── #25 ─────────────────────────────────────────────────────────────────────

@pytest.fixture
def artists():
    s = TrackStore()

    def tr(i, artist, album_artist=None):
        return {"id": i, "path": f"/hvsc/{i}.sid", "title": f"T{i}", "artist": artist,
                "album_artist": album_artist, "album": "", "format": "SID",
                "added_at": 1000}
    s.upsert_tracks_batch([
        tr("a", "Marcin Romanowski (Sidder)"), tr("b", "Marcin Romanowski (Sidder)"),
        tr("c", "Marcin Romanowski"), tr("d", "Marek Szoltysek (Shy)"),
        tr("e", "Ghost"), tr("f", "Ghost Inside"), tr("g", "Zoë Keating"),
        tr("h", "A\x00Marcinek", album_artist="Various Marcins"),
    ])
    return s


def _ids(store, **kw):
    return sorted(t["id"] for t in store.filter_tracks(limit=100, **kw))


@pytest.mark.parametrize("value,want", [
    ("Marcin", ["a", "b", "c", "h"]), ("marcin", ["a", "b", "c", "h"]),
    ("Marcin Romanowski", ["a", "b", "c"]), ("marcin   romanowski", ["a", "b", "c"]),
    ("Marcin Romanowski (Sidder)", ["a", "b"]), ("sidder", ["a", "b"]),
    ("arcin", []), ("zoe", ["g"]), ("Ghost", ["e", "f"]), ("nobody", []),
])
def test_artist_match_is_a_word_start(artists, value, want):
    assert _ids(artists, artist_match=value) == want


def test_an_artists_page_stays_exact(artists):
    assert _ids(artists, artist="Ghost") == ["e"]
    assert _ids(artists, artist="Marcin") == []
    assert _ids(artists, album_artist_match="marcins") == ["h"]


@pytest.mark.asyncio
async def test_the_search_box_artist_operator(artists, monkeypatch):
    from soniqboom.api import search as search_api
    from soniqboom.core import store as store_mod
    monkeypatch.setattr(store_mod, "_store", artists)
    adv = search_api._parse_advanced_query("artist:Marcin")
    assert adv == "@artist_match:{Marcin}"
    from soniqboom.core.data import _parse_tag_query
    assert _parse_tag_query(adv) == {"artist_match": "Marcin"}
    rows = await search_api.run_search_dicts("artist:Marcin", limit=50)
    assert sorted(r["id"] for r in rows) == ["a", "b", "c", "h"]
    assert sorted(artists.filter_track_ids(**_parse_tag_query(adv))) == ["a", "b", "c", "h"]


def test_every_typed_word_is_a_prefix_even_when_it_is_also_a_whole_word():
    """#25 follow-up: "artist:rob var" found nothing because "var" was matched
    as the whole word of another track ("Var Intro"), never as the start of
    "Varga"."""
    s = TrackStore()

    def tr(i, title, artist):
        return {"id": i, "path": f"/x/{i}.sid", "title": title, "artist": artist,
                "album": "", "format": "SID", "added_at": 1}
    s.upsert_tracks_batch([tr("a", "Call me!", "Robert Varga"), tr("b", "Happy Birthday", "Robert Varga"),
                           tr("c", "Var Intro", "Someone Else"), tr("d", "Rob", "Ro"),
                           tr("e", "A Song", "X"), tr("f", "Alpha", "Y")])
    ids = lambda **k: sorted(t["id"] for t in s.filter_tracks(limit=50, **k))  # noqa: E731
    assert ids(query="var") == ["a", "b", "c"]
    assert ids(query="rob var") == ["a", "b"]
    assert ids(query="robert var") == ["a", "b"]
    assert ids(artist_match="rob", query="var") == ["a", "b"]
    assert ids(query="a") == ["e"]                    # one character: that word, if any track has it
    assert ids(query="al") == ["f"]


# ── #27 ─────────────────────────────────────────────────────────────────────

def _vgm(clocks: dict, *, version=0x161, data_rel=None, gz=False) -> bytes:
    hdr = bytearray(0x100)
    hdr[0:4] = b"Vgm "
    struct.pack_into("<I", hdr, 0x04, 0x100 + 1 - 4)
    struct.pack_into("<I", hdr, 0x08, version)
    for off, clk in clocks.items():
        struct.pack_into("<I", hdr, off, clk)
    if data_rel is None:
        data_rel = 0x100 - 0x34
    struct.pack_into("<I", hdr, 0x34, data_rel)
    raw = bytes(hdr) + b"\x66"                           # end of sound data
    return gzip.compress(raw) if gz else raw


SN, YM2413, YM2612, YM2151, NES, AY = 0x0C, 0x10, 0x2C, 0x30, 0x84, 0x74


@pytest.mark.parametrize("clocks,want", [
    ({SN: 3579545}, False),
    ({SN: 3579545, YM2612: 7670453}, False),
    ({NES: 1789773}, True), ({YM2151: 4000000}, True), ({AY: 1500000}, True),
    ({SN: 3579545, NES: 1789773}, True),
    ({YM2413: 3579545}, True), ({SN: 3579545, YM2413: 3579545}, True),   # libgme's YM2413 is a stub
    ({SN: 3579545 | 0x40000000}, False),               # a dual-chip flag is still a clock
    ({SN: 3579545, 0x78: 0x0010, 0x7C: 0x0A}, False),   # AY type / volume fields: no chips
])
@pytest.mark.parametrize("gz", [False, True])
def test_vgm_needs_other_engine(tmp_path, clocks, want, gz):
    from soniqboom.core.gme_render import vgm_needs_other_engine
    p = tmp_path / ("t.vgz" if gz else "t.vgm")
    p.write_bytes(_vgm(clocks, gz=gz))
    assert vgm_needs_other_engine(p) is want


def test_a_pre_110_vgm_shares_the_ym2413_field(tmp_path):
    from soniqboom.core.gme_render import vgm_needs_other_engine
    p = tmp_path / "t.vgm"
    p.write_bytes(_vgm({SN: 3579545, YM2413: 7670453}, version=0x101))
    assert vgm_needs_other_engine(p) is False


@pytest.mark.parametrize("gz", [False, True])
@pytest.mark.parametrize("music,want", [
    (b"\x50\x9f\x61\x10\x00\x62\x51\x10\x20", True),              # YM2413: libgme refuses it
    (b"\x4f\xff\x67\x66\x00\x02\x00\x00\x00\x52\x52\x51\x0e\x00", True),  # (a data block is no command)
    (b"\x50\x9f\x52\x28\x00\x51\x10\x20", False),                # YM2612: libgme plays it
    (b"\x50\x51\x53\x28\x00", False),                           # (0x51 as a PSG value)
    (b"\x54\x08\x00", True),                                    # YM2151
    (b"\x50\x9f\x66\x51\x10\x20", False),                        # nothing after the end counts
])
def test_a_pre_110_vgm_tells_its_fm_chip_by_its_first_write(tmp_path, music, want, gz):
    """Before 1.10 one clock field stands for the YM2413, YM2612 and YM2151:
    the Master System "(FM)" rips of Out Run (VGM 1.01) went to libgme."""
    from soniqboom.core.gme_render import vgm_needs_other_engine
    raw = _vgm({SN: 3579540, YM2413: 3579540}, version=0x101, data_rel=0)[:0x40] + music + b"\x66"
    p = tmp_path / "t.vgz"
    p.write_bytes(gzip.compress(raw) if gz else raw)
    assert vgm_needs_other_engine(p) is want


def test_vgm_header_end_bounds_the_chip_fields(tmp_path):
    from soniqboom.core.gme_render import vgm_needs_other_engine
    p = tmp_path / "t.vgm"
    # v1.50, data right after 0x40: the bytes from 0x40 on are music, not clocks
    p.write_bytes(_vgm({SN: 3579545, NES: 0xDEADBEEF}, version=0x150, data_rel=0x0C))
    assert vgm_needs_other_engine(p) is False
    p.write_bytes(_vgm({SN: 3579545, YM2151: 4000000}, version=0x101))
    assert vgm_needs_other_engine(p) is True
    for junk in (b"", b"Vgm ", b"\x1f\x8b\x08junk", b"RIFF" + b"\0" * 0x100):
        p.write_bytes(junk)
        assert vgm_needs_other_engine(p) is False
    assert vgm_needs_other_engine(tmp_path / "missing.vgm") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("clocks,engine", [({NES: 1789773}, "zxtune"),
                                           ({SN: 3579545}, "libgme")])
async def test_render_gme_routes_by_chip(tmp_path, monkeypatch, clocks, engine):
    from soniqboom.api import stream
    from soniqboom.core import gme_render
    p = tmp_path / "t.vgz"
    p.write_bytes(_vgm(clocks, gz=True))
    used = []

    async def zx(path, *, kind, stated_s=None):
        used.append("zxtune")
        out = tmp_path / "zx.wav"
        out.write_bytes(b"RIFF")
        return out

    def gme(data, subsong, duration, fade_at_s=None, fade_len_s=None):
        used.append("libgme")
        return b"RIFF"
    monkeypatch.setattr(stream, "_render_zxtune_capped", zx)
    monkeypatch.setattr(gme_render, "is_available", lambda: True)
    monkeypatch.setattr(gme_render, "render_wav", gme)
    out = await stream._render_gme(p)
    out.unlink(missing_ok=True)
    assert used == [engine]


def _nes_tone(seconds: int, loop: bool = False) -> bytes:
    """A VGM of one NES APU tone (pulse 1), ``seconds`` long."""
    cmds = bytes([0xB4, 0x00, 0xBF, 0xB4, 0x02, 0xFD, 0xB4, 0x03, 0x00,
                  0xB4, 0x15, 0x01]) + bytes([0x61, 0x44, 0xAC]) * seconds + b"\x66"
    hdr = bytearray(_vgm({NES: 1789773})[:0x100])
    struct.pack_into("<I", hdr, 0x04, 0x100 + len(cmds) - 4)
    struct.pack_into("<I", hdr, 0x18, seconds * 44100)
    if loop:
        struct.pack_into("<II", hdr, 0x1C, 0x100 - 0x1C, seconds * 44100)
    return bytes(hdr) + cmds


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds,stated,want", [
    (12, 12, 12.0),          # longer than the default length: to its own end
    (3, 3, 3.0),             # shorter: its own end too
    (12, 0, 5.0),            # no length stated: cut at the default
])
async def test_a_zxtune_vgm_plays_to_the_length_it_states(tmp_path, monkeypatch, seconds, stated, want):
    if not shutil.which("zxtune123"):
        pytest.skip("zxtune123 is missing")
    from soniqboom.api import stream
    from soniqboom.core import gme_render
    monkeypatch.setattr(stream.settings, "sid_default_duration", 5)
    raw = bytearray(_nes_tone(seconds))
    struct.pack_into("<I", raw, 0x18, stated * 44100)
    p = tmp_path / "t.vgm"
    p.write_bytes(raw)
    assert gme_render.vgm_seconds(bytes(raw)) == (stated or None)
    out = await stream._render_gme(p)
    try:
        assert abs((out.stat().st_size - 44) / 176400 - want) < 0.1
    finally:
        out.unlink(missing_ok=True)


@pytest.mark.parametrize("loop", [False, True])
def test_the_scan_lists_a_zxtune_vgm_with_the_length_it_plays(tmp_path, monkeypatch, loop):
    """Its header's whole length, once through and without a fade — not the
    chiptune default (and not the loop twice, as libgme plays one)."""
    from soniqboom.core import gme_render, metadata, repair
    if not gme_render.is_available():
        pytest.skip("libgme is missing")
    data = _nes_tone(400, loop)
    p = tmp_path / "t.vgz"
    p.write_bytes(gzip.compress(data))
    d = metadata._extract_gme(p, "v1")
    assert (d["duration"], d["tune_lengths"], d["tune_fades"]) == (400.0, [400.0], [0.0])
    assert repair._read_tune_lengths("gme1", data, 1) == {
        "duration": 400.0, "tune_lengths": [400.0], "tune_fades": [0.0]}


@pytest.mark.parametrize("default,stated,cap", [
    (300, None, 300), (300, 323.23, 325), (300, 67.2, 300), (60, 166.5, 168), (300, 9000, 3600), (1, None, 5)])
def test_where_a_zxtune_render_is_cut(monkeypatch, default, stated, cap):
    from soniqboom.api import stream
    monkeypatch.setattr(stream.settings, "sid_default_duration", default)
    assert stream._zxtune_cap_s(stated) == cap


@pytest.mark.asyncio
async def test_an_nes_apu_vgm_renders_audibly(tmp_path):
    if not shutil.which("zxtune123"):
        pytest.skip("zxtune123 is missing")
    from soniqboom.api import stream
    from soniqboom.core import silence
    # NES APU: pulse 1 at full volume, a 440 Hz-ish tone, then 2 s of waits
    cmds = bytes([0xB4, 0x00, 0xBF, 0xB4, 0x02, 0xFD, 0xB4, 0x03, 0x00,
                  0xB4, 0x15, 0x01]) + bytes([0x61, 0x44, 0xAC]) * 2 + b"\x66"
    hdr = bytearray(_vgm({NES: 1789773})[:0x100])
    total = 2 * 0xAC44
    struct.pack_into("<I", hdr, 0x18, total)
    data = bytes(hdr) + cmds
    struct.pack_into("<I", hdr, 0x04, len(data) - 4)
    p = tmp_path / "nes.vgm"
    p.write_bytes(bytes(hdr) + cmds)
    out = await stream._render_gme(p)
    try:
        assert silence.wav_audible(out) is True
    finally:
        out.unlink(missing_ok=True)
