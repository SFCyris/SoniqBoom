# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The SoundFonts and the TOSEC / Redump game-title lists — not bundled —
downloaded by a new Docker deployment at its first start
(``SONIQBOOM_SOUNDFONTS`` / ``SONIQBOOM_GAME_TITLES``: yes in the image's
``ENV``, nothing when unset), and by ``soniqboom soundfonts|game-titles
add`` at any time (``core/setup_requests``); the SoundFont download itself
(``api/admin.fetch_soundfont``: complete or nothing, never through a link);
the catalogue the same as Settings' list."""
from __future__ import annotations

import http.server
import io
import json
import os
import re
import socketserver
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

from soniqboom.config import load_local_conf, settings, update_local_conf
from soniqboom.core import setup_requests as sr
from soniqboom.core.soundfont_catalog import CATALOG

ROOT = Path(__file__).resolve().parent.parent
ALL_SF = [k for k, e in CATALOG.items() if e.get("url")]


@pytest.fixture
def clean(monkeypatch, tmp_path):
    before = load_local_conf().get("setup")

    def drop(conf):
        conf.pop("setup", None)
    update_local_conf(drop)
    data = tmp_path / "data"
    data.mkdir()
    sf = tmp_path / "soundfonts"
    sf.mkdir()
    monkeypatch.setattr(settings, "data_dir", str(data))
    # (the setting, not the variable: it is read when the settings are made —
    # unset, the folder is the source tree's own ``soundfonts``)
    monkeypatch.setattr(settings, "soundfonts_dir", str(sf))
    monkeypatch.setenv("SONIQBOOM_OFFLINE", "0")
    sr._retry_at.clear()
    sr._hopeless.clear()
    sr._why.clear()
    yield tmp_path

    def put(conf):
        conf.pop("setup", None)
        if before is not None:
            conf["setup"] = before
    update_local_conf(put)


def test_the_catalogue_is_settings_list():
    """``soundfont_catalog.CATALOG`` and ``admin.js`` ``KNOWN_SOUNDFONTS``
    name the same files at the same URLs."""
    js = (ROOT / "soniqboom/frontend/js/admin.js").read_text(encoding="utf-8")
    block = js[js.index("const KNOWN_SOUNDFONTS = ["):]
    block = block[:block.index("\n];")]
    rows = []
    for entry in re.findall(r"\{(.*?)\n  \}", block, re.S):
        field = lambda k: (re.search(rf'\b{k}: "([^"]+)"', entry) or [None, None])[1]  # noqa: E731
        rows.append((field("name"), field("url"), field("page"), field("size")))
    assert rows == [(e["name"], e.get("url"), e.get("page"), e["size"]) for e in CATALOG.values()]
    # (the server downloads only the ones with a url — sr.SOUNDFONTS)
    assert list(sr.SOUNDFONTS) == ["generaluser", "fluidr3", "musescore", "timgm6mb"]


@pytest.mark.parametrize("env, sf, gt", [
    ({}, [], []),                                                   # (the macOS app, any install)
    ({"SONIQBOOM_SOUNDFONTS": "yes", "SONIQBOOM_GAME_TITLES": "yes"}, ALL_SF, ["tosec", "redump"]),
    ({"SONIQBOOM_SOUNDFONTS": "timgm6mb, generaluser", "SONIQBOOM_GAME_TITLES": "no"},
     ["timgm6mb", "generaluser"], []),
    ({"SONIQBOOM_SOUNDFONTS": "sc55", "SONIQBOOM_GAME_TITLES": "no"}, [], []),   # (only a browser can)
    ({"SONIQBOOM_SOUNDFONTS": "maybe", "SONIQBOOM_GAME_TITLES": "redump"}, [], ["redump"]),
])
def test_a_new_installs_first_start_takes_them_when_its_variables_say_so(clean, env, sf, gt):
    chosen = sr.first_start_defaults(env)
    assert chosen["soundfonts"] == sf and chosen["game_titles"] == gt
    assert sr.pending()["soundfonts"] == [n for n in ALL_SF if n in sf]      # (the catalogue's order)
    assert sr.pending()["game_titles"] == [n for n in ("tosec", "redump") if n in gt]
    assert chosen["collections"] == list(sr.COLLECTIONS)          # (unset: everything, as before)


