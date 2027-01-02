# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""XMIDI files holding several songs: each song that plays a note is a tune
of its own (``metadata.xmidi_tune_fields``).

* The scan reads the song list from the file's IFF structure ("FORM XDIR"
  INFO count, "CAT XMID" of "FORM XMID"s) and which songs play a note (an
  EVNT note-on of non-zero velocity) — no midirender run for that — and each
  tune's length from ``midirender -i -n``.  A song without a note (The
  Legend of Kyrandia 2's initialisation stubs) is no tune: it is never
  offered, and the file's default tune is its first song that plays.
* A tune's render is ``midirender -n <song>`` with the play's own synth
  arguments, cached per tune (``stream.midi_cache_key``: ``sub{N}`` next to
  the id); a single-song file and every other MIDI file keep the key and the
  command they always had.
* Records scanned before learn the list on their play / Track Info
  (``stream.xmidi_tunes``) and at start-up (``repair.fill_tune_lengths``).
* Exports of a chosen tune: Save audio, the MIDI file, the Logic Pro project.

Real files: internal/testdata/gamemidi/xmidi (Kyrandia 2's K2INTRO.XMI: 22
songs, 4 without a note; K2TEST1.XMI: 4 songs, 2 without; single-song files
of Ultima Underworld, Eye of the Beholder III, SimCity 2000)."""
from __future__ import annotations

import asyncio
import hashlib
import io
import math
import shutil
import struct
import subprocess
import wave
import zipfile
from pathlib import Path

import pytest

from soniqboom.api import stream
from soniqboom.config import settings
from soniqboom.core import conversion_cache as cc
from soniqboom.core import metadata as md

from test_export_audio import ROOT, app  # noqa: F401 — app is a fixture
from test_export_logic import _logic_zip, _smf

XMIDI = ROOT / "internal" / "testdata" / "gamemidi" / "xmidi"
K2INTRO = XMIDI / "Kyrandia 2" / "K2INTRO.XMI"
K2TEST1 = XMIDI / "Kyrandia 2" / "K2TEST1.XMI"
UW06 = XMIDI / "Ultima Underworld" / "uw06.xmi"
MIDIRENDER = shutil.which("midirender")
K2_SLOTS = [2, 3, 4, 5, 6, 7, 8, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21]

needs_k2 = pytest.mark.skipif(not (K2INTRO.is_file() and UW06.is_file() and MIDIRENDER),
                              reason="midirender / internal/testdata/gamemidi/xmidi absent")


# ── XMIDI files built here ──────────────────────────────────────────────────

def _chunk(cid: bytes, body: bytes) -> bytes:
    return cid + struct.pack(">I", len(body)) + body + (b"\0" if len(body) & 1 else b"")


def _song(notes=(), *, vel=100, timb=True) -> bytes:
    """A FORM XMID: a tempo, a program change, then ``notes`` (60 ticks — half
    a second — apart), the end of the track."""
    ev = bytearray(b"\xff\x51\x03\x07\xa1\x20\xc0\x00")
    for n in notes:
        ev += b"\x90" + bytes([n, vel, 30]) + bytes([60])     # note, velocity, duration; delay
    ev += b"\xff\x2f\x00"
    body = b"XMID" + (_chunk(b"TIMB", struct.pack("<H", 0)) if timb else b"") + _chunk(b"EVNT", bytes(ev))
    return _chunk(b"FORM", body)


def _xmi(*songs: bytes, count: "int | None" = None) -> bytes:
    n = len(songs) if count is None else count
    return (_chunk(b"FORM", b"XDIR" + _chunk(b"INFO", struct.pack("<H", n)))
            + _chunk(b"CAT ", b"XMID" + b"".join(songs)))


def test_the_song_list_is_read_from_the_iff_structure():
    stub = _song()                                       # (meta events only: an init stub)
    quiet = _song((60, 64), vel=0)                       # (note-ons of velocity 0: no note)
    a, b = _song((60, 64, 67)), _song((72,), timb=False)
    assert md.xmidi_songs(_xmi(stub, a, quiet, b)) == [False, True, False, True]
    assert md.xmidi_songs(_xmi(a)) == [True]
    # the INFO count bounds the list, as midirender's sequencer reads it
    assert md.xmidi_songs(_xmi(stub, a, b, count=2)) == [False, True]
    # a SysEx and a pitch bend before the note are stepped over
    sx = _chunk(b"FORM", b"XMID" + _chunk(b"EVNT", b"\xf0\x03\x41\x10\xf7\xe0\x00\x40\x05"
                                                   b"\x91\x3c\x40\x81\x00\xff\x2f\x00"))
    assert md.xmidi_songs(_xmi(sx)) == [True]
    # not an XMIDI file read this way
    for junk in (b"", b"MThd\0\0\0\6", _chunk(b"FORM", b"XMID") + b"x" * 8,
                 _chunk(b"FORM", b"XDIR" + _chunk(b"INFO", b"\1\0")) + b"LIST\0\0\0\4XMID"):
        assert md.xmidi_songs(junk) is None


@pytest.mark.skipif(not MIDIRENDER, reason="midirender absent")
def test_a_built_file_gets_its_tune_list(tmp_path, monkeypatch):
    f = tmp_path / "s.xmi"
    f.write_bytes(_xmi(_song(), _song((60,)), _song(), _song((64, 67))))
    got = md.xmidi_tune_fields(f)
    assert (got["tune_slots"], got["subsongs"]) == ([1, 3], 2)
    # (midirender's lengths: one note, then two half a second apart — plus its own end)
    assert got["duration"] == got["tune_lengths"][0] and 0 < got["tune_lengths"][0] < got["tune_lengths"][1]
    f.write_bytes(_xmi(_song((60,))))
    assert md.xmidi_tune_fields(f) == {"tune_slots": [0]}          # (one tune: the mark alone)
    f.write_bytes(_xmi(_song(), _song((60,))))
    one = md.xmidi_tune_fields(f)                                   # (one tune, not the first song)
    assert one["tune_slots"] == [1] and "subsongs" not in one and one["duration"] > 0
    f.write_bytes(b"MThd\0\0\0\6")
    assert md.xmidi_tune_fields(f) == {}
    # without midirender: no list that would need its lengths (read once it is there)
    monkeypatch.setattr(md, "find_midirender", lambda: None)
    f.write_bytes(_xmi(_song(), _song((60,)), _song((64,))))
    assert md.xmidi_tune_fields(f) == {}
    f.write_bytes(_xmi(_song((60,))))
    assert md.xmidi_tune_fields(f) == {"tune_slots": [0]}


# ── The real files ──────────────────────────────────────────────────────────

def _midirender_songs(path: Path) -> int:
    out = subprocess.run([MIDIRENDER, "-i", str(path)], capture_output=True, text=True,
                         timeout=30).stdout
    return int(out.split("songs=", 1)[1].split()[0])


@pytest.mark.skipif(not (XMIDI.is_dir() and MIDIRENDER), reason="midirender / test data absent")
def test_the_iff_count_and_notes_agree_with_midirender_on_every_real_file(tmp_path):
    files = sorted(p for p in XMIDI.rglob("*") if p.suffix.lower() == ".xmi")
    assert len(files) >= 8
    for f in files:
        songs = md.xmidi_songs(f.read_bytes())
        assert songs is not None and len(songs) == _midirender_songs(f), f.name
        for k, plays in enumerate(songs):
            # midirender -s midi: exit 1 "the song played no MIDI note"
            rc = subprocess.run([MIDIRENDER, "-s", "midi", "-n", str(k), str(f),
                                 str(tmp_path / "o.mid")], capture_output=True, timeout=60).returncode
            assert (rc == 0) == plays, (f.name, k, rc)
            if plays:
                # (and the synth plays it: an OPL3 render of it is audio, not "played nothing")
                r = subprocess.run([MIDIRENDER, *stream._midirender_args(".xmi", "opl3"), "-n",
                                    str(k), str(f), str(tmp_path / "o.wav")],
                                   capture_output=True, timeout=120)
                assert r.returncode == 0, (f.name, k, r.stderr)
    assert [k for k, p in enumerate(md.xmidi_songs(K2INTRO.read_bytes())) if not p] == [0, 1, 9, 10]
    assert [k for k, p in enumerate(md.xmidi_songs(K2TEST1.read_bytes())) if not p] == [0, 1]


def _info_seconds(path: Path, song: int) -> float:
    out = subprocess.run([MIDIRENDER, "-i", "-n", str(song), str(path)], capture_output=True,
                         text=True, timeout=30).stdout
    return round(float(out.split("seconds=", 1)[1].split()[0]), 2)


@needs_k2
def test_the_scan_lists_the_songs_that_play_and_defaults_to_the_first_of_them():
    m = md.extract(K2INTRO, "trkK2INTRO1")
    assert m.format == "XMIDI" and m.subsongs == 18 and m.tune_slots == K2_SLOTS
    assert m.tune_lengths == [_info_seconds(K2INTRO, s) for s in K2_SLOTS]
    # the row's length is its default tune's (the first that plays: song 3), not the
    # 1-second stub's
    assert m.duration == m.tune_lengths[0] == 9.01
    t1 = md.extract(K2TEST1, "trkK2TEST11")
    assert (t1.subsongs, t1.tune_slots, t1.tune_lengths) == (2, [2, 3], [130.99, 10.99])
    # a single-song file: as before (its length, no tune count) plus the mark "read"
    u = md.extract(UW06, "trkUW060001")
    assert u.subsongs is None and u.tune_slots == [0] and u.tune_lengths is None
    assert u.duration == _info_seconds(UW06, 0) == 33.02


# ── Keys and the renderer's arguments ───────────────────────────────────────

def _baseline_midi_key(track_id: str, variant: str) -> str:
    """The MIDI key every render had before (conversion_cache._cache_key 2.4.0),
    a FluidSynth render's with its revision after it (``FLUIDSYNTH_REV``)."""
    key = f"{track_id}__sf{hashlib.sha256(variant.encode()).hexdigest()[:8]}"
    return key if variant.startswith("midirender:") else f"{key}__fs{cc.FLUIDSYNTH_REV}"


