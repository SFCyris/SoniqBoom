# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""An Atari ST / Amiga ``.sc68`` tune in a Logic Pro project: its voices from
sc68render (``soniqboom/native/sc68render``: the sc68 2.2.1 player with a voice
mask and a YM register log), its notes from the YM registers its player
writes — ``core/daw/sc68log.py``, ``api/deep_sc68.py`` (an ``export_deep``
family).

The tool tests need sc68render 1.0 (``SB_TEST_SC68RENDER`` naming one, or one
on PATH) and the sc68 player the play uses; they skip without them.  Besides
the two real ``.sc68`` files under ``internal/``, two tunes are made here: an
STE tune (a 226-byte 68000 program that starts a looped DMA sample and plays a
YM tone) and an Amiga tune (a Future Composer 1.3 module of
``internal/format-samples`` with sc68's own FC replay)."""
from __future__ import annotations

import array
import asyncio
import math
import os
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from soniqboom.api import deep_sc68, export_deep, stream
from soniqboom.api import export_audio as ex
from soniqboom.core.daw import aynotes, sc68log

from test_export_audio import ROOT, app  # noqa: F401 — app is a fixture
from test_export_logic import _logic_zip, _mix_wav, _text, _wav_audio, _wholes

GEAR = ROOT / "internal" / "testdata" / "atari" / "sc68" / "gear.sc68"
BEACH = ROOT / "internal" / "format-samples" / "SC68" / "AJT" / "beachtro music.sc68"
FC13 = ROOT / "internal" / "format-samples" / "Future Composer 1.3" / "Alan" / "c-pack.smod"
PLAYER = shutil.which("sc68")


def _tool_version(binary: str) -> "tuple[int, int]":
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, text=True,
                             timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return (0, 0)
    return deep_sc68._version(out)


def _find_tool() -> "str | None":
    for cand in (os.environ.get("SB_TEST_SC68RENDER"), shutil.which("sc68render")):
        if cand and os.access(cand, os.X_OK) and _tool_version(cand) >= deep_sc68.MIN_VERSION:
            return cand
    return None


TOOL = _find_tool()
needs_tool = pytest.mark.skipif(TOOL is None or PLAYER is None,
                                reason="no sc68render 1.0 (SB_TEST_SC68RENDER) or no sc68")


@pytest.fixture
def sc68r(monkeypatch):
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_sc68",))
    if TOOL:
        monkeypatch.setattr(deep_sc68, "_tool", lambda: TOOL)


def _real(path: Path) -> Path:
    if not path.is_file():
        pytest.skip(f"no {path.name} in internal/")
    return path


# ── .sc68 files made here ────────────────────────────────────────────────────

_IDSTR = b"SC68 Music-file / (c) (BeN)jamin Gerard / SasHipA-Dev  \x00"
# (as68 of: bra init / rts / bra play; init points the STE's DMA at a 32-byte
# saw (mono, 12.5 kHz, looped) and turns voice A's tone on at volume 12; play
# steps voice A through 8 periods, 16 passes each)
STE_PROGRAM = bytes.fromhex(
    "6000000a4e754e716000006c41fa00b2200813c0ffff8907e08813c0ffff8905e08813c0ffff890341fa00b6"
    "200813c0ffff8913e08813c0ffff8911e08813c0ffff890f13fc0081ffff892113fc0003ffff890113fc0007"
    "ffff880013fc003effff880213fc0008ffff880013fc000cffff88024e7541fa003652503010e84802400007"
    "d04043fa00283231000013fc0000ffff880013c1ffff8802e04913fc0001ffff880013c1ffff88024e750000"
    "011c00fd00e100d500be00a90096008e00102030405060708090a0b0c0d0e0f00010203040506070809"
    "0a0b0c0d0e0f00000")


def sc68_file(data: bytes, *, replay: "str | None", flags: int, secs: int,
              frames: int = 0) -> bytes:
    """A one-track ``.sc68`` (file68's chunks): ``flags`` 1 YM, 2 STE, 4 Amiga."""
    def chunk(cid: bytes, body: bytes = b"") -> bytes:
        return b"SC" + cid + len(body).to_bytes(4, "little") + body
    num = lambda n: n.to_bytes(4, "little")                     # noqa: E731
    body = chunk(b"FN", b"test\x00") + chunk(b"MU")
    if replay:
        body += chunk(b"RE", replay.encode() + b"\x00")
    body += chunk(b"D0", num(1)) + chunk(b"TI", num(secs))
    if frames:
        body += chunk(b"FR", num(frames))
    body += chunk(b"TY", num(flags)) + chunk(b"DA", data) + chunk(b"EF")
    return _IDSTR + b"SC68" + len(body).to_bytes(4, "little") + body


@pytest.fixture
def ste(tmp_path) -> Path:
    p = tmp_path / "ste.sc68"
    p.write_bytes(sc68_file(STE_PROGRAM, replay=None, flags=3, secs=10))
    return p


@pytest.fixture
def amiga(tmp_path) -> Path:
    p = tmp_path / "fc.sc68"
    p.write_bytes(sc68_file(_real(FC13).read_bytes(), replay="fc13_14", flags=4, secs=30,
                            frames=1500))
    return p


# ── the log, read on bytes ───────────────────────────────────────────────────

def test_the_log_is_read_and_a_log_that_is_no_log_is_refused():
    lg = sc68log.parse("P 0 0\nW 0 7 62\nW 3 8 12\nP 1 884\nW 884 0 28\nL 1\nP 2 1768\nW 1768 0 9\n")
    assert lg.passes == [0, 884]                         # (past the L pass: the next track's)
    assert lg.writes == [[(0, 7, 62), (3, 8, 12)], [(884, 0, 28)]]
    for bad in ("", "W 0 7 62\n", "P 1 0\n", "P 0 0\nW 0 14 1\n", "P 0 0\nW 0 7 256\n",
                "P 0 0\nX 1\n", "opl 44100\n"):
        with pytest.raises(ValueError, match="not an sc68render log"):
            sc68log.parse(bad)


def test_frames_carry_the_registers_and_mark_an_envelope_restart():
    lg = sc68log.parse("P 0 0\nW 5 7 62\nW 5 8 16\nW 5 13 14\nW 6 0 28\nW 6 1 1\n"
                       "P 1 884\nW 890 8 12\nP 2 1768\n")
    fr, fx, starts = sc68log.frames(lg, 44100)
    assert starts == [5, 890, 1768]                      # (a frame starts at its first write)
    assert fr[0][7] == 62 and fr[0][0] == 28 and fr[0][1] == 1 and fr[0][8] == 16
    assert fr[0][13] == 14 and fr[1][13] == 0xFF and fr[2][13] == 0xFF
    assert fr[1][0] == 28 and fr[1][8] == 12 and fr[2] == fr[1]
    assert fx == [{}, {}, {}]
    assert sc68log.fps(lg, 44100) == pytest.approx(44100 / 884)


def test_a_voice_a_timer_plays_is_a_sid_voice_or_a_digidrum():
    # pass 0: voice B's volume switched 0 / 13 forty times in 882 samples (a
    # SID voice at 1000 Hz); pass 1: voice C's written 30 times with many levels
    sid = "".join(f"W {22 * k} 9 {13 if k % 2 else 0}\n" for k in range(41))
    drum = "".join(f"W {882 + 29 * k} 10 {k % 16}\n" for k in range(30))
    # pass 3: voice A's volume written 8 times, always 9 (one level: no effect)
    same = "".join(f"W {2646 + 50 * k} 8 9\n" for k in range(8))
    lg = sc68log.parse("P 0 0\nW 0 7 56\n" + sid + "P 1 882\n" + drum + "P 2 1764\nW 1764 10 3\n"
                       + "P 3 2646\n" + same)
    fr, fx, _st = sc68log.frames(lg, 44100)
    kind, p, first = fx[0][1]
    assert kind == aynotes.SIDV and not first
    assert p == pytest.approx(aynotes.pitch(44100 / 44), abs=0.05)   # (a write every 22 samples)
    assert fr[0][9] == 13                                # (its level: the loudest written)
    assert fx[1] == {2: (aynotes.DRUM, float(aynotes.DRUM_KEY), True)} and fr[1][10] == 15
    assert fx[2] == {} and fr[2][10] == 3
    assert fx[3] == {} and fr[3][8] == 9


def test_an_sc68_file_is_the_sc68_familys_and_nothing_else(sc68r):
    assert deep_sc68.claims(NS(), ".sc68")
    assert not deep_sc68.claims(NS(), ".sndh") and not deep_sc68.claims(NS(), ".ym")
    assert export_deep.family_of(NS(path="/x/gear.sc68", format="SC68")) == "sc68"


def test_the_tools_version_and_info_are_read():
    assert deep_sc68._version("sc68render 1.0 (sc68 2.2.1)\n") == (1, 0)
    assert deep_sc68._version("sc68 version 2.2.1") == (0, 0)
    text = "tracks=2\ntrack=1 ym=1 ste=0 amiga=0 rate=50 time_ms=1 replay=mcoder\n" \
           "track=2 ym=0 ste=0 amiga=1 rate=200 time_ms=2 replay=\n"
    assert deep_sc68._info(text, 2) == {"ym": 0, "ste": 0, "amiga": 1, "rate": 200}
    assert deep_sc68._info(text, 3) is None


def test_no_tool_or_an_old_one_gives_the_mix_alone(tmp_path, monkeypatch):
    exp = NS(id="t", work=tmp_path, idx=0, sources=[])
    monkeypatch.setattr(deep_sc68, "_tool", lambda: None)
    assert asyncio.run(deep_sc68.prepare(exp, NS(), NS(), tmp_path / "x.sc68", 44100)) is None
    old = tmp_path / "sc68render"
    old.write_text("#!/bin/sh\necho 'sc68render 0.9 (sc68 2.2.1)'\n")
    old.chmod(0o755)
    monkeypatch.setattr(deep_sc68, "_tool", lambda: str(old))
    monkeypatch.setattr(stream, "_find_renderer", lambda conf, name: "/bin/echo")
    assert asyncio.run(deep_sc68.prepare(exp, NS(), NS(), tmp_path / "x.sc68", 44100)) is None
    assert not (tmp_path / "sc68").exists()


# ── the tool ────────────────────────────────────────────────────────────────

def _env(tmp_path) -> dict:
    home = tmp_path / "home"
    (home / ".sc68").mkdir(parents=True, exist_ok=True)
    (home / ".sc68" / "config.txt").write_text("sampling_rate=44100\ndefault_time=180\n")
    return dict(os.environ, SC68_HOME=str(home), HOME=str(home))


def _opts(tmp_path) -> "list[str]":
    data = deep_sc68._data_dir(PLAYER)
    return [f"--home={tmp_path / 'home'}"] + ([f"--data={data}"] if data else [])


def _play(tmp_path, path: Path, track: int) -> bytes:
    """The play's PCM: the sc68 player's (``stream._render_sc68``'s command)."""
    return subprocess.run([PLAYER, str(path), f"--track={track}"], env=_env(tmp_path),
                          capture_output=True, check=True, timeout=300).stdout


def _tool(tmp_path, path: Path, track: int, *extra: str) -> bytes:
    _env(tmp_path)
    return subprocess.run([TOOL, str(path), f"--track={track}", *_opts(tmp_path), *extra],
                          capture_output=True, check=True, timeout=300).stdout


def _pcm(blob: bytes) -> "array.array":
    a = array.array("h")
    a.frombytes(blob)
    return a


@needs_tool
@pytest.mark.parametrize("path,track", [(GEAR, t) for t in range(1, 6)] + [(BEACH, 1)])
def test_the_plays_output_is_the_sc68_players_to_the_byte(tmp_path, path, track):
    play = _play(tmp_path, _real(path), track)
    assert len(play) > 44100 * 4 and _tool(tmp_path, path, track) == play
    # (and through --wav, with --home / --data instead of SC68_HOME)
    wav = tmp_path / "p.wav"
    _tool(tmp_path, path, track, f"--wav={wav}")
    pcm, rate, bits, ch = _wav_audio(wav.read_bytes())
    assert (rate, bits, ch) == (44100, 16, 2) and pcm == play


def _stems(tmp_path, path: Path, track: int, keys: str) -> "list[array.array]":
    _tool(tmp_path, path, track, f"--stems={tmp_path / 'v'}")
    out = []
    for k in keys.split():
        pcm, rate, bits, ch = _wav_audio((tmp_path / f"v.{k}.wav").read_bytes())
        assert (rate, bits, ch) == (44100, 16, 2)
        out.append(_pcm(pcm))
    return out


def _level(x, ref) -> float:
    mx = sum(x) / len(x)
    mr = sum(ref) / len(ref)
    return 10 * math.log10(max(sum((v - mx) ** 2 for v in x), 1e-9)
                           / sum((v - mr) ** 2 for v in ref))


@needs_tool
@pytest.mark.parametrize("path,track", [(GEAR, 3), (BEACH, 1)])
def test_the_ym_voices_add_up_to_the_play(tmp_path, path, track):
    play = _pcm(_play(tmp_path, _real(path), track))
    vs = _stems(tmp_path, path, track, "A B C")
    assert all(len(v) == len(play) for v in vs)
    assert not (tmp_path / "v.DMA.wav").exists()        # (no STE: no DMA track)
    worst = max(abs(p - a - b - c) for p, a, b, c in zip(play, *vs))
    assert worst <= 2                                    # (16-bit rounding of three shares)
    levels = [_level(v[::7], play[::7]) for v in vs]
    print(f"{path.name} t{track}: sum - play at most {worst}; voices {levels} dB of the play")
    assert all(-12 < lv < 0 for lv in levels)
    # a voice is its share, not the voice alone: the solo play (--ym) is louder,
    # yet the same sound
    solo = _pcm(_tool(tmp_path, path, track, "--ym=1"))
    a, s = vs[0][::5], solo[::5]
    ma, ms = sum(a) / len(a), sum(s) / len(s)
    corr = sum((x - ma) * (y - ms) for x, y in zip(a, s)) / math.sqrt(
        sum((x - ma) ** 2 for x in a) * sum((y - ms) ** 2 for y in s))
    assert corr > 0.95 and _level(solo[::7], play[::7]) > levels[0]


@needs_tool
def test_an_ste_tunes_dma_sound_is_a_track_of_its_own(tmp_path, ste):
    play = _pcm(_play(tmp_path, ste, 1))
    a, b, c, dma = _stems(tmp_path, ste, 1, "A B C DMA")
    assert max(abs(p - w - x - y - z) for p, w, x, y, z in zip(play, a, b, c, dma)) <= 2
    assert not any(b) and not any(c)                     # (the program plays voice A alone)
    assert max(a) > 1000 and max(dma) > 1000
    # the DMA track is the play with the YM silent: its saw, both channels alike
    assert dma == _pcm(_tool(tmp_path, ste, 1, "--ym=0"))


@needs_tool
def test_an_amiga_tunes_paula_voices_add_up_to_the_play(tmp_path, amiga):
    play = _pcm(_play(tmp_path, amiga, 1))
    assert len(play) > 44100 * 2 * 25
    vs = _stems(tmp_path, amiga, 1, "1 2 3 4")
    worst = max(abs(p - sum(v)) for p, *v in zip(play, *vs))
    assert worst <= 4                                    # (Paula's LR blend, rounded)
    assert all(any(v) for v in vs) and vs[0] != vs[2]
    assert vs[0] == _pcm(_tool(tmp_path, amiga, 1, "--paula=1"))


@needs_tool
def test_the_log_is_the_plays_and_its_notes_are_where_the_voices_sound(tmp_path):
    path = _real(GEAR)
    logf = tmp_path / "r.log"
    logged = _tool(tmp_path, path, 3, f"--log={logf}")
    play = _play(tmp_path, path, 3)
    # (one call a sample: the same PCM but for the track's last block)
    assert len(logged) == len(play) and logged[:-2048] == play[:-2048]
    lg = sc68log.parse(logf.read_text())
    assert len(lg.passes) == 1000                        # (20 s at 50 passes a second)
    assert sc68log.fps(lg, 44100) == pytest.approx(8_000_000 / 160256, rel=0.002)
    fr, fx, starts = sc68log.frames(lg, 44100)
    notes = aynotes.notes(fr, clock=aynotes.CLOCK_ATARI, fps=sc68log.fps(lg, 44100), rate=44100,
                          frames_total=len(play) // 4, fx=fx, starts=lambda i: starts[i])
    counts = [len(o) for o in notes.ons]
    print(f"gear t3: notes {counts}")
    assert counts[0] > 20 and counts[2] > 20
    # a note of voice A starts where its share starts to sound: the 10 ms after
    # it louder than the 10 ms before (the voice silent or quieter before)
    a = _stems(tmp_path, path, 3, "A")[0][::2]
    rms = lambda xs: math.sqrt(sum(v * v for v in xs) / max(1, len(xs)))      # noqa: E731
    tone = [n for n in notes.ons[0] if aynotes.KINDS[n.inst] == "Tone"]
    rises = sum(rms(a[n.frame:n.frame + 441]) > 1.5 * rms(a[max(0, n.frame - 441):n.frame])
                for n in tone)
    assert tone and rises >= 0.8 * len(tone), (rises, len(tone))


# ── prepare: the family ──────────────────────────────────────────────────────

def _ref(tmp_path, path: Path, idx: int):
    """The render that plays (``stream._render_sc68``) as the export holds it."""
    wav = Path(asyncio.run(stream._render_sc68(path, subsong=idx)))
    dest = tmp_path / f"ref{idx}.wav"
    shutil.move(wav, dest)
    return ex._Ref(dest, ex._wav_info(dest), 1.0)


def _exp(tmp_path, path: Path, idx: int):
    work = tmp_path / f"work{idx}"
    work.mkdir()
    return NS(id="t", work=work, idx=idx, sources=[("Source/" + path.name, path)])


@needs_tool
def test_prepare_gives_each_track_of_a_disk_its_voices_and_notes(tmp_path, sc68r):
    path = _real(GEAR)

    async def go(exp, ref):
        d = await deep_sc68.prepare(exp, NS(), ref, path, 44100)
        heard = [await d.stem(v, tmp_path / f"s{exp.idx}{v}.wav", lambda f: None)
                 for v in range(len(d.names))]
        tl = await d.timeline(44100, ref.frames)
        await d.close()
        return d, heard, tl
    for idx in (0, 2):                                   # (wire 0: track 1; wire 2: track 3)
        ref = _ref(tmp_path, path, idx)
        d, heard, tl = asyncio.run(go(_exp(tmp_path, path, idx), ref))
        assert d.names == ["Voice A", "Voice B", "Voice C"] and d.unit == "voice" and not d.extra
        assert heard == [True] * 3
        assert d.engine[0][1].startswith("sc68render 1.") and "share" in d.engine[0][1]
        counts = [len(o) for o in tl["notes"].ons]
        print(f"gear wire {idx}: {ref.frames / 44100:.0f} s, notes {counts}")
        assert all(counts) and tl["free"] and tl["inst_labels"] == list(aynotes.KINDS)
        assert all(n.frame < ref.frames for o in tl["notes"].ons for n in o)
        total = None
        for v in range(3):
            x = _pcm(_wav_audio((tmp_path / f"s{idx}{v}.wav").read_bytes())[0])
            total = x if total is None else array.array("h", (t + s for t, s in zip(total, x)))
        mix = _pcm(_wav_audio(ref.wav.read_bytes())[0])
        assert len(total) == len(mix) and max(abs(t - m) for t, m in zip(total, mix)) <= 2
        assert not (tmp_path / f"work{idx}" / "sc68").exists()       # (closed: all gone)


@needs_tool
def test_prepare_gives_an_ste_tune_its_dma_track_and_an_amiga_tune_its_four_voices(
        tmp_path, sc68r, ste, amiga):
    async def go(path, exp, ref):
        d = await deep_sc68.prepare(exp, NS(), ref, path, 44100)
        heard = [await d.stem(v, tmp_path / f"{path.stem}{v}.wav", lambda f: None)
                 for v in range(len(d.names))]
        tl = await d.timeline(44100, ref.frames)
        await d.close()
        return d, heard, tl
    d, heard, tl = asyncio.run(go(ste, _exp(tmp_path, ste, 0), _ref(tmp_path, ste, 0)))
    assert d.names == ["Voice A", "Voice B", "Voice C", "STE DMA sound"] and d.extra == d.names[3]
    assert heard == [True, False, False, True]           # (B and C never sound: left out)
    assert tl["notes"].channels == 4 and tl["notes"].ons[3] == []
    assert len(tl["notes"].ons[0]) >= 30                 # (8 periods, 16 passes each, 10 s)
    assert "DMA sound" in d.engine[0][1] and not d.sound_notes   # (DMA: chords)
    # an STE disk's track with no DMA sound: the YM's voices alone
    quiet = tmp_path / "ste-quiet.sc68"
    quiet.write_bytes(ste.read_bytes())
    exp = NS(id="t", work=tmp_path / "wq", idx=0, sources=[])
    exp.work.mkdir()
    qref = _ref(tmp_path, quiet, 0)

    async def no_dma():
        orig = deep_sc68._run

        async def run(cmd, out, kind):
            await orig(cmd, out, kind)
            dma = out.parent / "v.DMA.wav"
            if any(c.startswith("--stems=") for c in cmd):
                body = dma.read_bytes()
                dma.write_bytes(body[:44] + bytes(len(body) - 44))   # (silenced)
        deep_sc68._run = run
        try:
            d = await deep_sc68.prepare(exp, NS(), qref, quiet, 44100)
            await d.close()
            return d
        finally:
            deep_sc68._run = orig
    d = asyncio.run(no_dma())
    assert d.names == ["Voice A", "Voice B", "Voice C"] and d.extra == "" and d.sound_notes
    assert "DMA" not in d.engine[0][1]
    # Amiga: no YM log — the notes are read from the voices' sound (sound_notes)
    exp = NS(id="t", work=tmp_path / "wa", idx=0, sources=[])
    exp.work.mkdir()
    d, heard, tl = asyncio.run(go(amiga, exp, _ref(tmp_path, amiga, 0)))
    assert d.names == ["Voice 1", "Voice 2", "Voice 3", "Voice 4"] and heard == [True] * 4
    assert tl is None and d.sound_notes and "Paula" in d.engine[0][1]


@needs_tool
def test_a_render_that_isnt_the_play_gives_the_mix_alone(tmp_path, sc68r):
    """The voices come from the play's own engine or not at all: a reference
    render sc68render doesn't make to the byte (here: another track's) leaves
    the project of the mix."""
    path = _real(GEAR)
    ref = _ref(tmp_path, path, 2)
    exp = _exp(tmp_path, path, 2)
    d = asyncio.run(deep_sc68.prepare(exp, NS(), ref, path, 44100))
    assert d is not None
    asyncio.run(d.close())
    # one sample of the reference changed: no longer the play's
    raw = bytearray(ref.wav.read_bytes())
    raw[ref.offset + 4 * 44100 * 10] ^= 1
    ref.wav.write_bytes(bytes(raw))
    exp = _exp(tmp_path, path, 12)
    exp.idx = 2
    assert asyncio.run(deep_sc68.prepare(exp, NS(), ref, path, 44100)) is None
    assert not (exp.work / "sc68").exists()
    # another track's render (another length): neither
    exp = _exp(tmp_path, path, 13)
    exp.idx = 2
    assert asyncio.run(deep_sc68.prepare(exp, NS(), _ref(tmp_path, path, 3), path, 44100)) is None


# ── the Logic ZIP ────────────────────────────────────────────────────────────

@needs_tool
def test_a_real_tunes_logic_zip_has_its_voices_and_notes(app, sc68r):
    path = _real(GEAR)
    tid = app.add(id="trkSC6800001", path=str(path), format="SC68", title="5th Gear",
                  artist="Jochen Hippel")
    app.as_("ro1")
    zf, st, folder = _logic_zip(app, tid)
    base = "Jochen Hippel - 5th Gear"
    assert (st["family"], st["layout"], st["projects"]) == ("sc68", "notes", 2)
    assert st["notes_project"] is True and st["audio_tracks"] == 3 and st["notes"] > 1000
    wholes = _wholes(zf, folder, base, rate=44100)
    assert len(wholes) == 3
    names = zf.namelist()
    assert f"{folder}/{base}.mid" in names and f"{folder}/00 Full mix.flac" in names
    assert [n for n in names if n.endswith(".exs")]
    mix, rate, bits, ch = _wav_audio(_mix_wav(zf, folder))
    m = _pcm(mix[60 * rate * 4:70 * rate * 4])[::2]
    parts = [_pcm(_wav_audio(zf.read(n))[0][60 * rate * 4:70 * rate * 4])[::2] for n in wholes]
    rms = lambda xs: math.sqrt(sum(v * v for v in xs) / len(xs))      # noqa: E731
    res = 20 * math.log10(rms([x - sum(p) for x, *p in zip(m, *parts)]) / rms(m))
    print(f"gear zip: 3 voices sum vs mix {res:.1f} dB; {st['notes']} notes, "
          f"{st['midi_tracks']} MIDI tracks")
    assert res < -40, res
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert "Tracks engine: sc68render 1." in about
    assert re.search(r"3 audio tracks, one per voice", about), about
