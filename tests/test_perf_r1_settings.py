# SPDX-FileCopyrightText: 2026 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Settings panel's markup out of the page's DOM until Settings opens, and
Settings › System's save-as-you-go rows (review R1, P7 + U6).

* ``#admin-panel`` (~125 KB, ~1,050 elements) waits in
  ``<template id="admin-panel-tpl">``; app.js ``loadAdmin()`` clones it into
  place before it imports admin.js.  The page's live DOM at load is measured
  in browsers at 1,129 elements against 2,180 before; here the budget is a
  ratio of the parsed markup, so it holds however index.html grows.
* Nothing that runs before Settings opens may look up an element of the
  template (it would get ``null``): only admin.js, and the modules only it
  imports, may.
* The confirm and alias dialogs stay outside the template — admin.js opens the
  confirm on its own (playlist delete, DLNA toggle, ffmpeg download).
* Every control in Settings › System's settings grids has a save path in
  admin.js ``_SYSTEM_ROWS`` (there is no Save button to fall back on).
"""
from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

FRONTEND = Path(__file__).resolve().parent.parent / "soniqboom" / "frontend"
JS = FRONTEND / "js"
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
        "meta", "source", "track", "wbr", "param"}
# Modules only admin.js imports (they load after the panel is in place).
ADMIN_ONLY = {"admin.js", "viz/scanflow.js", "viz/cachecascade.js", "viz/ftplanes.js"}


class _Walk(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, str]] = []
        self.total = 0
        self.in_tpl = 0
        self.tpl_ids: set[str] = set()
        self.where: dict[str, list[str]] = {}       # id → ancestor ids

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        el_id = a.get("id") or ""
        self.total += 1
        inside = any(t == "template" for t, _ in self.stack)
        if inside:
            self.in_tpl += 1
            if el_id:
                self.tpl_ids.add(el_id)
        if el_id:
            self.where[el_id] = [i for _, i in self.stack if i]
        if tag not in VOID:
            self.stack.append((tag, el_id))

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                return


def _index() -> _Walk:
    w = _Walk()
    w.feed((FRONTEND / "index.html").read_text(encoding="utf-8"))
    return w


def test_the_settings_panel_waits_in_a_template_inside_the_overlay():
    w = _index()
    assert w.where["admin-panel"][-2:] == ["admin-overlay", "admin-panel-tpl"], w.where["admin-panel"]
    for dlg in ("confirm-dialog", "admin-alias-dialog"):
        assert "admin-panel-tpl" not in w.where[dlg], f"#{dlg} must stay in the page (admin.js opens it alone)"
        assert w.where[dlg][-1] == "admin-overlay"


def test_most_of_the_page_markup_is_out_of_the_dom_at_load():
    w = _index()
    live = w.total - w.in_tpl
    # 2.3.3: the whole panel was live (≈2,180 elements in the browser, 1,129 now).
    assert w.in_tpl > 900, w.in_tpl
    assert live < 0.6 * w.total, (live, w.total)


def test_load_admin_mounts_the_panel_before_importing_admin_js():
    app = (JS / "app.js").read_text(encoding="utf-8")
    # (_lazy calls ``before`` — the mount — ahead of every import attempt)
    assert re.search(r"loadAdmin = lazyModule\('\./admin\.js', \{\s*pick: m => m\.Admin, before: _mountAdminPanel", app)
    lazy = (JS / "lazy_load.js").read_text(encoding="utf-8")
    assert re.search(r"before\?\.\(\);\s*const url", lazy)        # mounted before every import try
    assert "getElementById('admin-panel-tpl')" in app
    # (and no other path imports admin.js)
    others = [p for p in JS.rglob("*.js") if p.name != "admin.js"
              and re.search(r"""import\(\s*['"]\./admin\.js|from\s+['"]\./admin\.js|lazyModule\(\s*['"]\./admin\.js""",
                            p.read_text(encoding="utf-8"))]
    assert [p.name for p in others] == ["app.js"], others


# (app.js _mountAdminPanel: "is the panel in place yet?" — null is the answer it wants)
_ALLOWED = {("app.js", "admin-panel")}


def test_no_early_module_looks_up_an_element_of_the_template():
    ids = _index().tpl_ids
    bad = []
    for p in JS.rglob("*.js"):
        rel = p.relative_to(JS).as_posix()
        if rel in ADMIN_ONLY or rel.startswith("vendor/"):
            continue
        src = p.read_text(encoding="utf-8")
        for m in re.finditer(r"""getElementById\(\s*['"]([\w-]+)['"]|['"]#([\w-]+)""", src):
            el_id = m.group(1) or m.group(2)
            if el_id in ids and (rel, el_id) not in _ALLOWED:
                bad.append(f"{rel}: #{el_id}")
    assert bad == [], "looked up before Settings opens (null then): " + ", ".join(bad)


def test_every_system_setting_row_has_a_save_path():
    html = (FRONTEND / "index.html").read_text(encoding="utf-8")
    admin = (JS / "admin.js").read_text(encoding="utf-8")
    assert "btn-save-settings" not in html and "btn-save-settings" not in admin
    start = html.index('id="tab-system"')
    end = html.index('id="services-section"', start)
    system = html[start:end]
    controls = set(re.findall(r'<(?:input|select|textarea)\b[^>]*\bid="([\w-]+)"', system))
    rows_src = admin[admin.index("const _SYSTEM_ROWS = {"):]
    rows_src = rows_src[:rows_src.index("\n};")]
    rows = set(re.findall(r"^  '([\w-]+)':", rows_src, re.M))
    assert len(controls) >= 25, controls
    assert controls - rows == set(), f"no save path: {sorted(controls - rows)}"
    assert rows - controls == set(), f"stale rows: {sorted(rows - controls)}"
    # A server row's PUT goes through the one-at-a-time chain.
    assert "function _putSettings(body)" in admin and "_sysPut.then(" in admin
    # close() saves a field still being edited, and the panel is a modal dialog.
    close_src = admin[admin.index("function close() {"):]
    assert "_flushSystemRows();" in close_src[:400]
    assert "_adminTrapRelease = trapFocus(adminPanel)" in admin
    assert re.search(r'id="admin-panel"[^>]*role="dialog"[^>]*aria-modal="true"[^>]*aria-labelledby="admin-panel-title"', html)