def test_single_song_and_other_midi_keys_are_byte_identical_and_tunes_are_keyed_apart():
    var = "midirender:-s opl3 -b AIL (The Fat Man 2op set, default AIL) -c 1 r1"
    single = {"format": "XMIDI", "tune_slots": [0], "duration": 33.02}
    smf_rec = {"format": "MIDI"}
    for tid, rec, v in (("trkUW060001", single, var), ("trkMID00001", smf_rec, "/sf/x.sf2"),
                        ("trkHMI00001", {"format": "HMI MIDI"}, var)):
        for tune in (0, 3):                              # (a wire on a one-song file: its one key)
            assert stream.midi_cache_key(tid, rec, tune, v) == _baseline_midi_key(tid, v)
        assert stream.midi_song_args(rec, 0) == []
    multi = {"format": "XMIDI", "subsongs": 18, "tune_slots": K2_SLOTS}
    k0, k7 = (stream.midi_cache_key("trkK2", multi, t, var) for t in (0, 7))
    tail = _baseline_midi_key("", var)
    assert (k0, k7) == (f"trkK2__sub0{tail}", f"trkK2__sub7{tail}")
    assert cc.key_matches(k7, "trkK2", 7) and not cc.key_matches(k7, "trkK2", 0)
    assert not cc.key_matches(k0, "trkK2", 7)
    from soniqboom.core import loudness
    assert loudness.key_tune(k7) == ("trkK2", 7)
    # the song each tune plays (0-based ``-n``); a one-tune file that isn't the first song
    assert stream.midi_song_args(multi, 0) == ["-n", "2"]
    assert stream.midi_song_args(multi, 7) == ["-n", "11"]
    assert stream.midi_song_args(multi, 30) == ["-n", "21"]        # (past the last tune: the last)
    assert stream.midi_song_args({"format": "XMIDI", "tune_slots": [1]}, 0) == ["-n", "1"]
    assert stream.midi_song_args({"format": "XMIDI", "tune_slots": []}, 0) == []


