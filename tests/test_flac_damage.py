"""FLAC files with parts of their audio missing (core/flac_damage.py).

A FLAC an unfinished download left with zero-filled holes has the right size
and readable tags, and plays until its first hole.  ffmpeg drops the frames
it can't decode, so a waveform or transcode made from it used to come out
short, with the rest of the song moved up.  These tests make such files
(a real FLAC with 16 KB-aligned stretches overwritten by zeros, as the
reported files were) and check that:

* the decode measures how much is missing and where it starts, and a whole
  file decodes clean;
* the waveform keeps the file's length, with flat bins over the hole;
* the WAV transcode filter keeps the file's length;
* the track is marked damaged (and keeps a scan-time defect), the mark is
  carried while the file is the same and dropped when it changed, and a
  clean decode takes it off;
* the library check reads local files and streams share files over FTP.
"""
from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from soniqboom.core import flac_damage, skip_rules, unplayable  # noqa: E402
from soniqboom.core import store as store_mod  # noqa: E402
from soniqboom.core.store import TrackStore, _carry_enrichment  # noqa: E402

FFMPEG = shutil.which("ffmpeg")
pytestmark = pytest.mark.skipif(FFMPEG is None, reason="ffmpeg not installed")

SECONDS = 12.0
RATE = 48000


def _make_flac(path: Path) -> Path:
    """12 s of a 440 Hz tone with a little noise (so frames aren't constant):
    48 kHz, 24-bit stereo."""
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"sine=frequency=440:sample_rate={RATE}:duration={SECONDS}",
                    "-f", "lavfi", "-i", f"anoisesrc=a=0.02:r={RATE}:d={SECONDS}",
                    "-filter_complex", "amix=inputs=2,aformat=channel_layouts=stereo",
                    "-c:a", "flac", "-sample_fmt", "s32", "-bits_per_raw_sample", "24",
                    str(path)], check=True)
    return path


def _audio_start(b: bytes) -> int:
    o = 4
    while True:
        last = b[o] & 0x80
        o += 4 + int.from_bytes(b[o + 1:o + 4], "big")
        if last:
            return o


def _holed(src: Path, dst: Path, *, at: float, length: int = 256 * 1024,
           tail: bool = False) -> Path:
    """A copy of ``src`` with ``length`` bytes zeroed on a 16 KB boundary at
    about ``at`` of its audio (or its last ``length`` bytes)."""
    b = bytearray(src.read_bytes())
    a = _audio_start(b)
    if tail:
        start = len(b) - length
    else:
        start = (a + int((len(b) - a) * at)) // 16384 * 16384
    b[start:start + length] = bytes(length)
    dst.write_bytes(bytes(b))
    return dst


@pytest.fixture(scope="module")
def flacs(tmp_path_factory):
    d = tmp_path_factory.mktemp("flacs")
    good = _make_flac(d / "good.flac")
    return {"good": good,
            "mid": _holed(good, d / "mid.flac", at=0.4),
            "tail": _holed(good, d / "tail.flac", at=0, length=128 * 1024, tail=True)}


@pytest.fixture
def store(monkeypatch):
    s = TrackStore()
    monkeypatch.setattr(store_mod, "_store", s)
    monkeypatch.setattr(skip_rules, "_STALE_OK_S", 0.0)
    monkeypatch.setattr(skip_rules, "_BACKGROUND", False)
    monkeypatch.setattr(flac_damage, "_broadcast", lambda tid: None)
    skip_rules.reset_for_tests()
    unplayable.reset_for_tests()
    yield s
    skip_rules.reset_for_tests()


def _track(store, f: Path, tid="t1", **kw) -> dict:
    d = {"id": tid, "title": f.stem, "artist": "a", "album": "b", "genre": [],
         "duration": SECONDS, "format": "FLAC", "path": str(f), "added_at": 1,
         "file_size": f.stat().st_size, "mtime": 1000.0}
    d.update(kw)
    store.upsert_track(d)
    return d


def _run(coro):
    return asyncio.run(coro)


# ── the measure ─────────────────────────────────────────────────────────────

def test_a_whole_file_decodes_clean(flacs):
    assert _run(flac_damage.check_local(str(flacs["good"]), SECONDS)) is None


def test_a_hole_is_measured_where_it_is(flacs):
    d = _run(flac_damage.check_local(str(flacs["mid"]), SECONDS))
    assert d is not None and d.errors >= 1
    # 256 KB of a ~1.3 Mbit/s stream: about 1.5 s; the frames the hole touches
    # at its edges go too
    assert 0.8 < d.missing_s < 3.5, d
    assert 0.3 * SECONDS < d.first_s < 0.5 * SECONDS, d
    assert "missing" in d.detail() and "silence" in d.detail()


