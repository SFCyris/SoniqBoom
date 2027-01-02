# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stems of the voices / channels that add nothing are left out of the ZIP.

A channel or voice silent all through the tune gets no file; the ZIP's About
file names it ("Left out — silent all through this tune"), the status counts
it (``skipped``) and the files heard keep their numbers.  Silence is the
engine's own: a tracker channel or a libgme voice alone is digital silence;
a SID voice or an OPL channel alone is the chip's output with EVERY voice
muted, byte for byte (reSIDfp's volume-register click and DC, an OPL
render's resampling dither: neither is zeros).  A silent stem is never
kept in the stems cache, so one found there is one heard.

Real renders: an XM whose last five channels play no note (libopenmpt), a
crafted PSID that sounds voice 1 only (sidplayfp), an A2M that plays five of
the OPL's channels (oplvoices) — and the tunes with every voice heard,
where nothing is left out."""
import asyncio
import io
import re
import shutil
import struct
import time
import zipfile
from pathlib import Path

import pytest

from soniqboom.api import export_audio as ex
from soniqboom.api import stream
from soniqboom.config import settings
from soniqboom.core import tracker_voices

from test_export_audio import (  # noqa: F401 — app is a fixture
    MOD, ROOT, SID, XM, _about, _about_of, _rms, _f32, app,
)

A2M = ROOT / "internal" / "testdata" / "adlib" / "CLASS05.A2M"

needs_openmpt = pytest.mark.skipif(
    not XM.is_file() or not tracker_voices.is_available() or not stream._find_renderer(
        settings.openmpt123_path, "openmpt123") or not shutil.which("ffmpeg"),
    reason="libopenmpt / openmpt123 / ffmpeg or the test module not available")
needs_sidplayfp = pytest.mark.skipif(
    not stream._find_renderer(settings.sidplayfp_path, "sidplayfp") or not shutil.which("ffmpeg"),
    reason="sidplayfp / ffmpeg not available")


def _needs_adlib():
    from soniqboom.api import voices
    return pytest.mark.skipif(
        not A2M.is_file() or not voices._oplvoices_binary() or not shutil.which("ffmpeg")
        or not stream._find_renderer(settings.adplay_path, "adplay"),
        reason="oplvoices / adplay / ffmpeg or the test tune not available")


def one_voice_sid(path: Path) -> Path:
    """A PSID whose init sets the volume and gates a triangle on voice 1
    only (play: RTS) — voices 2 and 3 are never heard."""
    init = bytes([0xA9, 0x0F, 0x8D, 0x18, 0xD4, 0xA9, 0x00, 0x8D, 0x05, 0xD4, 0xA9, 0xF0,
                  0x8D, 0x06, 0xD4, 0xA9, 0x25, 0x8D, 0x00, 0xD4, 0xA9, 0x11, 0x8D, 0x01,
                  0xD4, 0xA9, 0x11, 0x8D, 0x04, 0xD4, 0x60])
    code = init.ljust(0x20, b"\xEA") + b"\x60"
    hdr = (b"PSID" + struct.pack(">HHHHHHHI", 2, 0x7C, 0, 0x1000, 0x1020, 1, 1, 0)
           + b"One Voice".ljust(32, b"\0") + b"Probe".ljust(32, b"\0")
           + b"2026".ljust(32, b"\0") + struct.pack(">HBBBB", 0, 0, 0, 0, 0))
    path.write_bytes(hdr + struct.pack("<H", 0x1000) + code)
    return path


def _played(app, tid: str) -> "list[str]":
    c = app.as_("ro1")
    assert c.get(f"/api/stream/{tid}").status_code == 200
    for _ in range(300):
        info = c.get(f"/api/tracks/{tid}/voices").json()
        if info.get("mute") and info.get("voices"):
            return info["voices"]
        time.sleep(0.2)
    raise AssertionError(info)


def _export(app, tid: str, kind: str = "stems", **params) -> "tuple[dict, bytes]":
    c = app.c
    r = c.post(f"/api/tracks/{tid}/export", params={"kind": kind, "width": 100, **params})
    assert r.status_code == 202, r.text
    st = app.wait(r.json()["id"], limit=600)
    if st["state"] != "done":
        return st, b""
    body = c.get(f"/api/exports/{st['id']}/file").content
    return st, body


def _flacs(zf: zipfile.ZipFile, folder: str) -> "list[str]":
    return [n[len(folder) + 1:] for n in zf.namelist()
            if n.endswith(".flac") and "/Source/" not in n]


def _left_out(about: str) -> "list[str]":
    """The names under About's "Left out — silent …" heading (none: [])."""
    lines = about.split("\r\n")
    at = next((i for i, ln in enumerate(lines)
               if ln.startswith("Left out — silent all through this tune (")), None)
    if at is None:
        return []
    while not lines[at].endswith("):"):           # (the heading, wrapped)
        at += 1
    out = []
    for ln in lines[at + 1:]:
        if not ln.startswith("    "):
            break
        out.append(ln.strip())
    return out


# ── the rules, without an engine ────────────────────────────────────────────

def test_same_audio_is_the_samples_not_the_header(tmp_path):
    def wav(p: Path, data: bytes, pad: bytes = b"") -> Path:
        fmt = struct.pack("<HHIIHH", 1, 2, 44100, 44100 * 4, 4, 16)
        extra = b"LIST" + struct.pack("<I", len(pad)) + pad if pad else b""
        body = b"WAVE" + b"fmt " + struct.pack("<I", 16) + fmt + extra + b"data" \
            + struct.pack("<I", len(data)) + data
        p.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)
        return p
    pcm = bytes(range(256)) * 4096                 # (1 MiB: crosses the read block)
    a = wav(tmp_path / "a.wav", pcm)
    assert ex._same_audio(a, wav(tmp_path / "b.wav", pcm, pad=b"tag!"))     # (another header)
    assert not ex._same_audio(a, wav(tmp_path / "c.wav", pcm[:-4] + b"\0\0\0\1"))  # (the last sample)
    assert not ex._same_audio(a, wav(tmp_path / "d.wav", pcm[:-4]))         # (a frame shorter)
    assert not ex._same_audio(a, tmp_path / "missing.wav")


