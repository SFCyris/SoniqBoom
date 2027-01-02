# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Music Folders: "Browse…" (``GET /api/admin/dirs/browse``) and the Docker
"Add /music" offer (``GET /api/admin/dirs`` → ``suggest``).

The folder browser lists the server's folders, so it must never answer before
the first administrator exists nor to anyone but a signed-in admin.  In-process: the whole app through
``TestClient`` with the session gate."""
from __future__ import annotations

import asyncio
import os

import pytest
from fastapi.testclient import TestClient

from soniqboom.api import admin as admin_api
from soniqboom.core import store as store_mod
from soniqboom.core import update_check
from soniqboom.core import users as users_mod
from soniqboom.core.users import UserStore

_PW = "Longenough-1"


@pytest.fixture()
def app_store(tmp_data_dir, monkeypatch):
    from soniqboom.main import app
    store = UserStore(tmp_data_dir)
    monkeypatch.setattr(users_mod, "_instance", store)
    return app, store


@pytest.fixture()
def tree(tmp_path):
    """music/ with sub-folders, a file, a hidden folder, a symlink to a folder,
    a symlink to a file."""
    root = tmp_path / "tree" / "music"
    for d in ("Beta", "alpha", "Chiptunes", ".hidden", "alpha/inner"):
        (root / d).mkdir(parents=True)
    (root / "song.mp3").write_bytes(b"x")
    os.symlink(root / "Chiptunes", root / "linked")
    os.symlink(root / "song.mp3", root / "file-link")
    return root


def _as(app, store, role):
    u = store.create(f"u{role}", _PW, role=role)
    c = TestClient(app)
    c.cookies.set("sb_session", store.issue_session(u.id)[0])
    return c


# ── who may browse ───────────────────────────────────────────────────────────

def test_refused_before_the_first_admin_exists(app_store, tree):
    """No account: refused like every admin route (tests/test_pre_admin_lock.py);
    the endpoint's own dependency refuses the pre-admin state as well."""
    app, store = app_store
    assert store.count() == 0
    c = TestClient(app)
    r = c.get("/api/admin/dirs/browse", params={"path": str(tree)})
    assert r.status_code == 401
    assert "alpha" not in r.text
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:                # (the dependency alone)
        admin_api._require_admin_session(None)
    assert e.value.status_code == 401


def test_refused_to_anonymous_and_to_non_admins(app_store, tree):
    app, store = app_store
    ed = _as(app, store, "edit")
    assert ed.get("/api/admin/dirs/browse", params={"path": str(tree)}).status_code == 403
    assert TestClient(app).get("/api/admin/dirs/browse",
                               params={"path": str(tree)}).status_code == 401
    _as(app, store, "admin")                               # (an admin exists: still not for them)
    assert ed.get("/api/admin/dirs/browse", params={"path": str(tree)}).status_code == 403


# ── what it lists ────────────────────────────────────────────────────────────

def test_lists_sub_folders_only_sorted_without_hidden_ones(app_store, tree):
    app, store = app_store
    c = _as(app, store, "admin")
    r = c.get("/api/admin/dirs/browse", params={"path": str(tree)})
    assert r.status_code == 200, r.text
    doc = r.json()
    assert doc["path"] == os.path.realpath(tree)
    assert doc["parent"] == os.path.dirname(os.path.realpath(tree))
    names = [d["name"] for d in doc["dirs"]]
    assert names == ["alpha", "Beta", "Chiptunes", "file-link", "linked"]
    assert ".hidden" not in names and "song.mp3" not in names
    links = {d["name"]: d["link"] for d in doc["dirs"]}
    assert links["linked"] is True and links["alpha"] is False
    assert doc["truncated"] is False


def test_paths_are_resolved_dot_dot_and_symlinks(app_store, tree):
    app, store = app_store
    c = _as(app, store, "admin")
    r = c.get("/api/admin/dirs/browse", params={"path": f"{tree}/alpha/inner/../.."})
    assert r.json()["path"] == os.path.realpath(tree)
    r = c.get("/api/admin/dirs/browse", params={"path": str(tree / "linked")})
    assert r.json()["path"] == os.path.realpath(tree / "Chiptunes")
    # A symlink to a file is no folder.
    assert c.get("/api/admin/dirs/browse",
                 params={"path": str(tree / "file-link")}).status_code == 404


@pytest.mark.parametrize("bad, status", [
    ("relative/path", 400),
    ("smb://nas/share", 400),
    ("/no/such/folder/anywhere", 404),
])
def test_bad_paths(app_store, bad, status):
    app, store = app_store
    c = _as(app, store, "admin")
    assert c.get("/api/admin/dirs/browse", params={"path": bad}).status_code == status