@pytest.mark.asyncio
async def test_the_render_hands_midirender_the_song(tmp_path, monkeypatch):
    seen = []

    async def fake_tail(cmd, tmp, live_key, **kw):
        seen.append(cmd)
        return tmp
    monkeypatch.setattr(stream, "_tail_render", fake_tail)
    monkeypatch.setattr(stream, "_find_renderer", lambda *a: "/x/midirender")
    monkeypatch.setattr(settings, "game_midi_synth", "opl3")
    f = tmp_path / "a.xmi"
    f.write_bytes(_xmi(_song((60,))))
    for args in ([], ["-n", "11"]):
        out = await stream._render_midi(f, live_key="k", song_args=args)
        Path(out).unlink(missing_ok=True)
    base = ["/x/midirender", *stream._midirender_args(".xmi", "opl3")]
    assert seen[0][:-1] == [*base, str(f)]               # (the command it always had)
    assert seen[1][:-1] == [*base, "-n", "11", str(f)]


# ── Plays, Track Info, Subsonic, cast (TestClient) ──────────────────────────

def _k2_record(**kw) -> dict:
    m = md.extract(K2INTRO, "trkK2INTRO1").model_dump(exclude_none=True)
    return {**m, "title": "K2INTRO", "artist": "Test", **kw}