def test_the_about_file_names_the_silent_voices_and_the_status_counts_them():
    names = [f"Channel {i + 1}" for i in range(12)]
    about = _about_of("tracker", names=names, silent=[11, 9],
                      files=[(f"{i + 1:02d} Channel {i + 1}.flac", Path("x"), 1, 0)
                             for i in range(12) if i not in (9, 11)])
    flat = " ".join(about.split())
    assert "One file per channel heard, that channel alone" in flat
    assert ("Left out — silent all through this tune (2 channels: each one alone is digital "
            "silence; the other files keep their numbers):") in flat
    assert _left_out(about) == ["10 Channel 10", "12 Channel 12"]
    sid = " ".join(_about_of("sid", names=["Voice 1", "Voice 2", "Voice 3"], silent=[1],
                             files=[("01 Voice 1.flac", Path("x"), 1, 0),
                                    ("03 Voice 3.flac", Path("x"), 1, 0)]).split())
    assert ("(1 voice: alone, it gives exactly what the chip gives with every voice "
            "muted;") in sid and "02 Voice 2" in sid
    # nothing silent: no such section, and the files are "one per channel"
    whole = _about_of("tracker", names=names[:2], files=[("01 Channel 1.flac", Path("x"), 1, 0),
                                                         ("02 Channel 2.flac", Path("x"), 1, 0)])
    assert "Left out" not in whole and "One file per channel, that" in " ".join(whole.split())
    # (an instrument ZIP's own "Left out" is unchanged: its silent list isn't voices)
    e = ex._Export(1, "stems", "t", None, 0, None, 100)
    try:
        e.names, e.silent, e.parts = names, [3], [1.0, 1.0] + [1.0] * 12
        assert e.public()["skipped"] == 1
        e.silent = []
        assert "skipped" not in e.public()
    finally:
        e.close()


# ── real renders ────────────────────────────────────────────────────────────

