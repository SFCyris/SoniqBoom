# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A share link's look (UX5 E12): Retro hi-fi — the default, every link made
before there was a choice, every link a Subsonic app makes — or Modern,
chosen per link (``look`` on POST / PATCH /api/shares), stored in the record
(``shares.json``, version 1: an optional field) and served by the page and
the embed (``<html data-ui-style-fixed>``, the look's stylesheets).  Access
rules don't change with the look.  css/share-modern.css carries the
desktop's Modern tokens (css/app.css) — kept equal here.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from soniqboom.core import shares as shares_core

from test_share_links import PW, _make, _rest, env  # noqa: F401 — env is a fixture

FE = Path(__file__).resolve().parent.parent / "soniqboom" / "frontend"


def _look_of(html: str) -> dict:
    m = re.search(r"<html [^>]*>", html)
    assert m, html[:300]
    tag = m.group(0)
    return {
        "fixed": re.search(r'data-ui-style-fixed="([^"]*)"', tag).group(1),
        "style": re.search(r'data-ui-style="([^"]*)"', tag).group(1),
        "cls": re.search(r'class="([^"]*)"', tag).group(1),
        "scheme": re.search(r'<meta name="color-scheme" content="([^"]*)">', html).group(1),
        "css": re.findall(r'<link rel="stylesheet" href="/assets/(css/[^"?]+)\?v=[0-9a-f]+">', html),
    }


def test_default_is_retro_page_and_embed(env):
    j, tok = _make(env)
    assert j["look"] == "retro"
    assert shares_core.get_share_store().get(j["id"])["look"] == "retro"
    for path, mode in ((f"/s/{tok}", "sb-share-page"), (f"/s/{tok}/embed", "sb-share-embed")):
        r = env.anon.get(path)
        assert r.status_code == 200, path
        assert not re.search(r"__SB_[A-Z_]+__", r.text)
        lk = _look_of(r.text)
        assert lk["fixed"] == lk["style"] == "retro"
        assert lk["cls"].split() == [mode, "sb-share-retro"]
        assert lk["scheme"] == "dark"
        assert lk["css"] == ["css/np-medium.css", "css/share.css"]


def test_modern_link_serves_the_modern_page_and_embed(env):
    j, tok = _make(env, look="modern", items=["trkAAAA1111", "trkBBBB2222"])
    assert j["look"] == "modern"
    for path, mode in ((f"/s/{tok}", "sb-share-page"), (f"/s/{tok}/embed", "sb-share-embed")):
        r = env.anon.get(path)
        assert r.status_code == 200, path
        assert not re.search(r"__SB_[A-Z_]+__", r.text)
        lk = _look_of(r.text)
        assert lk["fixed"] == lk["style"] == "modern"
        assert lk["cls"].split() == [mode, "sb-share-modern"]
        assert lk["scheme"] == "light dark"
        assert lk["css"] == ["css/share-modern.css"]           # (no medium drawing)
    # the stylesheet is served, and the page's script is the same module
    assert env.anon.get("/assets/css/share-modern.css").status_code == 200
    retro_j, retro_tok = _make(env)
    js = lambda t: re.search(r'src="(/assets/js/share/share_page\.js\?v=[0-9a-f]+)"',  # noqa: E731
                             env.anon.get(f"/s/{t}").text).group(1)
    assert js(tok) == js(retro_tok)
    # the list shows it
    mine = env.as_editor.get("/api/shares").json()["shares"]
    assert {s["id"]: s["look"] for s in mine} == {j["id"]: "modern", retro_j["id"]: "retro"}
    every = env.as_admin.get("/api/shares?all=1").json()["shares"]
    assert {s["id"]: s["look"] for s in every}[j["id"]] == "modern"


def test_oembed_is_the_same_for_both_looks(env):
    out = {}
    for look in ("retro", "modern"):
        for items in (["trkAAAA1111"], ["trkAAAA1111", "trkBBBB2222"]):
            _j, tok = _make(env, look=look, items=items)
            o = env.anon.get(f"/s/{tok}/oembed").json()
            assert o["html"].count(f"/s/{tok}/embed") == 1
            out[(look, len(items))] = (o["width"], o["height"], o["type"])
    assert out[("retro", 1)] == out[("modern", 1)] == (560, 176, "rich")
    assert out[("retro", 2)] == out[("modern", 2)] == (560, 340, "rich")


def test_unknown_look_is_refused_and_nothing_is_made(env):
    before = len(shares_core.get_share_store().list_all())
    for bad in ("neon", "", "RETRO", 1, None, ["modern"]):
        r = env.as_editor.post("/api/shares", json={"items": ["trkAAAA1111"], "look": bad})
        assert r.status_code == 422, (bad, r.status_code)
    assert len(shares_core.get_share_store().list_all()) == before
    j, _tok = _make(env)
    r = env.as_editor.patch(f"/api/shares/{j['id']}", json={"look": "neon"})
    assert r.status_code == 422
    assert shares_core.get_share_store().get(j["id"])["look"] == "retro"


def test_patch_changes_the_look_access_unchanged(env):
    j, tok = _make(env)
    # another edit account, a reader and a visitor can't change it
    other = env.us.create(username="othereditor", password=PW, role="edit")
    assert env.session(other).patch(f"/api/shares/{j['id']}", json={"look": "modern"}).status_code == 404
    assert env.as_reader.patch(f"/api/shares/{j['id']}", json={"look": "modern"}).status_code in (403, 404)
    assert env.anon.patch(f"/api/shares/{j['id']}", json={"look": "modern"}).status_code in (401, 403)
    assert _look_of(env.anon.get(f"/s/{tok}").text)["fixed"] == "retro"
    # the owner can; an admin can
    r = env.as_editor.patch(f"/api/shares/{j['id']}", json={"look": "modern"})
    assert r.status_code == 200 and r.json()["look"] == "modern"
    assert _look_of(env.anon.get(f"/s/{tok}").text)["fixed"] == "modern"
    assert _look_of(env.anon.get(f"/s/{tok}/embed").text)["fixed"] == "modern"
    r = env.as_admin.patch(f"/api/shares/{j['id']}", json={"look": "retro"})
    assert r.status_code == 200 and r.json()["look"] == "retro"
    # a PATCH without look keeps it
    env.as_editor.patch(f"/api/shares/{j['id']}", json={"look": "modern"})
    env.as_editor.patch(f"/api/shares/{j['id']}", json={"description": "new note"})
    assert shares_core.get_share_store().get(j["id"])["look"] == "modern"


def test_sharing_off_or_revoked_the_modern_page_is_gone_too(env):
    j, tok = _make(env, look="modern")
    env.on = False
    for path in (f"/s/{tok}", f"/s/{tok}/embed", f"/s/{tok}/data", f"/s/{tok}/oembed"):
        assert env.anon.get(path).status_code == 404, path
    env.on = True
    assert env.as_editor.delete(f"/api/shares/{j['id']}").status_code == 200
    assert env.anon.get(f"/s/{tok}").status_code == 404


def test_older_records_without_a_look_are_retro(env, monkeypatch):
    j1, tok1 = _make(env, look="modern")
    j2, tok2 = _make(env, look="modern")
    store = shares_core.get_share_store()
    store.flush()
    path = store.path
    doc = json.loads(path.read_text())
    assert doc["version"] == 1
    for r in doc["shares"]:
        if r["id"] == j1["id"]:
            del r["look"]                        # (a record from before the choice)
        else:
            r["look"] = "neon"                   # (a value this server doesn't know)
    path.write_text(json.dumps(doc))
    # a fresh process reads the file
    monkeypatch.setattr(shares_core, "_instance", None)
    fresh = shares_core.get_share_store()
    assert fresh is not store
    assert fresh.get(j1["id"])["look"] == "retro"
    assert fresh.get(j2["id"])["look"] == "retro"
    for tok in (tok1, tok2):
        assert _look_of(env.anon.get(f"/s/{tok}").text)["fixed"] == "retro"
    # the next write keeps every record, now with its look; the version stays 1
    _make(env, look="modern")
    doc = json.loads(path.read_text())
    assert doc["version"] == 1
    looks = {r["id"]: r.get("look") for r in doc["shares"]}
    assert looks[j1["id"]] == "retro" and looks[j2["id"]] == "retro"


def test_subsonic_made_links_are_retro(env):
    from soniqboom.core.users import get_user_store
    get_user_store().check_cached_password = lambda u, p: get_user_store().get_by_username(u) \
        if p == PW else None
    r = _rest(env, "createShare", id="trkAAAA1111").json()["subsonic-response"]
    assert r["status"] == "ok", r
    sh = r["shares"]["share"][0]
    assert shares_core.get_share_store().get(sh["id"])["look"] == "retro"
    tok = sh["url"].rsplit("/", 1)[1]
    assert _look_of(env.anon.get(f"/s/{tok}").text)["fixed"] == "retro"
    # updateShare keeps the look
    env.as_editor.patch(f"/api/shares/{sh['id']}", json={"look": "modern"})
    assert _rest(env, "updateShare", id=sh["id"], description="x").json()["subsonic-response"]["status"] == "ok"
    assert shares_core.get_share_store().get(sh["id"])["look"] == "modern"


def test_clean_look():
    assert shares_core.DEFAULT_LOOK == "retro"
    assert shares_core.LOOKS == ("retro", "modern")
    for v, want in (("modern", "modern"), ("retro", "retro"), (None, "retro"), ("", "retro"),
                    ("Modern", "retro"), (1, "retro"), (["modern"], "retro")):
        assert shares_core.clean_look(v) == want, v


# ── css/share-modern.css carries the desktop's Modern tokens ───────────────

_TOKEN_RE = re.compile(r"(--[a-z0-9-]+):\s*([^;]+);")


def _block(css: str, selector_re: str) -> dict:
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    m = re.search(selector_re + r"\s*\{(.*?)\n\s*\}", css, flags=re.S)
    assert m, selector_re
    return {k: v.strip() for k, v in _TOKEN_RE.findall(m.group(1))}


def test_modern_share_tokens_match_the_desktop():
    app = (FE / "css" / "app.css").read_text()
    share = (FE / "css" / "share-modern.css").read_text()
    app_dark = _block(app, r"\n:root")
    app_light = _block(app, r':root\[data-theme="light"\]')
    mine_dark = _block(share, r"\n:root")
    mine_light = _block(share, r"@media \(prefers-color-scheme: light\) \{\s*:root")
    own = {"--sh-accent-text", "--sh-rail", "--danger"}
    shared_dark = {k: v for k, v in mine_dark.items() if k not in own}
    shared_light = {k: v for k, v in mine_light.items() if k not in own}
    assert len(shared_dark) >= 15 and len(shared_light) >= 10
    for k, v in shared_dark.items():
        assert app_dark.get(k) == v, (k, v, app_dark.get(k))
    for k, v in shared_light.items():
        assert app_light.get(k) == v, (k, v, app_light.get(k))
    assert mine_dark["--danger"] == app_dark["--danger"]


def _media(css: str, query: str) -> str:
    """The bodies of every ``@media <query> { … }`` block, joined."""
    out = []
    for m in re.finditer(r"@media " + re.escape(query) + r"\s*\{", css):
        depth, i = 1, m.end()
        while depth:
            depth += {"{": 1, "}": -1}.get(css[i], 0)
            i += 1
        out.append(css[m.end():i - 1])
    return "\n".join(out)


def test_narrow_embeds_keep_their_keys_in_the_frame():
    """oEmbed hands out 200–560 px.  Measured in Chromium, WebKit and Firefox
    (every key inside the frame and hit-testable, no scrolling, the list
    above the bottom): Download drops its label from 360 px down (its name
    stays in aria-label), the cover / medium goes below 260 / from 300 px,
    and no look turns the embed into a column (that pushed the keys out of
    the frame)."""
    for name in ("share.css", "share-modern.css"):
        css = (FE / "css" / name).read_text()
        narrow = _media(css, "(max-width: 360px)")
        assert re.search(r"html\.sb-share-embed \.sh-dl \{[^}]*font-size: 0;", narrow), name
        assert re.search(r'html\.sb-share-embed \.sh-dl::before \{ content: "\\2193";', narrow), name
        gone = _media(css, "(max-width: 300px)") + _media(css, "(max-width: 260px)")
        assert re.search(r"html\.sb-share-embed \.sh-medium \{ display: none; \}", gone), name
        assert not re.search(r"html\.sb-share-embed \.sh-top \{[^}]*flex-direction: column", css), name
    retro = (FE / "css" / "share.css").read_text()
    # (Retro: the embed's list keeps its dark ground on a light host page)
    assert re.search(r"html\.sb-share-embed \.sh:has\(\.sh-list\) \{ background: #101113;", retro)
    page = (FE / "js" / "share" / "share_page.js").read_text()
    assert "dl.setAttribute('aria-label', `Download ${it.title}`)" in page


def test_modern_light_focus_ring_is_the_desktops_dark_one():
    css = (FE / "css" / "share-modern.css").read_text()
    assert re.search(r":focus-visible \{ outline-color: #1a1d22; \}", _media(css, "(prefers-color-scheme: light)"))


def test_footer_names_soniqboom_as_a_link_to_the_project():
    """The share page's "Played by SoniqBoom" links SoniqBoom to the GitHub
    project, in a new tab without an opener, styled in both looks."""
    page = (FE / "js" / "share" / "share_page.js").read_text()
    assert "export const PROJECT_URL = 'https://github.com/SFCyris/SoniqBoom';" in page
    assert "el('a', 'sh-home', 'SoniqBoom')" in page
    assert "home.href = PROJECT_URL;" in page
    assert "home.rel = 'noopener noreferrer';" in page
    assert "foot.append(el('p', null, 'Played by SoniqBoom'))" not in page
    for name in ("share.css", "share-modern.css"):
        css = (FE / "css" / name).read_text()
        assert re.search(r"\.sh-foot \.sh-home \{[^}]*text-decoration: underline", css), name
