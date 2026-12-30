"""Track Info's Tags tab: every tag of a file (core/tag_dump.py) and the
endpoint behind it (GET /api/tracks/{id}/tags).

Files of each tag system are made with ffmpeg and mutagen, then read back:
the key as stored, a readable name, text values, pictures described (never
their bytes); RIFF INFO (WAV) and AIFF text chunks too, and an APEv2 tag
beside an MP3's ID3.  The endpoint reads a local file, a share file's tag
header (FTP), and — with ``peek`` — never downloads a share file whole.
"""
from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from soniqboom.core import store as store_mod  # noqa: E402
from soniqboom.core.store import TrackStore  # noqa: E402
from soniqboom.core.tag_dump import MAX_VALUE, read_tags  # noqa: E402

FFMPEG = shutil.which("ffmpeg")
pytestmark = pytest.mark.skipif(FFMPEG is None, reason="ffmpeg not installed")

META = ["-metadata", "title=Tëst", "-metadata", "artist=Artist", "-metadata", "album=Album",
        "-metadata", "track=3/12", "-metadata", "comment=hello",
        "-metadata", "REPLAYGAIN_TRACK_GAIN=-6.5 dB"]


def _make(path: Path, *extra: str) -> Path:
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=1",
                    *META, *extra, str(path)], check=True)
    return path


def _by_key(r: dict) -> dict:
    return {t["key"]: t for t in r["tags"]}


@pytest.fixture(scope="module")
def files(tmp_path_factory):
    from mutagen.flac import FLAC, Picture
    from mutagen.id3 import APIC, ID3, POPM
    from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm
    d = tmp_path_factory.mktemp("tags")
    out = {e: _make(d / f"s.{e}") for e in ("mp3", "flac", "m4a", "ogg", "opus", "wv", "wav", "aiff")}
    t = ID3(out["mp3"])
    t.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="front", data=b"\xff" * 5000))
    t.add(POPM(email="x@y", rating=196, count=4))
    t.save()
    f = FLAC(out["flac"])
    p = Picture()
    p.type, p.mime, p.data, p.width, p.height = 3, "image/jpeg", b"\x00" * 3000, 500, 500
    f.add_picture(p)
    f.save()
    m = MP4(out["m4a"])
    m["covr"] = [MP4Cover(b"\x89PNG" + b"\x00" * 2000, imageformat=MP4Cover.FORMAT_PNG)]
    m["----:com.apple.iTunes:MusicBrainz Album Id"] = [MP4FreeForm(b"abc-123")]
    m.save()
    out["bare"] = d / "bare.mp3"
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=1",
                    "-map_metadata", "-1", "-fflags", "+bitexact", "-write_xing", "0",
                    "-id3v2_version", "0", str(out["bare"])], check=True)
    out["junk"] = d / "junk.mp3"
    out["junk"].write_bytes(b"not audio at all" * 100)
    return out


# ── the reader ──────────────────────────────────────────────────────────────

def test_id3_frames_with_names_and_a_described_picture(files):
    r = read_tags(files["mp3"])
    assert r["formats"] == ["ID3v2.4"]
    k = _by_key(r)
    assert (k["TIT2"]["name"], k["TIT2"]["value"]) == ("Title", "Tëst")
    assert k["TRCK"]["value"] == "3/12"
    assert k["TXXX:REPLAYGAIN_TRACK_GAIN"]["name"] == "ReplayGain track gain"
    assert k["TXXX:REPLAYGAIN_TRACK_GAIN"]["value"] == "-6.5 dB"
    # COMM with language "und": none in the key.  (An older ffmpeg writes a TXXX.)
    assert k["COMM" if "COMM" in k else "TXXX:comment"]["value"] == "hello"
    assert k["POPM"]["value"].startswith("196 of 255")
    pic = k["APIC"]["value"]
    assert "Front cover" in pic and "image/jpeg" in pic and "5 KB" in pic
    assert "\xff" not in pic


