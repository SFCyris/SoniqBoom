# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Type column's short badge names (frontend js/format_short.js) are the
formats' own short names from the code — and every format name the scanner can
store that is too long for the column has one."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from soniqboom.core import catalogue
from soniqboom.core import metadata as md
from soniqboom.core import uade_formats as uf

_JS = Path(__file__).resolve().parents[1] / "soniqboom" / "frontend" / "js" / "format_short.js"


def _table() -> tuple[dict[str, str], int]:
    """FORMAT_SHORT, and the length past which every name must be listed."""
    src = _JS.read_text(encoding="utf-8")
    body = src[src.index("export const FORMAT_SHORT = {"):]
    body = body[:body.index("\n};")]
    table = {}
    for m in re.finditer(r"""^\s+(?:'([^']*)'|"([^"]*)"):\s*'([A-Z0-9]+)',$""", body, re.M):
        table[m.group(1) if m.group(1) is not None else m.group(2)] = m.group(3)
    return table, 10


def _uade_names() -> set[str]:
    return {uf.display_name(p) for p in set(uf.player_map().values())} | set(uf._FRIENDLY.values())


def test_the_short_names_are_suffix_like():
    table, _full_max = _table()
    assert len(table) > 50
    for name, short in table.items():
        assert len(short) < len(name), name
        assert re.fullmatch(r"[A-Z0-9]{1,6}", short), (name, short)


def test_every_long_name_of_the_scanners_own_tables_has_its_suffix():
    table, full_max = _table()
    uade = _uade_names()
    names = {n for n in md.FORMAT_NAMES.values() if n not in uade}
    names |= {n for n, _t in md.ZX_FORMATS.values()}
    names |= set(md._OPENMPT_OPTIONAL.values()) | set(md.GAME_MIDI_FORMATS.values())
    names |= {md.GOATTRACKER_FORMAT, md.FAMITRACKER_FORMAT, md.DEFLEMASK_FORMAT, md.FURNACE_FORMAT,
              md.SAWTEETH_FORMAT, md.DMX_MUS_FORMAT, *catalogue.PACKAGE_FORMATS}
    missing = sorted(n for n in names if len(n) > full_max and n not in table)
    assert not missing, missing
    # the short name is one of the name's own suffixes (or its head word: "DSF (Dreamcast)")
    by_name: dict[str, set[str]] = {}
    for ext, n in md.FORMAT_NAMES.items():
        by_name.setdefault(n, set()).add(ext.lstrip(".").upper())
    for ext, (n, _t) in md.ZX_FORMATS.items():
        by_name.setdefault(n, set()).add(ext.lstrip(".").upper())
    # (a suffix another engine owns, the format told by content: DeFy AdLib Tracker .dtm …)
    for ext, n in md.ADLIB_SHARED_FORMATS.items():
        by_name.setdefault(n, set()).add(ext.lstrip(".").upper())
    for n in names & set(table):
        head = re.fullmatch(r"([A-Za-z0-9]{2,6}) \(.+\)", n)
        own = by_name.get(n, set()) | ({head.group(1).upper()} if head else set())
        if own:
            assert table[n] in own, (n, table[n], sorted(own))


def test_the_names_from_elsewhere():
    """Aminet's .mpg uploads and uade's play-time name for Art And Magic."""
    from soniqboom.core import online_aminet
    src = Path(online_aminet.__file__).read_text(encoding="utf-8")
    assert '"format": "MPEG audio"' in src and ".mpg" in src
    table, _ = _table()
    assert table["MPEG audio"] == "MPG"
    assert table["Art&Magic"] == table["Art And Magic"] == "AAM"


def test_uade_names_have_an_eagleplayer_prefix_where_the_conf_is_installed():
    table, full_max = _table()
    if uf.conf_path() is None:
        pytest.skip("uade's eagleplayer.conf is not installed here")
    prefixes: dict[str, set[str]] = {}
    for tok, player in uf.player_map().items():
        prefixes.setdefault(uf.display_name(player), set()).add(tok.upper())
    for player, name in uf._FRIENDLY.items():
        for tok, p in uf.player_map().items():
            if p == player:
                prefixes.setdefault(name, set()).add(tok.upper())
    long_names = [n for n in prefixes if len(n) > full_max]
    covered = [n for n in long_names if n in table]
    # (a newer uade may add a player: most, not all, must be listed)
    assert len(covered) >= 0.9 * len(long_names), sorted(set(long_names) - set(covered))
    for n in covered:
        own = prefixes[n] | {e.lstrip(".").upper() for e, nn in md.FORMAT_NAMES.items() if nn == n}
        assert table[n] in own, (n, table[n], sorted(own))


def test_a_name_with_several_suffixes_lists_its_own():
    """FORMAT_SUFFIXES: a file shows its own suffix or prefix ("x.st1" → ST1)."""
    src = _JS.read_text(encoding="utf-8")
    body = src[src.index("export const FORMAT_SUFFIXES = {"):]
    body = body[:body.index("\n};")]
    listed = {}
    for m in re.finditer(r"""^\s+(?:'([^']*)'|"([^"]*)"):\s*\[([^\]]*)\],$""", body, re.M):
        listed[m.group(1) if m.group(1) is not None else m.group(2)] = re.findall(r"'([A-Z0-9]+)'", m.group(3))
    assert len(listed) > 20
    own: dict[str, set[str]] = {}
    for ext, n in md.FORMAT_NAMES.items():
        own.setdefault(n, set()).add(ext.lstrip(".").upper())
    for ext, (n, _t) in md.ZX_FORMATS.items():
        own.setdefault(n, set()).add(ext.lstrip(".").upper())
    for ext, n in md.ADLIB_SHARED_FORMATS.items():
        own.setdefault(n, set()).add(ext.lstrip(".").upper())
    table, _ = _table()
    for name, toks in listed.items():
        assert len(toks) > 1 and table[name] in toks, name
        assert set(toks) <= own[name], (name, sorted(set(toks) - own[name]))
    assert listed["Sound Tracker"] == ["STC", "ST1"]
