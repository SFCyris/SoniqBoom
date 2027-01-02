# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A GoatTracker song in a Logic Pro project: a track per SID voice, every
note a region, MIDI tracks and Sampler instruments — the song converted to
a SID tune by gt2reloc, as its play converts it (``api/deep_goat.py``, an
``export_deep`` family)."""
from __future__ import annotations

import array
import math
import shutil
from types import SimpleNamespace as NS

import pytest

from soniqboom.api import export_daw, export_deep
from soniqboom.config import settings
from soniqboom.core.daw import exs, midi

from test_export_audio import ROOT, app  # noqa: F401 — app is a fixture
from test_export_logic import _logic_zip, _project, _rebuilds, _text, _wav_audio, _smp, _wholes, _mix_wav

GOAT = ROOT / "internal" / "testdata" / "goattracker"
_SIDMIX = shutil.which("sidmix")
needs_tools = pytest.mark.skipif(
    not shutil.which("gt2reloc") or not shutil.which("sidplayfp") or not shutil.which("ffmpeg")
    or not _SIDMIX or not export_daw._sidmix_notes(_SIDMIX),
    reason="no gt2reloc / sidplayfp / sidmix 1.5 / ffmpeg")
_CAP = 20                       # (the SID length setting: what a GoatTracker song plays to)


@pytest.fixture
def goat(monkeypatch):
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_goat",))
    monkeypatch.setattr(settings, "sid_default_duration", _CAP)
    # (a longer song plays whole — here: cut at _CAP, for short renders)
    from soniqboom.core import metadata
    monkeypatch.setattr(metadata, "goattracker_seconds", lambda raw, tune=0: None)
    # (the server probes sidplayfp's --delay=0 at its start: every render of
    # the play then starts at the same cycle — the voices' and notes' too)
    from soniqboom.api import stream
    player = shutil.which("sidplayfp")
    if player:
        assert stream.sid_delay_ok(player)


def test_a_goattracker_song_is_the_goat_familys_and_nothing_else(goat):
    assert export_deep.family_of(NS(path="/m/x/sanction.sng", format="GoatTracker")) == "goat"
    # (a .sng that is no GoatTracker song, and a C64 SID, are not)
    assert export_deep.family_of(NS(path="/m/x/song.sng", format="Richard Joseph")) is None
    assert export_deep.family_of(NS(path="/m/x/a.sid", format="SID")) is None


def test_a_note_is_heard_from_its_waveform_not_from_a_gate_held_by_the_test_bit():
    from soniqboom.core.daw import sidnotes
    # GoatTracker's hard restart: gate + test bit ($09), the waveform a frame later
    # (every SID's notes are read so: ``sidnotes.notes``)
    ev = [(100, 0, 0x09, 0), (982, 0, 0x41, 7000), (5000, 0, 0x40, 7000),
          (6000, 0, 0x09, 7000), (6882, 0, 0x21, 9000)]
    n = sidnotes.notes(ev, rate=44100, clock="pal", voices=1, frames=9000)
    assert [x.frame for x in n.ons[0]] == [982, 6882] and n.offs[0] == [5000]
    assert [x.inst for x in n.ons[0]] == [4, 2]                    # (Pulse, Sawtooth)
    # a test bit set in the middle of a note (a noise reset) ends it; the note
    # after it starts where the test bit is cleared
    mid = [(100, 0, 0x41, 7000), (2000, 0, 0x49, 7000), (2100, 0, 0x41, 7000)]
    m = sidnotes.notes(mid, rate=44100, clock="pal", voices=1, frames=9000)
    assert [x.frame for x in m.ons[0]] == [100, 2100] and m.offs[0] == [2000]


def _mono(zf, member: "str | bytes", frames: int) -> "array.array":
    pcm, rate, bits, ch = _wav_audio(member if isinstance(member, bytes) else zf.read(member))
    assert (rate, bits, ch) == (44100, 16, 2)
    a = array.array("h")
    a.frombytes(pcm[:frames * 4])
    return array.array("i", (a[i] + a[i + 1] for i in range(0, len(a), 2)))


@needs_tools
@pytest.mark.parametrize("name,tunes,subsong", [("sanction", 1, None), ("dojo-example", 4, 2)])
def test_a_real_goattracker_songs_logic_zip_has_its_voices_notes_and_instruments(
        app, goat, name, tunes, subsong):
    path = GOAT / f"{name}.sng"
    if not path.is_file():
        pytest.skip(f"no {path.name} in internal/testdata/goattracker")
    assert path.read_bytes()[100] == tunes
    tid = app.add(id="trkGOAT0001", path=str(path), format="GoatTracker", title=name,
                  artist="Test", **({"subsongs": tunes} if tunes > 1 else {}))
    app.as_("ro1")
    zf, st, folder = _logic_zip(app, tid, **({"subsong": subsong} if subsong is not None else {}))
    base = f"Test - {name}" + (f" ({subsong + 1} of {tunes})" if subsong is not None else "")
    names = zf.namelist()
    if not any(n.startswith(f"{folder}/{base} - Notes.logicx/") for n in names):
        base = next(n for n in names if n.endswith(" - Notes.logicx/Alternatives/000/ProjectData")
                    )[len(folder) + 1:-len(" - Notes.logicx/Alternatives/000/ProjectData")]
    assert (st["family"], st["layout"], st["projects"]) == ("goat", "notes", 2), st
    assert st["notes_project"] is True  # (no Stems project)
    voices = st["audio_tracks"]
    assert 1 <= voices <= 3 and voices + st["skipped"] == 3
    wholes = _wholes(zf, folder, base, rate=44100)   # (each voice whole: rebuilt from the Notes project)
    assert len(wholes) == voices
    m = _project(zf, folder, base)
    regions = _rebuilds(zf, folder, base, m, rate=44100)
    assert len(regions) == voices and sum(regions.values()) > 10
    regs = [r for r in m["midi_regions"] if r["notes"]]
    assert len(regs) == st["midi_tracks"] >= voices
    assert sum(len(r["notes"]) for r in regs) == st["notes"] >= 10
    mf = midi.read(zf.read(f"{folder}/{base}.mid"))
    assert sum(len(n) for _p, n in mf["parts"]) == st["notes"]
    insts = [n for n in names if n.endswith(".exs")]
    assert insts
    for n in insts:
        ins = exs.read(zf.read(n))
        (smp,) = ins["samples"]
        assert ins["zones"] and _smp(zf, folder, smp.name) in names
    assert f"{folder}/00 Full mix.flac" in names and f"{folder}/Source/{path.name}" in names
    # the voices are the play's render (the mix), voice by voice: their sum
    # against the mix, and the mix's length — the SID length, faded.  Each
    # voice carries the chip's output with every voice muted (its DC and
    # volume-register output), so the sum is above the mix by that much
    # (the exact match: test_the_voices_are_the_plays_render_voice_by_voice)
    frames = _CAP * 44100
    mix = _mono(zf, _mix_wav(zf, folder), frames + 1000)
    assert len(mix) == frames
    parts = [_mono(zf, n, frames) for n in names if n in wholes]
    assert len(parts) == voices and all(len(p) == frames for p in parts)
    total = [sum(v) for v in zip(*parts)]
    rms = lambda xs: math.sqrt(sum(x * x for x in xs) / len(xs))        # noqa: E731
    res = [a - b for a, b in zip(total, mix)]
    db, res_db = 20 * math.log10(rms(total) / rms(mix)), 20 * math.log10(rms(res) / rms(mix))
    # (no voice is offset: the residual is least at lag 0, over a busy 0.2 s)
    at = max(range(44100, frames - 44100, 4410), key=lambda i: rms(mix[i:i + 8820]))
    w = mix[at:at + 8820]
    lag = min(range(-300, 301), key=lambda k: sum((a - b) ** 2 for a, b in zip(total[at + k:at + k + 8820], w)))
    assert lag == 0 and abs(db) < 3.0, (lag, db, res_db)
    # (the fade: the last second is far below the song)
    tail = rms(mix[-4410:]) / max(1.0, rms(mix))
    assert tail < 0.1, tail
    print(f"GOAT {name}{'' if subsong is None else f' tune {subsong + 1}'}: voices {voices}, "
          f"notes {st['notes']}, instruments {len(insts)}, stems sum vs mix {db:+.2f} dB, "
          f"residual {res_db:.1f} dB, best lag {lag}")
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert f"{voices} audio tracks, one per voice" in about or voices == 1
    assert "Tracks engine: sidplayfp" in about and "converted to a SID tune by gt2reloc" in about
    assert f"stops at the server's SID length ({_CAP} s)" in about
    assert "filter and output stage" in about and "no separate voices" not in about


@needs_tools
@pytest.mark.parametrize("name,tunes,tune", [("sanction", 1, 0), ("dojo-example", 4, 2),
                                             ("everlasting", 1, 0)])
def test_the_voices_are_the_plays_render_voice_by_voice(goat, tmp_path, name, tunes, tune):
    """``prepare`` → ``stem`` / ``timeline`` on a real song, against the
    play's own render (``stream._render_goattracker``): every voice on is
    that render to the byte; the voices add up to it once the all-muted
    output each carries is taken out; every note starts where its voice's
    sound rises."""
    import asyncio

    from soniqboom.api import deep_goat
    from soniqboom.api import export_audio as ex
    from soniqboom.api import stream
    path = GOAT / f"{name}.sng"
    if not path.is_file():
        pytest.skip(f"no {path.name} in internal/testdata/goattracker")
    track = NS(path=str(path), format="GoatTracker", subsongs=tunes if tunes > 1 else 0)
    exp = NS(id="t", work=tmp_path, idx=tune, wire=tune or None, muted=None, muted_path=None,
             unsure=set(), sources=[(path.name, path)])

    def pcm(p) -> "array.array":
        tag, ch, rate, bits, off, frames = ex._wav_info(p)
        assert (tag, ch, rate, bits) == (1, 2, 44100, 16)
        a = array.array("h")
        with open(p, "rb") as f:
            f.seek(off)
            a.frombytes(f.read(frames * 4))
        return array.array("i", (a[i] + a[i + 1] for i in range(0, len(a), 2)))

    async def run():
        play = await stream._render_goattracker(path, subsong=tune)
        try:
            ref = ex._Ref(play, ex._wav_info(play), 1.0)
            d = await deep_goat.prepare(exp, track, ref, path, 44100)
            assert d is not None and d.names == ["Voice 1", "Voice 2", "Voice 3"]
            assert (d.unit, d.what, d.tune) == ("voice", "waveform", tune)
            every, muted = tmp_path / "all.wav", tmp_path / "none.wav"
            await d.render(7, every, lambda f: None)
            await d.render(0, muted, lambda f: None)
            heard = [await d.stem(v, tmp_path / f"v{v}.wav", lambda f: None) for v in range(3)]
            tl = await d.timeline(44100, ref.frames)
            # a voice that adds nothing (rendered here as every voice muted) is left out
            real = d.render
            d.render = lambda mask, out, report: real(0, out, report)
            silent = await d.stem(1, tmp_path / "silent.wav", lambda f: None)
            d.render = real
            assert silent is False
            await asyncio.gather(exp.muted, return_exceptions=True)
            return pcm(play), pcm(every), pcm(muted), heard, tl, d
        finally:
            play.unlink(missing_ok=True)
    mix, every, muted, heard, tl, d = asyncio.run(run())
    assert len(mix) == _CAP * 44100 and every == mix          # (the play's command, to the byte)
    assert all(heard)
    stems = [pcm(tmp_path / f"v{v}.wav") for v in range(3)]
    rms = lambda xs: math.sqrt(sum(x * x for x in xs) / len(xs))        # noqa: E731
    total = [a + b + c - 2 * m for a, b, c, m in zip(*stems, muted)]
    res_db = 20 * math.log10(max(1e-9, rms([t - x for t, x in zip(total, mix)])) / rms(mix))
    db = 20 * math.log10(rms(total) / rms(mix))
    assert abs(db) < 0.5 and res_db < -18, (db, res_db)
    # every note heard after silence, against its voice's sound (1 ms
    # blocks, the all-muted output taken out): the voice is silent to the
    # sample up to the note, and its first sound comes after it — and some
    # within the trace's ~2 ms step (a low note or a combined waveform
    # starts slowly: the median is later).  A trace a frame (20 ms) off
    # either way fails
    assert tl is not None and tl["free"] and len(tl["notes"].ons) == 3
    offsets = []
    for v, ons in enumerate(tl["notes"].ons):
        env = [sum(abs(a - b) for a, b in zip(stems[v][i:i + 44], muted[i:i + 44]))
               for i in range(0, len(mix) - 44, 44)]
        for n in ons:
            k0 = n.frame // 44
            if not 25 <= k0 < len(env) - 30:
                continue
            if max(env[k0 - 25:k0 - 3]) or not max(env[k0:k0 + 30]):
                continue                    # (not after silence)
            offsets.append(next(j for j in range(k0 - 3, k0 + 30) if env[j]) - k0)
    offsets.sort()
    near = sum(1 for o in offsets if -1 <= o <= 3) / len(offsets)
    med = offsets[len(offsets) // 2]
    print(f"GOAT {name} tune {tune + 1}: notes {sum(map(len, tl['notes'].ons))}, sum vs mix "
          f"{db:+.2f} dB, residual {res_db:.1f} dB (muted taken out), notes after quiet: "
          f"{len(offsets)}, first sound median {med} ms after, {near:.0%} at -1..+3 ms, "
          f"range {offsets[0]}..{offsets[-1]} ms")
    assert len(offsets) >= 2 and offsets[0] >= -1 and 0 <= med <= 12 and near > 0, offsets
    rows = dict(d.engine)
    assert "converted to a SID tune by gt2reloc" in rows["Tracks engine"]
    assert rows["Ending"].startswith(f"stops at the server's SID length ({_CAP} s)")
    assert rows["SID chip"] == "MOS 6581, as the tune states; 1 chip" and "SID filter" in rows
