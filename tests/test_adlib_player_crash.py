# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""An AdLib player that crashes on a tune (AdPlug 2.4 on an AdLib Tracker 2
tune with a volume effect on a channel without an instrument).

The render runs in a shell pipe whose exit status is ffmpeg's, so a crash
went unseen: a tune cut short was kept as if whole, one that crashed at once
was called corrupt, and the per-channel pass crashed once per subsong tried.
The players here are stand-ins named and answering like the real ones; the
last test plays the real tune where oplvoices 1.3 and the file are present.
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from soniqboom.api import stream, voices
from soniqboom.core import unplayable as U

FAKE = r'''import os, resource, signal, struct, sys
a = sys.argv[1:]
if "--version" in a:
    print("oplvoices @VER@ (2.4)"); sys.exit(0)
with open(@RUNS@, "a") as f:
    f.write(" ".join(a) + "\n")
ss = int(a[a.index("-s") + 1]) if "-s" in a else 0
own = "-w" in a or "-v" in a
rate = int(a[a.index("-r" if own else "-f") + 1])
secs, crash = @PLAN@.get(ss, (0, False))
fd = -1
to = a[a.index("-w" if own else "-d") + 1] if "-v" not in a else None
if to: fd = {"-": 1, "/dev/fd/3": 3}.get(to) or os.open(to, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
if fd >= 0:
    pcm = struct.pack("<hh", 12000, 12000) * 50 + struct.pack("<hh", -12000, -12000) * 50
    out = b"RIFF\xff\xff\xff\xffWAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 2, rate, rate * 4, 4, 16)
    out += b"data\xff\xff\xff\xff" + pcm * int(secs * rate / 100)
    while out:
        out = out[os.write(fd, out):]
if crash:
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.kill(os.getpid(), signal.SIGSEGV)
print("seconds=%.3f" % secs, file=sys.stderr if fd == 1 else sys.stdout)
'''

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")


@pytest.fixture
def player(tmp_path, monkeypatch):
    """``make(plan, name, ver)``: a player whose subsong N plays ``plan[N]`` =
    (seconds, crashes then?); ``runs()``: its runs so far."""
    log = tmp_path / "runs"
    monkeypatch.setattr(stream, "_rtmp", lambda: str(tmp_path))
    monkeypatch.setattr("soniqboom.core.merger._is_bundled", lambda: False)
    monkeypatch.setattr(stream.settings, "adplay_path", "", raising=False)
    bins = tmp_path / "bin"
    bins.mkdir()
    real = shutil.which
    monkeypatch.setattr(shutil, "which", lambda n, *a, **k: (
        str(bins / n) if (bins / n).exists() else None if n in ("adplay", "oplvoices") else real(n, *a, **k)))

    def make(plan, name="oplvoices", ver="1.3"):
        py = tmp_path / f"{name}.py"
        py.write_text(FAKE.replace("@VER@", ver).replace("@RUNS@", repr(str(log)))
                      .replace("@PLAN@", repr(plan)))
        b = bins / name
        b.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{py}" "$@"\n')
        b.chmod(0o755)
        voices._OPL_VERSIONS.clear()
        voices._OPL_FAILED.clear()
        U._labels.clear()
        return str(b)
    return SimpleNamespace(make=make, runs=lambda: log.read_text().splitlines() if log.exists() else [])


@pytest.fixture
def tune(tmp_path):
    f = tmp_path / "tune.a2m"
    f.write_bytes(b"_A2module_" + b"\0" * 64)
    return f


@pytest.fixture
def track(tune, monkeypatch):
    """The library's record of ``tune``, and the play its render is for."""
    rec = {"id": "t1", "title": "Tune", "path": str(tune), "file_size": tune.stat().st_size, "mtime": 5.0}
    told = []
    store = SimpleNamespace(get_track=lambda tid: rec if tid == "t1" else None,
                            update_track_fields=lambda tid, f: rec.update(f),
                            forget_waveforms=lambda ids: None, _tracks={"t1": rec})
    monkeypatch.setattr(U, "_store", lambda: store)
    monkeypatch.setattr(U, "_broadcast", told.append)
    U.set_play("t1", tune, bare=True, remote=False)
    yield SimpleNamespace(rec=rec, told=told, store=store)
    U._play.set(None)
    U.reset_for_tests()


def test_which_player_renders(player, tmp_path, monkeypatch):
    assert stream._adlib_player() is None
    adplay = player.make({}, name="adplay")
    assert stream._adlib_player() == adplay
    old = player.make({}, ver="1.2")                    # (it has the system's AdPlug)
    assert stream._adlib_player() == adplay and voices._oplvoices_serves(old)
    new = player.make({}, ver="1.3")
    assert stream._adlib_player() == new
    monkeypatch.setattr(stream.settings, "adplay_path", adplay)
    assert stream._adlib_player() == adplay             # (Settings' own comes first)


