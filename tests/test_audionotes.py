# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Notes read from a voice's own sound (``core/daw/audionotes.py``) and a
libgme tune's notes in its Logic Pro project (``api/export_gme_notes.py``):
synthetic voices with known notes, then real voices whose notes are known —
a SID's (its gates, from sidmix) and a module's (its pattern rows) — against
what the reader hears in their stems, and a real NSF."""
from __future__ import annotations

import inspect
import math
import random
import shutil
import statistics
import struct
import textwrap
from fractions import Fraction
from pathlib import Path

import pytest

from soniqboom.api import export_daw
from soniqboom.core.daw import audionotes, logic, midi

from test_export_audio import MOD, ROOT, SID, app  # noqa: F401 — app is a fixture
from test_export_logic import SIDMIX, _logic_zip, _play, _project, _rebuilds, _text

R = audionotes.RATE
NSF = ROOT / "internal" / "testdata" / "gme" / "8bp028-b1-nullsleep-axel_f.nsf"
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="no ffmpeg")


def _hz(midi_key: float) -> float:
    return 440.0 * 2 ** ((midi_key - 69) / 12)


class _Score:
    """A voice made sample by sample: band-limited enough (each sample the
    mean of 8 sub-samples) that its crossings fall between samples."""

    def __init__(self):
        self.out: "list[int]" = []
        self.phase = 0.0

    def at(self) -> float:
        return len(self.out) / R

    def silence(self, s: float) -> None:
        self.out += [0] * round(s * R)
        self.phase = 0.0

    def tone(self, s: float, key, amp: float = 0.5, wave: str = "pulse") -> None:
        """``key``: a MIDI key, or a function of the time into the tone."""
        for n in range(round(s * R)):
            k = key(n / R) if callable(key) else key
            step = _hz(k) / R / 8
            acc = 0.0
            for _ in range(8):
                self.phase = (self.phase + step) % 1.0
                p = self.phase
                acc += (1.0 if p < 0.25 else -1.0) if wave == "pulse" else (4 * abs(p - 0.5) - 1)
            a = amp(n / R) if callable(amp) else amp
            self.out.append(round(a * 30000 * acc / 8))

    def noise(self, s: float, amp: float = 0.5) -> None:
        rnd = random.Random(7)
        self.out += [round(amp * 30000 * rnd.uniform(-1, 1)) for _ in range(round(s * R))]


def _synthetic():
    sc, want = _Score(), []                       # (seconds, key or None for noise, kind)
    sc.silence(0.3)
    want.append((sc.at(), 69, "start")); sc.tone(0.3, 69)
    sc.silence(0.1)
    want.append((sc.at(), 72, "start")); sc.tone(0.25, 72)
    want.append((sc.at(), 76, "pitch")); sc.tone(0.2, 76)
    # the same key again: its level dropped, then jumps back up (a retriggered envelope)
    sc.tone(0.05, 76, amp=0.06)
    want.append((sc.at(), 76, "start")); sc.tone(0.25, 76)
    sc.silence(0.1)
    # an arpeggio at a 60 Hz frame rate: one note, its first step's key
    want.append((sc.at(), 60, "start"))
    sc.tone(0.4, lambda t: (60, 64, 67)[int(t * 60) % 3])
    sc.silence(0.1)
    # a vibrato: one note
    want.append((sc.at(), 57, "start"))
    sc.tone(0.4, lambda t: 57 + 0.3 * math.sin(2 * math.pi * 6 * t))
    sc.silence(0.1)
    want.append((sc.at(), None, "start")); sc.noise(0.1)
    sc.silence(0.1)
    # a triangle bass, then legato: a fifth up, an octave up and back (no
    # envelope to retrigger on: the pitch alone)
    want.append((sc.at(), 40, "start")); sc.tone(0.4, 40, wave="triangle")
    want.append((sc.at(), 45, "pitch")); sc.tone(0.2, 45, wave="triangle")
    want.append((sc.at(), 57, "pitch")); sc.tone(0.2, 57, wave="triangle")
    want.append((sc.at(), 45, "pitch")); sc.tone(0.2, 45, wave="triangle")
    sc.silence(0.15)
    # the same key three times, a frame (1/60 s) of silence between
    for _ in range(3):
        want.append((sc.at(), 64, "start")); sc.tone(0.12, 64); sc.silence(1 / 60)
    sc.silence(0.1)
    # an envelope that runs down to half, then starts again on the same key
    for _ in range(2):
        want.append((sc.at(), 67, "start"))
        sc.tone(0.15, 67, amp=lambda t: 0.5 * (1 - 3.3 * t))
    sc.silence(0.15)
    return sc.out, want


def test_a_voices_notes_are_its_starts_pitch_jumps_and_retriggers_not_its_arpeggios():
    pcm, want = _synthetic()
    ons, offs = audionotes.read([pcm], rate=R)
    assert [n.frame for n in ons] == sorted(n.frame for n in ons)
    assert len(ons) == len(want), [(round(n.frame / R, 3), n.note - 1) for n in ons]
    for n, (t, key, kind) in zip(ons, want):
        err = (n.frame - t * R) / R
        # never after its sound (a region must hold the attack): a start from
        # silence or a retrigger at its 5 ms block; a pitch that jumps and
        # stays a little earlier (read a few of its periods late, moved back)
        assert (-0.006 if kind == "start" else -0.040) <= err <= 0.001, (t, kind, err)
        if key is None:
            assert n.inst == audionotes.LABELS.index("Noise")
        else:
            assert n.inst == audionotes.LABELS.index("Tone") and n.note == key + 1, (t, n)
        assert 1 <= n.vol <= 64
    # the retrigger's level: full again; ends: where the voice falls silent
    assert ons[3].vol == 64 and ons[0].vol == 64
    # (a frame's gap is shorter than the level's hold: no note-off in it)
    assert len(offs) == 8 and all(a < b for a, b in zip(offs, offs[1:]))
    assert abs(offs[0] / R - 0.6) <= 0.006


def test_a_voice_read_in_chunks_of_any_size_gives_the_same_notes():
    pcm, _want = _synthetic()
    whole = audionotes.read([pcm], rate=R)
    for size in (1, 97, 4096):
        assert audionotes.read([pcm[i:i + size] for i in range(0, len(pcm), size)], rate=R) == whole
    # (scaled to the project's rate; nothing at or after ``frames``)
    ons, offs = audionotes.read([pcm], rate=R, scale=Fraction(48000, R), frames=48000)
    assert [n.frame for n in ons] == [int(Fraction(n.frame) * Fraction(48000, R))
                                      for n in whole[0] if n.frame * 48000 // R < 48000]


def test_silence_and_a_steady_tone_without_a_start():
    assert audionotes.read([[0] * R], rate=R) == ([], [])
    sc = _Score()
    sc.tone(1.0, 64)
    ons, offs = audionotes.read([sc.out], rate=R)
    assert [(n.frame, n.note) for n in ons] == [(0, 65)] and offs == []


def test_a_stereo_voice_of_opposite_sides_is_read_from_their_difference(tmp_path):
    sc = _Score()
    sc.silence(0.1)
    sc.tone(0.3, 69)
    raw = tmp_path / "v.raw"
    raw.write_bytes(b"".join(struct.pack("<hh", x // 2, -(x // 2)) for x in sc.out))
    ons, _offs = audionotes.read(audionotes.mono(raw), rate=R)
    assert [n.note for n in ons] == [70] and abs(ons[0].frame / R - 0.1) <= 0.006
    # (the same sides added: as heard)
    raw.write_bytes(b"".join(struct.pack("<hh", x // 2, x // 2) for x in sc.out))
    assert [n.note for n in audionotes.read(audionotes.mono(raw), rate=R)[0]] == [70]


# ── real voices whose notes are known ───────────────────────────────────────

def _match(true, got, rate: int, within: float = 0.05):
    """Greedy one-to-one pairs of true and read notes, nearest first."""
    pairs = sorted((abs(g.frame - t.frame), i, j) for i, t in enumerate(true)
                   for j, g in enumerate(got) if abs(g.frame - t.frame) <= within * rate)
    ti, gi, out = set(), set(), []
    for _d, i, j in pairs:
        if i not in ti and j not in gi:
            ti.add(i)
            gi.add(j)
            out.append((true[i], got[j]))
    return out


def _known(app, monkeypatch, tid: str, family: str):
    """Every voice's stem as the Logic export holds it, read by the reader,
    with the notes the export knows (``_sid_timeline`` / ``_timeline``)."""
    got: dict = {}
    real_vf = export_daw._voice_files

    async def voice_files(exp, track, ref, rate):
        files = await real_vf(exp, track, ref, rate)
        stems = got["stems"] = {}
        for v, p in files.items():
            raw = p.with_suffix(".raw")
            await _ffmpeg_raw(p, raw)
            stems[v] = audionotes.read(audionotes.mono(raw), rate=R, scale=Fraction(rate, R))
            raw.unlink()
        got["rate"], got["seconds"] = rate, ref.frames / ref.rate
        return files
    monkeypatch.setattr(export_daw, "_voice_files", voice_files)
    name = "_sid_timeline" if family == "sid" else "_timeline"
    real_tl = getattr(export_daw, name)

    async def tl(*a, **k):
        t = got["tl"] = await real_tl(*a, **k)
        return t
    monkeypatch.setattr(export_daw, name, tl)
    app.as_("ro1")
    _play(app, tid)
    _logic_zip(app, tid)
    return got


async def _ffmpeg_raw(src: Path, out: Path) -> None:
    import asyncio
    p = await asyncio.create_subprocess_exec(
        shutil.which("ffmpeg"), "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i",
        str(src), "-ac", "2", "-ar", str(R), "-c:a", "pcm_s16le", "-f", "s16le", str(out))
    assert await p.wait() == 0


def _score(got, tracker: bool) -> dict:
    tl, rate = got["tl"], got["rate"]
    true_n = read_n = matched = 0
    errs, signed, exact, keyed = [], [], 0, 0
    for v, (ons, _offs) in got["stems"].items():
        true = tl["notes"].ons[v]
        m = _match(true, ons, rate)
        true_n, read_n, matched = true_n + len(true), read_n + len(ons), matched + len(m)
        errs += [abs(g.frame - t.frame) * 1000 / rate for t, g in m]
        signed += [(g.frame - t.frame) * 1000 / rate for t, g in m]
        # (a module's sample plays its own pitch at a note: each instrument's
        # usual difference taken off; a SID's noise waveform has no key)
        shift: dict = {}
        if tracker:
            for t, g in m:
                if g.inst == 0:
                    shift.setdefault(t.inst, []).append(g.note - t.note)
        for t, g in m:
            if g.inst != 0 or (not tracker and t.inst & 8):
                continue
            d = g.note - t.note - (round(statistics.median(shift[t.inst])) if tracker else 0)
            keyed += 1
            exact += d == 0
    errs.sort()
    return {"recall": matched / true_n, "precision": matched / read_n,
            "median_ms": statistics.median(errs), "p95_ms": errs[int(0.95 * (len(errs) - 1))],
            "late_ms": statistics.median(signed),
            "keys": exact / keyed, "false_per_min": (read_n - matched) / (got["seconds"] / 60)}


@needs_ffmpeg
@pytest.mark.skipif(not SID.is_file() or not SIDMIX or not export_daw._sidmix_notes(SIDMIX),
                    reason="no sidmix that writes notes / the test SID")
def test_a_sids_voices_read_from_their_sound_against_its_gates(app, monkeypatch):
    from soniqboom.api import voices
    monkeypatch.setattr(voices, "_sidmix_binary", lambda: SIDMIX)
    s = _score(_known(app, monkeypatch, "trkSID00001", "sid"), tracker=False)
    # measured 2026-12-05: recall 1.00, precision 0.72, keys 0.95, onsets
    # 9.4 ms from the gate (median; p95 31 — a SID's envelope can start late,
    # its ADSR delay: the sound comes after the write), 5.4 ms before it
    # (signed median), 32.7 notes a minute the gates don't have (20 of them
    # a rise of 6 dB or more: drums played by switching the waveform)
    assert s["recall"] >= 0.97 and s["precision"] >= 0.65, s
    assert s["keys"] >= 0.92 and s["median_ms"] <= 14 and s["late_ms"] <= 2, s
    assert s["false_per_min"] <= 45, s


@needs_ffmpeg
@pytest.mark.skipif(not MOD.is_file(), reason="the test module is not available")
def test_a_modules_channels_read_from_their_sound_against_its_rows(app, monkeypatch):
    from soniqboom.core import tracker_voices
    if not tracker_voices.is_available():
        pytest.skip("no libopenmpt")
    s = _score(_known(app, monkeypatch, "trkMOD00001", "tracker"), tracker=True)
    # measured 2026-12-05: recall 0.86, precision 0.98, keys 0.98, onsets
    # 3.2 ms from the row (median; p95 33), 3.2 ms before it (signed median),
    # 28.7 notes a minute the rows don't have: a sample retriggered on a held
    # low bass has no start to hear
    assert s["recall"] >= 0.8 and s["precision"] >= 0.95, s
    assert s["keys"] >= 0.93 and s["median_ms"] <= 6 and s["late_ms"] <= 1, s
    assert s["false_per_min"] <= 40, s


# ── a libgme tune's notes in its Logic project ──────────────────────────────

def _patched_make_logic(monkeypatch):
    """``export_daw._make_logic`` with the libgme notes wired in — the lead's
    patch (``notes/lx2-gme.md``), applied here until it has landed."""
    src = textwrap.dedent(inspect.getsource(export_daw._make_logic))
    if "export_gme_notes" in src:
        return
    anchor = ("        elif fam == \"adlib\":\n"
              "            tl = await _opl_timeline(exp, ref, rate, files[0].frames)\n")
    if anchor not in src:
        pytest.skip("export_daw._make_logic changed: the patch's anchor is gone")
    src = src.replace(anchor, anchor + (
        "        elif fam == \"gme\":\n"
        "            from soniqboom.api import export_gme_notes\n"
        "            tl = await _deep_part(exp, \"libgme notes\", export_gme_notes.gme_timeline(\n"
        "                exp, ref, rate, files, index))\n"))
    src = src.replace('copies = 3 if fam in ("tracker", "sid") else 2',
                      'copies = 3 if fam in ("tracker", "sid", "gme") else 2')
    ns = dict(vars(export_daw))
    exec(compile(src, export_daw.__file__, "exec"), ns)      # noqa: S102 — our own source
    monkeypatch.setattr(export_daw, "_make_logic", ns["_make_logic"])


@needs_ffmpeg
@pytest.mark.skipif(not NSF.is_file(), reason="the test NSF is not available")
def test_an_nsfs_logic_zip_has_its_voices_notes_read_from_their_sound(app, monkeypatch):
    from soniqboom.core import gme_voices
    if not gme_voices.is_available():
        pytest.skip("no libgme")
    _patched_make_logic(monkeypatch)
    seen: dict = {}
    from soniqboom.api import export_gme_notes
    real = export_gme_notes.gme_timeline

    async def spy(exp, ref, rate, files, index):
        # (the voices' PCM, as the notes were read from it: for the check below)
        seen["pcm"] = {v: files[i].path.read_bytes() for v, i in index.items()}
        seen["names"] = list(exp.names)
        tl = seen["tl"] = await real(exp, ref, rate, files, index)
        return tl
    monkeypatch.setattr(export_gme_notes, "gme_timeline", spy)
    tid = app.add(id="trkNSFNOTE1", path=str(NSF), format="NSF", title="Axel F", artist="Nullsleep")
    app.as_("ro1")
    _play(app, tid)
    zf, st, folder = _logic_zip(app, tid)
    base = folder[:-len(" - LogicPro")]
    assert (st["family"], st["layout"], st["projects"]) == ("gme", "notes", 2), st
    assert st["notes_project"] is True and not [n for n in zf.namelist() if " - Stems.logicx" in n]
    tl = seen["tl"]
    notes = tl["notes"]
    assert seen["names"] == ["Square 1", "Square 2", "Triangle", "Noise", "DMC"]
    assert tl["free"] and tl["inst_labels"] == ["Tone", "Noise"]
    per_min = [len(o) / 3.0 for o in notes.ons]
    # measured 2026-12-05 (3 min): 127 / 140 / 167 / 425 / 145 notes a minute
    for n, want in zip(per_min, (127, 140, 167, 425, 145)):
        assert 0.75 * want <= n <= 1.25 * want, per_min
    for v, ons in enumerate(notes.ons):
        assert [n.frame for n in ons] == sorted({n.frame for n in ons})     # (in time order, one at a time)
    tones = {v: [n for n in notes.ons[v] if n.inst == 0] for v in range(5)}
    # the pulses and the triangle are tones in a plausible range; the noise channel is noise
    assert all(len(tones[v]) >= 0.85 * len(notes.ons[v]) for v in (0, 1, 2))
    assert len(tones[3]) <= 0.02 * len(notes.ons[3])        # (its short mode can ring as a tone)
    assert all(45 <= n.note - 1 <= 90 for v in (0, 1) for n in tones[v])
    assert all(20 <= n.note - 1 <= 60 for n in tones[2])               # (the triangle's bass)
    # a note is where its sound is: a voice's level rises within 6 ms after a
    # note read from silence (the 5 ms block it starts in)
    rate = 44100
    for v in (0, 2):
        pcm = seen["pcm"][v]
        off = pcm.index(b"data") + 8
        checked = 0
        for n in notes.ons[v][:60]:
            before = _peak(pcm, off, n.frame - int(0.010 * rate), n.frame)
            after = _peak(pcm, off, n.frame, n.frame + int(0.006 * rate))
            if before == 0:                                   # (from silence)
                assert after > 0, (v, n)
                checked += 1
        assert checked >= 3
    # the project of the notes, the MIDI tracks, the Sampler instruments, the MIDI file
    m = _project(zf, folder, base)
    regions = _rebuilds(zf, folder, base, m, rate=44100)
    assert len(regions) >= 4
    names = zf.namelist()
    insts = [n for n in names if n.endswith(".exs")]
    assert insts and any("Square 1 - Tone" in n for n in insts), insts
    mf = midi.read(zf.read(f"{folder}/{base}.mid"))
    assert sum(len(n) for _p, n in mf["parts"]) == st["notes"] >= 0.9 * sum(map(len, notes.ons))
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert f"{base} - Notes.logicx" in about


def _peak(pcm: bytes, off: int, a: int, b: int) -> int:
    a, b = max(0, a), max(0, b)
    seg = pcm[off + 4 * a:off + 4 * b]
    vals = struct.unpack(f"<{len(seg) // 2}h", seg[:len(seg) - len(seg) % 2])
    return max((abs(x) for x in vals), default=0)


@needs_ffmpeg
def test_a_tune_whose_voices_have_no_note_has_no_timeline(app, tmp_path):
    """``gme_timeline`` straight: silent PCM files give None, and the scratch is gone."""
    from types import SimpleNamespace as NS
    wavs = []
    for v in range(2):
        p = tmp_path / f"{v}.wav"
        pcm = bytes(4 * 44100)
        p.write_bytes(b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt "
                      + struct.pack("<IHHIIHH", 16, 1, 2, 44100, 176400, 4, 16)
                      + b"data" + struct.pack("<I", len(pcm)) + pcm)
        wavs.append(export_daw._audio_file(p))
    exp = NS(id="x", work=tmp_path, names=["A", "B"])
    from soniqboom.api import export_gme_notes
    got = app.c.portal.call(export_gme_notes.gme_timeline, exp, None, 44100, wavs, {0: 0, 1: 1})
    assert got is None and not (tmp_path / "gme-notes").exists()
    assert isinstance(wavs[0], logic.AudioFile) and wavs[0].frames == 44100
