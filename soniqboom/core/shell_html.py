# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The HTML shells (``index.html``, ``mobile.html``, ``multiroom.html``) as
served: every frontend JavaScript and stylesheet file is named by a URL that
carries its content hash (``/assets/js/player.js?v=<hash>``,
``/assets/css/app.css?v=<hash>``).

* Each ``"/assets/js/<file>.js"`` and ``"/assets/css/<file>.css"`` (with or
  without a hand-set ``?v=N``) quoted in the shell — the entry ``<script>``,
  the ``modulepreload`` links, classic scripts, the stylesheet links — is
  rewritten to its hashed URL.
* An import map with one entry per JS file goes before the first module
  script or ``modulepreload`` link, so the modules' own
  ``import … from './player.js'`` and ``import('./admin.js')`` resolve to
  the hashed URLs too.

A file whose content changes gets a new URL, so a browser that keeps
modules by URL across reloads (WebKit's memory cache) loads the new one on
the next page load, and a hashed URL can be cached for good
(``asset_hash``: ``main._add_cache_headers`` answers ``immutable`` for a
``?v=`` that is the file's current hash).  Nothing is bumped by hand; the
hashes follow the files on disk (a file's hash is read again when its size
or mtime changes).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import threading
from pathlib import Path

__all__ = ["asset_hash", "import_map", "module_versions", "render_shell", "shell_etag"]

# ``"/assets/js/x.js"`` or ``'/assets/js/sub/x.js?v=12'`` — a quoted URL.
_JS_URL_RE = re.compile(
    r"""(?P<q>["'])/assets/js/(?P<rel>[A-Za-z0-9_\-./]+?\.js)(?:\?v=[A-Za-z0-9_.\-]*)?(?P=q)""")
# ``"/assets/css/app.css?v=160"`` — a quoted stylesheet URL.
_CSS_URL_RE = re.compile(
    r"""(?P<q>["'])/assets/css/(?P<rel>[A-Za-z0-9_\-./]+?\.css)(?:\?v=[A-Za-z0-9_.\-]*)?(?P=q)""")
# The first thing that loads a module: the import map must come before it.
_FIRST_MODULE_RE = re.compile(
    r"""<link\b[^>]*\brel=["']modulepreload["']|<script\b[^>]*\btype=["']module["']""", re.IGNORECASE)
_HEAD_END_RE = re.compile(r"</head\s*>", re.IGNORECASE)

_lock = threading.Lock()
_file_hashes: dict[str, tuple[int, int, str]] = {}      # rel → (size, mtime_ns, hash)
_rendered: dict[str, tuple[tuple, bytes, str]] = {}      # shell path → (key, body, etag)


def _hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:12]


def _file_hash(full: str) -> str | None:
    """The content hash of the file at ``full`` (None: not a readable file);
    read again only when its size or mtime changed."""
    try:
        st = os.stat(full)
    except OSError:
        return None
    with _lock:
        known = _file_hashes.get(full)
    if known and known[0] == st.st_size and known[1] == st.st_mtime_ns:
        return known[2]
    try:
        h = _hash_bytes(Path(full).read_bytes())
    except OSError:
        return None
    with _lock:
        _file_hashes[full] = (st.st_size, st.st_mtime_ns, h)
    return h


def _dir_versions(top: Path, suffix: str) -> dict[str, str]:
    top = Path(top)
    out: dict[str, str] = {}
    if not top.is_dir():
        return out
    for root, dirs, files in os.walk(top):
        dirs.sort()
        for name in sorted(files):
            if not name.endswith(suffix):
                continue
            full = os.path.join(root, name)
            h = _file_hash(full)
            if h is not None:
                out[os.path.relpath(full, top).replace(os.sep, "/")] = h
    return out


def module_versions(js_dir: Path) -> dict[str, str]:
    """``{rel path under js_dir: content hash}`` for every ``.js`` file."""
    return _dir_versions(js_dir, ".js")


def asset_hash(frontend_dir: Path, rel: str) -> str | None:
    """The content hash the shells put in the URL of ``/assets/<rel>`` (a
    ``js/…`` or ``css/…`` file under ``frontend_dir``), or None when ``rel``
    is not such a file.  A request whose ``?v=`` equals it asks for exactly
    the bytes on disk now, so the answer may be cached for good."""
    if not rel.startswith(("js/", "css/")) or not rel.endswith((".js", ".css")):
        return None
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts) or "\\" in rel:
        return None
    full = os.path.join(str(frontend_dir), *parts)
    if not os.path.isfile(full):
        return None
    return _file_hash(full)


