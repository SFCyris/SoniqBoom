# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Voices tab's libgme mixer, meter and scopes of a tune whose song slot
isn't its index (a HES / KSS file's ``tune_slots``, ``stream.gme_slot``):
every libgme render the tab makes — the Mute / Solo mix through gmemix's
checkpoints or from the start, the scopes, the meter's pass — is of the
slot the play rendered, so a solo of each voice sums to what is heard; a
run or job of the slot before a remap gives way, and the remap's purge
drops the track's per-voice meters with its renders.

The file is a real GBS (44 song slots, no lengths) with a ``tune_slots`` map
stored on its record: the same field a HES / KSS probe writes."""
import array
import asyncio
import math
import time
import wave

import pytest

from soniqboom.api import stream as _s
from soniqboom.api import voices as _v

from test_export_audio import ROOT, app  # noqa: F401 — app is a fixture

GBS = ROOT / "internal" / "testdata" / "game" / "hello kitty no happy house.gbs"


def _gme_ok() -> bool:
    from soniqboom.core import gme_voices
    return GBS.is_file() and gme_voices.is_available()


needs_gme = pytest.mark.skipif(not _gme_ok(), reason="libgme or the GBS sample is not here")


def _rms(a) -> float:
    return math.sqrt(sum(x * x for x in a) / max(1, len(a)))


def _s16(b: bytes) -> array.array:
    a = array.array("h")
    a.frombytes(b)
    return a


def _reference(app, tid: str, tune: int, start: int, count: int) -> array.array:
    """Frames ``start`` … ``start + count`` of the play's cached render."""
    from soniqboom.core import conversion_cache as cc
    key = _v._SOURCES[(tid, tune)]["cache_key"]
    wav = app.c.portal.call(cc.get_cached, key)
    assert wav is not None, key
    with wave.open(str(wav), "rb") as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (2, 2, 44100)
        w.setpos(start)
        return _s16(w.readframes(count))