def _wav_frames(p: Path) -> bytes:
    with wave.open(str(p)) as w:
        return w.readframes(w.getnframes())


def _reference(path: Path, song: int, tmp: Path) -> bytes:
    """``midirender -n song`` with the play's own synth arguments."""
    out = tmp / f"ref{song}.wav"
    subprocess.run([MIDIRENDER, *stream._midirender_song_args(path, "opl3"), "-n", str(song),
                    str(path), str(out)], check=True, capture_output=True, timeout=120)
    return _wav_frames(out)


def _cached(c, key: str, wait: float = 15.0):
    """The cached render of ``key`` — a live render is stored as its stream
    ends, a moment after the response's last byte."""
    import time
    end = time.monotonic() + wait
    while True:
        got = c.portal.call(cc.get_cached, key)
        if got is not None or time.monotonic() > end:
            return got
        time.sleep(0.1)


@needs_k2
def test_each_tune_plays_its_own_song_exactly_as_midirender_renders_it(app, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "game_midi_synth", "opl3")
    tid = app.add(**_k2_record())
    rec = app.store.get_track(tid)
    var = stream.midi_variant(".xmi")
    c = app.as_("ro1")
    c.portal.call(cc.purge_entries_for, [tid], "midi")  # (the cache's index is the process's)
    got = {}
    # (cold renders of two different tunes — tune 4 first — then the bare id: the cache)
    for tune in (4, 0):
        key = stream.midi_cache_key(tid, rec, tune, var)
        assert c.portal.call(cc.get_cached, key) is None
        r = c.get(f"/api/stream/{tid}", params={"subsong": tune})
        assert r.status_code == 200, r.text
        cached = _cached(c, key)
        assert cached is not None, tune
        got[tune] = _wav_frames(Path(cached))
        assert got[tune] == _reference(K2INTRO, K2_SLOTS[tune], tmp_path), tune
    assert got[0][:4 * 44100 * 2] != got[4][:4 * 44100 * 2]     # (other music)
    # the bare id plays tune 1 of 18 — the first song that plays — from the cache
    r = c.get(f"/api/stream/{tid}")
    assert r.status_code == 200 and r.headers.get("X-Cache", "hit").startswith("hit"), r.headers
    # the render of a song without a note is never asked for: every key of the file is a tune's
    keys = [k for k in cc._meta if k.startswith(tid)]
    assert sorted(keys) == sorted(stream.midi_cache_key(tid, rec, t, var) for t in (0, 4))
    # each tune's own render state (tune 7 was never rendered), and HEAD's length of tune 4's
    for tune, state in ((4, "complete"), (0, "complete"), (7, "idle")):
        got_state = c.get(f"/api/stream/{tid}/render-status", params={"subsong": tune}).json()
        assert got_state["state"] == state, (tune, got_state)
    h = c.head(f"/api/stream/{tid}", params={"subsong": 4})
    size4 = Path(c.portal.call(cc.get_cached, stream.midi_cache_key(tid, rec, 4, var))).stat().st_size
    assert h.status_code == 200 and int(h.headers["content-length"]) == size4
    assert "content-length" not in c.head(f"/api/stream/{tid}", params={"subsong": 7}).headers