def test_vorbis_comments_and_flac_picture_blocks(files):
    r = read_tags(files["flac"])
    assert r["formats"] == ["Vorbis comment"]          # (pictures are no tag system)
    k = _by_key(r)
    assert k["TITLE"]["value"] == "Tëst" and k["ARTIST"]["name"] == "Artist"
    assert k["REPLAYGAIN_TRACK_GAIN"]["value"] == "-6.5 dB"
    assert k["vendor"]["value"].startswith("Lavf")
    assert "500×500" in k["PICTURE"]["value"]
    for e in ("ogg", "opus"):
        assert _by_key(read_tags(files[e]))["TITLE"]["value"] == "Tëst"


def test_mp4_atoms_freeform_and_cover(files):
    r = read_tags(files["m4a"])
    assert r["formats"] == ["MP4"]
    k = _by_key(r)
    assert k["©nam"]["value"] == "Tëst"
    assert k["trkn"]["value"] == "3 of 12"
    ff = k["----:com.apple.iTunes:MusicBrainz Album Id"]
    assert ff["value"] == "abc-123"
    assert "image/png" in k["covr"]["value"]


def test_ape_riff_info_and_aiff_text(files):
    k = _by_key(read_tags(files["wv"]))
    assert k["title"]["name"] == "Title" and k["title"]["value"] == "Tëst"
    r = read_tags(files["wav"])
    assert r["formats"] == ["RIFF INFO"]
    k = _by_key(r)
    assert (k["INAM"]["name"], k["INAM"]["value"]) == ("Title", "Tëst")
    assert k["IART"]["value"] == "Artist"
    r = read_tags(files["aiff"])
    assert "AIFF text" in r["formats"] and _by_key(r)["NAME"]["value"] == "Tëst"


def test_an_ape_tag_beside_id3(tmp_path, files):
    from mutagen.apev2 import APEv2
    f = tmp_path / "both.mp3"
    shutil.copy(files["mp3"], f)
    a = APEv2()
    a["Catalog"] = "CAT-9"
    a.save(f)
    r = read_tags(f)
    assert r["formats"] == ["ID3v2.4", "APEv2"]
    assert _by_key(r)["Catalog"]["value"] == "CAT-9"
    assert _by_key(r)["TIT2"]["value"] == "Tëst"


def test_no_tags_and_not_audio(files, tmp_path):
    assert read_tags(files["bare"])["tags"] == []
    assert read_tags(files["junk"]) == {"formats": [], "tags": []}
    # An Ogg / FLAC with only the encoder's vendor string has no tags.
    v = tmp_path / "vendor.flac"
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=1",
                    "-map_metadata", "-1", "-fflags", "+bitexact", str(v)], check=True)
    from mutagen.flac import FLAC
    assert FLAC(v).tags is not None and FLAC(v).tags.vendor
    assert read_tags(v)["tags"] == []


def test_one_tag_system_that_fails_never_hides_the_others(tmp_path, files, monkeypatch):
    from mutagen.apev2 import APEv2
    from soniqboom.core import tag_dump
    f = tmp_path / "both.mp3"
    shutil.copy(files["mp3"], f)
    a = APEv2()
    a["Catalog"] = "CAT-9"
    a.save(f)
    monkeypatch.setattr(tag_dump, "_ape_rows", lambda t: 1 / 0)
    r = read_tags(f)
    assert r["formats"] == ["ID3v2.4"] and _by_key(r)["TIT2"]["value"] == "Tëst"


def test_id3_volume_adjustment_and_unnamed_user_text(tmp_path, files):
    from mutagen.id3 import ID3, RVA2, TXXX
    f = tmp_path / "rva.mp3"
    shutil.copy(files["mp3"], f)
    t = ID3(f)
    t.add(RVA2(desc="track", channel=1, gain=-3.5, peak=0.9))
    t.add(RVA2(desc="album", channel=1, gain=-4.0, peak=1.0))
    t.add(TXXX(encoding=3, desc="", text=["free"]))
    t.save()
    k = _by_key(read_tags(f))
    assert k["RVA2:track"]["value"].startswith("-3.50 dB")
    assert k["RVA2:album"]["value"].startswith("-4.00 dB")
    assert (k["TXXX"]["name"], k["TXXX"]["value"]) == ("User text", "free")


