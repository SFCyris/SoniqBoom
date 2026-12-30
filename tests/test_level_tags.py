"""Settings › "Use loudness tags": iTunes Sound Check (``iTunNORM``) read at
scan and — for a track scanned before — as it plays (render-status), and a
file with ReplayGain tags measured when a player that ignores the tags asks
(prewarm ``level=measured`` → ``loudness.request_native(tagged=True)``).
"""
from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path

import pytest

from soniqboom.core import loudness as L
from soniqboom.core import store as S
from soniqboom.core.metadata import extract, soundcheck_of, soundcheck_of_file

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg absent")

# 0xA00 = 2560 → −10·log10(2.56) = −4.08 dB; peak 0x7D70 = 32112 / 32768
NORM = " 00000A00 000009C4 00001900 00001860 00024CA8 00024CA8 00007D70 00007A12 00024CA8 00024CA8"
QUIET = " 000001F4 000001F4 0 0 0 0 00004000 00004000 0 0"      # 500 → +3.01 dB, peak 0.5


@pytest.fixture(autouse=True)
def _fresh():
    L.reset_for_tests()
    yield
    L.reset_for_tests()


def _sine(path: Path, amp: float = 0.5) -> Path:
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"sine=f=997:d=4,volume={amp}", str(path)], check=True)
    return path


def _mp3(path: Path, norm: "str | None") -> Path:
    from mutagen.id3 import COMM, ID3
    _sine(path)
    if norm is not None:
        t = ID3(path)
        t.add(COMM(encoding=0, lang="eng", desc="iTunNORM", text=[norm]))
        t.save()
    return path


def _m4a(path: Path, norm: str) -> Path:
    from mutagen.mp4 import MP4, MP4FreeForm
    _sine(path)
    m = MP4(path)
    m["----:com.apple.iTunes:iTunNORM"] = [MP4FreeForm(norm.encode())]
    m.save()
    return path


def test_sound_check_values():
    g, p = soundcheck_of(NORM)
    assert g == pytest.approx(-4.08, abs=0.005) and p == pytest.approx(32112 / 32768, abs=1e-6)
    assert soundcheck_of(QUIET) == (pytest.approx(3.01, abs=0.005), 0.5)
    assert soundcheck_of(" 000003E8 000003E8 0 0 0 0 0 0 0 0")[0] == 0.0     # (never −0.0)
    for bad in ("", "not hex", "00000A00 000009C4", " 0 0 0 0 0 0 0 0 0 0", None):
        assert soundcheck_of(bad) is None


@needs_ffmpeg
def test_a_scan_reads_sound_check_from_mp3_and_m4a(tmp_path):
    a = extract(_mp3(tmp_path / "a.mp3", NORM), "a")
    assert a.soundcheck_gain == pytest.approx(-4.08, abs=0.005)
    assert a.soundcheck_peak == pytest.approx(0.98, abs=0.001)
    assert a.replaygain_track_gain is None
    b = extract(_m4a(tmp_path / "b.m4a", QUIET), "b")
    assert b.soundcheck_gain == pytest.approx(3.01, abs=0.005) and b.soundcheck_peak == 0.5
    assert a.soundcheck_read is True and b.soundcheck_read is True
    c = extract(_mp3(tmp_path / "c.mp3", None), "c")
    assert c.soundcheck_gain is None and c.soundcheck_peak is None
    assert soundcheck_of_file(tmp_path / "c.mp3") == {}
    assert soundcheck_of_file(tmp_path / "missing.mp3") == {}


@pytest.fixture
def store(monkeypatch):
    s = S.TrackStore()
    monkeypatch.setattr(S, "_store", s)
    from soniqboom.api import stream
    stream._SC_CHECKED.clear()
    yield s
    stream._SC_CHECKED.clear()


def _add(store, tid: str, path: str, **kw):
    d = {"id": tid, "title": tid, "artist": "a", "album": "b", "genre": [], "duration": 4.0,
         "format": "MP3", "path": path, "added_at": 1, "file_size": 1, "mtime": 1000.0}
    d.update(kw)
    store.upsert_track(d)
    from soniqboom.models.track import Track
    return Track(**store.get_track(tid))


async def _settle():
    from soniqboom.api import stream
    while stream._SC_TASKS:
        await asyncio.gather(*list(stream._SC_TASKS))


@needs_ffmpeg
@pytest.mark.asyncio
async def test_render_status_reads_an_older_scans_sound_check_once(store, tmp_path, monkeypatch):
    """Cold (track A: never looked at — read in the background, stored with
    ``soundcheck_read``, its next status carries the value) and warm (track
    B: the field is there — no file read); a file without the tag is read
    once and marked; a share, archive member, tagged or other file never."""
    from soniqboom.api import stream
    from soniqboom.core import metadata
    reads = []
    real = metadata._soundcheck_file_read
    monkeypatch.setattr(metadata, "_soundcheck_file_read", lambda p: reads.append(p) or real(p))
    a = _add(store, "A", str(_mp3(tmp_path / "a.mp3", NORM)))
    assert await stream._soundcheck_of_track("A", a) == "pending"     # (no read on the request)
    await _settle()
    stored = store.get_track("A")
    assert stored["soundcheck_gain"] == pytest.approx(-4.08, abs=0.005) and stored["soundcheck_read"]
    from soniqboom.models.track import Track
    sc = await stream._soundcheck_of_track("A", Track(**stored))
    assert sc[0] == pytest.approx(-4.08, abs=0.005) and len(reads) == 1

    b = _add(store, "B", str(tmp_path / "gone.m4a"), soundcheck_gain=3.01, soundcheck_peak=0.5)
    assert await stream._soundcheck_of_track("B", b) == [3.01, 0.5]
    assert len(reads) == 1                                  # (warm: no file read)

    c = _add(store, "C", str(_mp3(tmp_path / "c.mp3", None)))
    assert await stream._soundcheck_of_track("C", c) == "pending"
    await _settle()
    assert store.get_track("C")["soundcheck_read"] is True
    assert store.get_track("C").get("soundcheck_gain") is None
    stream._SC_CHECKED.clear()                              # (a new server run)
    assert await stream._soundcheck_of_track("C", Track(**store.get_track("C"))) is None
    assert len(reads) == 2                                  # (marked: never read again)
    for tid, p, kw in (("D", "smb://nas/m/d.mp3", {"file_size": 0}), ("E", f"{tmp_path}/x.zip::e.mp3", {}),
                       ("F", str(tmp_path / "a.mp3"), {"replaygain_track_gain": -2.0}),
                       ("G", str(tmp_path / "g.flac"), {}),
                       ("H", str(tmp_path / "a.mp3"), {"soundcheck_read": True})):
        assert await stream._soundcheck_of_track(tid, _add(store, tid, p, **kw)) is None
    await _settle()
    assert len(reads) == 2