def test_a_missing_end_counts(flacs):
    d = _run(flac_damage.check_local(str(flacs["tail"]), SECONDS))
    assert d is not None
    assert d.missing_s > 0.3, d
    assert d.first_s > 0.8 * SECONDS, d


def test_probe_reads_frames_split_across_reads():
    p = flac_damage.Probe()
    lines = b"".join(
        b"[Parsed_ashowinfo_0 @ 0x1] n:%d pts:%d pts_time:0 duration:4096 fmt:s32 "
        b"channels:2 chlayout:stereo rate:48000 nb_samples:4096 checksum:0\n" % (i, pts)
        for i, pts in enumerate([0, 4096, 8192 + 48000, 12288 + 48000]))
    for k in range(0, len(lines), 7):          # tiny reads cut every line
        p.feed(lines[k:k + 7])
    d = p.result((16384 + 48000) / 48000)
    assert d is not None and abs(d.missing_s - 1.0) < 1e-6 and abs(d.first_s - 8192 / 48000) < 1e-6


def test_tags_that_read_like_errors_are_not_damage(tmp_path, flacs):
    f = tmp_path / "tagged.flac"
    subprocess.run([FFMPEG, "-v", "error", "-y", "-i", str(flacs["good"]), "-c", "copy",
                    "-metadata", "title=Fatal Error (CRC failed, invalid)",
                    "-metadata", "comment=lost sync corrupt", str(f)], check=True)
    assert _run(flac_damage.check_local(str(f), SECONDS)) is None


def _appended(src: Path, dst: Path, tail: bytes) -> Path:
    dst.write_bytes(src.read_bytes() + tail)
    return dst


@pytest.mark.parametrize("kind", ["id3v1", "junk"])
def test_bytes_after_the_last_frame_are_not_damage(tmp_path, flacs, kind):
    # an ID3v1 tag (128 bytes, "TAG…") or trailing junk after the audio: the
    # FLAC parser logs errors, but every sample is there
    tail = (b"TAG" + b"Song".ljust(30, b"\0") + b"\0" * 95) if kind == "id3v1" \
        else bytes(range(256)) * 8
    f = _appended(flacs["good"], tmp_path / f"{kind}.flac", tail)
    assert _run(flac_damage.check_local(str(f), SECONDS)) is None


def test_an_unreadable_cover_is_not_damage(tmp_path, flacs):
    jpg = tmp_path / "bad.jpg"
    jpg.write_bytes(b"\xff\xd8\xff\xe0" + bytes(range(256)) * 4)   # a JPEG start, then junk
    f = tmp_path / "badcover.flac"
    f.write_bytes(flacs["good"].read_bytes())
    metaflac = shutil.which("metaflac")
    if not metaflac:
        pytest.skip("metaflac is not installed")
    subprocess.run([metaflac, f"--import-picture-from=3|image/jpeg||16x16x24|{jpg}", str(f)], check=True)
    assert _run(flac_damage.check_local(str(f), SECONDS)) is None


# ── waveform and transcode keep the length ──────────────────────────────────

def test_the_waveform_keeps_the_gap_in_place(flacs):
    from soniqboom.api.tracks import _compute_waveform_unbounded
    box = [SECONDS]
    wf = _run(_compute_waveform_unbounded(str(flacs["mid"]), 200, flac=box))
    peaks = wf["peaks"]
    assert len(box) == 1 and box[0] is not None
    d = box[0]
    flat = [i for i, v in enumerate(peaks) if v < 0.02]
    # exactly the bins of the measured gap are flat (200 bins over 12 s)
    lo = d.first_s / SECONDS * 200
    hi = (d.first_s + d.missing_s) / SECONDS * 200
    assert flat and abs(flat[0] - lo) <= 1.5 and abs(flat[-1] + 1 - hi) <= 1.5, (flat, lo, hi)
    assert len(flat) == flat[-1] - flat[0] + 1           # one stretch
    assert min(peaks[:int(lo) - 1] + peaks[int(hi) + 2:]) > 0.2
    # without the gap-keeping decode the hole vanishes (the old behaviour)
    old = _run(_compute_waveform_unbounded(str(flacs["mid"]), 200))
    assert min(old["peaks"]) > 0.2


def test_the_waveform_of_a_whole_file_is_unchanged(flacs):
    from soniqboom.api.tracks import _compute_waveform_unbounded
    box = [SECONDS]
    a = _run(_compute_waveform_unbounded(str(flacs["good"]), 200, flac=box))
    b = _run(_compute_waveform_unbounded(str(flacs["good"]), 200))
    assert box == [None]
    assert max(abs(x - y) for x, y in zip(a["peaks"], b["peaks"])) < 1e-3


