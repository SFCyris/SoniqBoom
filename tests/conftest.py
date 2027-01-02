# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Pytest fixtures shared across the SoniqBoom test suite.

Two patterns we lean on:

  • ``tmp_data_dir`` — every test that touches the persistence /
    conversion-cache / users layers gets a clean ``$DATA_DIR`` so
    parallel tests can't poison each other's snapshots.

  • ``sine_wav`` — a 2-second 44.1 kHz / stereo / 16-bit WAV
    generated via ffmpeg's ``lavfi sine`` source, suitable for
    feeding into cast_pipe and cast_render without dragging real
    library files into version control.

The harness deliberately avoids hardcoding the project root path —
the ``ROOT`` fixture walks up from the conftest until it finds a
``pyproject.toml``, which makes the suite portable across
checkout locations and CI runners.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


# ── Config isolation ───────────────────────────────────────────────────────
# ``soniqboom.config`` resolves SoniqBoom.conf ONCE, at import.  Point it at a
# throw-away file before anything imports it, so the suite runs on the shipped
# defaults (every optional service mounted) instead of whatever this machine's
# personal config says — with Cast switched off locally, main.py mounts 404
# stubs and the cast API tests fail — and can never write to the real file.
#
# Every service is switched ON in it: main.py decides which routers to mount at
# import, and it is imported once per process — a fixture that enables a service
# later (``set_service_enabled("dlna_server", True)``) only works if no earlier
# test imported the app first.  (That fixture used to write into the REAL conf.)
if "SONIQBOOM_CONF" not in os.environ:
    import json
    import tempfile
    _conf = Path(tempfile.mkdtemp(prefix="soniqboom-test-conf-")) / "SoniqBoom.conf"
    _conf.write_text(json.dumps({"services": {
        "subsonic": True, "multiroom": True, "cast": True, "dlna_server": True}}))
    os.environ["SONIQBOOM_CONF"] = str(_conf)

# ── No internet ────────────────────────────────────────────────────────────
# Offline mode for the whole suite (``core.netpolicy``): no client contacts an
# internet host — local fakes (127.0.0.1) still answer.  A test of a client's
# own logic may switch it off (``monkeypatch.setenv("SONIQBOOM_OFFLINE", "0")``)
# with its transport mocked; the strict name-lookup guard installed below
# still refuses any internet host.
os.environ.setdefault("SONIQBOOM_OFFLINE", "1")

# ── Credential key ─────────────────────────────────────────────────────────
# ``core.credentials`` creates ``credential.key`` in the data dir on first use;
# a test that encrypts without ``tmp_data_dir`` would make one in this
# machine's data dir.  Point it at a throw-away file instead (tests of the
# key file itself set or clear the variable).
if "SONIQBOOM_CREDENTIAL_KEY_FILE" not in os.environ:
    import tempfile
    os.environ["SONIQBOOM_CREDENTIAL_KEY_FILE"] = str(
        Path(tempfile.mkdtemp(prefix="soniqboom-test-key-")) / "credential.key")


@pytest.fixture(autouse=True)
def _isolate_dlna_udn(tmp_path_factory, monkeypatch):
    """``dlna_server._derive_udn`` keeps the UDN in the data dir: a test
    without ``tmp_data_dir`` (a ``DLNAServer`` built with no ``udn``) gets a
    throw-away file instead of this machine's."""
    from soniqboom.core import dlna_server
    real = dlna_server._udn_file
    base = str(tmp_path_factory.getbasetemp())
    spare = tmp_path_factory.getbasetemp() / "dlna_udn-spare" / "dlna_udn"

    def _udn_file():
        f = real()
        if f is not None and str(f).startswith(base):
            return f
        spare.parent.mkdir(exist_ok=True)
        return spare
    monkeypatch.setattr(dlna_server, "_udn_file", _udn_file)


# ── Path bootstrap ─────────────────────────────────────────────────────────

def _find_repo_root(start: Path) -> Path:
    cur = start.resolve()
    for parent in (cur, *cur.parents):
        if (parent / "pyproject.toml").is_file():
            return parent
    raise RuntimeError(f"Could not find repo root (pyproject.toml) starting from {start}")


@pytest.fixture(scope="session")
def repo_root() -> Path:
    """Absolute path to the repository root (the directory containing
    ``pyproject.toml``)."""
    return _find_repo_root(Path(__file__).parent)


@pytest.fixture(scope="session", autouse=True)
def add_repo_root_to_path(repo_root: Path) -> None:
    """Make ``soniqboom`` importable from anywhere the tests run.

    We don't rely on pip-install editable mode being active because
    the test suite is often run from a fresh clone before ``install.sh``
    has finished.  Inserting at position 0 also wins over any older
    site-packages install that might shadow the working tree.
    """
    p = str(repo_root)
    if p not in sys.path:
        sys.path.insert(0, p)


