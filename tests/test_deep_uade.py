# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""An Amiga tune uade123 plays in a Logic Pro project: its four Paula
channels and their notes from uade's ``--write-audio`` dump
(``core/daw/paula.py``, ``api/deep_uade.py`` — an ``export_deep`` family)."""
from __future__ import annotations

import array
import asyncio
import io
import random
import shutil
import struct
import sys
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from soniqboom.api import deep_uade, export_deep
from soniqboom.api import export_audio as ex
from soniqboom.api import stream
from soniqboom.config import settings
from soniqboom.core.daw import paula

from test_export_audio import ROOT, app  # noqa: F401 — app is a fixture
from test_export_logic import _logic_zip, _project, _rebuilds, _text, _wav_audio, _wholes, _mix_wav

SAMPLES = ROOT / "internal" / "format-samples"
TFMX = SAMPLES / "TFMX" / "Axk" / "mdat.unicorn"
UADE = stream._find_renderer(settings.uade123_path, "uade123")
needs_uade = pytest.mark.skipif(not UADE or not shutil.which("ffmpeg"),
                                reason="no uade123 / ffmpeg")


# ── a dump made the way uade makes one ──────────────────────────────────────

def _audio(dt: int, vals) -> bytes:
    return struct.pack(">Ihhhh", dt, *vals)


def _event(dt: int, ch: int, typ: int, val: int) -> bytes:
    return struct.pack(">IBBHI", 0x80000000 | dt, ch, typ, val & 0xFFFF, 0xDEADBEEF)


def _fake_dump(n: int, seed: int = 1, led=None, regs=None, head_dt: int = 0):
    """``(dump bytes, the channels' values per output sample, the output)``:
    ``n`` output samples of four channels that change at random cycles —
    an audio frame at each change and at each output sample, then the
    sample's left and right (event 8) — as uade123 writes them.  ``led(k)``:
    the LED filter on at sample ``k`` (uade's A1200 model, on the sums).
    ``regs``: ``{sample: [(ch, type, value)]}`` register events written in it."""
    rng = random.Random(seed)
    a = paula._a0(paula.RATE, paula.LED_HZ)
    st = [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0]]
    out = [paula.MAGIC]
    if head_dt:
        out.append(_event(head_dt, 0, 1, 0))            # (a long wait before anything: a delta of 17 bits)
    cur = [0, 0, 0, 0]
    chans, lo, ro = [[], [], [], []], [], []
    acc = 0
    for k in range(n):
        span = 80 + (1 if k and (k * 37) % 100 < 43 else 0)    # (80.43 cycles a sample)
        area, t = [0, 0, 0, 0], 0
        for (c, typ, v) in (regs or {}).get(k, ()):
            out.append(_event(0, c, typ, v))
        while True:
            step = rng.choice((7, 13, 29, 41, 90))
            if t + step >= span:
                break
            for c in range(4):
                area[c] += cur[c] * step
            t += step
            out.append(_audio(step, cur))
            cur = [v if rng.random() < 0.6 else rng.randint(-127, 127) * rng.randint(0, 64)
                   for v in cur]
        for c in range(4):
            area[c] += cur[c] * (span - t)
        out.append(_audio(span - t, cur))
        avg = [int(area[c] / span) for c in range(4)]           # (C's division)
        for c in range(4):
            chans[c].append(2 * avg[c])
        sums = [2 * (avg[0] + avg[3]), 2 * (avg[1] + avg[2])]
        for side in (0, 1):
            r = st[side]
            r[0] = a * sums[side] + (1 - a) * r[0]
            r[1] = a * r[0] + (1 - a) * r[1]
            r[2] = a * r[1] + (1 - a) * r[2]
            if led is not None and led(k):
                sums[side] = int(r[2])
        lo.append(sums[0])
        ro.append(sums[1])
        out.append(_event(0, 0, 8, sums[0]))
        out.append(_event(0, 1, 8, sums[1]))
        acc += span
    return b"".join(out), chans, (lo, ro)


def _ref_wav(path: Path, lead: int, lo, ro, tail: int = 0) -> "tuple[int, int]":
    """A 16-bit stereo WAV of ``lead`` silent frames, the output, ``tail`` more."""
    pcm = array.array("h", [0] * (2 * lead))
    for x, y in zip(lo, ro):
        pcm += array.array("h", (x, y))
    pcm += array.array("h", [0] * (2 * tail))
    if sys.byteorder == "big":
        pcm.byteswap()
    data = pcm.tobytes()
    path.write_bytes(b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt "
                     + struct.pack("<IHHIIHH", 16, 1, 2, 44100, 176400, 4, 16)
                     + b"data" + struct.pack("<I", len(data)) + data)
    return 44, len(data) // 4


def _channel(path: Path, side: int) -> "list[int]":
    pcm, rate, bits, ch = _wav_audio(path.read_bytes())
    assert (rate, bits, ch) == (44100, 16, 2)
    a = array.array("h", pcm)
    if sys.byteorder == "big":
        a.byteswap()
    assert not any(a[1 - side::2]), "a channel on the other side"
    return list(a[side::2])


def _split(tmp_path, dump: bytes, ref: Path, layout, chunk: int = 1 << 16, monkeypatch=None):
    if monkeypatch is not None:
        monkeypatch.setattr(paula, "CHUNK_FRAMES", chunk)
    outs = [tmp_path / f"ch{c}.wav" for c in range(4)]
    return paula.split(io.BytesIO(dump), ref, layout, outs), outs


def test_the_channels_are_rebuilt_as_uades_resampler_makes_its_output(tmp_path, monkeypatch):
    dump, chans, (lo, ro) = _fake_dump(6000, seed=3)
    ref = tmp_path / "ref.wav"
    layout = _ref_wav(ref, 1234, lo, ro, tail=50)
    # (chunks that end inside a sample, between its left and its right …)
    res, outs = _split(tmp_path, dump, ref, layout, chunk=997, monkeypatch=monkeypatch)
    assert res.aligned and res.offset == 1234 and res.frames == 1234 + 6000 + 50
    assert res.compared == res.same == 7284 and res.led == 0 and res.residual_db() is None
    for c in range(4):
        got = _channel(outs[c], paula.PAN[c])
        assert got[:1234] == [0] * 1234 and got[1234:7234] == chans[c] and got[7234:] == [0] * 50
    assert res.heard == [any(ch) for ch in chans]


def test_the_registers_a_player_writes_land_on_the_render_frame_they_were_written_in(
        tmp_path, monkeypatch):
    regs = {0: [(0, 2, 428)], 10: [(1, 1, 33)], 2500: [(2, 5, 1), (2, 6, 0x2000), (2, 7, 0)],
            2999: [(3, 2, 113)]}
    dump, chans, (lo, ro) = _fake_dump(3000, seed=13, regs=regs, head_dt=70000)
    ref = tmp_path / "ref.wav"
    layout = _ref_wav(ref, 900, lo, ro)
    res, _o = _split(tmp_path, dump, ref, layout, chunk=777, monkeypatch=monkeypatch)
    assert res.aligned and res.offset == 900 and res.compared == res.same == 3900
    assert list(res.events()) == [(900, 0, 1, 0), (900, 0, 2, 428), (910, 1, 1, 33), (3400, 2, 5, 1),
                                  (3400, 2, 6, 0x2000), (3400, 2, 7, 0), (3899, 3, 2, 113)]


def test_a_dump_that_starts_before_the_render_and_runs_past_it_is_cut_to_it(tmp_path, monkeypatch):
    dump, chans, (lo, ro) = _fake_dump(3000, seed=5)
    ref = tmp_path / "ref.wav"
    k0 = next(i for i, (x, y) in enumerate(zip(lo, ro)) if x or y)
    # the render holds the dump's samples 100 … 2499 only: a dump starting before it
    layout = _ref_wav(ref, 0, lo[100:2500], ro[100:2500])
    res, outs = _split(tmp_path, dump, ref, layout, chunk=4096, monkeypatch=monkeypatch)
    assert k0 < 100 and res.aligned and res.offset == -100
    assert res.frames == 2400 and res.compared == res.same == 2400
    assert _channel(outs[1], 1) == chans[1][100:2500]


def test_a_dump_that_isnt_the_renders_lines_up_with_nothing(tmp_path):
    dump, _c, (lo, ro) = _fake_dump(3000, seed=7)
    _d2, _c2, (lo2, ro2) = _fake_dump(3000, seed=8)
    ref = tmp_path / "ref.wav"
    res, _o = _split(tmp_path, dump, ref, _ref_wav(ref, 500, lo2, ro2))
    assert not res.aligned and res.dump_bytes == len(dump)          # (read to its end all the same)
    res, _o = _split(tmp_path, b"not a dump" * 10, ref, _ref_wav(ref, 500, lo, ro))
    assert not res.aligned


def test_the_render_found_where_its_first_sound_isnt_the_dumps(tmp_path, monkeypatch):
    dump, chans, (lo, ro) = _fake_dump(4000, seed=9)
    ref = tmp_path / "ref.wav"
    # (a click before the tune in the render: its first sound isn't the dump's)
    layout = _ref_wav(ref, 700, [5] + [0] * 99 + lo, [0] * 100 + ro)
    res, outs = _split(tmp_path, dump, ref, layout)
    assert res.aligned and res.offset == 800
    assert res.compared == 4800 and res.same == 4799 and res.channels_sum_err == 1
    assert res.residual_db() is not None and res.residual_db() < -60


def test_with_the_led_filter_on_the_channels_are_filtered_and_still_add_up(tmp_path, monkeypatch):
    on = lambda k: 1500 <= k < 4200                                       # noqa: E731
    dump, chans, (lo, ro) = _fake_dump(6000, seed=11, led=on)
    ref = tmp_path / "ref.wav"
    layout = _ref_wav(ref, 300, lo, ro)
    res, outs = _split(tmp_path, dump, ref, layout, chunk=5000, monkeypatch=monkeypatch)
    assert res.aligned and res.compared == res.same == 6300 and res.channels_sum_err == 0
    # (where the filter's output equals its input — silence — it is off as far as anyone can tell)
    assert 2000 < res.led <= 2700
    got = [_channel(outs[c], paula.PAN[c])[300:] for c in range(4)]
    assert all(got[0][k] + got[3][k] == lo[k] and got[1][k] + got[2][k] == ro[k] for k in range(6000))
    assert got[0][:1500] == chans[0][:1500] and got[0][4300:] == chans[0][4300:]
    # filtered: smoother than the channel itself, and its own sound — not the other's
    a0 = paula._a0(44100, paula.LED_HZ)
    r = [0.0, 0.0, 0.0]
    want = []
    for x in chans[0][:4200]:
        r[0] = a0 * x + (1 - a0) * r[0]
        r[1] = a0 * r[0] + (1 - a0) * r[1]
        r[2] = a0 * r[1] + (1 - a0) * r[2]
        want.append(int(r[2]))
    assert max(abs(got[0][k] - want[k]) for k in range(1600, 4200)) <= 2


# ── notes ───────────────────────────────────────────────────────────────────

def _ev(t_ms: float, ch: int, typ: int, val: int):
    return (int(t_ms * 44.1), ch, typ, val)


def test_a_dma_start_is_a_note_at_its_period_volume_and_sample():
    evs = [_ev(0, 0, 1, 40), _ev(0, 0, 2, 428), _ev(0, 0, 5, 1), _ev(0, 0, 6, 0x2000),
           _ev(0.2, 0, 7, 0),
           _ev(0.8, 0, 5, 1), _ev(0.8, 0, 6, 0x2400),       # (the loop part, set after: same note)
           _ev(100, 0, 2, 214), _ev(100, 0, 1, 64), _ev(100, 0, 5, 1), _ev(100, 0, 6, 0x2000),
           _ev(100.1, 0, 7, 0),
           _ev(200, 0, 2, 856), _ev(200, 0, 5, 2), _ev(200, 0, 6, 0x10), _ev(200.2, 0, 7, 0),
           _ev(300, 0, 1, 0),
           _ev(400, 1, 2, 254), _ev(400, 1, 5, 1), _ev(400, 1, 6, 0x2000), _ev(400.1, 1, 7, 0),
           _ev(401, 1, 1, 33)]                                # (its volume set just after)
    n, labels = paula.notes(evs, rate=44100, frames=44100)
    assert [(x.frame, x.note, x.inst, x.vol) for x in n.ons[0]] == [
        (8, 61, 0, 40), (4414, 73, 0, 64), (8828, 49, 1, 64)]
    assert n.offs[0] == [13230]
    assert [(x.frame, x.note, x.inst, x.vol) for x in n.ons[1]] == [(17644, 70, 0, 33)]
    assert labels == ["Sample 01", "Sample 02"] and not n.ons[2] and not n.ons[3]


def test_a_synth_players_notes_are_its_volume_rises_and_the_periods_it_jumps_to_and_keeps():
    evs = [_ev(0, 2, 2, 428), _ev(0, 2, 1, 30), _ev(0.1, 2, 7, 0)]
    # an arpeggio: steps of a tick (20 ms) — no notes; a vibrato: small steps — none
    t = 20.0
    for p in (339, 285, 428, 339, 285, 428, 420, 436, 420, 436):
        evs.append(_ev(t, 2, 2, p))
        t += 20
    # a jump to another semitone that stays 60 ms: a note
    evs += [_ev(t, 2, 2, 381), _ev(t + 20, 2, 2, 381), _ev(t + 40, 2, 2, 381)]
    jump = t
    # the volume to 0 (the note ends), then up again: a note at the new period
    evs += [_ev(t + 60, 2, 1, 0), _ev(t + 80, 2, 2, 320), _ev(t + 100, 2, 1, 50)]
    n, _l = paula.notes(sorted(evs), rate=44100, frames=10 * 44100)
    got = [(x.frame, x.note) for x in n.ons[2]]
    assert got == [(4, 61), (int(jump * 44.1), 63), (int((jump + 100) * 44.1), 66)]
    assert n.offs[2] == [int((jump + 60) * 44.1)]
    # a volume rise on a channel whose DMA never started is no note
    n, _l = paula.notes([_ev(0, 3, 1, 0), _ev(5, 3, 2, 300), _ev(10, 3, 1, 40)],
                        rate=44100, frames=44100)
    assert not n.ons[3]


def test_notes_are_kept_to_the_render_and_scaled_to_the_project():
    evs = [_ev(0, 0, 2, 428), _ev(0, 0, 1, 64), _ev(0, 0, 7, 0), _ev(2000, 1, 2, 428),
           _ev(2000, 1, 1, 64), _ev(2000, 1, 7, 0)]
    n, _l = paula.notes(evs, rate=44100, frames=44100, scale=Fraction(48000, 44100))
    assert [x.frame for x in n.ons[0]] == [0] and not n.ons[1]
    n, _l = paula.notes([_ev(10, 0, 2, 428), _ev(10, 0, 1, 64), _ev(10, 0, 7, 0)],
                        rate=44100, frames=44100, scale=Fraction(48000, 44100))
    assert [x.frame for x in n.ons[0]] == [480]


def test_a_channel_a_player_mixes_voices_into_is_told_by_its_buffers():
    # (a new buffer each frame at one rate: Hippel 7V's channel 4; a synth's
    # waveform changes as often but its period moves with the notes)
    evs = [_ev(0, 3, 2, 300), _ev(0, 3, 7, 0), _ev(0, 0, 7, 0)]
    for k in range(250):
        evs += [_ev(k * 20, 3, 5, 1), _ev(k * 20, 3, 6, 0x1000 + k % 2),
                _ev(k * 20, 0, 6, 0x2000 + k % 7), _ev(k * 20, 0, 2, 300 + k % 5)]
    assert paula.streamed(sorted(evs), rate=44100, frames=5 * 44100) == [3]


# ── the family ──────────────────────────────────────────────────────────────

def test_the_family_claims_what_uade_plays_and_nothing_else():
    def fam(path, fmt):
        return export_deep.family_of(NS(path=path, format=fmt))
    import soniqboom.api.export_deep as ed
    saved = ed._FAMILIES
    ed._FAMILIES = ("deep_uade",)
    try:
        assert fam("/m/mdat.unicorn", "TFMX") == "uade"
        assert fam("/m/x.fc", "Future Composer 1.4") == "uade"
        assert fam("/m/real.mmd0", "OctaMED MMD0") == "uade"
        assert fam("/m/agony end.ahx", "AHX") == "uade"
        assert fam("/m/x.okta", "Oktalyzer") == "uade"
        for path, fmt in (("/m/x.hvl", "HivelyTracker"), ("/m/x.mod", "ProTracker"),
                          ("/m/x.okt", "Oktalyzer"), ("/m/x.xm", "FastTracker 2"),
                          ("/m/x.sid", "SID"), ("/m/x.klm", "KLM"), ("/m/x.mp3", "MP3")):
            assert fam(path, fmt) is None, path
    finally:
        ed._FAMILIES = saved


def test_an_oktalyzer_modules_mixed_channels_are_read_from_its_cmod_chunk(tmp_path):
    p = tmp_path / "x.okta"
    p.write_bytes(b"OKTASONG" + b"CMOD" + struct.pack(">I", 8) + struct.pack(">4H", 1, 0, 0, 1))
    assert deep_uade._okt_split(p) == [0, 3]
    p.write_bytes(b"MMD0" + bytes(40))
    assert deep_uade._okt_split(p) == []


# ── real tunes ──────────────────────────────────────────────────────────────

def _env(tmp_path, path: Path, companions=(), idx: int = 0):
    srcs = []
    (tmp_path / "Source").mkdir(exist_ok=True)
    for i, f in enumerate([path, *[path.parent / c for c in companions]]):
        d = tmp_path / "Source" / f"{i:03d}"
        shutil.copyfile(f, d)
        srcs.append((f"Source/{f.name}", d))
    return NS(id="t", work=tmp_path, base="T", idx=idx, wire=None, sources=srcs,
              track_id=f"trkUADE{abs(hash(str(path))) % 10 ** 8}")


def _onsets_heard(stem: list, notes, window: int = 441) -> float:
    """The part of a channel's notes where its sound starts or changes within
    ``window`` frames after the note (the energy over the window is more than
    over the window before, or the note starts out of silence)."""
    ok = 0
    for x in notes:
        f = x.frame
        before = sum(abs(v) for v in stem[max(0, f - window):f])
        after = sum(abs(v) for v in stem[f:f + window])
        diff = sum(abs(a - b) for a, b in zip(stem[f:f + window], stem[f - window:f]))
        ok += after > 0 and (diff > 0 or before == 0)
    return ok / max(1, len(notes))


REAL = [("TFMX/Axk/mdat.unicorn", ("smpl.unicorn",)),
        ("Sonic Arranger/Andreas Spreen/fleuch.sa", ()),
        ("Oktalyzer/Absys/les granges brulees.okta", ()),
        ("Future Composer 1.4/Andreas Junge/xerion-gameover.fc", ())]


@needs_uade
@pytest.mark.parametrize("rel,companions", REAL, ids=[r[0].split("/")[0] for r in REAL])
def test_a_real_tunes_channels_add_up_to_the_render_that_plays_and_its_notes_are_heard(
        tmp_path, rel, companions):
    path = SAMPLES / rel
    if not path.is_file():
        pytest.skip(f"no {rel} in internal/format-samples")

    async def run():
        wav = Path(await stream._render_uade(path, 0))          # (the play's own render)
        try:
            info = ex._wav_info(wav)
            ref = ex._Ref(wav, info, 1.0)
            exp = _env(tmp_path, path, companions)
            d = await deep_uade.prepare(exp, NS(path=str(path), format="?"), ref,
                                        exp.sources[0][1], 44100)
            assert d is not None and d.unit == "channel" and len(d.names) == 4
            r = d.res
            assert r.aligned and 500 < r.offset < 20000
            assert r.compared == ref.frames and r.same == r.compared    # (every sample)
            assert "add up to the full mix exactly" in d.note
            tl = await d.timeline(44100, ref.frames)
            stems = []
            for v in range(4):
                out = tmp_path / f"stem{v}.wav"
                if await d.stem(v, out, lambda f: None):
                    stems.append(_channel(out, paula.PAN[v]))
                else:
                    stems.append([0] * ref.frames)
            heard = [_onsets_heard(stems[c], tl["notes"].ons[c]) for c in range(4)
                     if tl["notes"].ons[c]]
            await d.close()
            assert not (tmp_path / "uade").exists()
            return r, tl, heard, ref
        finally:
            wav.unlink(missing_ok=True)
    r, tl, heard, ref = asyncio.run(run())
    secs = ref.frames / ref.rate
    per = [len(x) for x in tl["notes"].ons]
    assert sum(per) > 20 and tl["inst_labels"][0] == "Sample 01"
    assert min(heard) > 0.97, heard
    print(f"{rel.split('/')[0]}: offset {r.offset}, {r.same}/{r.compared} exact, LED {r.led}, "
          f"notes {per} ({[round(n / secs, 1) for n in per]}/s), heard {[round(h, 2) for h in heard]}")


@needs_uade
def test_a_real_tunes_logic_zip_has_its_four_channels_their_notes_and_instruments(app, monkeypatch):
    if not TFMX.is_file():
        pytest.skip("no TFMX sample in internal/format-samples")
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_uade",))
    tid = app.add(id="trkUADE0001", path=str(TFMX), format="TFMX", title="Unicorn", artist="Test")
    app.as_("ro1")
    zf, st, folder = _logic_zip(app, tid)
    base = "Test - Unicorn"
    assert (st["family"], st["layout"], st["projects"]) == ("uade", "notes", 2)
    assert st["notes_project"] is True  # (no Stems project)
    assert st["audio_tracks"] == 4 and st["skipped"] == 0
    names = zf.namelist()
    wholes = _wholes(zf, folder, base, rate=44100)   # (each voice whole: rebuilt from the Notes project)
    assert len(wholes) == 4
    m = _project(zf, folder, base)
    regions = _rebuilds(zf, folder, base, m, rate=44100)
    assert len(regions) == 4 and sum(regions.values()) > 500
    regs = [r for r in m["midi_regions"] if r["notes"]]
    # (the MIDI file has every note; a project's MIDI track the notes whose region isn't silence)
    shown = sum(len(r["notes"]) for r in regs)
    assert st["notes"] >= shown > 0.97 * st["notes"] and shown > 500
    assert any(n.endswith(".exs") for n in names) and f"{folder}/{base}.mid" in names
    assert f"{folder}/Source/mdat.unicorn" in names and f"{folder}/Source/smpl.unicorn" in names
    # the four channels add up to the mix that plays, every sample
    mix = array.array("h", _wav_audio(_mix_wav(zf, folder))[0])
    parts = [array.array("h", _wav_audio(zf.read(n))[0]) for n in names
             if n in wholes]
    assert len(parts) == 4 and all(len(p) == len(mix) for p in parts)
    assert all(a + b + c + d == x for a, b, c, d, x in zip(*parts, mix))
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert "4 audio tracks, one per channel" in about
    assert "Tracks engine: uade123" in about and "add up to the full mix exactly" in about