@pytest.mark.parametrize("name", ["mid", "tail", "good"])
def test_the_transcode_filter_keeps_the_files_length(flacs, name):
    # the pump's command (stream._pump_pcm_to_wav): s24le stereo at the rate
    out = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-i", str(flacs[name]),
                          "-vn", "-ar", str(RATE), "-ac", "2", "-af", flac_damage.filters(SECONDS),
                          "-f", "s24le", "-acodec", "pcm_s24le", "pipe:1"],
                         capture_output=True).stdout
    assert abs(len(out) / (RATE * 2 * 3) - SECONDS) < 0.02


def test_the_pump_uses_the_filter_for_flac_only():
    import inspect
    from soniqboom.api import stream
    src = inspect.getsource(stream._pump_pcm_to_wav)
    assert 'src_ext == ".flac"' in src and "_flac_damage.filters(source_duration)" in src


def _decoded_seconds(data: bytes, tmp_path, ext: str) -> float:
    f = tmp_path / f"out.{ext}"
    f.write_bytes(data)
    pcm = subprocess.run([FFMPEG, "-v", "error", "-i", str(f), "-f", "s16le", "-ac", "1",
                          "-ar", "48000", "pipe:1"], capture_output=True).stdout
    return len(pcm) / (48000 * 2)


@pytest.mark.parametrize("seek", [0.0, 3.0])
def test_the_seeking_transcode_keeps_the_gaps(flacs, tmp_path, seek):
    # the MP3 / Ogg transcode (a phone, a bitrate cap, Subsonic timeOffset)
    from soniqboom.api import stream

    async def collect():
        out = b""
        async for chunk in stream._transcode_stream(flacs["mid"], seek, codec="mp3",
                                                    bitrate_kbps=128):
            out += chunk
        return out
    got = _decoded_seconds(_run(collect()), tmp_path, "mp3")
    assert abs(got - (SECONDS - seek)) < 0.15, got


def test_a_damaged_flac_is_served_from_its_transcode():
    import inspect
    from soniqboom.api import stream
    src = inspect.getsource(stream._serve_plan)
    assert '_damaged = ext == ".flac" and getattr(track, "defect", None) == "damaged"' in src
    assert "and not _damaged):" in src


# ── the mark ────────────────────────────────────────────────────────────────

def test_a_play_with_a_stored_waveform_is_checked_once(store, flacs, monkeypatch):
    # (the waveform endpoint served a waveform stored before the check existed)
    _track(store, flacs["mid"])
    forgot = []
    monkeypatch.setattr(flac_damage, "_forget_waveform", forgot.append)
    monkeypatch.setattr(flac_damage, "_PLAY_CHECKED", set())
    _run(flac_damage.check_played("t1"))
    t = store.get_track("t1")
    assert t["defect"] == "damaged" and t["defect_renderer"] == flac_damage.FOUND_PLAYING
    assert forgot == ["t1"]
    store.update_track_fields("t1", {f: None for f in flac_damage.FIELDS})
    _run(flac_damage.check_played("t1"))                     # once per run
    assert not store.get_track("t1").get("defect")


def test_a_clean_play_check_marks_nothing(store, flacs, monkeypatch):
    _track(store, flacs["good"], tid="g1")
    monkeypatch.setattr(flac_damage, "_PLAY_CHECKED", set())
    _run(flac_damage.check_played("g1"))
    assert not store.get_track("g1").get("defect")


def test_a_short_cached_transcode_of_a_flac_is_dropped(flacs, monkeypatch, tmp_path):
    # made by an older server: the gaps squeezed out, so it ended early
    from types import SimpleNamespace
    from soniqboom.api import stream
    from soniqboom.core import conversion_cache as cc
    wav = tmp_path / "cached.wav"
    subprocess.run([FFMPEG, "-v", "error", "-y", "-i", str(flacs["mid"]), str(wav)], check=True)
    purged = []

    async def fake_get(key):
        return wav
    monkeypatch.setattr(cc, "get_cached", fake_get)
    monkeypatch.setattr(cc, "_purge_entry", purged.append)
    got = stream._wav_audio_seconds(wav)                      # (the gap squeezed out)
    assert 0 < got < SECONDS - 1
    tr = SimpleNamespace(duration=got + 3.5)
    _run(stream._drop_short_flac_wav(tr, flacs["mid"], "t1", None))
    assert len(purged) == 1                                   # over 3 s short: dropped
    _run(stream._drop_short_flac_wav(SimpleNamespace(duration=got + 1), flacs["mid"], "t1", None))
    assert len(purged) == 1                                   # within 3 s: kept
    _run(stream._drop_short_flac_wav(tr, Path("x.mp3"), "t1", None))
    assert len(purged) == 1                                   # not a FLAC: never looked at