def test_a_long_value_is_cut(tmp_path, files):
    from mutagen.id3 import ID3, USLT
    f = tmp_path / "long.mp3"
    shutil.copy(files["mp3"], f)
    t = ID3(f)
    t.add(USLT(encoding=3, lang="eng", desc="", text="la " * 20000))
    t.save()
    assert "USLT:eng" in _by_key(read_tags(f))             # (a real language: in the key)
    v = max((t["value"] for t in read_tags(f)["tags"] if t["key"].startswith("USLT")), key=len)
    assert len(v) <= MAX_VALUE + 2 and v.endswith("…")


# ── the endpoint ────────────────────────────────────────────────────────────

@pytest.fixture
def store(monkeypatch):
    from soniqboom.api import tracks
    s = TrackStore()
    monkeypatch.setattr(store_mod, "_store", s)
    tracks._tags_cache.clear()
    yield s
    tracks._tags_cache.clear()


def _add(store, tid: str, path: str, size: int, fmt="MP3") -> None:
    store.upsert_track({"id": tid, "title": tid, "artist": "a", "album": "b", "genre": [],
                        "duration": 1.0, "format": fmt, "path": path, "added_at": 1,
                        "file_size": size, "mtime": 1000.0})


def test_the_endpoint_reads_a_local_file_and_keeps_the_reply(store, files):
    from soniqboom.api import tracks
    _add(store, "l1", str(files["flac"]), files["flac"].stat().st_size, "FLAC")
    _add(store, "l2", str(files["mp3"]), files["mp3"].stat().st_size)
    r1 = asyncio.run(tracks.get_track_tags("l1"))
    r2 = asyncio.run(tracks.get_track_tags("l2"))
    assert r1["from"] == "file" and _by_key(r1)["TITLE"]["value"] == "Tëst"
    assert _by_key(r2)["TIT2"]["value"] == "Tëst"           # (a different track: not r1's)
    assert asyncio.run(tracks.get_track_tags("l1")) is r1    # kept
    tracks._forget_tags("l1")
    assert asyncio.run(tracks.get_track_tags("l1")) is not r1


def test_the_endpoint_404s(store, tmp_path):
    from fastapi import HTTPException
    from soniqboom.api import tracks
    with pytest.raises(HTTPException) as e:
        asyncio.run(tracks.get_track_tags("nope"))
    assert e.value.status_code == 404
    _add(store, "gone", str(tmp_path / "gone.mp3"), 10)
    with pytest.raises(HTTPException) as e:
        asyncio.run(tracks.get_track_tags("gone"))
    assert e.value.status_code == 404


def test_a_share_file_is_read_from_its_tag_header(store, files, tmp_path, monkeypatch):
    """MP3 / FLAC / M4A on FTP: the tag window (range reads), never the file
    whole; an Ogg (no window) with ``peek`` answers needs_fetch and downloads
    nothing, and without it is fetched into the share cache."""
    from _ftp_server import FtpServer
    from soniqboom.api import tracks
    from soniqboom.core import filesource
    from soniqboom.core.remote_cache import get_cache
    lib = tmp_path / "share" / "lib"
    lib.mkdir(parents=True)
    for e in ("mp3", "flac", "m4a", "ogg"):
        shutil.copy(files[e], lib / f"s.{e}")
    srv = FtpServer(lib.parent).start()
    src = filesource.FTPFileSource("127.0.0.1", port=srv.port, remote_path="/lib")
    root = f"ftp://127.0.0.1:{srv.port}/lib"
    monkeypatch.setattr(filesource, "get_source", lambda r: src)
    reads = []
    real_read_file = src.read_file
    monkeypatch.setattr(src, "read_file", lambda *a, **k: reads.append(a) or real_read_file(*a, **k))
    try:
        for e, key in (("mp3", "TIT2"), ("flac", "TITLE"), ("m4a", "©nam")):
            _add(store, f"r{e}", f"{root}:/s.{e}", (lib / f"s.{e}").stat().st_size)
            r = asyncio.run(tracks.get_track_tags(f"r{e}"))
            assert r["from"] == "tag header", e
            assert _by_key(r)[key]["value"] == "Tëst", e
        assert reads == []
        assert get_cache().get_cached(root, "/s.mp3") is None   # nothing downloaded
        _add(store, "rogg", f"{root}:/s.ogg", (lib / "s.ogg").stat().st_size, "Ogg Vorbis")
        p = asyncio.run(tracks.get_track_tags("rogg", peek=True))
        assert p["tags"] is None and p["needs_fetch"] is True
        assert get_cache().get_cached(root, "/s.ogg") is None
        r = asyncio.run(tracks.get_track_tags("rogg"))
        assert r["from"] == "share" and _by_key(r)["TITLE"]["value"] == "Tëst"
        assert get_cache().get_cached(root, "/s.ogg") is not None
    finally:
        src.close()
        srv.stop()


