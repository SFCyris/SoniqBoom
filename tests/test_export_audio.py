# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Save audio and stems (api/export_audio.py).

The ZIP writer on its own (stored members, sizes and CRCs up front, ZIP64),
file names, then the endpoints against the real app: who may export and
whose export is whose, the limits, a tune the server doesn't render, stems
of a tune not played; and on a short ProTracker module rendered by
libopenmpt: the saved FLAC is the reference render, the stems ZIP holds the
full mix and one file per channel, every one the mix's length, adding up to
the mix; a cancel removes the export's files.
"""
from __future__ import annotations

import array
import asyncio
import io
import math
import re
import shutil
import struct
import subprocess
import time
import wave
import zipfile
import zlib
from pathlib import Path

import pytest

from soniqboom.api import export_audio as ex
from soniqboom.api import stream, voices
from soniqboom.config import settings
from soniqboom.core import tracker_voices

ROOT = Path(__file__).resolve().parent.parent
MOD = ROOT / "internal" / "testdata" / "tracker" / "actionplatform.mod"
SID = ROOT / "internal" / "testdata" / "sid" / "SX-64_Demo.sid"
IT_INSTRUMENTS = (ROOT / "internal" / "format-samples" / "Impulsetracker" / "- unknown"
                  / "not by Skaven" / "villebiisi.it")
XM = (ROOT / "internal" / "format-samples" / "Fasttracker 2" / "- unknown" / "not by Chavez"
      / "sleepless.xm")


def write_it_samples(path: Path, samples: int = 8, played: "tuple[int, ...]" = (),
                     silent: "tuple[int, ...]" = (), channels: int = 8,
                     patterns: int = 2) -> Path:
    """An Impulse Tracker module in sample mode (no instruments) with
    ``samples`` looped waveforms; its notes use the samples in ``played``
    (0-based; default all), the ones in ``silent`` hold only zeros."""
    played = tuple(played) or tuple(range(samples))
    rows = 64
    orders = list(range(patterns)) + [255]
    hdr = bytearray(0xC0)
    hdr[0:4] = b"IMPM"
    hdr[4:4 + 12] = b"SB samples  "
    struct.pack_into("<HHHHHHHH", hdr, 0x20, len(orders), 0, samples, patterns, 0x0214,
                     0x0214, 0x01 | 0x08, 0)
    hdr[0x30:0x36] = bytes([128, 48, 6, 125, 128, 0])
    for c in range(64):
        hdr[0x40 + c] = 32 if c < channels else 160
        hdr[0x80 + c] = 64
    body = bytearray(hdr) + bytes(orders)
    off_pos = len(body)
    body += bytes(4 * (samples + patterns))
    smp_pos = []
    for _ in range(samples):
        smp_pos.append(len(body))
        body += bytes(0x50)
    pat_offs = []
    for p in range(patterns):
        packed = bytearray()
        for r in range(rows):
            for c in range(channels):
                if (r + c * 3 + p) % 8 == 0:
                    note = 36 + (c * 5 + r + p * 7) % 36
                    smp = played[(c + r // 8 + p) % len(played)]
                    packed += bytes([(c + 1) | 0x80, 0x07, note, 1 + smp, 24 + c % 30])
            packed += b"\0"
        pat_offs.append(len(body))
        body += struct.pack("<HH4x", len(packed), rows) + packed
    for k in range(samples):
        wave = bytearray()
        for i in range(2048):
            ph = (i % 64) / 64.0
            v = 0.0 if k in silent else (math.sin(2 * math.pi * ph * (1 + k % 3)),
                                         1.0 if ph < 0.5 else -1.0, 2 * ph - 1)[k % 3]
            wave += struct.pack("<h", int(v * 9000))
        ptr = len(body)
        body += wave
        h = bytearray(0x50)
        h[0:4] = b"IMPS"
        h[0x14:0x14 + 26] = (f"Smp {k + 1}" if k % 2 == 0 else ". ." if k == 3
                             else "").encode().ljust(26, b"\0")    # (". .": no name)
        h[0x11], h[0x12], h[0x13], h[0x2E] = 64, 0x01 | 0x02 | 0x10, 64, 1
        struct.pack_into("<IIIIIII", h, 0x30, 2048, 0, 2048, 8363 * 4, 0, 0, ptr)
        body[smp_pos[k]:smp_pos[k] + 0x50] = h
    struct.pack_into(f"<{samples}I", body, off_pos, *smp_pos)
    struct.pack_into(f"<{patterns}I", body, off_pos + 4 * samples, *pat_offs)
    path.write_bytes(bytes(body))
    return path

needs_openmpt = pytest.mark.skipif(
    not MOD.is_file() or not tracker_voices.is_available() or not stream._find_renderer(
        settings.openmpt123_path, "openmpt123") or not shutil.which("ffmpeg"),
    reason="libopenmpt / openmpt123 / ffmpeg or the test module not available")


# ── the ZIP ─────────────────────────────────────────────────────────────────

def _zip_bytes(members: "list[tuple[str, bytes]]", force64: bool = False) -> bytes:
    plan = [(n, len(b), zlib.crc32(b) & 0xFFFFFFFF) for n, b in members]
    heads, tail = ex._zip_plan(plan, force64=force64)
    return b"".join(h + b for h, (_n, b) in zip(heads, members)) + tail


@pytest.mark.parametrize("force64", [False, True])
def test_the_stored_zip_reads_back_member_for_member(force64, tmp_path):
    members = [("Artist - Tune - stems/00 Full mix.flac", bytes(range(256)) * 300),
               ("Artist - Tune - stems/01 Kanal 1 — Bäss.flac", b"x" * 7),
               ("Artist - Tune - stems/02 empty.flac", b"")]
    blob = _zip_bytes(members, force64)
    zf = zipfile.ZipFile(io.BytesIO(blob))
    assert zf.testzip() is None
    assert zf.namelist() == [n for n, _b in members]        # (UTF-8 names, in order)
    for (n, b), info in zip(members, zf.infolist()):
        assert info.compress_type == zipfile.ZIP_STORED
        assert info.file_size == len(b) and zf.read(n) == b
    if shutil.which("unzip"):
        p = tmp_path / "t.zip"
        p.write_bytes(blob)
        r = subprocess.run(["unzip", "-t", str(p)], capture_output=True, text=True, errors="replace")
        assert r.returncode == 0 and "No errors detected" in r.stdout, r.stdout + r.stderr


def test_source_names_keep_their_own_name_and_nothing_unsafe():
    assert ex._source_name("Track 01 (v2).MOD") == "Track 01 (v2).MOD"
    assert ex._source_name("a/b\\c:d?.it") == "a_b_c_d_.it"
    assert ex._source_name("..", "x.it") == "x.it" and ex._source_name("") == "tune"
    assert ex._source_name(" song.rol. ") == "song.rol"
    # (a Latin-1 name read from a folder on Linux: surrogates, never in the ZIP)
    latin = b"m\xe4nner.bnk".decode("utf-8", "surrogateescape")
    got = ex._source_name(latin)
    assert got.encode("utf-8") and got == "m\ufffdnner.bnk"
    utf8 = "männer.bnk".encode().decode("utf-8", "surrogateescape")
    assert ex._source_name(utf8) == "männer.bnk"


def test_digital_silence_is_zeros_and_negative_zeros_only():
    f = lambda *xs: struct.pack(f"<{len(xs)}f", *xs)
    assert not ex._heard(b"", True) and not ex._heard(f(0.0, 0.0), True)
    assert not ex._heard(f(-0.0, 0.0, -0.0, -0.0), True)      # (sign bits only)
    assert ex._heard(f(0.0, 1e-30), True) and ex._heard(f(-0.0, -1e-9), True)
    assert ex._heard(b"\0\x01", False) and not ex._heard(b"\0\0", False)


def test_names_are_safe_file_names():
    assert ex._clean('A/B: "C"*? <D>|E\x01') == "A B C D E"
    assert ex._clean("  ..tune.. ") == "tune"
    assert ex._clean("") == "tune"
    assert len(ex._clean("x" * 500)) == 120
    d = ex._disposition("Ärger - Tune.flac")
    assert 'filename="?rger - Tune.flac"' in d and "filename*=UTF-8''%C3%84rger%20-%20Tune.flac" in d


def test_the_flac_arguments_gain_then_width_then_the_exact_length():
    a = ex._flac_args(float_src=True, channels=2, frames=1234, gain=0.5, width=60)
    af = a[a.index("-af") + 1].split(",")
    assert af[0].startswith("volume=") and af[-2:] == ["apad=whole_len=1234", "atrim=end_sample=1234"]
    assert len(af) == 5 and af[1:3] == [                         # (the width between)
        "aformat=channel_layouts=stereo", "pan=stereo|c0=0.8*c0+0.2*c1|c1=0.2*c0+0.8*c1"]
    assert a[a.index("-sample_fmt") + 1] == "s32" and "24" in a
    b = ex._flac_args(float_src=False, channels=1, frames=10, gain=1.0, width=60)
    assert b[b.index("-af") + 1] == "apad=whole_len=10,atrim=end_sample=10"   # (mono: no width)
    assert b[b.index("-sample_fmt") + 1] == "s16"


def test_a_download_runs_to_its_end_when_the_export_is_removed_meanwhile():
    async def run():
        exp = ex._Export("u1", "stems", "trk", None, 0, None, 100)
        exp.folder, exp.state = "T - stems", "done"
        blobs = []
        for i in range(3):
            b = bytes([i]) * (3 << 20)
            p = exp.work / f"v{i}.flac"
            p.write_bytes(b)
            blobs.append(b)
            exp.files.append((f"{i:02d}.flac", p, len(b), zlib.crc32(b) & 0xFFFFFFFF))
        size = ex._download_size(exp)
        got, removed = [], False
        async for chunk in ex._stream(exp):
            got.append(chunk)
            if not removed and sum(map(len, got)) > (2 << 20):
                exp.close()                     # (evicted / swept / cancelled mid-download)
                await asyncio.sleep(0.2)
                removed = True
        assert removed and not exp.work.exists()
        blob = b"".join(got)
        assert len(blob) == size
        zf = zipfile.ZipFile(io.BytesIO(blob))
        assert zf.testzip() is None and [zf.read(n) for n in zf.namelist()] == blobs
    asyncio.run(run())


# ── the endpoints ───────────────────────────────────────────────────────────

class _App:
    def __init__(self, client, users, tokens, data, store=None):
        self.c, self.users, self.tokens, self.data = client, users, tokens, data
        self.store = store

    def add(self, **t) -> str:
        self.store.upsert_track({"added_at": 1, "duration": 0, **t})
        return t["id"]

    def as_(self, who: "str | None"):
        self.c.cookies.clear()
        if who:
            self.c.cookies.set("sb_session", self.tokens[who])
        return self.c

    def wait(self, eid: str, limit: float = 120.0) -> dict:
        end = time.monotonic() + limit
        while True:
            s = self.c.get(f"/api/exports/{eid}").json()
            if s["state"] not in ("queued", "rendering"):
                return s
            assert time.monotonic() < end, s
            time.sleep(0.1)


@pytest.fixture
def app(tmp_data_dir, monkeypatch):
    import anyio.from_thread
    from fastapi.testclient import TestClient
    from soniqboom.core import store as store_mod
    from soniqboom.core import users
    from soniqboom.core.store import TrackStore
    us = users.UserStore(tmp_data_dir)
    monkeypatch.setattr(users, "_instance", us)
    tokens = {}
    for name, role in (("ro1", "readonly"), ("ro2", "readonly"), ("adm", "admin")):
        tokens[name] = us.issue_session(us.create(name, "Password123!x", role).id)[0]
    st = TrackStore()
    st._aof_append = lambda *a, **k: None
    monkeypatch.setattr(store_mod, "_store", st)
    for t in ({"id": "trkMOD00001", "path": str(MOD), "format": "ProTracker",
               "title": "Action Platform", "artist": "Test"},
              {"id": "trkSID00001", "path": str(SID), "format": "SID",
               "title": "SX-64 Demo", "artist": "?"},
              {"id": "trkMP300001", "path": str(tmp_data_dir / "song.mp3"), "format": "MP3",
               "title": "A song", "artist": "Someone"}):
        st.upsert_track({"added_at": 1, "duration": 0, **t})
    for k, v in (("amiga_resampler", "auto"), ("tracker_loops", 0), ("tracker_fade", -1.0)):
        monkeypatch.setattr(settings, k, v)
    monkeypatch.setattr(ex, "_EXPORTS", type(ex._EXPORTS)())
    for d in (voices._TRACKER_PLANS, voices._TRACKER_NAMES, voices._TRACKMIX_DIFFERS,
              voices._TRACKER_NAMES_BY_KEY):
        d.clear()
    import soniqboom.main as main
    with anyio.from_thread.start_blocking_portal() as portal:
        c = TestClient(main.app, base_url="http://testserver")
        c.portal = portal                   # (one loop: the exports run between requests)
        # The cache's index is the process's: a stem another test stored for
        # these tracks would be found here (its key is the same).
        from soniqboom.core import conversion_cache
        portal.call(conversion_cache.purge_entries_for, ["trkMOD00001", "trkSID00001"], "stem")
        yield _App(c, us, tokens, tmp_data_dir, st)
        for e in list(ex._EXPORTS.values()):
            if e.task is not None and not e.task.done():
                portal.call(_cancel, e)
            e.close()
        ex._EXPORTS.clear()
        if ex._SWEEPER is not None and not ex._SWEEPER.done():
            portal.call(_stop, ex._SWEEPER)
    voices._SOURCES.clear()


async def _cancel(e):
    e.task.cancel()
    await asyncio.gather(e.task, return_exceptions=True)


async def _stop(t):
    t.cancel()
    await asyncio.gather(t, return_exceptions=True)


def test_an_export_needs_a_session_and_is_its_owners_alone(app, monkeypatch):
    async def slow(exp, track):            # (an export that stays under way)
        exp.state = "rendering"
        await asyncio.sleep(60)
    monkeypatch.setattr(ex, "_run", slow)
    url = "/api/tracks/trkMOD00001/export"
    assert app.as_(None).post(url).status_code == 401
    r = app.as_("ro1").post(url)                         # (a read-only account may save)
    assert r.status_code == 202, r.text
    eid = r.json()["id"]
    assert r.json()["filename"] == "Test - Action Platform.flac"
    for verb, u in (("get", f"/api/exports/{eid}"), ("get", f"/api/exports/{eid}/file"),
                    ("delete", f"/api/exports/{eid}")):
        assert getattr(app.as_(None), verb)(u).status_code == 401
        assert getattr(app.as_("ro2"), verb)(u).status_code == 404, (verb, u)
        assert getattr(app.as_("adm"), verb)(u).status_code == 404, (verb, u)
    c = app.as_("ro1")
    assert c.get(f"/api/exports/{eid}").json()["state"] == "rendering"
    assert c.get(f"/api/exports/{eid}/file").status_code == 409      # (not finished)
    # two at a time per account; the next one waits for them
    assert c.post(url).status_code == 202
    r = c.post(url)
    assert r.status_code == 429, r.text
    assert app.as_("ro2").post(url).status_code == 202   # (another account's own two)
    work = ex._EXPORTS[eid].work
    assert work.is_dir()
    assert app.as_("ro1").delete(f"/api/exports/{eid}").json() == {"ok": True}
    assert not work.exists()
    assert app.c.get(f"/api/exports/{eid}").status_code == 404
    assert app.c.post(url).status_code == 202            # (its place is free again)


def test_a_refused_export_leaves_the_finished_ones_and_four_are_kept(app, monkeypatch):
    async def quick(exp, track):
        exp.state, exp.ended = "done", time.monotonic()
    monkeypatch.setattr(ex, "_run", quick)
    c = app.as_("ro1")
    url = "/api/tracks/trkMOD00001/export"

    def settle():
        end = time.monotonic() + 5
        while any(e.running for e in ex._EXPORTS.values()):
            assert time.monotonic() < end
            time.sleep(0.01)
    ids = []
    for _ in range(4):
        ids.append(c.post(url).json()["id"])
        settle()
    assert c.post("/api/tracks/trkMP300001/export").status_code == 422
    r = c.post(url, params={"kind": "stem"})               # (refused in the handler: no voice named)
    assert r.status_code == 422 and r.json()["detail"] == "No such voice."
    assert all(i in ex._EXPORTS for i in ids)              # (a refusal removes nothing)
    work0 = ex._EXPORTS[ids[0]].work
    assert c.post(url).status_code == 202
    settle()
    assert ids[0] not in ex._EXPORTS and all(i in ex._EXPORTS for i in ids[1:])
    end = time.monotonic() + 5
    while work0.exists():
        assert time.monotonic() < end
        time.sleep(0.02)


def test_what_cannot_be_saved(app):
    c = app.as_("ro1")
    assert c.post("/api/tracks/trkNOPE0001/export").status_code == 404
    r = c.post("/api/tracks/trkMP300001/export")
    assert r.status_code == 422 and "render" in r.json()["detail"]
    assert c.post("/api/tracks/trkMOD00001/export?kind=zip").status_code == 422
    # a stem names its voice
    r = c.post("/api/tracks/trkMOD00001/export?kind=stem")
    assert r.status_code == 422 and r.json()["detail"] == "No such voice."
    # (an online collection's tune not fetched yet is fetched: tests/test_export_online.py)
    # (stems of a tune that hasn't played are made all the same: tests/test_export_unplayed.py)
    # instrument stems: a tracker module's only
    r = c.post("/api/tracks/trkSID00001/export?kind=instruments")
    assert r.status_code == 422 and "tracker" in r.json()["detail"]
    assert not ex._EXPORTS


def _f32(blob: bytes, fmt: str) -> "tuple[array.array, int]":
    ch = int(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=channels",
                             "-of", "csv=p=0", "-f", fmt, "-i", "pipe:0"], input=blob,
                            capture_output=True, check=True).stdout.strip())
    out = subprocess.run(["ffmpeg", "-v", "error", "-f", fmt, "-i", "pipe:0", "-f", "f32le",
                          "-acodec", "pcm_f32le", "pipe:1"], input=blob, capture_output=True,
                         check=True).stdout
    a = array.array("f")
    a.frombytes(out)
    return a, ch


def _rms(a) -> float:
    return math.sqrt(sum(x * x for x in a) / max(1, len(a)))


def _leftovers() -> "list[str]":
    return sorted(p.name for p in Path(ex._render_dir()).glob("sbexport*"))


@needs_openmpt
def test_save_audio_is_the_reference_render_and_the_stems_add_up_to_it(app):
    c = app.as_("ro1")
    before = _leftovers()
    # Save audio — no play needed
    r = c.post("/api/tracks/trkMOD00001/export", params={"kind": "audio", "width": 100})
    assert r.status_code == 202, r.text
    eid = r.json()["id"]
    s = app.wait(eid)
    assert s["state"] == "done" and s["progress"] == 1.0, s
    r = c.get(f"/api/exports/{eid}/file")
    assert r.status_code == 200 and r.headers["content-type"] == "audio/flac"
    assert int(r.headers["content-length"]) == len(r.content) == s["size"]
    assert "filename*=UTF-8''Test%20-%20Action%20Platform.flac" in r.headers["content-disposition"]
    mix, ch = _f32(r.content, "flac")
    ref_wav = app.c.portal.call(stream._render_tracker, MOD)          # (a render of its own)
    try:
        ref, rch = _f32(Path(ref_wav).read_bytes(), "wav")
    finally:
        Path(ref_wav).unlink(missing_ok=True)
    assert ch == rch == 2 and len(mix) == len(ref) > 44100 * 2
    assert max(abs(p - q) for p, q in zip(mix, ref)) < 2 ** -20          # (24-bit FLAC of it)

    # at another stereo width: the render's, narrowed (0: both channels alike)
    r = c.post("/api/tracks/trkMOD00001/export", params={"kind": "audio", "width": 0})
    nid = r.json()["id"]
    assert app.wait(nid)["state"] == "done"
    narrow, _ = _f32(c.get(f"/api/exports/{nid}/file").content, "flac")
    assert len(narrow) == len(mix)
    assert max(abs(narrow[i] - narrow[i + 1]) for i in range(0, len(narrow), 2)) < 1e-6
    assert max(abs(mix[i] - mix[i + 1]) for i in range(0, len(mix), 2)) > 0.01   # (the render is stereo)
    assert c.delete(f"/api/exports/{nid}").status_code == 200

    # Stems: once the tune has played (the Voices tab's source)
    assert c.get("/api/stream/trkMOD00001").status_code == 200
    vinfo = c.get("/api/tracks/trkMOD00001/voices").json()
    names = vinfo["voices"]
    assert len(names) == 4 and vinfo["source"] is True
    assert vinfo["instruments"] == len(_instruments_of(MOD.read_bytes())[2]) > 1
    r = c.post("/api/tracks/trkMOD00001/export", params={"kind": "stems", "width": 100})
    assert r.status_code == 202, r.text
    zid = r.json()["id"]
    s = app.wait(zid)
    assert s["state"] == "done", s
    r = c.get(f"/api/exports/{zid}/file")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert int(r.headers["content-length"]) == len(r.content) == s["size"]
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    assert zf.testzip() is None
    time.sleep(2.1)                     # (past the ZIP dates' two-second step)
    assert c.get(f"/api/exports/{zid}/file").content == r.content   # (Download again)
    folder = "Test - Action Platform - channel stems"           # (a tracker's: its channels)
    assert s["source"] is True and s["source_files"] == 1 and s["stems"] == 4, s
    assert s["files_total"] == s["files_done"] == 5 and s["phase"] == "files", s
    assert zf.namelist() == [f"{folder}/00 Full mix.flac"] + [
        f"{folder}/{i + 1:02d} {n}.flac" for i, n in enumerate(names)] + [
        f"{folder}/About these files.txt"] + _samples_of(MOD.read_bytes(), folder) + [
        f"{folder}/Source/actionplatform.mod"]
    assert all(i.compress_type == zipfile.ZIP_STORED for i in zf.infolist())
    assert zf.read(f"{folder}/Source/actionplatform.mod") == MOD.read_bytes()   # (as stored)
    about = _about(zf, folder)
    assert "Title:" in about and "Action Platform" in about
    assert re.search(r"Engine: +openmpt123 \d[\w.]*.*\(libopenmpt \d", " ".join(about.split())), about
    assert re.search(r"Stems engine: +libopenmpt \d[\w.+]*.* one channel heard", " ".join(about.split())), about
    assert re.search(r"Sample rate: +48,000 Hz", about) and "24-bit" in about
    assert re.search(r"Stereo width: +100 %", about)
    from soniqboom.core import render_options
    assert ("Amiga resampler:" in about) == (render_options.amiga_resampler() != "off")
    assert "Source file: " in about and "actionplatform.mod" in about
    assert "add up to the full mix, to within rounding" in about
    assert f"({len(mix) // 2:,} samples)" in " ".join(about.split())                  # (stereo: frames)
    assert "".join(f"    {i + 1:02d} {n}.flac\r\n" for i, n in enumerate(names)) in about
    zmix, _ = _f32(zf.read(zf.namelist()[0]), "flac")
    assert zmix == mix                                       # (the same file as Save audio)
    total = None
    for n in zf.namelist()[1:5]:
        a, sch = _f32(zf.read(n), "flac")
        assert sch == 2 and len(a) == len(mix), n            # (every stem: the mix's length)
        assert _rms(a) > 1e-4, n                             # (each one heard)
        total = a if total is None else array.array("f", (p + q for p, q in zip(total, a)))
    d = _rms(array.array("f", (p - q for p, q in zip(total, mix))))
    assert 20 * math.log10(max(d, 1e-12) / _rms(mix)) < -80, d

    # one voice alone: the stem in the ZIP
    r = c.post("/api/tracks/trkMOD00001/export", params={"kind": "stem", "voice": 1, "width": 100})
    assert r.status_code == 202 and r.json()["filename"] == f"Test - Action Platform - {names[1]}.flac"
    sid = r.json()["id"]
    assert app.wait(sid)["state"] == "done"
    one = c.get(f"/api/exports/{sid}/file").content
    assert _f32(one, "flac")[0] == _f32(zf.read(zf.namelist()[2]), "flac")[0]
    assert r.json()["filename"].endswith(".flac")            # (a stem alone: no source)
    assert c.post("/api/tracks/trkMOD00001/export",
                  params={"kind": "stem", "voice": 4}).status_code == 422

    # removed: no files left behind
    for e in (eid, zid, sid):
        assert c.delete(f"/api/exports/{e}").status_code == 200
    assert _leftovers() == before


@needs_openmpt
def test_a_cancel_mid_export_stops_it_and_removes_its_files(app):
    c = app.as_("ro1")
    before = _leftovers()
    assert c.get("/api/stream/trkMOD00001").status_code == 200
    gate = asyncio.Event()
    real = ex._encode

    async def held(exp, *a, **k):          # (the stems held in their first encode)
        await real(exp, *a, **k)
        await gate.wait()
    ex._encode = held
    try:
        r = c.post("/api/tracks/trkMOD00001/export", params={"kind": "stems"})
        assert r.status_code == 202
        eid = r.json()["id"]
        exp = ex._EXPORTS[eid]
        end = time.monotonic() + 60
        while not list(exp.work.glob("*.flac")):
            assert time.monotonic() < end and exp.running
            time.sleep(0.05)
        assert c.get(f"/api/exports/{eid}").json()["state"] == "rendering"
        assert c.delete(f"/api/exports/{eid}").status_code == 200
    finally:
        ex._encode = real
    assert exp.task.done() and exp.state == "cancelled"
    assert not exp.work.exists() and _leftovers() == before
    assert c.get(f"/api/exports/{eid}").status_code == 404


@needs_openmpt
def test_progress_tells_the_render_phase_then_the_files(app, monkeypatch):
    """While the reference renders: phase "render", no fraction (its length
    can't be told); then "files" with a fixed total that only goes up."""
    c = app.as_("ro1")
    assert c.get("/api/stream/trkMOD00001").status_code == 200
    ref_gate, enc_gate = asyncio.Event(), asyncio.Event()
    real_ref, real_enc = ex._reference, ex._encode

    async def ref_held(exp, track):
        await ref_gate.wait()
        return await real_ref(exp, track)

    async def enc_held(exp, *a, **k):
        await enc_gate.wait()
        await real_enc(exp, *a, **k)
    monkeypatch.setattr(ex, "_reference", ref_held)
    monkeypatch.setattr(ex, "_encode", enc_held)
    r = c.post("/api/tracks/trkMOD00001/export", params={"kind": "stems"})
    assert r.status_code == 202
    st = r.json()
    assert (st["phase"], st["progress"], st["files_total"], st["source"]) == ("render", 0, 0, True), st
    eid = st["id"]
    st = c.get(f"/api/exports/{eid}").json()
    assert st["phase"] == "render" and st["progress"] == 0, st
    c.portal.call(_set, ref_gate)
    end = time.monotonic() + 60
    while (st := c.get(f"/api/exports/{eid}").json())["phase"] != "files":
        assert time.monotonic() < end and st["state"] == "rendering", st
        time.sleep(0.05)
    assert st["files_total"] == 5 and st["files_done"] == 0 and st["progress"] < 0.2, st
    c.portal.call(_set, enc_gate)
    seen = [st["progress"]]
    while (st := c.get(f"/api/exports/{eid}").json())["state"] == "rendering":
        assert st["files_total"] == 5, st
        seen.append(st["progress"])
        time.sleep(0.02)
    assert st["state"] == "done" and st["progress"] == 1 and st["files_done"] == 5, st
    assert seen == sorted(seen), seen                          # (never back)
    assert c.delete(f"/api/exports/{eid}").status_code == 200


async def _set(ev):
    ev.set()


@needs_openmpt
def test_a_source_that_cannot_be_read_leaves_it_out_not_the_zip(app, monkeypatch):
    c = app.as_("ro1")
    assert c.get("/api/stream/trkMOD00001").status_code == 200
    monkeypatch.setattr(ex, "_source_files", lambda exp, track: [
        ("actionplatform.mod", MOD), ("standard.bnk", app.data / "gone.bnk")])
    zf, st = _zip_of(app, "trkMOD00001", "stems")
    assert st["source"] is False and st["source_missing"] is True and st["source_files"] == 0, st
    assert not [n for n in zf.namelist() if "/Source/" in n]      # (none of it, not half)
    # (the mix, 4, About, Samples/)
    assert zf.namelist()[:6] == [n for n in zf.namelist() if "/Samples/" not in n]
    assert zf.namelist()[6:] == _samples_of(MOD.read_bytes(), "Test - Action Platform - channel stems")
    about = _about(zf, "Test - Action Platform - channel stems")
    assert "Source file: " in about and "not included — it couldn't be read" in " ".join(about.split())
    assert "Source/" not in about
    assert not (ex._EXPORTS[st["id"]].work / "Source").exists()


def test_an_export_nobody_asks_about_is_stopped_and_cleaned(app, monkeypatch):
    c = app.as_("ro1")
    started = asyncio.Event()

    async def slow(exp, track):
        exp.state = "rendering"
        try:
            started.set()
            await asyncio.sleep(60)
        finally:
            ex._drop_files(exp)
    monkeypatch.setattr(ex, "_run", slow)
    eid = c.post("/api/tracks/trkMOD00001/export").json()["id"]
    exp = ex._EXPORTS[eid]
    exp.last -= ex._ABANDON_S + 1
    app.c.portal.call(_sweep_now)
    assert exp.state == "cancelled" and "nobody" in exp.error
    end = time.monotonic() + 10
    while exp.work.exists():
        assert time.monotonic() < end
        time.sleep(0.05)
    # kept a while to say so, then gone
    assert c.get(f"/api/exports/{eid}").json()["state"] == "cancelled"
    exp.ended -= ex._KEEP_DONE_S + 1
    exp.last -= ex._KEEP_DONE_S + 1
    app.c.portal.call(_sweep_now)
    assert eid not in ex._EXPORTS


async def _sweep_now():
    ex._sweep()
    await asyncio.sleep(0.05)


# ── instrument stems and the source files ──────────────────────────────────

def _about(zf: zipfile.ZipFile, folder: str) -> str:
    """The ZIP's About file: UTF-8 (with its mark), CRLF lines only."""
    raw = zf.read(f"{folder}/About these files.txt")
    assert raw.startswith(b"\xef\xbb\xbf") and raw.endswith(b"\r\n")
    text = raw[3:].decode("utf-8")
    assert "\n" not in text.replace("\r\n", "") and "\r" not in text.replace("\r\n", "")
    assert "/Volumes" not in text and "/tmp" not in text.lower() and "sbexport" not in text
    return text


def _zip_of(app, tid: str, kind: str) -> "tuple[zipfile.ZipFile, dict]":
    c = app.c
    r = c.post(f"/api/tracks/{tid}/export", params={"kind": kind, "width": 100})
    assert r.status_code == 202, r.text
    st = app.wait(r.json()["id"], limit=300)
    assert st["state"] == "done", st
    r = c.get(f"/api/exports/{st['id']}/file")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert int(r.headers["content-length"]) == len(r.content) == st["size"]
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    assert zf.testzip() is None                              # (every member's CRC)
    assert all(i.compress_type == zipfile.ZIP_STORED for i in zf.infolist())
    return zf, st


def _samples_of(data: bytes, folder: str) -> "list[str]":
    """The Samples/ members a tracker ZIP holds for the module: a WAV per
    sample slot with data (numbered by the module's own slots), then the list."""
    from soniqboom.core import openmpt_vu, tracker_samples
    slots = tracker_samples.read_samples(data, openmpt_vu.sample_slots(data)["type"])
    w = max(2, len(str(len(slots))))
    return [f"{folder}/Samples/sample{s.number:0{w}d}.wav" for s in slots if s.frames] + [
        f"{folder}/Samples/Samples.txt"]


def _instruments_of(data: bytes) -> "tuple[str, list[str], list[int]]":
    r = tracker_voices.TrackerRender(data)
    try:
        kind, names = r.instrument_names()
        return kind, names, sorted(r.used_instruments())
    finally:
        r.close()


def _sums_to_the_mix(zf, members: "list[str]", mix_member: str) -> float:
    mix, _ = _f32(zf.read(mix_member), "flac")
    total = None
    for n in members:
        a, ch = _f32(zf.read(n), "flac")
        assert ch == 2 and len(a) == len(mix), n             # (the mix's frame count)
        assert _rms(a) > 0, n                                # (none silent)
        total = a if total is None else array.array("f", (p + q for p, q in zip(total, a)))
    d = _rms(array.array("f", (p - q for p, q in zip(total, mix))))
    return 20 * math.log10(max(d, 1e-12) / _rms(mix))


@needs_openmpt
def test_a_mods_instrument_stems_are_its_samples_heard_with_its_source(app):
    c = app.as_("ro1")
    before = _leftovers()
    assert c.get("/api/stream/trkMOD00001").status_code == 200
    kind, names, used = _instruments_of(MOD.read_bytes())
    assert kind == "sample" and len(names) == 31 and 1 < len(used) < 31
    zf, st = _zip_of(app, "trkMOD00001", "instruments")
    folder = "Test - Action Platform - instrument stems"
    stems = [f"{folder}/{i + 1:02d} {names[i] or f'Sample {i + 1:02d}'}.flac" for i in used]
    assert zf.namelist() == [f"{folder}/00 Full mix.flac"] + stems + [
        f"{folder}/About these files.txt"] + _samples_of(MOD.read_bytes(), folder) + [
        f"{folder}/Source/actionplatform.mod"]
    assert st["instruments"] == st["stems"] == len(used)
    # (P11 — left out: every sample with data the patterns never play, named
    # or not; not the 31 slots' empty ones. actionplatform: 15 with data, all
    # unnamed, 9 heard — 02, 06, 07, 08, 10 and 14 left out)
    from soniqboom.core import openmpt_vu, tracker_samples
    slots = tracker_samples.read_samples(MOD.read_bytes(), openmpt_vu.sample_slots(MOD.read_bytes())["type"])
    gone = [i for i in range(31) if i not in used and slots[i].frames]
    assert [i + 1 for i in gone] == [2, 6, 7, 8, 10, 14]
    assert st["skipped"] == len(gone) and st["files_total"] == len(used) + 1
    assert st["samples"] == 15                                  # (§3: Samples/'s WAVs, not the stems)
    about = _about(zf, folder)
    assert re.search(r"Stems engine: +libopenmpt .* one instrument heard", " ".join(about.split())), about
    assert "One file per sample heard, that sample alone" in " ".join(about.split())
    assert "00 Full mix.flac\r\n    The whole tune, every sample heard." in about
    head = f"Left out — never heard in this tune ({len(gone)}):"
    assert head in " ".join(about.split())
    assert "".join(f"    {i + 1:02d} {names[i].strip() or f'Sample {i + 1:02d}'}\r\n" for i in gone) in about
    assert zf.read(f"{folder}/Source/actionplatform.mod") == MOD.read_bytes()
    assert _sums_to_the_mix(zf, stems, f"{folder}/00 Full mix.flac") < -80
    assert c.delete(f"/api/exports/{st['id']}").status_code == 200
    assert _leftovers() == before


@needs_openmpt
def test_unplayed_and_silent_samples_get_no_stem_and_an_archive_member_is_its_source(app):
    """A module in a ZIP (an archive member): its stems are the samples its
    patterns play and that sound — sample 5 is played but silent, 6 is never
    played; its source is the member's bytes as the archive stores them."""
    it = write_it_samples(app.data / "synth.it", samples=6, played=(0, 1, 2, 3, 4), silent=(4,))
    arc = app.data / "pack.zip"
    with zipfile.ZipFile(arc, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(it, "songs/synth.it")
    member = it.read_bytes()
    it.unlink()                                  # (only in the archive)
    tid = app.add(id="trkZIPIT0001", path=f"{arc}::songs/synth.it", format="Impulse Tracker",
                  title="Synth", artist="Test")
    c = app.as_("ro1")
    assert c.get(f"/api/stream/{tid}").status_code == 200
    kind, names, used = _instruments_of(member)
    assert kind == "sample" and used == [0, 1, 2, 3, 4]
    zf, st = _zip_of(app, tid, "instruments")
    folder = "Test - Synth - instrument stems"
    stems = [f"{folder}/01 Smp 1.flac", f"{folder}/02 Sample 02.flac", f"{folder}/03 Smp 3.flac",
             f"{folder}/04 Sample 04.flac"]
    assert zf.namelist() == [f"{folder}/00 Full mix.flac"] + stems + [
        f"{folder}/About these files.txt"] + [
        f"{folder}/Samples/sample{k:02d}.wav" for k in range(1, 7)] + [
        f"{folder}/Samples/Samples.txt", f"{folder}/Source/synth.it"]
    assert st["instruments"] == 4
    # (6 samples: 1 played but silent — its part done without a file — and
    # 1 never played and unnamed but holding sound: both left out, both named —
    # P11; libopenmpt alone can't tell it from an empty slot, the sample reader can)
    assert st["skipped"] == 2 and st["files_total"] == 6 and st["files_done"] == 6
    assert "Left out — never heard in this tune (2):\r\n    05 Smp 5\r\n    06 Sample 06\r\n" in _about(zf, folder)
    assert zf.read(f"{folder}/Source/synth.it") == member
    assert _sums_to_the_mix(zf, stems, f"{folder}/00 Full mix.flac") < -80
    # the channel stems' ZIP carries the same source
    zf2, _st = _zip_of(app, tid, "stems")
    assert zf2.read("Test - Synth - channel stems/Source/synth.it") == member


@needs_openmpt
@pytest.mark.skipif(not IT_INSTRUMENTS.is_file(), reason="the IT sample is not here")
def test_an_it_modules_instrument_stems_are_its_instruments(app):
    """Instruments (not samples) with their names; new-note actions leave
    notes playing in background channels — each still in its own stem."""
    data = IT_INSTRUMENTS.read_bytes()
    tid = app.add(id="trkITINS0001", path=str(IT_INSTRUMENTS), format="Impulse Tracker",
                  title="Villebiisi", artist="")
    c = app.as_("ro1")
    assert c.get(f"/api/stream/{tid}").status_code == 200
    kind, names, used = _instruments_of(data)
    assert kind == "instrument" and len(used) >= 10
    zf, st = _zip_of(app, tid, "instruments")
    folder = "Villebiisi - instrument stems"
    stems = [n for n in zf.namelist()[1:] if "/Source/" not in n and "/About" not in n
             and "/Samples/" not in n]
    assert stems == [f"{folder}/{i + 1:02d} {ex._clean(names[i] or f'Instrument {i + 1:02d}', 80)}.flac"
                     for i in used]
    assert zf.namelist()[len(stems) + 1:] == [f"{folder}/About these files.txt"] + _samples_of(
        data, folder) + [f"{folder}/Source/villebiisi.it"]
    about = _about(zf, folder)
    assert "Artist:" not in about and "Title:" in about and "Villebiisi" in about
    assert "Amiga resampler" not in about                    # (an IT: libopenmpt's own)
    assert "One file per instrument heard, that instrument alone" in " ".join(about.split())
    assert _sums_to_the_mix(zf, stems, f"{folder}/00 Full mix.flac") < -90


def _listing(zf: zipfile.ZipFile, folder: str) -> str:
    """Samples.txt: UTF-8 (with its mark), CRLF lines only."""
    raw = zf.read(f"{folder}/Samples/Samples.txt")
    assert raw.startswith(b"\xef\xbb\xbf") and raw.endswith(b"\r\n")
    text = raw[3:].decode("utf-8")
    assert "\n" not in text.replace("\r\n", "") and "\r" not in text.replace("\r\n", "")
    return text


def _check_samples(zf: zipfile.ZipFile, folder: str, data: bytes) -> int:
    """Every slot of the module in Samples.txt as the owner asked
    (``Sample #N : "name"`` / ``Filename: …``), every WAV its decoded data
    with the format, rate and loops the list states; how many WAVs."""
    from soniqboom.core import openmpt_vu, tracker_samples as ts
    meta = openmpt_vu.sample_slots(data)
    slots = ts.read_samples(data, meta["type"])
    text = _listing(zf, folder)
    w = max(2, len(str(len(slots))))
    wavs = 0
    for s in slots:
        name = ex._plain(meta["names"][s.number - 1])
        head = f"Sample #{s.number} : " + (f'"{name}"' if name else "(no name)") + "\r\n"
        if not (s.frames or name):
            assert head not in text                              # (an empty slot)
            continue
        if not s.frames:
            assert head + "Filename: (no sample data" in text
            continue
        fname = f"sample{s.number:0{w}d}.wav"
        assert f"{head}Filename: {fname}\r\nFormat:   {ts.describe(s)}\r\n" in text, head
        blob = zf.read(f"{folder}/Samples/{fname}")
        with wave.open(io.BytesIO(blob)) as wf:
            assert (wf.getnchannels(), wf.getsampwidth() * 8, wf.getframerate(),
                    wf.getnframes()) == (s.channels, s.bits, s.rate, s.frames)
            pcm = wf.readframes(s.frames)
        assert pcm == s.decode() and len(pcm) == s.nbytes
        i = blob.find(b"smpl", 44 + len(pcm))
        if s.loop or s.sustain:
            loops = struct.unpack_from("<I", blob, i + 8 + 28)[0]
            first = struct.unpack_from("<6I", blob, i + 8 + 36)
            lp = s.loop or s.sustain
            assert loops == (2 if s.loop and s.sustain else 1)
            assert first[1:4] == (1 if lp[2] else 0, lp[0], lp[1] - 1)
        else:
            assert i < 0
        wavs += 1
    return wavs


def test_samples_txt_lists_each_slot_with_data_or_a_name():
    from soniqboom.core import tracker_samples as ts
    slots = [ts.Slot(n) for n in range(1, 8)]
    slots[0].frames, slots[0].loop = 100, (10, 50, True)
    slots[2].synth = "an AdLib (OPL) instrument"
    slots[4].frames, slots[4].problem = 40, "stored packed"
    slots[5].frames, slots[5].bits, slots[5].channels = 9000, 16, 2
    names = ["Kick\r\ndrum", "", "OPL bass", "only text", "", "", ""]
    text = ex._samples_text(slots, names, {1: "sample01.wav"},
                            {5: "stored packed", 6: "larger than 64 MiB"}, 2)
    body = text.split("numbered:\r\n\r\n", 1)[1]
    assert body == (
        'Sample #1 : "Kick drum"\r\nFilename: sample01.wav\r\n'
        "Format:   8-bit mono, 8363 Hz, 100 samples, loop 10–50 (ping-pong)\r\n\r\n"
        'Sample #3 : "OPL bass"\r\nFilename: (no sample data: an AdLib (OPL) instrument)\r\n\r\n'
        'Sample #4 : "only text"\r\nFilename: (no sample data)\r\n\r\n'
        "Sample #5 : (no name)\r\nFilename: (not saved: stored packed)\r\n\r\n"
        "Sample #6 : (no name)\r\nFilename: (not saved: larger than 64 MiB)\r\n\r\n"
        "Generated by SoniqBoom · https://github.com/SFCyris/SoniqBoom\r\n")


def test_a_crafted_module_cant_blow_up_its_samples_folder(tmp_path, monkeypatch):
    """Every slot naming the same compressed data: the folder stops at its
    budget; a slot over the size cap is never decoded, one that fails to be
    written leaves no file — each listed with why, never a failed export."""
    from types import SimpleNamespace
    from soniqboom.core import openmpt_vu
    from soniqboom.core import tracker_samples as ts
    if not openmpt_vu._bind():
        pytest.skip("libopenmpt is not available")
    n, frames = 7, 4 * 0x8000
    hdr = bytearray(0xC0)
    hdr[0:4] = b"IMPM"
    struct.pack_into("<HHHHHH", hdr, 0x20, 1, 0, n, 0, 0x0214, 0x0214)
    body = bytearray(hdr) + b"\xff" + bytes(4 * n)
    stream_at = len(body) + 0x50 * n
    for i in range(n):
        h = bytearray(0x50)
        h[0:4], h[0x12], h[0x2E] = b"IMPS", 0x09, 1            # (8-bit, compressed)
        struct.pack_into("<7I", h, 0x30, frames, 0, 0, 8363, 0, 0, stream_at)
        struct.pack_into("<I", body, 0xC1 + 4 * i, len(body))
        body += h
    body += (struct.pack("<H", 0x9000) + bytes(0x9000)) * 4     # (9 bits a sample: silence)
    exp = SimpleNamespace(id="t", tracker={"data": bytes(body)}, work=tmp_path, written=0,
                          samples=[], sample_wavs=0, samples_unsaved=0, samples_why="")
    assert ex._samples_budget(len(body)) > 7 * frames               # (the real one: all fit)
    monkeypatch.setattr(ex, "_samples_budget", lambda size: 3 * frames)
    monkeypatch.setattr(ts, "MAX_SAMPLE_BYTES", frames)
    real_trailer = ts.wav_trailer

    def trailer(slot):
        if slot.number == 2:
            raise OSError(28, "No space left on device")
        return real_trailer(slot)
    monkeypatch.setattr(ts, "wav_trailer", trailer)
    monkeypatch.setattr(ts.Slot, "nbytes", property(
        lambda self: (self.frames + (self.number == 7)) * self.channels * (self.bits // 8)))
    asyncio.run(ex._samples(exp))
    # (#1, #3, #4 fill the budget; #2 failed to write; #5, #6 past the budget;
    # #7 over the cap)
    assert [m for m, _p in exp.samples] == ["Samples/sample01.wav", "Samples/sample03.wav",
                                            "Samples/sample04.wav", ex.SAMPLES_LIST]
    assert exp.sample_wavs == 3 and exp.samples_unsaved == 4 and not exp.samples_why
    text = exp.samples[-1][1].read_bytes().decode("utf-8-sig")
    assert "Sample #2 : (no name)\r\nFilename: (not saved: it couldn't be written)" in text
    assert text.count("(not saved: the size limit of this ZIP's Samples folder was reached)") == 2
    assert "Sample #7 : (no name)\r\nFilename: (not saved: larger than 64 MiB)" in text
    assert sorted(p.name for p in (tmp_path / "samples").iterdir()) == [
        "Samples.txt", "sample01.wav", "sample03.wav", "sample04.wav"]
    assert exp.written == sum(p.stat().st_size for p in (tmp_path / "samples").iterdir())
    # (a module the reader can't take: no folder, one line why)
    exp2 = SimpleNamespace(id="t", tracker={"data": b"IMPM" + bytes(100)}, work=tmp_path / "b",
                           written=0, samples=[], sample_wavs=0, samples_unsaved=0,
                           samples_why="")
    asyncio.run(ex._samples(exp2))
    assert exp2.samples == [] and exp2.samples_why
    # (the list can't be written — the disk full, say: no folder at all,
    # its bytes not counted, the export goes on)
    def full(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(ex, "_samples_text", full)
    exp3 = SimpleNamespace(id="t", tracker={"data": bytes(body)}, work=tmp_path / "c",
                           written=123, samples=[], sample_wavs=0, samples_unsaved=0,
                           samples_why="")
    (tmp_path / "c").mkdir()
    asyncio.run(ex._samples(exp3))
    assert exp3.samples == [] and exp3.written == 123
    assert exp3.samples_why == "the samples couldn't be written"
    assert not (tmp_path / "c" / "samples").exists()


@needs_openmpt
@pytest.mark.skipif(not XM.is_file(), reason="the XM sample is not here")
def test_an_xm_modules_zip_holds_its_samples_and_their_list(app):
    data = XM.read_bytes()
    tid = app.add(id="trkXMSMP0001", path=str(XM), format="Fasttracker 2",
                  title="Sleepless", artist="Test")
    c = app.as_("ro1")
    assert c.get(f"/api/stream/{tid}").status_code == 200
    zf, st = _zip_of(app, tid, "stems")
    folder = "Test - Sleepless - channel stems"
    names = zf.namelist()
    at = names.index(f"{folder}/About these files.txt")
    assert names[at + 1:] == _samples_of(data, folder) + [f"{folder}/Source/sleepless.xm"]
    assert st["stems"] == at - 1                              # (Samples/ isn't a stem)
    wavs = _check_samples(zf, folder, data)
    assert wavs == 23 == len(names) - at - 3
    about = " ".join(_about(zf, folder).split())
    assert st["samples"] == 23
    assert ("Samples/ The module's own samples, decoded from it (a packed sample is unpacked), not "
            "rendered: one WAV per sample (23 in all)") in about
    assert "The stems are renders of the tune; these are the sounds it is made of" in about
    assert "Samples/Samples.txt gives each sample's number" in about


@needs_openmpt
def test_a_mods_samples_and_a_module_the_reader_cant_take(app, monkeypatch):
    c = app.as_("ro1")
    assert c.get("/api/stream/trkMOD00001").status_code == 200
    zf, _st = _zip_of(app, "trkMOD00001", "instruments")
    folder = "Test - Action Platform - instrument stems"
    assert _check_samples(zf, folder, MOD.read_bytes()) == 15
    # (the reader refuses it: no Samples/, the About file says why)
    from soniqboom.core import tracker_samples as ts

    def refuse(data, kind):
        raise ts.Unsupported("its layout isn't one this reader knows")
    monkeypatch.setattr(ts, "read_samples", refuse)
    zf, st = _zip_of(app, "trkMOD00001", "stems")
    folder = "Test - Action Platform - channel stems"
    assert not [n for n in zf.namelist() if "/Samples/" in n] and st["stems"] == 4
    about = " ".join(_about(zf, folder).split())
    assert "Samples/ isn't included: its layout isn't one this reader knows." in about


@needs_openmpt
def test_the_size_limit_is_the_files_written_not_the_pcm_bound(app, monkeypatch):
    """The up-front estimate is the PCM (far above what FLAC makes of quiet
    stems): an export over it but under the limit in files is made; one whose
    files pass the limit stops with its files removed."""
    it = write_it_samples(app.data / "cap.it", samples=6, played=(0, 1, 2, 3, 4))
    tid = app.add(id="trkCAPIT0001", path=str(it), format="Impulse Tracker",
                  title="Cap", artist="Test")
    c = app.as_("ro1")
    assert c.get(f"/api/stream/{tid}").status_code == 200
    _zf, st = _zip_of(app, tid, "instruments")
    estimate, written = ex._EXPORTS[st["id"]].estimate, ex._EXPORTS[st["id"]].written
    files = sum(f[2] for f in ex._EXPORTS[st["id"]].files)
    assert written == files and written < st["size"] and written * 2 < estimate
    before = _leftovers()
    monkeypatch.setattr(ex, "_MAX_BYTES", (written + estimate) // 2)
    _zf, st2 = _zip_of(app, tid, "instruments")              # (over the bound, under the limit)
    assert st2["size"] == st["size"]
    assert c.delete(f"/api/exports/{st2['id']}").status_code == 200
    sizes = {n: sz for n, _p, sz, _c in ex._EXPORTS[st["id"]].files}
    stems_end = sum(sz for n, sz in sizes.items()             # (Source/, the mix, the stems)
                    if not n.startswith("Samples/") and n != ex.ABOUT_NAME)
    for cap in (stems_end - 1,                                # (the last stem)
                sizes["Source/cap.it"] + sizes["00 Full mix.flac"] + 1):  # (the first)
        monkeypatch.setattr(ex, "_MAX_BYTES", cap)
        r = c.post(f"/api/tracks/{tid}/export", params={"kind": "instruments", "width": 100})
        assert r.status_code == 202, r.text
        st3 = app.wait(r.json()["id"], limit=300)
        assert st3["state"] == "error" and "Too large" in st3["error"], st3
        assert ex._EXPORTS[st3["id"]].files == []
        assert c.delete(f"/api/exports/{st3['id']}").status_code == 200
        assert _leftovers() == before
    # samples past the limit are left out — listed, not a failed export
    assert sizes["Samples/sample01.wav"] == 44 + 4096 + 68          # (header, PCM, smpl)
    monkeypatch.setattr(ex, "_MAX_BYTES", stems_end + ex._SAMPLES_ROOM + 4096 + 44 + 68 + 4000)
    zf4, st4 = _zip_of(app, tid, "instruments")
    folder = "Test - Cap - instrument stems"
    assert [n for n in zf4.namelist() if "/Samples/" in n] == [
        f"{folder}/Samples/sample01.wav", f"{folder}/Samples/Samples.txt"]
    listing = zf4.read(f"{folder}/Samples/Samples.txt").decode("utf-8-sig")
    assert listing.count("Filename: (not saved: the size limit of this export was reached)") == 5
    assert "Filename: sample01.wav\r\n" in listing
    about = " ".join(_about(zf4, folder).split())
    assert "(1 in all)" in about and "5 more couldn't be saved" in about, about
    assert c.delete(f"/api/exports/{st4['id']}").status_code == 200


def test_an_adlib_tunes_source_holds_the_banks_its_player_reads(tmp_path):
    """The companion files the AdLib render reads beside the tune — as
    ``stream._ADLIB_COMPANION_GLOBS`` names them — and nothing else."""
    from types import SimpleNamespace
    d = tmp_path / "game"
    d.mkdir()
    for n in ("intro.rol", "standard.bnk", "extra.BNK", "readme.txt", "other.rol", "Intro.Bnk"):
        (d / n).write_bytes(n.encode())
    exp = SimpleNamespace(src={"src": d / "intro.rol"}, family="adlib")
    got = ex._source_files(exp, SimpleNamespace(path=str(d / "intro.rol")))
    # (AdPlug's ROL player: its own-named bank, standard.bnk — not every .bnk)
    assert [n for n, _f in got] == ["intro.rol", "Intro.Bnk", "standard.bnk"]
    # a Sierra tune and its patch; a tune whose format needs none: itself only
    for n in ("kq1.sci", "kq1patch.003", "tune.a2m", "kq2patch.003"):
        (d / n).write_bytes(b"x")
    got = ex._source_files(SimpleNamespace(src={"src": d / "kq1.sci"}, family="adlib"),
                           SimpleNamespace(path=f"{tmp_path}/pack.zip::game/kq1.sci"))
    assert [n for n, _f in got] == ["kq1.sci", "kq1patch.003"]
    got = ex._source_files(SimpleNamespace(src={"src": d / "tune.a2m"}, family="adlib"),
                           SimpleNamespace(path=str(d / "tune.a2m")))
    assert [n for n, _f in got] == ["tune.a2m"]
    # a tracker module's own banks are not looked for
    got = ex._source_files(SimpleNamespace(src={"src": d / "intro.rol"}, family="tracker"),
                           SimpleNamespace(path=str(d / "intro.rol")))
    assert [n for n, _f in got] == ["intro.rol"]
    # Ken Silverman's KSM and its INSTS.DAT (any case)
    for n in ("song.ksm", "INSTS.DAT"):
        (d / n).write_bytes(b"k")
    got = ex._source_files(SimpleNamespace(src={"src": d / "song.ksm"}, family="adlib"),
                           SimpleNamespace(path=str(d / "song.ksm")))
    assert [n for n, _f in got] == ["song.ksm", "INSTS.DAT"]
    # a Stereo Sidplayer song's second SID, found as its render finds it (a
    # SID-family tune only: an AdLib MUS beside a .str gets no .str)
    for n in ("tune.mus", "TUNE.STR"):
        (d / n).write_bytes(b"m")
    got = ex._source_files(SimpleNamespace(src={"src": d / "tune.mus"}, family="sid"),
                           SimpleNamespace(path=str(d / "tune.mus")))
    assert [(n, f.name) for n, f in got] == [("tune.mus", "tune.mus"), ("TUNE.STR", "TUNE.STR")]
    got = ex._source_files(SimpleNamespace(src={"src": d / "tune.mus"}, family="adlib"),
                           SimpleNamespace(path=str(d / "tune.mus")))
    assert [n for n, _f in got] == ["tune.mus"]


def _about_of(family, *, kind="stems", track=None, ref=None, render=None, **exp_kw):
    from types import SimpleNamespace
    exp = ex._Export(1, kind, "trkX", None, 0, None, exp_kw.pop("width", 100))
    try:
        exp.family = family
        for k, v in exp_kw.items():
            setattr(exp, k, v)
        ref = ref or ex._Ref(Path("/x.wav"), (1, 1, 44100, 16, 44, 44100 * 90), 1.0)
        track = track or SimpleNamespace(title="Tune", artist="Someone", path="/m/tune")
        rows = asyncio.run(ex._about_render(exp, track, ref)) if render is None else render
        return ex._about_text(exp, track, ref, rows, [("Source/tune", Path("/x"))], 0.0)
    finally:
        exp.close()


def test_the_about_file_names_the_sid_engine_chip_and_ending(monkeypatch):
    """A SID ZIP's About file: sidplayfp and its library as they state their
    versions, the chip as the tune / the server sets it, the fade, and how
    the stems relate to the mix."""
    from types import SimpleNamespace

    async def tool(name, binary):
        return {"sidplayfp": ("3.2.3", "libsidplayfp 3.1.2")}.get(name, ("", ""))
    monkeypatch.setattr(ex, "_tool_version", tool)
    monkeypatch.setattr(stream, "_find_renderer", lambda *a: "/bin/sidplayfp")
    monkeypatch.setattr(settings, "sid_model", "auto")
    monkeypatch.setattr(settings, "sid_model_force", False)
    monkeypatch.setattr(settings, "sid_filter", True)
    monkeypatch.setattr(settings, "sid_digiboost", False)
    monkeypatch.setattr(settings, "sid_fade", 0.0)
    # (a scanned SID without HVSC lengths carries the default as its duration)
    t = SimpleNamespace(title="Commando", artist="Rob Hubbard", path="/m/c.sid", channels=2,
                        sid_model="8580", duration=180.0)
    text = _about_of("sid", track=t, names=["Voice 1"] * 6)
    assert "Engine:" in text and "sidplayfp 3.2.3 (libsidplayfp 3.1.2), reSIDfp emulation" in text
    assert re.search(r"SID chip: +MOS 8580, as the tune states; 2 chips", text), text
    assert re.search(r"SID filter: +on", text) and "Digi boost" not in text
    assert re.search(r"Ending: +stops at the server's default length for a tune with no known",
                     text), text
    assert re.search(r"Channels: +mono", text) and re.search(r"Stereo width: +— \(a mono render\)", text)
    assert "don't add up to it exactly" in " ".join(text.split()) and "1:30.000 (3,969,000 samples per channel)" in text
    assert re.search(r"Made: +19[67]\d-\d\d-\d\d \d\d:\d\d \(UTC[+-]\d\d:\d\d\) by SoniqBoom \d", text)
    # a model forced on the server, a fade, digi boost
    monkeypatch.setattr(settings, "sid_model", "6581")
    monkeypatch.setattr(settings, "sid_model_force", True)
    monkeypatch.setattr(settings, "sid_digiboost", True)
    monkeypatch.setattr(settings, "sid_fade", 3.0)
    t.channels, t.sid_model = 1, ""
    text = _about_of("sid", track=t)
    assert re.search(r"SID chip: +MOS 6581, set on the server for every tune; 1 chip", text), text
    assert "fading out over its last 3 s" in " ".join(text.split()) and "Digi boost:" in text
    # a tune for either chip, the setting on auto: libsidplayfp's default; a known length
    monkeypatch.setattr(settings, "sid_model", "auto")
    monkeypatch.setattr(settings, "sid_filter_curve", 0.5)
    t.sid_model, t.hvsc_lengths = "6581/8580", [120]
    text = " ".join(_about_of("sid", track=t).split())
    assert "SID chip: MOS 6581, sidplayfp's default for a tune that runs on either; 1 chip" in text
    assert "SID filter: on, filter curve 0.5" in text
    assert "stops at the tune's length from the HVSC song lengths" in text


def test_the_about_file_of_libgme_and_adlib_and_a_non_ascii_tune(monkeypatch):
    from types import SimpleNamespace
    from soniqboom.core import gme_render

    async def tool(name, binary):
        return {"adplay": ("1.9", ""), "oplvoices": ("1.1", "")}.get(name, ("", ""))
    monkeypatch.setattr(ex, "_tool_version", tool)
    monkeypatch.setattr(gme_render, "lib_version", lambda: "0.6.4")
    t = SimpleNamespace(title="Axel F — Ünïcødé ♪", artist="Harold Faltermeyer", path="/m/a.nsf",
                        format="NSF")
    ref = ex._Ref(Path("/x.wav"), (1, 2, 44100, 16, 44, 441000), 0.5)
    text = _about_of("gme", track=t, ref=ref, gme_fade_ms=8000, width=60)
    assert re.search(r"Engine: +libgme 0\.6\.4 — the full mix and every stem", text)
    assert re.search(r"Format: +NSF", text) and re.search(r"Title: +Axel F — Ünïcødé ♪", text)
    assert re.search(r"Ending: +fades out over the last 8 s", text)
    assert re.search(r"Render gain: +-6\.0 dB \(the render peaks above full scale", text)
    assert re.search(r"Stereo width: +60 %", text) and "don't add up to it exactly" in " ".join(text.split())
    from soniqboom.api import stream
    monkeypatch.setattr(stream, "_adlib_player", lambda: "/x/oplvoices")
    assert re.search(r"\nEngine: +oplvoices 1\.1 — the full mix",
                     _about_of("adlib", track=t, ref=ref, adlib={"rate": 49716}))
    monkeypatch.setattr(stream, "_adlib_player", lambda: "/x/adplay")
    text = _about_of("adlib", track=t, ref=ref, adlib={"rate": 49716})
    assert re.search(r"Engine: +adplay 1\.9 \(AdPlug\) — the full mix", text), text
    assert re.search(r"Stems engine: +oplvoices 1\.1 \(AdPlug\)", text)
    assert re.search(r"OPL emulation: +Nuked OPL3", text) and "from the OPL chip's 49,716 Hz" in text
    assert "equal the full mix, apart from the dither each file gets" in " ".join(text.split())
    # the bytes: UTF-8 with its mark, CRLF
    raw = asyncio.run(_write_about_bytes(t, ref))
    assert raw.startswith(b"\xef\xbb\xbf") and "Ünïcødé ♪".encode() in raw and b"\r\n" in raw
    assert b"\n" not in raw.replace(b"\r\n", b"")


async def _write_about_bytes(track, ref) -> bytes:
    exp = ex._Export(1, "stems", "trkX", None, 0, None, 100)
    try:
        exp.family = "gme"
        p = await ex._write_about(exp, track, ref, [])
        return p.read_bytes()
    finally:
        exp.close()


@needs_openmpt
def test_a_non_ascii_tunes_zip_carries_its_about_file_whole(app):
    it = write_it_samples(app.data / "uni.it", samples=4, played=(0, 1, 2))
    tid = app.add(id="trkUNIIT0001", path=str(it), format="Impulse Tracker",
                  title="Café Ölmühle ♪", artist="Zoë")
    c = app.as_("ro1")
    assert c.get(f"/api/stream/{tid}").status_code == 200
    for kind, label in (("stems", "channel stems"), ("instruments", "instrument stems")):
        zf, st = _zip_of(app, tid, kind)                    # (every member's CRC checked)
        folder = f"Zoë - Café Ölmühle ♪ - {label}"
        info = zf.getinfo(f"{folder}/About these files.txt")
        about = _about(zf, folder)
        assert info.compress_type == zipfile.ZIP_STORED and info.file_size == len(
            about.encode()) + 3
        assert re.search(r"Artist: +Zoë\r\n", about) and re.search(r"Title: +Café Ölmühle ♪\r\n", about)
        assert re.search(r"Source file: +Source/uni\.it\r\n", about)
        assert re.search(r"Sample rate: +48,000 Hz", about) and re.search(r"Stereo width: +100 %", about)


NSF = ROOT / "internal" / "testdata" / "gme" / "8bp028-b1-nullsleep-axel_f.nsf"


@pytest.mark.skipif(not NSF.is_file() or not shutil.which("ffmpeg"), reason="no NSF sample / ffmpeg")
def test_a_libgme_tunes_stems_zip_and_its_about_file(app):
    """A console chiptune (libgme, in-process): the full mix, a FLAC per
    voice, its About file naming libgme and the fade the render has."""
    from soniqboom.core import gme_voices
    if not gme_voices.is_available():
        pytest.skip("libgme is not available")
    tid = app.add(id="trkNSF000001", path=str(NSF), format="NSF", title="Axel F", artist="Test")
    c = app.as_("ro1")
    assert c.get(f"/api/stream/{tid}").status_code == 200
    for _ in range(50):
        if c.get(f"/api/tracks/{tid}/voices").json().get("mute"):
            break
        time.sleep(0.2)
    zf, st = _zip_of(app, tid, "stems")
    folder = "Test - Axel F - stems"
    names = zf.namelist()
    assert names[0] == f"{folder}/00 Full mix.flac" and names[-2:] == [
        f"{folder}/About these files.txt", f"{folder}/Source/{NSF.name}"]
    assert st["stems"] == len(names) - 3 >= 4
    about = _about(zf, folder)
    flat = " ".join(about.split())
    assert re.search(r"Engine: +libgme [\d.]* ?— the full mix and every stem", about), about
    assert re.search(r"Format: +NSF", about) and re.search(r"Sample rate: +44,100 Hz", about)
    fade = ex._EXPORTS[st["id"]].gme_fade_ms
    assert re.search(r"Ending: +" + (rf"fades out over the last {fade / 1000:g} s" if fade
                                     else "stops at the tune's length"), about), (fade, about)
    assert "don't add up to it exactly" in flat
    assert zf.read(f"{folder}/Source/{NSF.name}") == NSF.read_bytes()
    # again, every stem from the stems cache: the same ending is stated
    ending = re.search(r"Ending: +([^\r\n]*)", about).group(1)
    zf2, st2 = _zip_of(app, tid, "stems")
    assert ex._EXPORTS[st2["id"]].gme_fade_ms == fade > 0
    assert re.search(r"Ending: +([^\r\n]*)", _about(zf2, folder)).group(1) == ending


def test_the_about_file_states_a_modules_ending_as_rendered(monkeypatch):
    """openmpt123's --repeat as the render plan sets it is the passes
    captured (render_options.tracker_ending: 1 with only a fade)."""
    async def tool(name, binary):
        return ("0.8.10", "libopenmpt 0.8.10") if name == "openmpt123" else ("", "")
    monkeypatch.setattr(ex, "_tool_version", tool)
    monkeypatch.setattr(tracker_voices, "library_version", lambda: "0.8.10")
    ref = ex._Ref(Path("/x.wav"), (3, 2, 48000, 32, 44, 48000 * 60), 1.0)
    t = __import__("types").SimpleNamespace(title="Song", artist="", path="/m/song.it",
                                             format="Impulse Tracker")
    for rep, fade, want in ((0, (0, 0), "plays once"), (1, (0, 48000 * 3), "plays once, then fades out over 3 s"),
                            (2, (0, 48000 * 3), "plays 2 times, then fades out over 3 s"),
                            (4, (0, 0), "plays 4 times")):
        text = " ".join(_about_of("tracker", track=t, ref=ref,
                                  tracker={"plan": {"repeat": rep, "fade": fade, "ctls": []}}).split())
        assert f"Ending: {want} Sample rate:" in text, (rep, text)
        assert "Amiga resampler" not in text and "24-bit" in text