@needs_k2
def test_a_record_scanned_before_reads_its_songs_on_its_first_play(app, monkeypatch):
    """The owner's library: a K2INTRO row from before — one song, 1 s, which
    midirender refused ("the song played nothing")."""
    monkeypatch.setattr(settings, "game_midi_synth", "opl3")
    old = {k: v for k, v in _k2_record().items()
           if k not in ("subsongs", "tune_slots", "tune_lengths")}
    # (… marked "can't play" by its two refused bare plays)
    tid = app.add(**{**old, "duration": 1.0, "defect": "unplayable",
                     "defect_detail": "The OPL3 MIDI synth (midirender) played nothing.",
                     "defect_renderer": "midirender 1.2", "defect_at": 1.0})
    var = stream.midi_variant(".xmi")
    c = app.as_("ro1")
    c.portal.call(cc.purge_entries_for, [tid], "midi")
    # a render made under the file's one key before (as a file whose song 0 played
    # would have) — every tune's render state would read it
    junk = Path(app.data) / "old.wav"
    junk.write_bytes(_wav_bytes())
    untuned = stream.midi_cache_key(tid, app.store.get_track(tid), 0, var)
    c.portal.call(cc.store_cached, untuned, "midi", junk)
    assert cc.key_matches(untuned, tid, 5)
    assert c.portal.call(cc.get_cached, untuned) is not None and untuned in cc._meta
    r = c.get(f"/api/stream/{tid}")
    assert r.status_code == 200, r.text
    rec = app.store.get_track(tid)
    assert (rec["subsongs"], rec["tune_slots"], rec["duration"]) == (18, K2_SLOTS, 9.01)
    assert rec.get("defect") is None                     # (the mark is off)
    assert untuned not in cc._meta and c.portal.call(cc.get_cached, untuned) is None
    assert _cached(c, stream.midi_cache_key(tid, rec, 0, var)) is not None
    assert c.get(f"/api/stream/{tid}/render-status", params={"subsong": 5}).json()["state"] == "idle"


def _wav_bytes(seconds: float = 2.0) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(b"".join(struct.pack("<hh", v, -v) for v in
                               (int(9000 * math.sin(i * 0.0627)) for i in range(int(44100 * seconds)))))
    return buf.getvalue()


@needs_k2
def test_track_info_subsonic_and_cast_see_the_tunes(app, monkeypatch):
    monkeypatch.setattr(settings, "game_midi_synth", "opl3")
    old = {k: v for k, v in _k2_record().items()
           if k not in ("subsongs", "tune_slots", "tune_lengths")}
    tid = app.add(**{**old, "id": "trkK2INTRO2", "duration": 1.0})
    ext = app.as_("ro1").get(f"/api/tracks/{tid}/extended").json()
    assert ext["subsongs"] == 18 and ext["tune_lengths"][:2] == [9.01, 8.99]
    rec = app.store.get_track(tid)
    from soniqboom.api import subsonic as sub
    from soniqboom.core import subsonic_index as sx
    song = sub._track_to_song(rec)
    kids = sub._with_tunes(rec, song, None)
    assert [k["id"] for k in kids] == [tid] + [f"{tid}~{i}" for i in range(1, 18)]
    assert kids[0]["duration"] == 9 and kids[3]["duration"] == round(sx.wire_length(rec, 3))
    from soniqboom.core import cast_render
    var = stream.midi_variant(".xmi")
    for wire, tune in ((0, 0), (5, 5)):
        assert cast_render.rendered_cache_key(tid, ".xmi", wire) == \
            stream.midi_cache_key(tid, rec, tune, var)


# ── Exports of a chosen tune ────────────────────────────────────────────────