def test_a_share_mp3s_end_tags_and_an_empty_window(store, files, tmp_path, monkeypatch):
    """An MP3 on a share with an APEv2 + ID3v1 tag at its end (and none or an
    ID3v2 one at the front) lists them; a window with no tags is not believed
    — peek answers needs_fetch (the tab stays), the full read finds the tags;
    and nothing empty is kept."""
    from _ftp_server import FtpServer
    from mutagen.apev2 import APEv2
    from mutagen.id3 import ID3
    from soniqboom.api import tracks
    from soniqboom.core import filesource
    lib = tmp_path / "share" / "lib"
    lib.mkdir(parents=True)
    # a long MP3 (the end well past the front window)
    long = lib / "end.mp3"
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=30",
                    "-map_metadata", "-1", "-id3v2_version", "0", "-write_xing", "0",
                    "-b:a", "128k", str(long)], check=True)
    a = APEv2()
    a["Catalog"] = "CAT-9"
    a.save(long)
    t = ID3()
    t.add(__import__("mutagen.id3", fromlist=["TIT2"]).TIT2(encoding=0, text=["V1 title"]))
    t.save(long, v1=2, v2_version=3)              # an ID3v2 at the front, ID3v1 at the end
    v1only = lib / "v1only.mp3"
    shutil.copy(long, v1only)
    ID3(v1only).delete(v1only, delete_v1=False, delete_v2=True)
    APEv2(v1only).delete()
    bare = lib / "bare.mp3"
    shutil.copy(files["bare"], bare)
    srv = FtpServer(lib.parent).start()
    src = filesource.FTPFileSource("127.0.0.1", port=srv.port, remote_path="/lib")
    root = f"ftp://127.0.0.1:{srv.port}/lib"
    monkeypatch.setattr(filesource, "get_source", lambda r: src)
    try:
        _add(store, "e1", f"{root}:/end.mp3", long.stat().st_size)
        r = asyncio.run(tracks.get_track_tags("e1"))
        assert r["from"] == "tag header"
        assert r["formats"] == ["ID3v2.3", "ID3v1", "APEv2"]    # (ID3v1 from the end too)
        assert _by_key(r)["Catalog"]["value"] == "CAT-9"
        # ID3v1 only (nothing at the front): read from the end
        _add(store, "e2", f"{root}:/v1only.mp3", v1only.stat().st_size)
        r = asyncio.run(tracks.get_track_tags("e2", peek=True))
        assert r["from"] == "tag header" and r["formats"] == ["ID3v1"]
        assert _by_key(r)["TIT2"]["value"] == "V1 title"
        # no tags in the window: not believed — peek keeps the tab, nothing kept
        _add(store, "e3", f"{root}:/bare.mp3", bare.stat().st_size)
        p = asyncio.run(tracks.get_track_tags("e3", peek=True))
        assert p["tags"] is None and p["needs_fetch"]
        assert not [k for k in tracks._tags_cache if k[0] == "e3"]
        r = asyncio.run(tracks.get_track_tags("e3"))
        assert r["from"] == "share" and r["tags"] == []
    finally:
        src.close()
        srv.stop()