@needs_ffmpeg
@pytest.mark.asyncio
async def test_a_share_file_is_read_from_its_cached_copy_only(store, tmp_path, monkeypatch):
    """A share's MP3: no cached copy → nothing read, nothing marked, asked
    again on a later play; with a copy of that file version → read from it."""
    from soniqboom.api import stream
    from soniqboom.core import remote_cache
    copy = _mp3(tmp_path / "copy.mp3", NORM)
    asked = []

    class _Cache:
        have = None

        def get_cached(self, share, rel, *, ident=None):
            asked.append((share, rel, ident))
            return self.have
    cache = _Cache()
    monkeypatch.setattr(remote_cache, "get_cache", lambda: cache)
    monkeypatch.setattr("soniqboom.core.filesource.parse_remote_path",
                        lambda p: ("share1", "/m/s.mp3"))
    t = _add(store, "S", "smb://nas/m/s.mp3", file_size=4321, mtime=77.0)
    assert await stream._soundcheck_of_track("S", t) == "pending"
    await _settle()
    assert asked == [("share1", "/m/s.mp3", (4321, 77.0))]
    assert store.get_track("S").get("soundcheck_read") is None and "S" not in stream._SC_CHECKED
    cache.have = copy                                       # (a play cached it)
    assert await stream._soundcheck_of_track("S", t) == "pending"
    await _settle()
    assert store.get_track("S")["soundcheck_gain"] == pytest.approx(-4.08, abs=0.005)
    assert store.get_track("S")["soundcheck_read"] is True


def test_a_malformed_peak_is_dropped_and_txxx_is_read(tmp_path):
    g, p = soundcheck_of(" 00000A00 000009C4 0 0 0 0 FFFFFFFF FFFFFFFF 0 0")
    assert g == pytest.approx(-4.08, abs=0.005) and p == 0.0
    from soniqboom.core.metadata import _soundcheck_fields
    assert _soundcheck_fields(" 00000A00 000009C4 0 0 0 0 FFFFFFFF FFFFFFFF 0 0")["soundcheck_peak"] is None


@needs_ffmpeg
def test_a_txxx_itunnorm_any_case(tmp_path):
    from mutagen.id3 import ID3, TXXX
    f = _sine(tmp_path / "t.mp3")
    t = ID3(f)
    t.add(TXXX(encoding=3, desc="ITUNNORM", text=[QUIET]))
    t.save()
    m = extract(f, "t")
    assert m.soundcheck_gain == pytest.approx(3.01, abs=0.005) and m.soundcheck_read is True


def test_a_tagged_file_is_a_candidate_only_when_asked():
    t = {"id": "t", "path": "/m/t.flac", "format": "FLAC", "replaygain_track_gain": -3.0}
    assert not L.native_candidate(t)
    assert L.native_candidate(t, tagged=True)
    assert not L.native_candidate({**t, "loudness": {"0": [-9.0, 0.9]}}, tagged=True)
    assert not L.native_candidate({**t, "path": "smb://nas/t.flac"}, tagged=True)


@needs_ffmpeg
@pytest.mark.asyncio
async def test_a_tagged_file_is_measured_on_request_and_kept_on_rescan(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "_store", S.TrackStore())
    st = S.get_store()
    w = _sine(tmp_path / "t.wav")
    base = {"title": "t", "artist": "x", "album": "", "format": "WAV", "duration": 4.0,
            "added_at": 1, "file_size": 1000, "mtime": 5}
    st.upsert_tracks_batch([{**base, "id": "tg", "path": str(w), "replaygain_track_gain": -3.2},
                            {**base, "id": "tg2", "path": str(w), "replaygain_track_gain": -1.0}])
    assert L.request_native("tg2") is False                 # (tags win unless asked)
    assert L.request_native("tg", tagged=True) is True
    t0 = asyncio.get_running_loop().time()
    while L._QUEUED or (L._WORKER is not None and not L._WORKER.done() and L._QUEUE):
        assert asyncio.get_running_loop().time() - t0 < 30
        await asyncio.sleep(0.05)
    L.flush()
    tg = st.get_track("tg")
    assert tg["replaygain_track_gain"] == -3.2
    assert -30 < tg["loudness"]["0"][0] < 0                 # measured, tags kept
    assert st.get_track("tg2").get("loudness") is None
    # a rescan of the same file keeps the measurement; a file whose tags
    # appeared since does not carry an untagged measurement
    again = {**base, "id": "tg", "path": str(w), "replaygain_track_gain": -3.2}
    S._carry_loudness(tg, again)
    assert again["loudness"] == tg["loudness"]