def test_the_docker_image_says_yes():
    df = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"SONIQBOOM_SOUNDFONTS=yes\b", df) and re.search(r"SONIQBOOM_GAME_TITLES=yes\b", df)


_KNOBS: dict = {}       # (the downloads fixture's failures by kind: "gone", "stopped")


@pytest.fixture
def downloads(clean, monkeypatch):
    """``fetch_soundfont`` and the game-title download recorded instead of run."""
    from fastapi import HTTPException
    from soniqboom.api import admin
    from soniqboom.core import game_titles
    got, fail, gone, stopped = [], set(), {}, {}
    sf_dir = clean / "soundfonts"

    async def fetch(url, name):
        got.append(("sf", name))
        if name in fail:
            raise OSError("connection reset")
        if name == "409":
            raise HTTPException(409, "there")
        if name in gone:
            raise gone[name]
        (sf_dir / name).write_bytes(b"RIFF....sfbk")
        return {"name": name, "size": 12}
    monkeypatch.setattr(admin, "fetch_soundfont", fetch)
    jobs = {}

    def start(source, local=False):
        got.append(("gt", source))
        jobs[source] = ({"state": "interrupted", "message": stopped[source][1], "by": stopped[source][0]}
                        if source in stopped
                        else {"state": "error", "message": "The download failed: boom"} if source in fail
                        else {"state": "done"})
        if source not in fail and source not in stopped:
            (clean / "data" / "game_titles").mkdir(exist_ok=True)
            (clean / "data" / "game_titles" / f"{source}.tsv.gz").write_bytes(b"x" * 10)
        return jobs[source]
    monkeypatch.setattr(game_titles, "start_download", start)
    monkeypatch.setattr(game_titles, "_jobs", jobs)
    _KNOBS.update(gone=gone, stopped=stopped)
    return got, fail, sf_dir


async def test_each_request_downloads_and_what_is_there_is_left(downloads):
    got, fail, sf_dir = downloads
    # the image's own General MIDI SoundFont, linked in: never downloaded over
    target = sf_dir.parent / "FluidR3_GM.sf2"
    target.write_bytes(b"RIFF fluid")
    (sf_dir / "FluidR3_GM.sf2").symlink_to(target)
    sr.request("soundfonts", ["fluidr3", "generaluser", "timgm6mb"])
    sr.request("game_titles", ["tosec", "redump"])
    done = await sr.apply_pending()
    assert done["soundfonts"] == ["generaluser", "timgm6mb"] and done["left"]["soundfonts"] == ["fluidr3"]
    assert done["game_titles"] == ["tosec", "redump"]
    assert got == [("sf", "GeneralUser_GS.sf2"), ("sf", "TimGM6mb.sf2"), ("gt", "tosec"), ("gt", "redump")]
    assert target.read_bytes() == b"RIFF fluid"
    assert sr.pending()["soundfonts"] == [] and sr.pending()["game_titles"] == []
    got.clear()
    sr.request("soundfonts", ["timgm6mb"])
    sr.request("game_titles", ["redump"])
    done = await sr.apply_pending()
    assert got == [] and done["left"] == {**done["left"], "soundfonts": ["timgm6mb"], "game_titles": ["redump"]}


async def test_a_failed_download_is_kept_and_tried_again_later(downloads):
    got, fail, sf_dir = downloads
    fail.update({"TimGM6mb.sf2", "redump"})
    sr.request("soundfonts", ["timgm6mb"])
    sr.request("game_titles", ["redump"])
    done = await sr.apply_pending()
    assert done["soundfonts"] == [] and done["game_titles"] == []
    assert sr.pending()["soundfonts"] == ["timgm6mb"] and sr.pending()["game_titles"] == ["redump"]
    got.clear()
    await sr.apply_pending()                            # (within the hour: not again)
    assert got == []
    fail.clear()
    sr.request("soundfonts", ["timgm6mb"])              # (asked again: at once)
    await sr.apply_pending()
    assert got == [("sf", "TimGM6mb.sf2")] and sr.pending()["soundfonts"] == []