def test_a_cached_copy_of_another_version_is_not_read(store, files, tmp_path, monkeypatch):
    from soniqboom.api import tracks
    from soniqboom.core import filesource
    from soniqboom.core.remote_cache import get_cache
    calls = []

    class _Cache:
        def get_cached(self, share, rel, *, ident=None):
            calls.append(ident)
            return None if ident != (files["flac"].stat().st_size, 1000.0) else files["flac"]

    monkeypatch.setattr("soniqboom.core.remote_cache.get_cache", lambda: _Cache())
    monkeypatch.setattr(filesource, "get_source", lambda r: None)
    _add(store, "v1", "ftp://h/lib:/a.flac", files["flac"].stat().st_size, "FLAC")
    r = asyncio.run(tracks.get_track_tags("v1"))
    assert r["from"] == "cached copy" and calls == [(files["flac"].stat().st_size, 1000.0)]
    _add(store, "v2", "ftp://h/lib:/b.flac", 123, "FLAC")      # another version: no copy
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        asyncio.run(tracks.get_track_tags("v2"))
    assert e.value.status_code == 503 and "share" in e.value.detail
    assert get_cache is not None


# ── ID3v1 beside ID3v2, ffprobe's formats, the FLAC cue sheet ────────────────

def _with_v1(src: Path, dst: Path, title: bytes = b"V1 ONLY TITLE") -> Path:
    from mutagen.id3 import ID3
    shutil.copy(src, dst)
    ID3(dst).save(v1=2)                              # an ID3v1 copy at the end
    b = bytearray(dst.read_bytes())
    b[-125:-95] = title.ljust(30, b"\0")
    dst.write_bytes(bytes(b))
    return dst


def test_an_id3v1_tag_beside_id3v2(tmp_path, files):
    r = read_tags(_with_v1(files["mp3"], tmp_path / "v1v2.mp3"))
    assert r["formats"] == ["ID3v2.4", "ID3v1"]
    k = _by_key(r)
    assert k["TIT2"]["value"] == "Tëst"
    assert (k["ID3v1:title"]["name"], k["ID3v1:title"]["value"]) == ("Title", "V1 ONLY TITLE")
    assert k["ID3v1:track"]["value"] == "3"                    # ID3v1.1
    # no ID3v1 at the end: none listed
    assert "ID3v1" not in read_tags(files["mp3"])["formats"]


def test_matroska_and_raw_aac_through_ffprobe(tmp_path):
    mka = _make(tmp_path / "s.mka")
    r = read_tags(mka)
    assert r["formats"] == ["MATROSKA"]
    k = _by_key(r)
    assert k["title"]["name"] == "Title" and k["title"]["value"] == "Tëst"   # (as ffprobe names it)
    assert k["ARTIST"]["value"] == "Artist"
    assert "stream 0:DURATION" not in k                    # (container statistics: no tag)
    aac = tmp_path / "s.aac"
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=1", *META,
                    "-write_id3v2", "1", str(aac)], check=True)
    r = read_tags(aac)
    assert r["formats"] and _by_key(r).get("title", _by_key(r).get("TITLE"))["value"] == "Tëst"
    # an untagged one: only what ffmpeg writes itself
    bare = tmp_path / "bare.mka"
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=1",
                    "-map_metadata", "-1", "-fflags", "+bitexact", str(bare)], check=True)
    keys = {t["key"] for t in read_tags(bare)["tags"]}
    assert "title" not in keys and keys <= {"encoder", "ENCODER", "stream 0:ENCODER",
                                            "stream 0:DURATION"}   # (ffmpeg's own only)


def test_ffprobe_is_not_asked_for_a_format_mutagen_reads(files, monkeypatch):
    from soniqboom.core import tag_dump
    monkeypatch.setattr(tag_dump, "_ffprobe_rows", lambda p: 1 / 0)
    assert read_tags(files["bare"])["tags"] == []


METAFLAC = shutil.which("metaflac")


@pytest.mark.skipif(METAFLAC is None, reason="metaflac not installed")
def test_a_flac_cue_sheet_block(tmp_path, files):
    f = tmp_path / "cue.flac"
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=6:sample_rate=44100",
                    "-ac", "2", "-sample_fmt", "s16", *META, str(f)], check=True)
    cue = tmp_path / "a.cue"
    cue.write_text('CATALOG 0123456789012\nFILE "cue.flac" WAVE\n'
                   '  TRACK 01 AUDIO\n    ISRC GBAAA0000001\n    INDEX 01 00:00:00\n'
                   '  TRACK 02 AUDIO\n    INDEX 01 00:03:00\n')
    subprocess.run([METAFLAC, f"--import-cuesheet-from={cue}", str(f)], check=True)
    r = read_tags(f)
    assert r["formats"] == ["Vorbis comment", "FLAC cue sheet"]
    k = _by_key(r)
    assert k["CUESHEET:catalog"]["value"] == "0123456789012"
    assert k["CUESHEET"]["value"].splitlines() == [
        "Track 01 at 0:00.000 · ISRC GBAAA0000001", "Track 02 at 0:03.000"]
    assert k["CUESHEET:cd"]["value"] == "yes"