def _song_notes(path: Path, song: int, tmp: Path) -> list:
    out = tmp / f"n{song}.mid"
    subprocess.run([MIDIRENDER, "-s", "midi", "-n", str(song), str(path), str(out)], check=True,
                   capture_output=True, timeout=60)
    return _note_ons(out.read_bytes())


def _note_ons(blob: bytes) -> list:
    """``(tick, channel, key)`` of every note-on of a Standard MIDI File."""
    _f, _d, tracks = _smf(blob)
    out = []
    for t in tracks:
        for e in t:
            if e[1] != 0xFF and e[1] & 0xF0 == 0x90 and e[2][1]:
                out.append((e[0], e[1] & 0x0F, e[2][0]))
    return sorted(out)


@needs_k2
def test_the_midi_file_and_save_audio_of_an_unplayed_tune(app, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "game_midi_synth", "opl3")
    tid = app.add(**_k2_record())
    c = app.as_("ro1")
    for tune in (4, 1):                                  # (never played: no render yet)
        r = c.post(f"/api/tracks/{tid}/export", params={"kind": "midi", "subsong": tune})
        assert r.status_code == 202, r.text
        assert r.json()["filename"] == f"Test - K2INTRO (tune {tune + 1}).mid"
        st = app.wait(r.json()["id"])
        assert st["state"] == "done", st
        blob = c.get(f"/api/exports/{st['id']}/file").content
        assert _note_ons(blob) == _song_notes(K2INTRO, K2_SLOTS[tune], tmp_path) != []
    r = c.post(f"/api/tracks/{tid}/export", params={"kind": "audio", "subsong": 2})
    assert r.status_code == 202 and r.json()["filename"] == "Test - K2INTRO (tune 3).flac"
    st = app.wait(r.json()["id"])
    assert st["state"] == "done", st
    flac = tmp_path / "t3.flac"
    flac.write_bytes(c.get(f"/api/exports/{st['id']}/file").content)
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", str(flac), "-f", "s16le", "-"],
                         capture_output=True, check=True).stdout
    ref = _reference(K2INTRO, K2_SLOTS[2], tmp_path)
    assert abs(len(pcm) - len(ref)) <= 4 * 4800 and pcm[:4 * 44100 * 2] != b"\0" * (4 * 44100 * 2)
    # Audio and source: the tune's FLAC, the file, and the tune named in About these files
    r = c.post(f"/api/tracks/{tid}/export", params={"kind": "source", "subsong": 3})
    assert r.status_code == 202 and r.json()["filename"] == "Test - K2INTRO (tune 4).zip", r.text
    st = app.wait(r.json()["id"])
    assert st["state"] == "done", st
    zf = zipfile.ZipFile(io.BytesIO(c.get(f"/api/exports/{st['id']}/file").content))
    names = zf.namelist()
    assert any(n.endswith("Test - K2INTRO (tune 4).flac") for n in names), names
    assert any(n.endswith("K2INTRO.XMI") for n in names), names
    about = next(n for n in names if n.endswith("About these files.txt"))
    assert "4 of 18" in zf.read(about).decode("utf-8-sig")


@needs_k2
def test_the_logic_project_of_a_tune_has_that_songs_notes(app, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "game_midi_synth", "opl3")
    tid = app.add(**_k2_record())
    app.as_("ro1")
    zf, st, folder = _logic_zip(app, tid, subsong=1)
    base = "Test - K2INTRO (tune 2)"
    assert folder == f"{base} - LogicPro"
    names = zf.namelist()
    for want in (f"{base} - Notes.logicx/", f"{base} - Instruments.logicx/", "00 Full mix.flac"):
        assert any(want in n for n in names), (want, names[:20])
    want = _song_notes(K2INTRO, K2_SLOTS[1], tmp_path)
    assert _note_ons(zf.read(f"{folder}/{base}.mid")) == want
    assert st["notes"] == len(want)


# ── Records scanned before: the start-up pass ───────────────────────────────