def test_the_root_has_no_parent(app_store, monkeypatch, tree):
    app, store = app_store
    c = _as(app, store, "admin")
    # (the listing of "/" itself is not read: only its path and parent matter)
    monkeypatch.setattr(admin_api.os, "scandir", lambda p: _Empty())
    doc = c.get("/api/admin/dirs/browse", params={"path": "/"}).json()
    assert doc["path"] == "/" and doc["parent"] is None


class _Empty:
    def __enter__(self):
        return iter(())

    def __exit__(self, *a):
        return False


def test_a_huge_folder_is_capped(app_store, tmp_path, monkeypatch):
    app, store = app_store
    c = _as(app, store, "admin")
    big = tmp_path / "big"
    for i in range(30):
        (big / f"d{i:03d}").mkdir(parents=True)
    for i in range(10):
        (big / f"f{i}.txt").write_bytes(b"")
    monkeypatch.setattr(admin_api, "_BROWSE_MAX_DIRS", 12)
    doc = c.get("/api/admin/dirs/browse", params={"path": str(big)}).json()
    assert len(doc["dirs"]) == 12 and doc["truncated"] is True
    assert doc["dirs"][0]["name"] == "d000"
    # Entries read from one directory are capped too.
    monkeypatch.setattr(admin_api, "_BROWSE_MAX_DIRS", 500)
    monkeypatch.setattr(admin_api, "_BROWSE_MAX_SCAN", 5)
    doc = c.get("/api/admin/dirs/browse", params={"path": str(big)}).json()
    assert len(doc["dirs"]) <= 5 and doc["truncated"] is True


def test_no_stat_of_the_entries(app_store, tree, monkeypatch):
    """An entry is judged by its directory-entry type: a stalled network
    mount among them is never followed (no ``is_dir()`` that stats)."""
    app, store = app_store
    c = _as(app, store, "admin")
    followed = []

    class _Entry:
        def __init__(self, name, kind):
            self.name, self.kind = name, kind

        def is_symlink(self):
            return self.kind == "link"

        def is_dir(self, follow_symlinks=True):
            if follow_symlinks:
                followed.append(self.name)
                raise AssertionError("stat of an entry")
            return self.kind == "dir"

    class _Scan:
        def __enter__(self):
            return iter([_Entry("Stalled SMB", "dir"), _Entry("nas-link", "link"),
                         _Entry("track.flac", "file")])

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(admin_api.os, "scandir", lambda p: _Scan())
    r = c.get("/api/admin/dirs/browse", params={"path": str(tree)})
    assert r.status_code == 200, r.text
    assert [d["name"] for d in r.json()["dirs"]] == ["nas-link", "Stalled SMB"]
    assert followed == []


# ── Docker: "Add /music" ─────────────────────────────────────────────────────

@pytest.fixture()
def music(tmp_path, monkeypatch):
    m = tmp_path / "music"
    m.mkdir()
    monkeypatch.setattr(admin_api, "_DOCKER_MUSIC_DIR", str(m))
    return m


def _suggest(dirs):
    return asyncio.run(admin_api._docker_music_suggestion(dirs))


def test_music_is_offered_in_a_container_with_nothing_added(music, monkeypatch):
    (music / "a.mod").write_bytes(b"x")
    monkeypatch.setattr(update_check, "install_type", lambda root=None: "docker-prebuilt")
    assert _suggest([]) == str(music)
    # Online collections don't count as one's own folder.
    assert _suggest([{"path": "modland://", "catalogue": True}]) == str(music)
    # A folder of one's own: no offer.
    assert _suggest([{"path": str(music)}]) is None


def test_music_is_not_offered_when_empty_or_outside_a_container(music, monkeypatch):
    monkeypatch.setattr(update_check, "install_type", lambda root=None: "docker")
    assert _suggest([]) is None                                 # empty /music
    (music / "a.mod").write_bytes(b"x")
    monkeypatch.setattr(update_check, "install_type", lambda root=None: "git")
    assert _suggest([]) is None


def test_the_dirs_answer_carries_the_offer(app_store, music, monkeypatch):
    app, store = app_store
    monkeypatch.setattr(store_mod, "_store", store_mod.TrackStore())
    (music / "a.mod").write_bytes(b"x")
    monkeypatch.setattr(update_check, "install_type", lambda root=None: "docker-source")
    c = _as(app, store, "admin")
    doc = c.get("/api/admin/dirs").json()
    assert doc["suggest"] == str(music) and doc["dirs"] == []
    monkeypatch.setattr(update_check, "install_type", lambda root=None: "zip")
    assert "suggest" not in c.get("/api/admin/dirs").json()