# Test modules that replace a client's transport with a fake answering for an
# internet host name (no request leaves the process): offline mode is off
# for them, so the client's own logic runs — the strict guard below still
# refuses a real lookup of any internet host.
_FAKED_INTERNET_CLIENTS = frozenset({
    "test_game_titles", "test_online_aminet", "test_online_aminet_rules",
    "test_songdb", "test_songdb_pinned", "test_subsonic_parity", "test_subsonic_r2",
    "test_subsonic_r3", "test_subsonic_r4", "test_render_r1_misc",
})


@pytest.fixture(autouse=True)
def _faked_internet_clients_online(request, monkeypatch):
    mod = getattr(request, "module", None)
    if mod is not None and mod.__name__.rsplit(".", 1)[-1] in _FAKED_INTERNET_CLIENTS:
        monkeypatch.setenv("SONIQBOOM_OFFLINE", "0")


@pytest.fixture(scope="session", autouse=True)
def _no_internet(add_repo_root_to_path) -> None:
    """Strict name-lookup guard for the whole run: a lookup that would lead
    to an internet host fails, whatever offline mode says (see "No internet"
    above)."""
    from soniqboom.core import netpolicy
    netpolicy.install_guard(strict=True)


# ── Optional-binary skip markers ───────────────────────────────────────────

def _which(name: str) -> str | None:
    return shutil.which(name)


@pytest.fixture(scope="session")
def have_ffmpeg() -> bool:
    return _which("ffmpeg") is not None


@pytest.fixture(scope="session")
def have_uade123() -> bool:
    """uade123 is the renderer for AHX, Hively, and ~200 other Amiga
    formats.  Optional dep — tests that need it skip when absent."""
    return _which("uade123") is not None


@pytest.fixture(scope="session")
def have_sidplayfp() -> bool:
    return _which("sidplayfp") is not None


@pytest.fixture(scope="session")
def have_openmpt123() -> bool:
    return _which("openmpt123") is not None


# ── Test-asset fixtures ───────────────────────────────────────────────────

@pytest.fixture()
def sine_wav(tmp_path: Path, have_ffmpeg: bool) -> Path:
    """2-second 440 Hz sine, 44.1 kHz / stereo / 16-bit.

    Re-generated per test (deterministic content, ~350 KB) so a test
    that mutates the file in-place can't affect siblings.
    """
    if not have_ffmpeg:
        pytest.skip("ffmpeg not on PATH")
    out = tmp_path / "sine.wav"
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-ac", "2", "-ar", "44100", str(out),
        ],
        check=True,
    )
    return out


# ── Isolated data dir ──────────────────────────────────────────────────────

