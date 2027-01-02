# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every variant of an export's "About these files.txt" keeps to 76 columns
(Notepad doesn't wrap unless asked): the stems and instrument ZIPs of each
family — with Samples/, its reasons, the instruments left out, Source/ —
"Audio and source" (one source file, several, some unreadable, a capped
folder) and several tunes (every reason a tune is left out).  Built from the
About functions themselves: no render, no server."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from soniqboom.api import export_audio as ex

COLS = 76
TRACK = SimpleNamespace(title="A tune whose title is long enough to wrap twice in a row", artist="Somebody",
                        path="/music/a.mod", subsongs=None)


def _ref(float_src=True, gain=0.8):
    return ex._Ref(Path("/nonexistent.wav"), (3 if float_src else 1, 2, 44100, 32, 44, 9_000_000), gain)


def _stems(kind, family, **kw):
    e = ex._Export("u", kind, "t1", None, 0, None, 85)
    e.family = family
    e.files = [("00 Full mix.flac", Path("x"), 0, 0)] + [
        (f"{i:02d} Channel {i}.flac", Path("x"), 0, 0) for i in range(1, 5)]
    for k, v in kw.items():
        setattr(e, k, v)
    return e


def _too_wide(text: str) -> "list[str]":
    assert "\r\n" in text
    return [ln for ln in text.split("\r\n") if len(ln) > COLS]


RENDER = [("Engine", "libopenmpt 0.8.3 (the module's own player, with its interpolation filter)")]
SOURCES = [("Source/a.mod", Path("x")), ("Source/a companion file.smp", Path("y"))]


@pytest.mark.parametrize("kind,family,kw", [
    ("stems", "sid", {}),
    ("stems", "gme", {}),
    ("stems", "adlib", {"adlib": {"rate": 49716}}),
    ("stems", "tracker", {"samples": [("Samples/sample01.wav", Path("x"))], "sample_wavs": 23,
                          "samples_unsaved": 2}),
    ("stems", "tracker", {"samples": [("Samples/Samples.txt", Path("x"))], "sample_wavs": 0,
                          "samples_unsaved": 3}),
    ("stems", "tracker", {"samples_why": "the sample reader finds 31 samples where the player finds 15"}),
    ("instruments", "tracker", {"inst_kind": "sample", "inst": [0, 2, 4], "silent": [4],
                                "inst_filled": {0, 1, 2, 3, 4, 5}, "inst_width": 2,
                                "names": ["Kick", "Sample 02", "Bass", "Sample 04", "A long sample name xx",
                                          "Sample 06"],
                                "samples": [("Samples/sample01.wav", Path("x"))], "sample_wavs": 6}),
    ("instruments", "tracker", {"inst_kind": "instrument", "inst": [0], "inst_named": {0, 1},
                                "inst_width": 2, "names": ["Lead", "Unused but named instrument"]}),
])
def test_stems_and_instrument_abouts_keep_to_76_columns(kind, family, kw):
    e = _stems(kind, family, **kw)
    for sources, missing in ((SOURCES, False), ([], True)):
        e.source_missing = missing
        text = ex._about_text(e, TRACK, _ref(), list(RENDER), sources, 1_765_000_000.0)
        assert _too_wide(text) == [], text


@pytest.mark.parametrize("n", [1, 2, 12])
def test_audio_and_source_abouts_keep_to_76_columns(n):
    e = ex._Export("u", "source", "t1", None, 0, None, 100)
    e.filename = "Somebody - A tune whose title is long enough.zip"
    sizes = [(f"Source/{'companion' if i else 'tune'} {i}.dat", 1_234_567 * (i + 1)) for i in range(n)]
    e.source_lost = ["Source/missing one.smp", "Source/missing two.smp"] if n > 1 else []
    e.source_capped = "Instruments" if n > 2 else ""
    text = ex._about_source_text(e, TRACK, _ref(False, 1.0), list(RENDER), sizes, 1_765_000_000.0)
    assert _too_wide(text) == [], text
    # (P7: the indented Source/ paragraph — 78 columns before)
    assert "    The tune's own" in text


def test_several_tunes_about_keeps_to_76_columns():
    e = ex._Export("u", "tunes", "", None, 0, None, 100)
    e.tunes = [{"file": "01 Somebody - A tune whose title is long enough.flac",
                "rows": [("Artist", "Somebody"), ("Title", TRACK.title), ("Engine", RENDER[0][1])]}]
    e.left = [(i, f"Left-out tune number {i} with a longish title", k, "detail")
              for i, k in enumerate(list(ex._WHY) + ["failed"])]
    text = ex._about_tunes_text(e, 1_765_000_000.0)
    assert _too_wide(text) == [], text
    # (P6: an ordinary audio file is one the server doesn't render — it plays it)
    assert "not a tune the server renders (an ordinary audio file)" in " ".join(text.split())


def test_p12_a_trackers_full_mix_is_every_channel_heard_and_p11_unnamed_samples_with_data_are_named():
    e = _stems("stems", "tracker")
    text = " ".join(ex._about_text(e, TRACK, _ref(), list(RENDER), [], 0.0).split())
    assert "The whole tune, every channel heard." in text and "every voice heard" not in text
    assert "every voice heard" in " ".join(ex._about_text(_stems("stems", "sid"), TRACK, _ref(),
                                                          list(RENDER), [], 0.0).split())
    # a MOD's instrument ZIP: unnamed samples with data left out are listed;
    # an empty slot (named or not) is not an instrument
    e = _stems("instruments", "tracker", inst_kind="sample", inst=[0, 2], silent=[],
               inst_filled={0, 1, 2, 3}, inst_named={0, 4}, inst_width=2,
               names=["Kick", "Sample 02", "Bass", "Sample 04", "only text in an empty slot"])
    assert e.left_out() == [1, 3]
    text = ex._about_text(e, TRACK, _ref(), list(RENDER), [], 0.0)
    flat = " ".join(text.split())
    assert "Left out — never heard in this tune (2):" in flat
    assert "    02 Sample 02\r\n    04 Sample 04\r\n" in text
    assert "only text" not in text
    # the samples unknown (the reader couldn't tell): the named ones, as before
    e.inst_filled = None
    assert e.left_out() == [4]
    assert "a named slot the tune never plays may hold only text" in " ".join(
        ex._about_text(e, TRACK, _ref(), list(RENDER), [], 0.0).split())