# ── names that aren't UTF-8, and a filesystem that stalls ───────────────────

def test_a_folder_name_that_is_not_utf8_is_left_out_and_counted(app_store, tmp_path):
    """(Security review L3.)  It used to make the answer a 500."""
    app, store = app_store
    root = tmp_path / "odd"
    root.mkdir()
    (root / "Fine").mkdir()
    try:
        os.mkdir(os.fsencode(root) + b"/Caf\xe9-latin1")
    except OSError:
        pytest.skip("this filesystem refuses names that aren't UTF-8")
    c = _as(app, store, "admin")
    r = c.get("/api/admin/dirs/browse", params={"path": str(root)})
    assert r.status_code == 200, r.text
    assert [d["name"] for d in r.json()["dirs"]] == ["Fine"]
    assert r.json()["unreadable"] == 1


def test_a_link_into_a_folder_whose_name_is_not_utf8_is_a_clean_400(app_store, tmp_path):
    app, store = app_store
    root = tmp_path / "odd2"
    root.mkdir()
    try:
        os.mkdir(os.fsencode(root) + b"/Caf\xe9")
    except OSError:
        pytest.skip("this filesystem refuses names that aren't UTF-8")
    os.symlink(os.fsencode(root) + b"/Caf\xe9", os.fsencode(root) + b"/lnk")
    c = _as(app, store, "admin")
    r = c.get("/api/admin/dirs/browse", params={"path": str(root / "lnk")})
    assert r.status_code == 400, r.text


def test_at_most_two_listings_at_once_the_third_gets_503(app_store, tree, monkeypatch):
    """(Security review L4.)  A listing that timed out keeps its thread and
    its slot; a third request is turned away at once.  One event loop for
    all requests, as in the server (a TestClient call per loop would wait for
    the stalled thread when its loop closes)."""
    import httpx
    import threading
    import time
    app, store = app_store
    admin = store.create("uadmin", _PW, role="admin")
    cookie = store.issue_session(admin.id)[0]
    release = threading.Event()
    real = admin_api._browse_listing

    def stalled(raw):
        release.wait(5)
        return real(raw)
    monkeypatch.setattr(admin_api, "_browse_listing", stalled)
    monkeypatch.setattr(admin_api, "_BROWSE_TIMEOUT_SEC", 0.2)
    slots = threading.BoundedSemaphore(2)
    monkeypatch.setattr(admin_api, "_BROWSE_SLOTS", slots)

    async def run():
        transport = httpx.ASGITransport(app=app, client=("192.168.1.50", 4000))
        async with httpx.AsyncClient(transport=transport, base_url="http://t",
                                     cookies={"sb_session": cookie}) as c:
            get = lambda: c.get("/api/admin/dirs/browse", params={"path": str(tree)})
            first = [(await get()).status_code for _ in range(2)]
            t0 = time.monotonic()
            third = await get()
            took = time.monotonic() - t0
            release.set()
            for _ in range(100):                      # the stalled threads end …
                if slots._value == 2:
                    break
                await asyncio.sleep(0.05)
            after = (await get()).status_code          # … and free their slots
            return first, third.status_code, took, after
    try:
        first, third, took, after = asyncio.run(run())
    finally:
        release.set()
    assert first == [504, 504]
    assert third == 503 and took < 1.0
    assert after == 200


def test_a_surrogate_escaped_name_is_left_out_and_counted_any_filesystem(app_store, tree, monkeypatch):
    """L3 where the filesystem itself refuses such names (APFS): the listing
    as Linux gives it — a byte that isn't UTF-8 comes back as a surrogate
    escape, which can't go into JSON (it used to be a 500)."""
    app, store = app_store
    c = _as(app, store, "admin")

    class _Entry:
        def __init__(self, name):
            self.name = name

        def is_symlink(self):
            return False

        def is_dir(self, follow_symlinks=True):
            return True

    class _Scan:
        def __enter__(self):
            return iter([_Entry(os.fsdecode(b"Caf\xe9")), _Entry("Fine"),
                         _Entry(os.fsdecode(b"\xff\xfe"))])

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(admin_api.os, "scandir", lambda p: _Scan())
    r = c.get("/api/admin/dirs/browse", params={"path": str(tree)})
    assert r.status_code == 200, r.text
    assert [d["name"] for d in r.json()["dirs"]] == ["Fine"]
    assert r.json()["unreadable"] == 2