@pytest.mark.parametrize("name", ["oplvoices", "adplay"])
async def test_a_crash_at_once_is_told_and_not_probed(player, tune, track, name):
    player.make({0: (0, True), 1: (2, False)}, name=name)
    with pytest.raises(U.RenderRefusal) as e:
        await stream._render_adlib(tune)
    assert e.value.status_code == 422 and "crashed on this tune" in e.value.detail
    assert "corrupt" not in e.value.detail and "SIGSEGV" in e.value.why
    assert len(player.runs()) == 1
    assert not track.rec.get("defect")
    assert not list(tune.parent.glob("*.wav*"))         # (nor a status file left)


@pytest.mark.parametrize("name", ["oplvoices", "adplay"])
async def test_a_tune_cut_by_a_crash_plays_and_is_marked_partial(player, tune, track, name):
    player.make({0: (3, True)}, name=name)
    out = await stream._render_adlib(tune)
    assert stream._wav_audio_seconds(out) == pytest.approx(3, abs=0.1)
    assert track.rec["defect"] == "partial" and track.told == ["t1"]
    assert "only the first 0:0" in track.rec["defect_detail"]
    assert track.rec["defect_renderer"].startswith(name)
    # …a re-read of the same file keeps it, a changed file doesn't
    new = {"file_size": track.rec["file_size"], "mtime": 5.0}
    U.carry(track.rec, new)
    assert new["defect"] == "partial"
    new = {"file_size": 99, "mtime": 6.0}
    U.carry(track.rec, new)
    assert "defect" not in new
    # …and a player that gets to the end takes it off.
    player.make({0: (4, False)}, name=name)
    out = await stream._render_adlib(tune)
    assert stream._wav_audio_seconds(out) == pytest.approx(4, abs=0.1)
    assert track.rec["defect"] is None and track.rec["defect_evidence"] is None
    assert not list(tune.parent.glob("*.status"))


@pytest.fixture(params=["bundled", "no ffmpeg"])
def alone(request, player, monkeypatch):
    """The player without the resampler's pipe: the Mac app, or no ffmpeg."""
    if request.param == "bundled":
        monkeypatch.setattr("soniqboom.core.merger._is_bundled", lambda: True)
    else:
        which = shutil.which
        monkeypatch.setattr(shutil, "which", lambda n, *a, **k: None if "ffmpeg" in str(n) else which(n, *a, **k))


async def test_a_crash_without_the_pipe(player, alone, tune, track):
    player.make({0: (0, True), 1: (2, False)})
    with pytest.raises(U.RenderRefusal) as e:
        await stream._render_adlib(tune)
    assert e.value.status_code == 422 and "crashed on this tune" in e.value.detail and len(player.runs()) == 1
    player.make({0: (3, True)})
    out = await stream._render_adlib(tune)
    assert stream._wav_audio_seconds(out) == pytest.approx(3, abs=0.1) and track.rec["defect"] == "partial"
    player.make({0: (0, False)})                        # (a file it can't read isn't a crash)
    with pytest.raises(Exception) as e:
        await stream._render_adlib(tune)
    assert e.value.status_code == 422 and "crashed" not in e.value.detail
    assert not list(tune.parent.glob("*.wav.status"))


async def test_a_newer_player_ends_the_mark_the_cut_render_and_its_length(player, tune, track, monkeypatch):
    from soniqboom.core import conversion_cache as cc
    dropped = []
    monkeypatch.setattr(cc, "drop_track", dropped.append)
    player.make({0: (3, True)}, name="adplay")
    await stream._render_adlib(tune)
    track.rec["duration"] = 3.0
    assert await U.sweep_stale(track.store) == 0 and track.rec["defect"] == "partial" and not dropped
    player.make({0: (4, False)})                        # (oplvoices 1.3 comes, however it was installed)
    assert await U.sweep_stale(track.store) == 1
    assert track.rec["defect"] is None and dropped == ["t1"] and track.rec["duration"] == 180.0


def test_drop_track_drops_that_tracks_renders_only(monkeypatch):
    from soniqboom.core import conversion_cache as cc
    gone = []
    monkeypatch.setattr(cc, "_meta", {k: {"path": k} for k in ("t1__sub0__adlib", "t1__sub3__adlib", "t10__sub0__adlib")})
    monkeypatch.setattr(cc, "_purge_entry", lambda k, e=None: gone.append(k))
    assert cc.drop_track("t1") == 2 and gone == ["t1__sub0__adlib", "t1__sub3__adlib"]