def test_record_marks_and_clears(store, flacs):
    _track(store, flacs["mid"])
    d = _run(flac_damage.check_local(str(flacs["mid"]), SECONDS))
    assert flac_damage.record("t1", d, flac_damage.FOUND_PLAYING,
                              size=flacs["mid"].stat().st_size)
    t = store.get_track("t1")
    assert t["defect"] == "damaged" and "missing" in t["defect_detail"]
    assert t["defect_renderer"] == flac_damage.FOUND_PLAYING
    assert not skip_rules.cant_play(t)              # it still plays: never passed by
    assert "damaged" in store_mod._status_keys(t)   # status:damaged
    # the same finding again changes nothing; a clean decode takes it off
    assert not flac_damage.record("t1", d, flac_damage.FOUND_PLAYING)
    assert flac_damage.record("t1", None, flac_damage.FOUND_CHECK)
    assert store.get_track("t1").get("defect") is None


def test_a_copy_of_another_size_is_not_judged(store, flacs):
    _track(store, flacs["mid"])
    d = _run(flac_damage.check_local(str(flacs["mid"]), SECONDS))
    assert not flac_damage.record("t1", d, flac_damage.FOUND_PLAYING, size=123)
    assert store.get_track("t1").get("defect") is None


def test_a_scan_time_defect_is_kept(store, flacs):
    _track(store, flacs["mid"], defect="corrupt", defect_detail="x")
    d = _run(flac_damage.check_local(str(flacs["mid"]), SECONDS))
    assert not flac_damage.record("t1", d, flac_damage.FOUND_PLAYING)
    assert not flac_damage.record("t1", None, flac_damage.FOUND_CHECK)
    assert store.get_track("t1")["defect"] == "corrupt"


def test_the_mark_follows_the_file_on_rescan(store, flacs):
    old = _track(store, flacs["mid"])
    flac_damage.record("t1", flac_damage.Damage(2.0, 4.0, 3, SECONDS),
                       flac_damage.FOUND_CHECK)
    old = store.get_track("t1")
    same = {k: v for k, v in old.items() if not k.startswith("defect")}
    _carry_enrichment(old, same)
    assert same["defect"] == "damaged"
    changed = dict(same, file_size=old["file_size"] + 1)
    for k in flac_damage.FIELDS:
        changed.pop(k, None)
    _carry_enrichment(old, changed)
    assert changed.get("defect") is None
    touched = {k: v for k, v in old.items() if not k.startswith("defect")}
    touched["mtime"] = 2000.0
    _carry_enrichment(old, touched)
    assert touched.get("defect") is None


# ── the library check ───────────────────────────────────────────────────────

def test_the_library_check_marks_local_files(store, flacs, monkeypatch):
    monkeypatch.setattr(flac_damage, "_forget_waveform", lambda tid: None)
    _track(store, flacs["good"], "g")
    _track(store, flacs["mid"], "m")
    _track(store, flacs["good"], "was", defect="damaged", defect_detail="old",
           defect_evidence={"size": flacs["good"].stat().st_size, "mtime": 1000.0})

    async def go():
        flac_damage.start_check()
        while flac_damage.is_running():
            await asyncio.sleep(0.05)
    _run(go())
    st = flac_damage.get_status()
    assert (st["total"], st["checked"], st["damaged"], st["cleared"]) == (3, 3, 1, 1), st
    assert [f["id"] for f in st["found"]] == ["m"]
    assert store.get_track("m")["defect"] == "damaged"
    assert store.get_track("g").get("defect") is None
    assert store.get_track("was").get("defect") is None


def test_a_share_file_streams_into_the_check(tmp_path, flacs):
    from _ftp_server import FtpServer
    from soniqboom.core.filesource import FTPFileSource
    lib = tmp_path / "share" / "lib"
    lib.mkdir(parents=True)
    shutil.copy(flacs["mid"], lib / "mid.flac")
    shutil.copy(flacs["good"], lib / "good.flac")
    srv = FtpServer(lib.parent).start()
    try:
        src = FTPFileSource("127.0.0.1", port=srv.port, remote_path="/lib")
        d, n = _run(flac_damage.check_stream(src, "/mid.flac", SECONDS))
        assert n == (lib / "mid.flac").stat().st_size
        local = _run(flac_damage.check_local(str(flacs["mid"]), SECONDS))
        assert d is not None and abs(d.missing_s - local.missing_s) < 0.01
        d2, n2 = _run(flac_damage.check_stream(src, "/good.flac", SECONDS))
        assert d2 is None and n2 == (lib / "good.flac").stat().st_size
        src.close()
    finally:
        srv.stop()