@needs_openmpt
def test_an_xms_silent_channels_are_left_out_and_named(app):
    """sleepless.xm has 24 channels; 20-24 play no note (an independent read
    of its patterns: libxmp, no note events).  Their stems are left out, and
    the left-out list is the same on a second export (stems from the cache)
    and after the run's silent-stem memory is gone (rendered again)."""
    tid = app.add(id="trkXM000001", path=str(XM), format="FastTracker 2", title="Sleepless",
                  artist="Test")
    names = _played(app, tid)
    assert len(names) == 24
    silent = list(range(19, 24))
    folder = "Test - Sleepless - channel stems"
    seen = []
    for rnd in ("cold", "cache", "forgotten"):
        if rnd == "forgotten":
            ex._SILENT_STEMS.clear()               # (a restart: silence told again)
        st, body = _export(app, tid)
        assert st["state"] == "done", st
        zf = zipfile.ZipFile(io.BytesIO(body))
        flacs = _flacs(zf, folder)
        want = ["00 Full mix.flac"] + [f"{i + 1:02d} {ex._clean(n, 80)}.flac"
                                       for i, n in enumerate(names) if i not in silent]
        assert flacs == want, (rnd, flacs)
        assert st["stems"] == 19 and st["skipped"] == 5 and st["files_total"] == 25, st
        about = _about(zf, folder)
        assert _left_out(about) == [f"{i + 1:02d} {names[i]}" for i in silent], about
        for n in flacs[1:]:
            a, _ch = _f32(zf.read(f"{folder}/{n}"), "flac")
            assert _rms(a) > 0, (rnd, n)           # (every stem kept: heard)
        seen.append([zf.read(f"{folder}/{n}") for n in flacs])
    assert seen[0] == seen[1] == seen[2]           # (byte for byte, cached or not)
    # one silent channel alone: an error that says so; a heard one: its FLAC
    st, _ = _export(app, tid, "stem", voice=21)
    assert st["state"] == "error" and st["error"] == f"“{names[21]}” is silent all through this tune.", st
    st, body = _export(app, tid, "stem", voice=0)
    assert st["state"] == "done" and body


@needs_openmpt
def test_a_module_with_every_channel_heard_leaves_nothing_out(app):
    names = _played(app, "trkMOD00001")
    st, body = _export(app, "trkMOD00001")
    assert st["state"] == "done" and st["stems"] == len(names) == 4 and "skipped" not in st, st
    folder = "Test - Action Platform - channel stems"
    zf = zipfile.ZipFile(io.BytesIO(body))
    assert "Left out" not in _about(zf, folder)


@needs_sidplayfp
def test_a_sid_voice_that_adds_nothing_is_left_out(app, tmp_path):
    """Voices 2 and 3 of the one-voice PSID: not zeros (the chip's click and
    DC) but the all-muted render byte for byte — left out; voice 1 kept.
    The all-muted render goes with the stems (no file left behind)."""
    sid = one_voice_sid(tmp_path / "onevoice.sid")
    tid = app.add(id="trkSIDONE001", path=str(sid), format="SID", title="One Voice",
                  artist="Probe", duration=20)
    names = _played(app, tid)
    assert len(names) == 3
    st, body = _export(app, tid)
    assert st["state"] == "done" and st["stems"] == 1 and st["skipped"] == 2, st
    folder = "Probe - One Voice - stems"
    zf = zipfile.ZipFile(io.BytesIO(body))
    assert _flacs(zf, folder) == ["00 Full mix.flac", f"01 {ex._clean(names[0], 80)}.flac"]
    about = _about(zf, folder)
    assert _left_out(about) == [f"02 {names[1]}", f"03 {names[2]}"]
    assert "with every voice muted" in " ".join(about.split())
    exp = ex._EXPORTS[st["id"]]
    assert exp.muted is None and not (exp.work / "muted.wav").exists()      # (ended, removed)
    # the silent voice alone: refused; and from the cache, voice 1 is still heard
    st2, _ = _export(app, tid, "stem", voice=2)
    assert st2["state"] == "error" and "is silent all through this tune" in st2["error"], st2
    st3, body3 = _export(app, tid)
    assert st3["stems"] == 1 and st3["skipped"] == 2 and _flacs(
        zipfile.ZipFile(io.BytesIO(body3)), folder) == _flacs(zf, folder)