def test_a_resolved_path_that_is_not_utf8_is_a_clean_400_any_filesystem(app_store, tree, monkeypatch):
    app, store = app_store
    c = _as(app, store, "admin")
    monkeypatch.setattr(admin_api.os.path, "realpath",
                        lambda p: os.fsdecode(b"/srv/Caf\xe9"))
    r = c.get("/api/admin/dirs/browse", params={"path": str(tree)})
    assert r.status_code == 400 and "can't be shown" in r.json()["detail"]


# ── WSL (Windows): Windows paths, the start folder, the Music-folder offer ──

from pathlib import Path

from soniqboom.api import library as library_api
from soniqboom.core import hostenv


@pytest.fixture()
def wsl(tmp_path, monkeypatch):
    """WSL with the drive letters under ``tmp/mnt/`` (``[automount] root``):
    ``C:\\Music`` is ``tmp/mnt/c/Music``.  Not managed by the installer
    unless the test sets ``SONIQBOOM_WINDOWS_INSTALL``."""
    mnt = tmp_path / "mnt"
    (mnt / "c" / "Music" / "Chip").mkdir(parents=True)
    (mnt / "d").mkdir()
    conf = tmp_path / "wsl.conf"
    conf.write_text(f"[automount]\nroot = {mnt}/\n")
    monkeypatch.setattr(hostenv, "is_wsl", lambda: True)
    monkeypatch.setattr(hostenv, "_WSL_CONF", str(conf))
    monkeypatch.delenv("SONIQBOOM_WINDOWS_INSTALL", raising=False)
    monkeypatch.delenv("SONIQBOOM_WINDOWS_MUSIC", raising=False)
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    return mnt


@pytest.fixture()
def not_wsl(monkeypatch):
    monkeypatch.setattr(hostenv, "is_wsl", lambda: False)
    monkeypatch.setenv("SONIQBOOM_WINDOWS_INSTALL", "1")        # (ignored off WSL)


@pytest.fixture()
def adds(monkeypatch):
    """The add / scan endpoints with the store, the scan and the folder list
    replaced: what they would add or scan is recorded."""
    got = {"upsert": [], "scan": [], "split": []}

    async def upsert(p):
        got["upsert"].append(p)

    async def scan(dirs, **kw):
        got["scan"].append(list(dirs))

    async def listed():
        return []

    async def split(dirs, cb=None):
        got["split"].append(list(dirs))
        return {"started": list(dirs), "skipped": []}
    for mod in (admin_api, library_api):
        monkeypatch.setattr(mod, "upsert_scan_dir", upsert)
        monkeypatch.setattr(mod, "start_scan", scan)
        monkeypatch.setattr(mod, "list_scan_dirs", listed)
    monkeypatch.setattr(admin_api, "_scan_dirs_split", split)
    return got


def _http(exc_info):
    return exc_info.value.status_code, exc_info.value.detail


@pytest.mark.parametrize("typed, rel", [
    (r"C:\Music", "c/Music"), ("C:/Music/Chip", "c/Music/Chip"), (r'"C:\Music\Chip"', "c/Music/Chip"),
    (r"c:\MUSIC\..\Music", "c/Music"), ("D:", "d"),
])
def test_windows_paths_are_added_and_scanned_as_their_linux_folder(wsl, adds, typed, rel):
    from fastapi import HTTPException
    want = str((wsl / rel).resolve())
    asyncio.run(admin_api.admin_add_dir({"path": typed}, _tok="t"))
    asyncio.run(library_api.add_library_dir({"path": typed}, _admin=None))
    assert adds["upsert"] == [want, want]
    assert adds["scan"] == [[want], [want]]
    asyncio.run(admin_api.admin_scan({"dirs": [typed, "smb://nas/music"]}, _tok="t"))
    assert adds["split"] == [[want, "smb://nas/music"]]
    # Browse… lists it too.
    doc = admin_api._browse_listing(typed)
    assert doc["path"] == want
    with pytest.raises(HTTPException):                # (a folder that isn't there)
        asyncio.run(admin_api.admin_add_dir({"path": r"C:\Nope"}, _tok="t"))


@pytest.mark.parametrize("unc", [r"\\nas\music", r"\\?\UNC\nas\music\Chip", r"\\wsl$\Ubuntu\home"])
def test_a_unc_path_is_refused_with_the_share_hint(wsl, adds, unc):
    from fastapi import HTTPException
    hint = (400, "That is a network path. Add it as a network share instead.")
    for call in (lambda: asyncio.run(admin_api.admin_add_dir({"path": unc}, _tok="t")),
                 lambda: asyncio.run(library_api.add_library_dir({"path": unc}, _admin=None)),
                 lambda: asyncio.run(admin_api.admin_scan({"dirs": [unc]}, _tok="t")),
                 lambda: admin_api._browse_listing(unc)):
        with pytest.raises(HTTPException) as e:
            call()
        assert _http(e) == hint
    assert adds["upsert"] == [] and adds["scan"] == [] and adds["split"] == []