def _import_map_body(versions: dict[str, str]) -> str:
    imports = {f"/assets/js/{rel}": f"/assets/js/{rel}?v={h}" for rel, h in sorted(versions.items())}
    # ``</`` can't end the <script> element early: JSON allows "\/".
    return json.dumps({"imports": imports}, separators=(",", ":")).replace("</", "<\\/")


def _import_map(versions: dict[str, str]) -> str:
    return f'<script type="importmap">{_import_map_body(versions)}</script>'


_map_memo: list = [None, "", ""]                         # [versions key, tag, CSP source]


def import_map(js_dir: Path) -> tuple[str, str]:
    """The shells' import map (every JS file under ``js_dir`` by its hashed
    URL) as a ``<script type="importmap">`` tag, and the CSP source that
    allows that inline script (``'sha256-…'``) — for a page served with a
    ``script-src`` that admits no inline script (the share page,
    ``api/shares.py``).  Made again only when a JS file changed."""
    versions = module_versions(js_dir)
    key = tuple(sorted(versions.items()))
    with _lock:
        if _map_memo[0] == key:
            return _map_memo[1], _map_memo[2]
    body = _import_map_body(versions)
    digest = base64.b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode("ascii")
    tag, src = f'<script type="importmap">{body}</script>', f"'sha256-{digest}'"
    with _lock:
        _map_memo[:] = [key, tag, src]
    return tag, src


def render_shell(html_path: Path, js_dir: Path, css_dir: Path | None = None) -> tuple[bytes, str]:
    """The shell at ``html_path`` with its JS and CSS URLs hashed and the
    import map added, and its ETag.  ``css_dir`` defaults to ``css`` beside
    ``js_dir``.  Re-rendered only when the shell, a JS or a CSS file changed."""
    html_path = Path(html_path)
    versions = module_versions(js_dir)
    css_versions = _dir_versions(Path(js_dir).parent / "css" if css_dir is None else css_dir, ".css")
    st = os.stat(html_path)
    key = (st.st_size, st.st_mtime_ns, tuple(sorted(versions.items())),
           tuple(sorted(css_versions.items())))
    with _lock:
        hit = _rendered.get(str(html_path))
    if hit and hit[0] == key:
        return hit[1], hit[2]
    text = html_path.read_text(encoding="utf-8")

    def _sub(m: re.Match) -> str:
        rel = m.group("rel")
        h = versions.get(rel)
        if h is None:                      # not a file we serve: leave it as written
            return m.group(0)
        q = m.group("q")
        return f"{q}/assets/js/{rel}?v={h}{q}"

    def _sub_css(m: re.Match) -> str:
        rel = m.group("rel")
        h = css_versions.get(rel)
        if h is None:                      # not a file we serve: leave it as written
            return m.group(0)
        q = m.group("q")
        return f"{q}/assets/css/{rel}?v={h}{q}"

    text = _JS_URL_RE.sub(_sub, text)
    text = _CSS_URL_RE.sub(_sub_css, text)
    tag = _import_map(versions)
    first = _FIRST_MODULE_RE.search(text) or _HEAD_END_RE.search(text)
    at = first.start() if first else 0
    text = text[:at] + tag + "\n  " + text[at:]
    body = text.encode("utf-8")
    etag = f'"{_hash_bytes(body)}"'
    with _lock:
        _rendered[str(html_path)] = (key, body, etag)
    return body, etag


def shell_etag(if_none_match: str | None, etag: str) -> bool:
    """True when ``If-None-Match`` names ``etag`` (the browser's copy is current)."""
    if not if_none_match:
        return False
    tags = [t.strip() for t in if_none_match.split(",")]
    bare = etag.strip('"')
    return any(t == "*" or t.removeprefix("W/").strip('"') == bare for t in tags)
