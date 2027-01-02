# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A share link's page and embed name every module by its hashed URL, as the
app's pages do (``core.shell_html.import_map``): ``share_page.js``'s own
imports (``../player/bar_medium.js``, ``../ui_style.js`` …) resolve to the
server's current files, never an older copy a browser or the app's service
worker kept under the bare URL.  The import map is an inline script: its
hash is the one inline source the page's ``script-src`` admits.  The error
page (no scripts) keeps the bare policy.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
from pathlib import Path

from soniqboom.core import shell_html

from test_share_links import _make, env  # noqa: F401 — env is a fixture

FE = Path(__file__).resolve().parent.parent / "soniqboom" / "frontend"
_MAP_RE = re.compile(r'<script type="importmap">(.*?)</script>', re.S)


def _script_src(csp: str) -> list[str]:
    part = next(p.strip() for p in csp.split(";") if p.strip().startswith("script-src "))
    return part.split()[1:]


def test_page_and_embed_carry_the_import_map_and_its_hash(env):
    _j, tok = _make(env)
    for path in (f"/s/{tok}", f"/s/{tok}/embed"):
        r = env.anon.get(path)
        assert r.status_code == 200, path
        t = r.text
        m = _MAP_RE.search(t)
        assert m, f"{path}: no import map"
        # before the module script (an import map after it is ignored)
        assert m.start() < t.index('<script type="module"'), path
        imports = json.loads(m.group(1).replace("<\\/", "</"))["imports"]
        for rel in ("share/share_page.js", "player/bar_medium.js", "mobile/np_medium.js", "ui_style.js", "utils.js"):
            h = shell_html.asset_hash(FE, f"js/{rel}")
            assert h and imports[f"/assets/js/{rel}"] == f"/assets/js/{rel}?v={h}", rel
        # the entry script's own URL is the one the map names
        entry = re.search(r'<script type="module" src="([^"]+)"', t).group(1)
        assert entry == imports["/assets/js/share/share_page.js"]
        digest = base64.b64encode(hashlib.sha256(m.group(1).encode("utf-8")).digest()).decode()
        src = _script_src(r.headers["content-security-policy"])
        assert src == ["'self'", f"'sha256-{digest}'"], src
        assert "'unsafe-inline'" not in src
        assert not re.search(r"__SB_[A-Z_]+__", t)


def test_error_page_keeps_the_bare_policy(env):
    r = env.anon.get("/s/" + "A" * 43)
    assert r.status_code in (404, 410)
    assert _script_src(r.headers["content-security-policy"]) == ["'self'"]
    assert "importmap" not in r.text


def test_import_map_follows_a_changed_module(tmp_path):
    js = tmp_path / "js"
    (js / "share").mkdir(parents=True)
    (js / "share" / "share_page.js").write_text("import './../utils.js';\n")
    (js / "utils.js").write_text("export const a = 1;\n")
    tag1, src1 = shell_html.import_map(js)
    (js / "utils.js").write_text("export const a = 2;  // changed\n")
    tag2, src2 = shell_html.import_map(js)
    assert tag1 != tag2 and src1 != src2
    body = _MAP_RE.search(tag2).group(1)
    assert src2 == "'sha256-" + base64.b64encode(hashlib.sha256(body.encode()).digest()).decode() + "'"
    h = hashlib.sha256((js / "utils.js").read_bytes()).hexdigest()[:12]
    assert f'"/assets/js/utils.js":"/assets/js/utils.js?v={h}"' in tag2
