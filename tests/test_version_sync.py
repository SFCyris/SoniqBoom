# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The version strings a release bump must change together.

The README's release badge is a static shields.io badge: a live one
(``/github/v/release``) answers too slowly for GitHub's image proxy, which
gives up after about 4 s and shows the badge's alt text.  So the badge names
the version itself and must follow every bump.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _package_version() -> str:
    text = (ROOT / "soniqboom" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'^__version__\s*=\s*"([^"]+)"', text, re.M)
    assert m, "no __version__ in soniqboom/__init__.py"
    return m.group(1)


def test_pyproject_matches_the_package_version():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r'^version\s*=\s*"([^"]+)"', text, re.M)
    assert m, "no version in pyproject.toml"
    assert m.group(1) == _package_version()


def test_readme_release_badge_names_the_package_version():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    badges = re.findall(r"img\.shields\.io/badge/release-v([0-9][^-\"]*)-", text)
    assert badges, "the README has no static release badge"
    assert badges == [_package_version()] * len(badges)
    # a live GitHub release badge times out behind GitHub's image proxy
    assert "img.shields.io/github/v/release" not in text