def test_a_share_mp3s_id3v1_beside_id3v2(store, files, tmp_path, monkeypatch):
    from _ftp_server import FtpServer
    from soniqboom.api import tracks
    from soniqboom.core import filesource
    lib = tmp_path / "share" / "lib"
    lib.mkdir(parents=True)
    f = _with_v1(files["mp3"], lib / "v1v2.mp3")
    srv = FtpServer(lib.parent).start()
    src = filesource.FTPFileSource("127.0.0.1", port=srv.port, remote_path="/lib")
    monkeypatch.setattr(filesource, "get_source", lambda r: src)
    try:
        _add(store, "s1", f"ftp://127.0.0.1:{srv.port}/lib:/v1v2.mp3", f.stat().st_size)
        r = asyncio.run(tracks.get_track_tags("s1", peek=True))
        assert r["from"] == "tag header" and r["formats"] == ["ID3v2.4", "ID3v1"]
        assert _by_key(r)["ID3v1:title"]["value"] == "V1 ONLY TITLE"
    finally:
        src.close()
        srv.stop()


def test_id3v1_fields_are_not_listed_as_id3v2(tmp_path):
    """mutagen copies the ID3v1 fields the ID3v2 lacks into it: the ID3v2
    rows are the ID3v2's own, the ID3v1's are listed once, as ID3v1."""
    from mutagen.id3 import ID3, TIT2
    f = tmp_path / "split.mp3"
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=1",
                    "-map_metadata", "-1", "-id3v2_version", "0", str(f)], check=True)
    only = ID3()
    only.add(TIT2(encoding=3, text=["V2 Title"]))
    only.save(f, v1=0, v2_version=4)
    pad = lambda t, n: t.encode("latin-1").ljust(n, b"\0")          # noqa: E731
    v1 = (b"TAG" + pad("V1 Title", 30) + pad("V1 Artist", 30) + pad("V1 Album", 30)
          + b"1999" + pad("", 28) + b"\0" + bytes([7]) + bytes([17]))   # ID3v1.1, genre 17
    with open(f, "ab") as fh:
        fh.write(v1)
    r = read_tags(f)
    assert r["formats"] == ["ID3v2.4", "ID3v1"]
    v2keys = [t["key"] for t in r["tags"] if not t["key"].startswith("ID3v1:")]
    assert v2keys == ["TIT2"]
    k = _by_key(r)
    assert k["TIT2"]["value"] == "V2 Title"
    assert k["ID3v1:artist"]["value"] == "V1 Artist"
    assert k["ID3v1:genre"]["value"] == "Rock" and k["ID3v1:track"]["value"] == "7"


@pytest.mark.skipif(METAFLAC is None, reason="metaflac not installed")
def test_a_cue_track_starts_at_its_index_01(tmp_path):
    f = tmp_path / "pregap.flac"
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=6:sample_rate=44100",
                    "-ac", "2", "-sample_fmt", "s16", str(f)], check=True)
    cue = tmp_path / "p.cue"
    cue.write_text('FILE "pregap.flac" WAVE\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n'
                   '  TRACK 02 AUDIO\n    INDEX 00 00:01:00\n    INDEX 01 00:03:00\n')
    subprocess.run([METAFLAC, f"--import-cuesheet-from={cue}", str(f)], check=True)
    assert _by_key(read_tags(f))["CUESHEET"]["value"].splitlines() == [
        "Track 01 at 0:00.000", "Track 02 at 0:03.000"]