async def test_removals_delete_the_file_or_the_list(downloads, monkeypatch, clean):
    from soniqboom.core import game_titles
    got, _fail, sf_dir = downloads
    (sf_dir / "TimGM6mb.sf2").write_bytes(b"x")
    target = clean / "image.sf2"
    target.write_bytes(b"keep")
    (sf_dir / "FluidR3_GM.sf2").symlink_to(target)
    calls = []
    monkeypatch.setattr(game_titles, "remove_download", lambda s: calls.append(("list", s)) or True)
    monkeypatch.setattr(game_titles, "delete_files", lambda s: calls.append(("files", s)) or 0)
    sr.request("soundfonts", ["timgm6mb", "fluidr3"], remove=True)
    sr.request("game_titles", ["tosec"], remove=True)
    done = await sr.apply_pending()
    assert done["removed"]["soundfonts"] == ["fluidr3", "timgm6mb"]
    assert not (sf_dir / "TimGM6mb.sf2").exists() and not (sf_dir / "FluidR3_GM.sf2").is_symlink()
    assert target.read_bytes() == b"keep"                # (a link: only the link goes)
    assert calls == [("list", "tosec"), ("files", "tosec")]

    def running(s):
        raise game_titles.DownloadRunning(s)
    monkeypatch.setattr(game_titles, "remove_download", running)
    sr.request("game_titles", ["redump"], remove=True)
    done = await sr.apply_pending()
    assert done["removed"]["game_titles"] == [] and sr.pending(remove=True)["game_titles"] == ["redump"]


def test_cli_soundfonts_and_game_titles(tmp_path):
    env = dict(os.environ, HOME=str(tmp_path), SONIQBOOM_CONF=str(tmp_path / "SoniqBoom.conf"),
               SONIQBOOM_DATA_DIR=str(tmp_path / "data"),
               SONIQBOOM_SOUNDFONTS_DIR=str(tmp_path / "sf"))
    (tmp_path / "data").mkdir()
    (tmp_path / "sf").mkdir()
    (tmp_path / "sf" / "TimGM6mb.sf2").write_bytes(b"x")

    def cli(*a):
        return subprocess.run([sys.executable, "-c", "from soniqboom.main import cli; cli()", *a],
                              env=env, capture_output=True, text=True, timeout=120)
    r = cli("soundfonts", "add", "timgm6mb", "generaluser")
    assert r.returncode == 0, r.stderr
    assert "already there" in r.stdout
    r = cli("game-titles", "add")
    assert r.returncode == 0, r.stderr
    setup = json.loads((tmp_path / "SoniqBoom.conf").read_text())["setup"]
    assert setup["pending"]["soundfonts"] == ["generaluser"]
    assert setup["pending"]["game_titles"] == ["tosec", "redump"]
    r = cli("soundfonts", "list")
    assert "generaluser" in r.stdout and "add requested" in r.stdout
    assert cli("game-titles", "add", "nope").returncode == 2
    assert cli("soundfonts", "add", "sc55").returncode == 2           # (only a browser can get it)
    r = cli("first-run-setup", "--collections", "no", "--scene-info", "no")
    assert r.returncode == 0, r.stderr                  # (the installer's two questions only)
    setup = json.loads((tmp_path / "SoniqBoom.conf").read_text())["setup"]
    assert setup["pending"]["game_titles"] == ["tosec", "redump"]


# ── fetch_soundfont: complete or nothing ─────────────────────────────────────

class _Handler(http.server.BaseHTTPRequestHandler):
    body = b""
    cut = False
    trickle = 0                                         # (> 0: that many 100-byte writes, 0.1 s apart)

    def do_GET(self):                                   # noqa: N802
        self.send_response(200)
        n = len(self.body) * (2 if self.cut else 1) + 100 * self.trickle
        self.send_header("Content-Length", str(n))
        self.end_headers()
        self.wfile.write(self.body)
        self.wfile.flush()
        try:
            for _ in range(self.trickle):
                time.sleep(0.1)
                self.wfile.write(bytes(100))
                self.wfile.flush()
        except OSError:
            return
        if self.cut:
            self.connection.shutdown(2)

    def log_message(self, *a):
        pass


@pytest.fixture
def web():
    srv = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/x.sf2"
    srv.shutdown()
    srv.server_close()


def _sf2(n: int) -> bytes:
    return b"RIFF" + (n + 4).to_bytes(4, "little") + b"sfbk" + bytes(n)