@needs_k2
@pytest.mark.asyncio
async def test_the_start_up_pass_lists_the_songs_of_every_xmidi_record_once(monkeypatch):
    from soniqboom.core import repair
    from soniqboom.core import store as S
    monkeypatch.setattr(S, "_store", S.TrackStore())
    st = S.get_store()
    old = {k: v for k, v in _k2_record().items()
           if k not in ("subsongs", "tune_slots", "tune_lengths")}
    st.upsert_tracks_batch([{**old, "duration": 1.0, "mtime": 1, "added_at": 1,
                             "defect": "unplayable", "defect_detail": "played nothing"},
                            {"id": "u", "path": str(UW06), "format": "XMIDI", "title": "uw06",
                             "duration": 33.02, "mtime": 1, "added_at": 1,
                             "file_size": UW06.stat().st_size}])
    purged = []

    async def fake_purge(ids, fmt):
        # (before the list is written: a stop in between leaves the file to read again)
        purged.append((list(ids), fmt, st.get_track("trkK2INTRO1").get("tune_slots")))
        return 1
    monkeypatch.setattr(cc, "purge_untuned_entries_for", fake_purge)
    got = await repair.fill_tune_lengths(st)
    assert got["updated"] == 2
    k2 = st.get_track("trkK2INTRO1")
    assert (k2["subsongs"], k2["tune_slots"], k2["duration"]) == (18, K2_SLOTS, 9.01)
    assert purged == [(["trkK2INTRO1"], "midi", None)] and k2.get("defect") is None
    u = st.get_track("u")
    assert u["tune_slots"] == [0] and u["duration"] == 33.02 and u.get("subsongs") is None
    assert (await repair.fill_tune_lengths(st))["checked"] == 0      # (read once)


def test_the_track_info_panel_lists_xmidi_tunes():
    js = (ROOT / "soniqboom/frontend/js/tunes.js").read_text()
    head = js.split("export const TUNE_CHIP_FORMAT_NAMES", 1)[1].split("]);", 1)[0]
    assert "'XMIDI'" in head


def test_the_purge_of_a_files_one_key_leaves_its_tunes_renders(app, tmp_path):
    """``purge_untuned_entries_for``: the render under ``<id>__sf…`` goes, the
    renders under ``<id>__sub<N>__sf…`` stay (as does another track's)."""
    c = app.as_("ro1")
    var = "opl3"
    keys = {"old": cc._cache_key("trkA", "midi", 0, var),
            "t0": cc._cache_key("trkA", "midi", 0, var, tuned=True),
            "t3": cc._cache_key("trkA", "midi", 3, var, tuned=True),
            "other": cc._cache_key("trkB", "midi", 0, var)}
    assert "__sub" not in keys["old"] and "__sub3__" in keys["t3"]
    for name, key in keys.items():
        f = tmp_path / f"{name}.wav"
        f.write_bytes(_wav_bytes(0.5))
        c.portal.call(cc.store_cached, key, "midi", f)
    assert all(k in cc._meta for k in keys.values())
    assert c.portal.call(cc.purge_untuned_entries_for, ["trkA"], "midi") == 1
    assert keys["old"] not in cc._meta
    assert all(keys[k] in cc._meta for k in ("t0", "t3", "other"))
    assert c.portal.call(cc.purge_untuned_entries_for, ["trkA"], "midi") == 0
    for key in keys.values():
        cc._purge_entry(key)


def test_a_tune_past_the_last_is_the_last_tune_in_key_and_song():
    rec = {"path": "/x/K2INTRO.XMI", "format": "XMIDI", "subsongs": 3, "tune_slots": [2, 5, 7]}
    assert stream.midi_cache_key("t", rec, 99, "opl3") == stream.midi_cache_key("t", rec, 2, "opl3")
    assert stream.midi_cache_key("t", rec, 1, "opl3") != stream.midi_cache_key("t", rec, 2, "opl3")
    assert stream.midi_song_args(rec, 99) == ["-n", "7"]
    assert stream._midi_tune(rec, 99) == 2 and stream._midi_tune(rec, None) == 0
    one = {"path": "/x/uw06.xmi", "format": "XMIDI", "tune_slots": [0]}
    assert stream._midi_tune(one, 5) == 0
    assert stream.midi_cache_key("t", one, 5, "opl3") == cc._cache_key("t", "midi", 0, "opl3")