async def test_a_casts_cut_render_marks_its_track_and_only_its(player, tune, track, monkeypatch):
    from soniqboom.core import cast_render
    U._play.set(None)

    async def rec(tid):
        return SimpleNamespace(id="t1", path=str(tune), format="AdLib Tracker 2", start_subsong=None,
                               subsongs=None, default_subsong=None)

    async def family(fam, tid, f, ext, idx, track=None):
        return await stream._render_adlib(f, idx), "k"
    monkeypatch.setattr("soniqboom.core.data.get_track", rec)
    monkeypatch.setattr(stream, "render_chip_family", family)
    player.make({0: (3, True)})
    out, kind = await cast_render.prepare_source_for_stream(track_id="t1", track_path=str(tune))
    assert kind == "wav" and track.rec["defect"] == "partial"
    assert U.current_play() is None


def test_a_version_that_didnt_answer_is_asked_again(player, monkeypatch):
    from soniqboom.core import forksafe
    b = player.make({})
    run, asked = forksafe.run, []

    def slow(*a, **k):
        asked.append(1)
        raise OSError("busy")
    monkeypatch.setattr(forksafe, "run", slow)
    assert voices._oplvoices_version(b) == (0, 0) == voices._oplvoices_version(b) and len(asked) == 1
    monkeypatch.setattr(forksafe, "run", run)
    monkeypatch.setattr(voices, "_OPL_RETRY_S", 0.0)
    assert voices._oplvoices_version(b) == (1, 3)


async def test_a_scans_partial_and_another_tune_are_left_alone(player, tune, track):
    track.rec.update(defect="partial", defect_detail="a sample is missing")
    player.make({0: (3, True)})
    await stream._render_adlib(tune)
    assert track.rec["defect_detail"] == "a sample is missing"
    player.make({0: (3, False)})
    await stream._render_adlib(tune)
    assert track.rec["defect"] == "partial"
    track.rec.update(defect=None, defect_detail=None)
    U.set_play("t1", tune, bare=False, remote=False)    # (a picked subsong)
    player.make({2: (3, True)})
    await stream._render_adlib(tune, 2)
    assert not track.rec["defect"]


async def test_an_empty_first_subsong_is_still_probed_up_to_a_crash(player, tune, track):
    player.make({0: (0.05, False), 1: (0.05, False), 2: (3, False)})
    out = await stream._render_adlib(tune)
    assert stream._wav_audio_seconds(out) == pytest.approx(3, abs=0.1) and len(player.runs()) == 3
    player.make({0: (0.05, False), 1: (0, True), 2: (3, False)})
    with pytest.raises(U.RenderRefusal):
        await stream._render_adlib(tune)
    assert len(player.runs()) == 5


async def test_the_meter_pass_stops_at_the_first_crash(player, tune, tmp_path, monkeypatch):
    player.make({n: (0, True) for n in range(20)})
    wav = tmp_path / "ref.wav"
    wav.write_bytes(stream._build_wav_header(44100, 2, 44100, 16) + b"\0" * 44100 * 4)
    monkeypatch.setattr(voices, "_still_wanted", lambda key: True)
    ent = {"src": tune, "subsong": 0, "cache_key": "k", "family": "adlib"}
    assert await voices._opl_vu(ent, wav, "adlib:t1") is None
    assert len(player.runs()) == 1


async def test_a_mark_of_adplays_ends_once_oplvoices_renders(player):
    player.make({}, name="adplay")
    was = await U.fingerprint("adplay", "adlib", fresh=True)
    player.make({}, ver="1.3")
    assert await U.fingerprint("adplay", "adlib", fresh=True) != was
    assert (await U.renderer_label("oplvoices", fresh=True)) == "oplvoices 1.3"


# (Modland's "Ad Lib/AdLib Tracker 2/Konakonaa/ff2-rebel-orch-pann.a2m")
REAL = Path(os.environ.get("SB_A2M_CRASH_TUNE") or "/nonexistent")
_own = shutil.which("oplvoices")


@pytest.mark.skipif(not (_own and REAL.is_file() and voices._oplvoices_version(_own) >= (1, 3)),
                    reason="oplvoices 1.3 not here, or SB_A2M_CRASH_TUNE not set")
async def test_the_tune_adplug_2_4_crashes_on_plays_to_its_end():
    ended: dict = {}
    out = await stream._render_adlib_one(_own, REAL, 0, ended=ended)
    try:
        assert ended == {"crash": 0}
        assert stream._wav_audio_seconds(out) == pytest.approx(127.88, abs=0.05)
    finally:
        out.unlink(missing_ok=True)