async def test_a_soundfont_download_is_complete_or_nothing(clean, web):
    from fastapi import HTTPException
    from soniqboom.api import admin
    sf_dir = clean / "soundfonts"
    _Handler.body, _Handler.cut = _sf2(200_000), False
    got = await admin.fetch_soundfont(web, "Good.sf2")
    assert got == {"name": "Good.sf2", "size": 200_012}
    _Handler.cut = True                                  # (the transfer cut off part-way)
    with pytest.raises(Exception):
        await admin.fetch_soundfont(web, "Cut.sf2")
    assert sorted(p.name for p in sf_dir.iterdir()) == ["Good.sf2"]    # (no Cut.sf2, no .partial)
    # a ZIP: its largest .sf2
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("readme.txt", "hi")
        z.writestr("small.sf2", _sf2(10))
        z.writestr("big.sf2", _sf2(5000))
    _Handler.body, _Handler.cut = buf.getvalue(), False
    got = await admin.fetch_soundfont(web, "Zip.sf2")
    assert got["size"] == 5012 and (sf_dir / "Zip.sf2").read_bytes()[:4] == b"RIFF"
    # a link to a file (the image's own SoundFont): never written through
    target = clean / "image.sf2"
    target.write_bytes(b"keep")
    (sf_dir / "Linked.sf2").symlink_to(target)
    with pytest.raises(HTTPException) as e:
        await admin.fetch_soundfont(web, "Linked.sf2")
    assert e.value.status_code == 409 and target.read_bytes() == b"keep"
    assert not [p for p in sf_dir.iterdir() if p.name.endswith(".partial")]


@pytest.mark.parametrize("body,what", [
    (b"<!DOCTYPE html><html>Just a moment...</html>", "not a SoundFont"),      # (a bot check)
    (b"RIFF\x10\x00\x00\x00sfpk" + bytes(16), "SF2Pack"),                   # (FluidSynth refuses it)
])
async def test_a_download_that_is_not_a_soundfont_2_is_never_kept(clean, web, body, what):
    from fastapi import HTTPException
    from soniqboom.api import admin
    sf_dir = clean / "soundfonts"
    _Handler.body, _Handler.cut = body, False
    with pytest.raises(HTTPException) as e:
        await admin.fetch_soundfont(web, "Page.sf2")
    assert e.value.status_code == 422 and what in e.value.detail
    assert not list(sf_dir.iterdir())                   # (no Page.sf2, no .partial)


async def test_a_soundfont_download_has_a_deadline(clean, web, monkeypatch):
    """A transfer that goes on too slowly for its length (bytes trickling
    in) ends at its deadline: 504, no file, no ``.partial`` left."""
    from fastapi import HTTPException
    from soniqboom.api import admin
    assert admin._soundfont_deadline(216_000_000) > 3 * 3600         # (MuseScore General at 16 KB/s)
    assert admin._soundfont_deadline(6_000_000) == 3600 and admin._soundfont_deadline(None) == 4 * 3600
    _Handler.body, _Handler.cut, _Handler.trickle = _sf2(10), False, 30
    monkeypatch.setattr(admin, "_soundfont_deadline", lambda n: 0.4)
    t0 = time.monotonic()
    try:
        with pytest.raises(HTTPException) as e:
            await admin.fetch_soundfont(web, "Slow.sf2")
    finally:
        _Handler.trickle = 0
    assert e.value.status_code == 504 and time.monotonic() - t0 < 2.5
    assert not list((clean / "soundfonts").iterdir())


async def test_a_zip_with_only_an_sf3_gives_the_sf3(clean, web):
    from soniqboom.api import admin
    sf3 = b"RIFF" + (24).to_bytes(4, "little") + b"sfbk" + b"vorbis-samples.."
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Font.sf3", sf3)
    _Handler.body, _Handler.cut = buf.getvalue(), False
    got = await admin.fetch_soundfont(web, "Font.sf3")
    assert got["size"] == len(sf3) and (clean / "soundfonts" / "Font.sf3").read_bytes() == sf3