def test_a_relative_path_under_wsl_names_the_drive_letter(wsl):
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        admin_api._browse_listing("Music")
    assert _http(e) == (400, "Give a full path (starting with / or a drive letter, such as C:\\).")


def test_browse_starts_at_the_drive_letters_on_a_managed_install(wsl, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert admin_api._browse_listing("")["path"] == str(tmp_path.resolve())    # own WSL: ~
    monkeypatch.setenv("SONIQBOOM_WINDOWS_INSTALL", "1")
    doc = admin_api._browse_listing("")
    assert doc["path"] == str(wsl.resolve())
    assert [d["name"] for d in doc["dirs"]] == ["c", "d"]


def test_the_windows_music_folder_is_offered_on_a_managed_install(wsl, monkeypatch, app_store):
    music = wsl / "c" / "Music"
    monkeypatch.setenv("SONIQBOOM_WINDOWS_MUSIC", str(music))
    monkeypatch.setattr(update_check, "install_type", lambda root=None: "zip")
    win = lambda dirs: asyncio.run(admin_api._windows_music_suggestion(dirs))
    assert win([]) is None                                     # someone's own WSL install
    monkeypatch.setenv("SONIQBOOM_WINDOWS_INSTALL", "1")
    assert win([]) == str(music)
    assert win([{"path": "modland://", "catalogue": True}]) == str(music)
    assert win([{"path": "/home/soniqboom/Music"}]) is None   # a folder of one's own
    # The answer of GET /admin/dirs names the kind.
    app, store = app_store
    monkeypatch.setattr(store_mod, "_store", store_mod.TrackStore())
    c = _as(app, store, "admin")
    doc = c.get("/api/admin/dirs").json()
    assert doc["suggest"] == str(music) and doc["suggest_kind"] == "windows"
    assert doc["windows_paths"] is True                       # (Browse… sends C:\… on)
    # An empty folder, or none named: no offer.
    for p in music.iterdir():
        p.rmdir()
    assert win([]) is None
    monkeypatch.setenv("SONIQBOOM_WINDOWS_MUSIC", str(wsl / "c" / "Gone"))
    assert win([]) is None
    assert "suggest" not in c.get("/api/admin/dirs").json()


def test_off_wsl_nothing_changes(not_wsl, adds, tree, music, monkeypatch, app_store):
    """macOS / plain Linux: a Windows spelling is a relative name as before,
    a UNC path too; Browse… starts at ~; the container offer has no
    ``suggest_kind``; the Windows offer is never made."""
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        asyncio.run(admin_api.admin_add_dir({"path": r"C:\Music"}, _tok="t"))
    assert e.value.status_code == 400
    assert e.value.detail == "Directory not found: " + str(Path(r"C:\Music").resolve())
    with pytest.raises(HTTPException) as e:
        asyncio.run(admin_api.admin_add_dir({"path": r"\\nas\music"}, _tok="t"))
    assert e.value.detail == "Directory not found: " + str(Path(r"\\nas\music").resolve())
    with pytest.raises(HTTPException) as e:
        admin_api._browse_listing(r"C:\Music")
    assert _http(e) == (400, "Give a full path (starting with /).")
    home = tree.parent
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(admin_api, "_in_container_now", lambda: False)
    assert admin_api._browse_listing("")["path"] == str(home.resolve())
    asyncio.run(admin_api.admin_scan({"dirs": [str(tree)]}, _tok="t"))
    assert adds["split"] == [[str(tree.resolve())]]
    monkeypatch.setenv("SONIQBOOM_WINDOWS_MUSIC", str(tree))
    assert asyncio.run(admin_api._windows_music_suggestion([])) is None
    (music / "a.mod").write_bytes(b"x")
    monkeypatch.setattr(update_check, "install_type", lambda root=None: "docker-prebuilt")
    app, store = app_store
    monkeypatch.setattr(store_mod, "_store", store_mod.TrackStore())
    doc = _as(app, store, "admin").get("/api/admin/dirs").json()
    assert doc["suggest"] == str(music) and "suggest_kind" not in doc
    assert sorted(doc) == ["dirs", "removing", "suggest"]