@needs_sidplayfp
def test_a_sid_with_every_voice_heard_keeps_them_all(app):
    names = _played(app, "trkSID00001")
    st, body = _export(app, "trkSID00001")
    assert st["state"] == "done" and st["stems"] == len(names) == 3 and "skipped" not in st, st
    zf = zipfile.ZipFile(io.BytesIO(body))
    folder = next(iter(zf.namelist())).split("/")[0]
    assert "Left out" not in _about(zf, folder)


@_needs_adlib()
def test_an_adlib_tunes_channels_heard_are_kept_and_an_unplayed_one_adds_nothing(app):
    """CLASS05.A2M plays OPL channels 1-5 (its voice list: those five) —
    each one kept.  An OPL channel it never plays, rendered alone through
    the same oplvoices → ffmpeg resample, is dither, not zeros — and the
    all-muted render byte for byte: ``_adlib_stem`` leaves it out (the voice
    list never offers such a channel today: this is the rule underneath)."""
    tid = app.add(id="trkA2M000001", path=str(A2M), format="AdLib Tracker 2",
                  title="Class 05", artist="Test")
    names = _played(app, tid)
    st, body = _export(app, tid)
    assert st["state"] == "done", st
    zf = zipfile.ZipFile(io.BytesIO(body))
    folder = next(iter(zf.namelist())).split("/")[0]
    flacs = _flacs(zf, folder)
    gone = _left_out(_about(zf, folder))
    # every voice is a file or named as left out — never both, never neither
    kept = {int(n[:2]) - 1 for n in flacs[1:]}
    out = {int(n[:2]) - 1 for n in gone}
    # (OPL 1-5, the five it lists, each differ from the all-muted render)
    assert kept == set(range(len(names))) and out == set(), (flacs, gone)
    assert st["stems"] == len(names) == 5 and "skipped" not in st, st
    for n in flacs[1:]:
        a, _ch = _f32(zf.read(f"{folder}/{n}"), "flac")
        assert _rms(a) > 1e-4, n                    # (a kept channel: more than dither)

    # a channel the tune never plays (OPL 13), and a heard one, through the
    # export's own prepared plan: the first adds nothing, the second is kept
    exp = ex._EXPORTS[st["id"]]
    assert exp.muted is None and exp.muted_path is None          # (ended with the stems)
    plan = dict(exp.adlib)
    plan["chans"] = list(plan["chans"]) + [12]
    exp.adlib = plan
    frames = _f32(zf.read(f"{folder}/00 Full mix.flac"), "flac")[0]
    ref = ex._Ref(Path("unused.wav"), (1, 2, 44100, 16, 44, len(frames) // 2), 1.0)
    quiet = exp.work / "quiet.wav"
    heard = exp.work / "heard.wav"
    portal = app.c.portal
    try:
        assert portal.call(_stem_with_muted, exp, ref, len(plan["chans"]) - 1, quiet) is None
        if plan["rate"] != 44100:                   # (resampled: dither, not zeros)
            info = ex._wav_info(quiet)
            with open(quiet, "rb") as fh:
                fh.seek(info[4])
                assert fh.read(1 << 16).strip(b"\0")
        assert portal.call(_stem_with_muted, exp, ref, 0, heard) == ["-i", str(heard)]
        assert not exp.unsure                       # (both judged)
        assert exp.muted_path is not None and exp.muted_path.is_file()
    finally:
        if exp.muted is not None:
            portal.call(_end, exp)


async def _end(exp):
    exp.muted.cancel()
    await asyncio.gather(exp.muted, return_exceptions=True)
    exp.muted_path.unlink(missing_ok=True)


def test_a_libgme_voice_silent_all_through_is_left_out(app, monkeypatch):
    """Axel F (NSF) sounds all five voices; with the DMC voice made silent
    inside libgme (its stem rendered with no voice on — libgme's all-muted
    render is digital silence) the DMC stem is left out and named."""
    from soniqboom.core import gme_voices
    from test_export_audio import NSF
    if not NSF.is_file() or not gme_voices.is_available():
        pytest.skip("libgme or the NSF sample is not here")
    tid = app.add(id="trkNSFSIL001", path=str(NSF), format="NSF", title="Axel F", artist="Test")
    names = _played(app, tid)
    dmc = names.index("DMC")
    real = gme_voices.VoiceRender

    def render(data, slot, audible, **kw):
        return real(data, slot, 0 if audible == 1 << dmc else audible, **kw)
    monkeypatch.setattr(gme_voices, "VoiceRender", render)
    st, body = _export(app, tid)
    assert st["state"] == "done" and st["stems"] == len(names) - 1 and st["skipped"] == 1, st
    folder = "Test - Axel F - stems"
    zf = zipfile.ZipFile(io.BytesIO(body))
    assert f"{dmc + 1:02d} DMC.flac" not in _flacs(zf, folder)
    about = _about(zf, folder)
    assert _left_out(about) == [f"{dmc + 1:02d} DMC"]
    assert "alone, it gives exactly what the chip gives with every voice muted" in " ".join(about.split())


SPC = ROOT / "internal" / "testdata" / "game" / "mmgg-02.spc"


def test_an_spcs_muted_dsp_voices_are_left_out_though_not_zeros(app):
    """A SNES SPC muted in libgme isn't digital silence (a few LSBs): DSP 6-8
    of mmgg-02.spc, alone, are the all-muted render byte for byte — left
    out (an independent probe: libgme VoiceRender, each voice vs mask 0)."""
    from soniqboom.core import gme_voices
    if not SPC.is_file() or not gme_voices.is_available():
        pytest.skip("libgme or the SPC sample is not here")
    tid = app.add(id="trkSPC000001", path=str(SPC), format="SPC", title="Two", artist="Test")
    names = _played(app, tid)
    assert len(names) == 8
    st, body = _export(app, tid)
    assert st["state"] == "done" and st["stems"] == 5 and st["skipped"] == 3, st
    zf = zipfile.ZipFile(io.BytesIO(body))
    folder = next(iter(zf.namelist())).split("/")[0]
    assert [n[:2] for n in _flacs(zf, folder)] == ["00", "01", "02", "03", "04", "05"]
    assert _left_out(_about(zf, folder)) == [f"0{i + 1} {names[i]}" for i in (5, 6, 7)]
    for n in _flacs(zf, folder)[1:]:
        a, _ch = _f32(zf.read(f"{folder}/{n}"), "flac")
        assert _rms(a) > 1e-4, n


@needs_sidplayfp
def test_a_stem_the_muted_render_cant_judge_is_kept_but_not_cached(app, tmp_path, monkeypatch):
    """The all-muted render fails: every stem is kept (it may be heard) and
    none goes in the stems cache — a later export judges them again."""
    sid = one_voice_sid(tmp_path / "onevoice.sid")
    tid = app.add(id="trkSIDONE002", path=str(sid), format="SID", title="One Voice",
                  artist="Probe", duration=10)
    _played(app, tid)
    real = ex._sid_render

    async def failing(exp, track, ref, mask, out, report):
        if mask == 0:
            raise RuntimeError("no muted render")
        return await real(exp, track, ref, mask, out, report)
    monkeypatch.setattr(ex, "_sid_render", failing)
    st, _ = _export(app, tid)
    assert st["state"] == "done" and st["stems"] == 3 and "skipped" not in st, st
    monkeypatch.setattr(ex, "_sid_render", real)
    st, _ = _export(app, tid)
    assert st["stems"] == 1 and st["skipped"] == 2, st          # (judged again: not cached)


async def _stem_with_muted(exp, ref, v, out):
    ex._start_muted(exp, None, ref)                 # (as _stem_flac does)
    return await ex._adlib_stem(exp, None, ref, v, out, lambda f: None)