async def test_what_cant_be_had_or_was_stopped_is_withdrawn_not_tried_hourly(downloads):
    """A SoundFont whose address answers 404 / 403, or gives no SoundFont
    (422), three tries an hour apart, and a game-title download stopped
    with its Stop button: the request is withdrawn (``dropped``, the reason
    in ``withdrawn()``); a 5xx, a cut connection or the server's own stop
    stay waiting for the next try."""
    import httpx
    from fastapi import HTTPException
    got, fail, sf_dir = downloads
    req = httpx.Request("GET", "https://example.invalid/x.sf2")

    def status(code):
        return httpx.HTTPStatusError("x", request=req, response=httpx.Response(code, request=req))
    _KNOBS["gone"].update({"GeneralUser_GS.sf2": status(404), "FluidR3_GM.sf2": HTTPException(422, "a page"),
                           "MuseScore_General.sf2": status(503), "TimGM6mb.sf2": status(403)})
    # (the user's Stop vs the server's own stop: told apart by "by", not the wording)
    _KNOBS["stopped"].update({"tosec": ("you", "Stopped — the next download starts it again"),
                              "redump": ("stop", "Stopped when SoniqBoom stopped")})
    sr.request("soundfonts", ["generaluser", "fluidr3", "musescore", "timgm6mb"])
    sr.request("game_titles", ["tosec", "redump"])
    for attempt in range(sr._FOR_GOOD_TRIES):
        sr._retry_at.clear()                            # (an hour later)
        done = await sr.apply_pending()
        if attempt < sr._FOR_GOOD_TRIES - 1:            # (a hopeless answer: tried again, twice)
            assert done["dropped"]["soundfonts"] == []
    assert done["dropped"]["soundfonts"] == ["generaluser", "fluidr3", "timgm6mb"]
    assert sr.pending()["soundfonts"] == ["musescore"] and sr.pending()["game_titles"] == ["redump"]
    assert not done["soundfonts"] and not done["game_titles"]
    why = sr.withdrawn()
    assert why["soundfonts:generaluser"].endswith("answered 404") and why["soundfonts:fluidr3"] == "a page"
    assert why["game_titles:tosec"].startswith("Stopped") and "soundfonts:musescore" not in why
    sr.request("soundfonts", ["fluidr3"])               # (asked again: no longer withdrawn)
    assert "soundfonts:fluidr3" not in sr.withdrawn() and "fluidr3" in sr.pending()["soundfonts"]


async def test_withdrawal_counts_anew_when_asked_again_and_a_hosts_504_is_tried_again(downloads):
    """The hopeless count restarts when the SoundFont is requested again
    (the CLI's request: another process — only its time is shared); a
    host's 504 (a gateway timeout) is never hopeless — only SoniqBoom's own
    deadline 504 is; a withdrawal reason goes when the request is answered
    otherwise (already there: ``withdraw``), and a request made while the
    try that gave up ran is not undone."""
    import httpx
    got, fail, sf_dir = downloads
    req = httpx.Request("GET", "https://example.invalid/x.sf2")

    def status(code):
        return httpx.HTTPStatusError("x", request=req, response=httpx.Response(code, request=req))
    _KNOBS["gone"].update({"TimGM6mb.sf2": status(403), "GeneralUser_GS.sf2": status(504)})
    sr.request("soundfonts", ["timgm6mb", "generaluser"])
    for _ in range(sr._FOR_GOOD_TRIES - 1):
        sr._retry_at.clear()
        await sr.apply_pending()
    time.sleep(0.01)
    sr.request("soundfonts", ["timgm6mb"])               # (asked again: counted anew)
    sr._retry_at.clear()
    done = await sr.apply_pending()
    assert done["dropped"]["soundfonts"] == [] and "timgm6mb" in sr.pending()["soundfonts"]
    for _ in range(sr._FOR_GOOD_TRIES + 1):
        sr._retry_at.clear()
        done = await sr.apply_pending()
        assert "generaluser" not in done["dropped"]["soundfonts"]     # (a host's 504: never)
    assert "generaluser" in sr.pending()["soundfonts"] and "timgm6mb" not in sr.pending()["soundfonts"]
    assert "soundfonts:timgm6mb" in sr.withdrawn()
    sr.withdraw("soundfonts", ["timgm6mb"])              # (the CLI found it there: answered)
    assert "soundfonts:timgm6mb" not in sr.withdrawn()
    # a request made while the try that gave up ran
    began = time.time() - 5
    sr.request("soundfonts", ["timgm6mb"])
    sr._drop("soundfonts", "timgm6mb", why="host answered 403", began=began)
    assert "timgm6mb" in sr.pending()["soundfonts"] and "soundfonts:timgm6mb" not in sr.withdrawn()