@pytest.fixture()
def tmp_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point SoniqBoom at a fresh data dir for this test only.

    Setting ``SONIQBOOM_DATA_DIR`` matches the env-var our config
    layer honours (see config.get_data_dir).  We avoid touching
    the user's real ``~/Library/Application Support/SoniqBoom``
    so the test suite is safe to run on a developer's daily-driver
    machine.
    """
    monkeypatch.setenv("SONIQBOOM_DATA_DIR", str(tmp_path))
    # ``settings`` is read once at import, so the env var alone doesn't
    # redirect ``config.get_data_dir()`` — patch the live value too.
    from soniqboom.config import settings
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    return tmp_path


@pytest.fixture(autouse=True)
def _spawns_open():
    """Processes can be started in every test: a test that ran the server's
    stop (or the restart's quiesce) left ``forksafe.spawn`` closed, as the
    process exits right after them in production."""
    from soniqboom.core import forksafe
    forksafe.open_spawns()
    yield
    forksafe.open_spawns()


@pytest.fixture(autouse=True)
def _isolate_cache_dirs(tmp_path_factory: pytest.TempPathFactory,
                        monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test renders / caches art into a throw-away dir, never into the
    developer's real ``~/Library/Application Support/SoniqBoom/cache``.  A test
    that points a cache elsewhere itself still wins (its monkeypatch runs
    after this fixture)."""
    from soniqboom.config import settings
    d = tmp_path_factory.mktemp("cache")
    monkeypatch.setattr(settings, "conversion_cache_dir", str(d / "conversion"))
    monkeypatch.setattr(settings, "art_cache_dir", str(d / "art"))


@pytest.fixture(autouse=True)
def _fresh_repair_task(monkeypatch: pytest.MonkeyPatch) -> None:
    """No repair task, and no pending one-time-backfill settle, carries over
    from another test (their event loops are closed: a task or done-callback
    left pending would read as a run still finishing — ``repair._busy``)."""
    from soniqboom.core import repair
    monkeypatch.setattr(repair, "_task", None)
    monkeypatch.setattr(repair, "_pending_settles", 0)
    monkeypatch.setattr(repair, "_probe_inflight", {})
    # Runs in a test follow each other in milliseconds: count each (the
    # spacing itself is tested on its own).
    monkeypatch.setattr(repair, "_UNREACHABLE_INTERVAL_S", 0.0)


@pytest.fixture(autouse=True)
def _isolate_songdb_index(tmp_path_factory: pytest.TempPathFactory,
                          monkeypatch: pytest.MonkeyPatch) -> None:
    """The UADE song-database index lives in the data dir, which is the
    developer's real one unless a test redirects it: point it at a throw-away
    path so a real index never feeds the post-scan runner in a test (a test
    that builds its own index still wins — its monkeypatch runs later)."""
    from soniqboom.core import songdb
    p = tmp_path_factory.mktemp("songdb") / "songdb.sqlite"
    monkeypatch.setattr(songdb, "_db_path", lambda: p)


# ── Async helpers ──────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolate_game_title_downloads(tmp_path_factory: pytest.TempPathFactory,
                                  monkeypatch: pytest.MonkeyPatch) -> None:
    """Downloaded game-title lists (TOSEC / Redump) go to a per-test folder,
    and no download job or pass signature leaks between tests."""
    from soniqboom.core import game_titles
    d = tmp_path_factory.mktemp("game_titles")
    monkeypatch.setattr(game_titles, "_download_dir", lambda: d)
    monkeypatch.setattr(game_titles, "_jobs", {})
    monkeypatch.setattr(game_titles, "_last_sig", None)
    monkeypatch.setattr(game_titles, "_last_result", None)
    monkeypatch.setattr(game_titles, "_pending", False)
    monkeypatch.setattr(game_titles, "_running", False)
    # A list download re-runs the scene enrichment in the app; in tests the data
    # dir may be the developer's, whose Modland index that runner would read —
    # only this module's own pass runs (tests of the hook patch it back).
    monkeypatch.setattr(game_titles, "_lists_changed_unpatched", game_titles._lists_changed,
                        raising=False)
    monkeypatch.setattr(game_titles, "_lists_changed", game_titles.schedule)


@pytest.fixture(autouse=True)
def _isolate_derived_genres(monkeypatch: pytest.MonkeyPatch) -> None:
    """The derived-genre pass (core/genre_derive.py) is scheduled after scans
    and enrichment passes in the app; in tests it runs only when a test calls
    it (``apply_derived_genres`` / ``rederive_now``, or the real ``schedule``
    kept as ``schedule_unpatched``) — so other tests' tracks are what they
    wrote — and no pass state leaks between tests."""
    from soniqboom.core import genre_derive
    monkeypatch.setattr(genre_derive, "schedule_unpatched", genre_derive.schedule,
                        raising=False)
    monkeypatch.setattr(genre_derive, "schedule", lambda: None)
    monkeypatch.setattr(genre_derive, "_last_sig", None)
    monkeypatch.setattr(genre_derive, "_last_result", None)
    monkeypatch.setattr(genre_derive, "_pending", False)
    monkeypatch.setattr(genre_derive, "_running", False)
    monkeypatch.setattr(genre_derive, "_poke_handle", None)


@pytest.fixture(scope="session")
def event_loop_policy():
    """Force the default asyncio policy on macOS — uvloop integration
    is fine for prod but the default policy is what we ship the test
    matrix against."""
    import asyncio
    return asyncio.DefaultEventLoopPolicy()


@pytest.fixture(autouse=True)
def _no_songdb_upstream_check(monkeypatch):
    """A song-database refresh asks GitHub for newer upstream TSV commits;
    tests never reach the network (patch ``songdb._latest_upstream`` in a
    test to exercise it)."""
    from soniqboom.core import songdb
    monkeypatch.setattr(songdb, "_latest_upstream", lambda: None)


@pytest.fixture(autouse=True)
def _no_modland_catalogue_network(monkeypatch):
    """The Modland catalogue (core/modland_catalog.py) never downloads its
    index in tests (pass ``local_zip=`` to ``enable`` / ``refresh``, or patch
    ``_download_index``), and every test starts with no catalogue root
    registered and clean fetch counters."""
    from soniqboom.core import catalogue, modland_catalog

    def _refuse(dest):
        raise RuntimeError("tests never download the Modland index")
    monkeypatch.setattr(modland_catalog, "_download_index", _refuse)

    def _no_changelogs():
        # (A test that wants the changelog path patches this back to an FTP
        # session on its own local server.)
        raise modland_catalog.NeedFullIndex("tests read no changelogs")
    monkeypatch.setattr(modland_catalog, "_delta_connect", _no_changelogs)
    yield
    for r in catalogue.roots():
        catalogue.unregister_root(r["root"])
    catalogue.reset_stats()