def _mix(c, tid: str, tune: int, mask: int, start: int, count: int) -> array.array:
    """The mixer's ``mask`` mix of frames ``start`` … ``start + count``."""
    got = b""
    end = time.monotonic() + 120
    while len(got) < count * 4:
        at = start + len(got) // 4
        r = c.get(f"/api/tracks/{tid}/voices/pcm",
                  params={"kind": "mix", "mask": mask, "start": at,
                          "count": count - len(got) // 4, "subsong": tune})
        assert r.status_code in (200, 202), (r.status_code, r.text)
        assert time.monotonic() < end, (tid, tune, mask, len(got))
        if r.status_code == 200 and r.headers.get("X-Voices-Partial") != "1":
            assert r.headers.get("X-Voices-Format", "s16") == "s16"
            assert int(r.headers["X-Voices-Start"]) == at
            got += r.content
        else:
            time.sleep(0.1)
    return _s16(got)


def _played(app, tid: str, tune: int) -> None:
    c = app.as_("ro1")
    assert c.get(f"/api/stream/{tid}", params={"subsong": tune}).status_code == 200
    for _ in range(150):
        if c.get(f"/api/tracks/{tid}/voices", params={"subsong": tune}).json().get("mute"):
            return
        time.sleep(0.2)
    raise AssertionError(f"no mixer for {tid} tune {tune}")


def _spy(monkeypatch) -> list:
    """The song slots the Voices tab hands libgme: its own renders, its
    inputs (libgme's lengths) and gmemix's ``--subsong``."""
    from soniqboom.core import gme_voices
    seen: list = []
    real_render, real_inputs, real_cmd = (gme_voices.VoiceRender, _v._gme_inputs_async,
                                          _v._gmemix_cmd)

    def render(data, subsong, *a, **k):
        seen.append(("render", subsong))
        return real_render(data, subsong, *a, **k)

    async def inputs(path, subsong):
        seen.append(("inputs", subsong))
        return await real_inputs(path, subsong)

    async def cmd(src, subsong, *a, **k):
        got = await real_cmd(src, subsong, *a, **k)
        if got:
            argv = got[0]
            seen.append(("gmemix", int(argv[argv.index("--subsong") + 1])))
        return got
    monkeypatch.setattr(gme_voices, "VoiceRender", render)
    monkeypatch.setattr(_v, "_gme_inputs_async", inputs)
    monkeypatch.setattr(_v, "_gmemix_cmd", cmd)
    return seen


@needs_gme
@pytest.mark.parametrize("gmemix", [True, False], ids=["gmemix", "from-start"])
def test_the_mute_solo_mix_of_an_identity_tune_and_a_remapped_one_is_the_slot_played(
        app, monkeypatch, gmemix):
    from soniqboom.core import gme_voices
    if gmemix and not _v._gmemix_ok():
        pytest.skip("gmemix can't run here")
    if not gmemix:
        monkeypatch.setattr(_v, "_gmemix_ok", lambda: False)
    seen = _spy(monkeypatch)
    n = len(gme_voices.voice_names(GBS.read_bytes()))
    assert n >= 4
    start, count = 12 * 44100 + 777, 44100
    sfx = "G" if gmemix else "F"
    plain = app.add(id=f"trkVGBSID00{sfx}", path=str(GBS), format="GBS", title="Kitty",
                    artist="Test", subsongs=44)
    mapped = app.add(id=f"trkVGBSMAP0{sfx}", path=str(GBS), format="GBS", title="Kitty",
                     artist="Test", subsongs=3, tune_slots=[5, 9, 12])
    # (cold, two inputs: an identity tune — tune 2 is slot 2 — and a remapped
    # one — tune 1 is slot 9 — each its own record and render)
    for tid, tune, slot in ((plain, 2, 2), (mapped, 1, 9)):
        assert _s.gme_slot(tid, tune) == slot
        seen.clear()
        _played(app, tid, tune)
        c = app.as_("ro1")
        ref = _reference(app, tid, tune, start, count)
        assert _rms(ref) > 100, (tid, "the window is heard")
        full = _mix(c, tid, tune, (1 << n) - 1, start, count)
        solos = [_mix(c, tid, tune, 1 << v, start, count) for v in range(n)]
        if gmemix:
            assert ("gmemix", slot) in seen, seen
        else:
            assert ("render", slot) in seen, seen
        # (every libgme render the tab made is of the slot the play rendered)
        assert {s for _, s in seen} == {slot}, (tid, seen)
        # (every voice heard: the play's render; each voice alone: they sum to it)
        d_full = _rms(array.array("i", (p - q for p, q in zip(full, ref)))) / _rms(ref)
        total = [sum(col) for col in zip(*solos)]
        d_sum = _rms(array.array("i", (p - q for p, q in zip(total, ref)))) / _rms(ref)
        assert 20 * math.log10(max(d_full, 1e-9)) < -20, (tid, d_full)
        assert 20 * math.log10(max(d_sum, 1e-9)) < -20, (tid, d_sum)


def test_the_meters_pass_reads_the_slot_played(app, monkeypatch, tmp_path):
    from soniqboom.core import gme_voices
    asked: list = []

    class Builder:
        done = True

        def __init__(self, data, subsong, **k):
            asked.append(("vu", subsong))

        def result(self):
            return "r"

        def close(self):
            pass

    async def inputs(path, subsong):
        asked.append(("inputs", subsong))
        return b"x", 150.0, 140.0
    monkeypatch.setattr(gme_voices, "is_available", lambda: True)
    monkeypatch.setattr(gme_voices, "VuBuilder", Builder)
    monkeypatch.setattr(gme_voices, "lead_in_frames",
                        lambda data, subsong: asked.append(("lead", subsong)) or 0)
    monkeypatch.setattr(_v, "_gme_inputs_async", inputs)
    monkeypatch.setattr(_v, "_wav_frames", lambda w: 44100 * 10)
    app.add(id="trkVGBSVU001", path=str(GBS), format="GBS", title="K", subsongs=3,
            tune_slots=[5, 9, 12])
    app.add(id="trkVGBSVU002", path=str(GBS), format="GBS", title="K", subsongs=44)
    for tid, tune, slot in (("trkVGBSVU001", 2, 12), ("trkVGBSVU002", 2, 2)):
        asked.clear()
        ent = {"family": "gme", "track_id": tid, "subsong": tune, "src": GBS,
               "cache_key": f"{tid}__sub{tune}", "pin": None}
        assert asyncio.run(_v._gme_vu(ent, tmp_path / "x.wav", "k")) == "r"
        assert asked == [("inputs", slot), ("lead", slot), ("vu", slot)], (tid, asked)


class _Run:
    def __init__(self, key, sig):
        self.key, self.sig, self.closed = key, sig, False

    def gone(self):
        return False

    def close(self, kill=True):
        self.closed = True


def test_a_gmemix_run_or_job_of_the_slot_before_a_remap_gives_way(app, monkeypatch):
    from soniqboom.core.store import get_store
    tid = app.add(id="trkVGBSRUN01", path=str(GBS), format="GBS", title="K", subsongs=44)
    src = {"family": "gme", "src": GBS, "cache_key": f"{tid}__sub0", "pin": None,
           "track_id": tid}
    started: list = []
    monkeypatch.setattr(_v, "_gmemix_ok", lambda: True)
    monkeypatch.setattr(_v, "_warm_after_reference",
                        lambda fam, t, s, sr, go: started.append((t, s)))
    old = _v._gmemix_sig(tid, 0, src)
    run = _Run((tid, 0), old)
    _v._SIDMIX_RUNS[(tid, 0)] = run
    try:
        # (the identity tune: its run goes on)
        _v.gmemix_warm(tid, 0, src)
        assert not started and _v._SIDMIX_RUNS.get((tid, 0)) is run
        assert _v._live_run((tid, 0), _v._gmemix_sig(tid, 0, src)) is run
        # remapped (tune 0 is slot 3 now): the read-ahead starts the new slot's
        # run, and the old one gives way to it
        get_store().update_track_fields(tid, {"tune_slots": [3, 7], "subsongs": 2})
        new = _v._gmemix_sig(tid, 0, src)
        assert new != old and new[-1] == 3
        _v.gmemix_warm(tid, 0, src)
        assert started == [(tid, 0)]
        assert _v._live_run((tid, 0), new) is None and run.closed
    finally:
        _v._SIDMIX_RUNS.pop((tid, 0), None)
        _v._LAST_WARM[0] = None


def test_a_mixer_job_of_the_slot_before_a_remap_is_not_reused(app, monkeypatch):
    from soniqboom.core.store import get_store
    tid = app.add(id="trkVGBSJOB01", path=str(GBS), format="GBS", title="K", subsongs=44)
    src = {"family": "gme", "src": GBS, "cache_key": f"{tid}__sub1", "pin": None,
           "track_id": tid}
    rendered: list = []

    async def job_of(job, src_, subsong, mask, track_id):
        rendered.append(_v._gme_slot(track_id, subsong))
        await asyncio.sleep(30)
    monkeypatch.setattr(_v, "_gme_job", job_of)
    monkeypatch.setattr(_v, "_gmemix_ok", lambda: False)

    async def go():
        try:
            a = await _v._start_job(None, tid, 1, "scope", 0, src)
            await asyncio.sleep(0)
            assert await _v._start_job(None, tid, 1, "scope", 0, src) is a  # (identity: reused)
            get_store().update_track_fields(tid, {"tune_slots": [4, 8], "subsongs": 2})
            b = await _v._start_job(None, tid, 1, "scope", 0, src)
            await asyncio.sleep(0)
            assert b is not a and (a.slot, b.slot) == (1, 8)
            return rendered
        finally:
            for j in list(_v._JOBS.values()):
                j.close()
            _v._JOBS.clear()
    assert asyncio.run(go()) == [1, 8]


def test_the_remap_purge_drops_the_tracks_per_voice_meters(app, tmp_path):
    from soniqboom.core import conversion_cache as cc
    tid = app.add(id="trkVGBSPRG01", path=str(GBS), format="GBS", title="K", subsongs=44)
    base = cc.get_conversion_cache_dir() / "gme"
    mine = [base / tid[:2] / f"{tid}__sub0.vu", base / tid[:2] / f"{tid}__sub0__e1.vu"]
    others = [base / "tr" / "trkOTHER0001__sub0.vu",          # (another track)
              base / tid[:2] / f"{tid}X__sub0.vu",            # (an id it is the start of)
              cc.get_conversion_cache_dir() / "tracker" / tid[:2] / f"{tid}__sub5.vu"]  # (another renderer)
    for p in mine + others:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"vu")
    # (an orphan sidecar — its WAV evicted — is what a re-render under the
    # same key would find: the meter of the slot before the remap)
    assert cc._find_orphan_sidecar(tid, 0) == mine[0]
    asyncio.run(_s.purge_gme_renders(tid))
    assert [p.exists() for p in mine] == [False, False]
    assert [p.exists() for p in others] == [True, True, True]
    assert cc._find_orphan_sidecar(tid, 0) is None


@needs_gme
def test_the_endless_play_of_a_remapped_tune_is_the_slot_played(app, monkeypatch):
    """Repeat-One / "Play looping tunes endlessly" (``/endless``) plays
    libgme itself: tune 1 of the remapped record is slot 9 — the same audio
    as tune 9 of an identity record of the same file, not its tune 1."""
    from soniqboom.core import endless
    asked: list = []
    real = endless.gme_pcm

    def pcm(data, subsong, start_s):
        asked.append(subsong)
        return real(data, subsong, start_s)
    monkeypatch.setattr(endless, "gme_pcm", pcm)
    plain = app.add(id="trkVGBSEND01", path=str(GBS), format="GBS", title="K", subsongs=44)
    mapped = app.add(id="trkVGBSEND02", path=str(GBS), format="GBS", title="K", subsongs=3,
                     tune_slots=[5, 9, 12])
    c = app.as_("ro1")
    n = 44 + 4 * 44100 * 3                       # (the header, then 3 s)

    def endless_of(tid, tune):
        r = c.get(f"/api/stream/{tid}/endless", params={"subsong": tune},
                  headers={"Range": f"bytes=0-{n - 1}"})
        assert r.status_code == 206 and r.headers["X-Endless-Engine"] == "gme", r.status_code
        assert len(r.content) == n
        return r.content[44:]
    got = {}
    for tid, tune, slot in ((mapped, 1, 9), (plain, 9, 9), (plain, 1, 1)):
        asked.clear()
        got[(tid, tune)] = endless_of(tid, tune)
        assert asked == [slot], (tid, tune, asked)
    a = _s16(got[(mapped, 1)])
    assert _rms(a) > 100
    assert got[(mapped, 1)] == got[(plain, 9)] != got[(plain, 1)]
