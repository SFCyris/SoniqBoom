# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Frontend files named by their content hash are cached for good.

The served shells name every JS and CSS file by ``?v=<content hash>``
(``core.shell_html``).  A request whose ``v`` is the file's hash NOW gets
``public, max-age=31536000, immutable`` (a repeat load asks for nothing); any
other ``v``, no ``v``, the shells themselves and every other frontend file stay
``no-cache`` (revalidated on each use) — ``main._add_cache_headers``.
"""
from __future__ import annotations

import os
import re

import pytest
from fastapi.testclient import TestClient

from soniqboom.core import shell_html

IMMUTABLE = "public, max-age=31536000, immutable"


@pytest.fixture(scope="module")
def site():
    from soniqboom import main
    return TestClient(main.app)          # (no lifespan: only the routes + middleware)


def _urls(html: str, kind: str) -> list[str]:
    return re.findall(rf'["\'](/assets/{kind}/[^"\'?]+\.{kind}\?v=[0-9a-f]+)["\']', html)


@pytest.mark.parametrize("shell,kind", [("/", "js"), ("/", "css"), ("/m", "js"), ("/m", "css"),
                                        ("/multiroom", "css")])
def test_every_hashed_url_a_shell_names_is_immutable(site, shell, kind):
    html = site.get(shell, headers={"User-Agent": "Mozilla/5.0 (Macintosh)"}).text
    urls = _urls(html, kind)
    assert urls, f"{shell} names no hashed {kind} URL"
    for u in urls:
        r = site.get(u)
        assert r.status_code == 200, u
        assert r.headers["cache-control"] == IMMUTABLE, u


def test_a_conditional_request_for_a_hashed_url_keeps_immutable(site):
    u = _urls(site.get("/").text, "css")[0]
    first = site.get(u)
    again = site.get(u, headers={"If-None-Match": first.headers["etag"]})
    assert again.status_code == 304
    assert again.headers["cache-control"] == IMMUTABLE


def _app_css_hash():
    from soniqboom import main
    return shell_html.asset_hash(main.FRONTEND_DIR, "css/app.css")


@pytest.mark.parametrize("url", [
    "/assets/css/app.css",                       # no v
    "/assets/css/app.css?v=160",                 # a hand-set cache-buster
    "/assets/css/app.css?v=000000000000",        # another (an older) hash
    "/assets/js/app.js?v=192",
    "/assets/js/library.js",
    "/assets/icons/icon.svg?v=1",                # not a JS / CSS file
    "/assets/manifest.webmanifest",
])
def test_anything_but_the_current_hash_is_revalidated(site, url):
    r = site.get(url)
    assert r.status_code == 200, url
    assert r.headers["cache-control"] == "no-cache", url


def test_a_second_v_or_a_missing_file_is_not_immutable(site):
    h = _app_css_hash()
    r = site.get(f"/assets/css/app.css?v={h}&v=160")
    assert r.headers["cache-control"] == "no-cache"
    r = site.get(f"/assets/css/nope.css?v={h}")
    assert r.status_code == 404
    assert "immutable" not in r.headers.get("cache-control", "")


def test_the_shells_and_the_service_worker_are_revalidated(site):
    for path in ("/", "/m", "/multiroom", "/sw.js"):
        assert site.get(path, headers={"User-Agent": "Mozilla/5.0 (Macintosh)"}).headers["cache-control"] == "no-cache", path


def test_the_share_page_asset_urls_are_the_same_hashes(site):
    # (api/shares.py _asset_url hashes the same way: its URLs are immutable too)
    from soniqboom.api.shares import _asset_url
    u = _asset_url("css/share.css")
    assert re.fullmatch(r"/assets/css/share\.css\?v=[0-9a-f]{12}", u)
    assert site.get(u).headers["cache-control"] == IMMUTABLE


def test_asset_hash_follows_the_content_and_refuses_other_paths(tmp_path):
    (tmp_path / "css").mkdir()
    (tmp_path / "js" / "sub").mkdir(parents=True)
    css = tmp_path / "css" / "a.css"
    css.write_text("a{}")
    (tmp_path / "js" / "sub" / "m.js").write_text("export {};")
    (tmp_path / "secret.css").write_text("x")
    h1 = shell_html.asset_hash(tmp_path, "css/a.css")
    assert re.fullmatch(r"[0-9a-f]{12}", h1)
    assert shell_html.asset_hash(tmp_path, "js/sub/m.js")
    st = os.stat(css)
    css.write_text("b{}")
    os.utime(css, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    assert shell_html.asset_hash(tmp_path, "css/a.css") not in (None, h1)
    for bad in ("css/../secret.css", "css//a.css", "./css/a.css", "icons/x.svg", "css/a.txt",
                "css/missing.css", "secret.css", "css\\a.css", "css/"):
        assert shell_html.asset_hash(tmp_path, bad) is None, bad