def test_ffprobe_only_for_its_formats_and_without_statistics(tmp_path, monkeypatch):
    from soniqboom.core import tag_dump
    calls = []
    real = tag_dump._ffprobe_rows
    monkeypatch.setattr(tag_dump, "_ffprobe_rows", lambda p: calls.append(p) or real(p))
    mod = tmp_path / "tune.sid"
    mod.write_bytes(b"PSID" + b"\0" * 200)
    assert read_tags(mod)["tags"] == [] and calls == []
    mka = _make(tmp_path / "s.mka")
    keys = {t["key"] for t in read_tags(mka)["tags"]}
    assert len(calls) == 1 and "stream 0:DURATION" not in keys and "title" in keys


def test_an_ape_footer_ending_in_tag_is_no_id3v1(tmp_path):
    from soniqboom.core.tag_dump import _id3v1_rows
    f = tmp_path / "ape.mp3"
    # the footer's "APETAGEX" with its "TAG" exactly 128 bytes from the end
    f.write_bytes(b"\0" * 300 + b"APETAGEX" + b"T" * 123)
    assert f.read_bytes()[-128:-125] == b"TAG"
    assert _id3v1_rows(f) == []


NORM = " 00000A00 000009C4 00001900 00001860 00024CA8 00024CA8 00007D70 00007A12 00024CA8 00024CA8"
SMPB = (" 00000000 00000840 000001CA 00000000004D2C76 00000000 00000000 00000000"
        " 00000000 00000000 00000000 00000000 00000000")


def test_itunes_sound_check_and_gapless_are_explained(tmp_path, files):
    from mutagen.id3 import COMM, ID3
    from mutagen.mp4 import MP4, MP4FreeForm
    mp3 = tmp_path / "it.mp3"
    shutil.copy(files["mp3"], mp3)
    t = ID3(mp3)
    t.add(COMM(encoding=0, lang="eng", desc="iTunNORM", text=[NORM]))
    t.add(COMM(encoding=0, lang="eng", desc="iTunSMPB", text=[SMPB]))
    t.save()
    k = _by_key(read_tags(mp3))
    norm, smpb = k["COMM:iTunNORM:eng"], k["COMM:iTunSMPB:eng"]
    # 0xA00 = 2560 → −10·log10(2.56) = −4.08 dB; peak 0x7D70 = 32112 of 32768 = 98 %
    assert norm["name"] == "Sound Check (iTunNORM)"
    assert norm["value"].splitlines()[0] == "Sound Check −4.1 dB · peak 98 %"
    assert norm["value"].splitlines()[1] == NORM.strip()        # the raw hex stays
    assert smpb["name"] == "Gapless info (iTunSMPB)"
    assert smpb["value"].splitlines()[0] == \
        "Gapless: 2,112 samples at the start, 458 at the end, 5,057,654 samples long"

    m4a = tmp_path / "it.m4a"
    shutil.copy(files["m4a"], m4a)
    m = MP4(m4a)
    m["----:com.apple.iTunes:iTunSMPB"] = [MP4FreeForm(SMPB.encode())]
    m["----:com.apple.iTunes:iTunNORM"] = [MP4FreeForm(b" 000003E8 000003E8 0 0 0 0 00008000 00007FFF 0 0")]
    m.save()
    k = _by_key(read_tags(m4a))
    assert k["----:com.apple.iTunes:iTunSMPB"]["value"].startswith("Gapless: 2,112 samples")
    assert k["----:com.apple.iTunes:iTunNORM"]["value"].startswith("Sound Check +0.0 dB · peak 100 %")


def test_a_malformed_itunes_value_is_shown_as_stored(tmp_path, files):
    from mutagen.id3 import COMM, ID3
    mp3 = tmp_path / "bad.mp3"
    shutil.copy(files["mp3"], mp3)
    t = ID3(mp3)
    t.add(COMM(encoding=0, lang="eng", desc="iTunNORM", text=["not hex at all"]))
    t.add(COMM(encoding=0, lang="eng", desc="iTunSMPB", text=["00000000 00000840"]))  # too short
    t.save()
    k = _by_key(read_tags(mp3))
    assert k["COMM:iTunNORM:eng"]["value"] == "not hex at all"
    assert k["COMM:iTunSMPB:eng"]["value"] == "00000000 00000840"
    assert k["COMM:iTunNORM:eng"]["name"] == "Sound Check (iTunNORM)"
