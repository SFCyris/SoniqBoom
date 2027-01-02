# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Runs the voice mixer, Voices tab and multi-SID meter tests (``tests/js/``)
under Node: the mixer's audio and scope data (voices/mixer.js), the Track Info
panel's Voices tab (voices/voices_tab.js — reads that land together attach
the mixer once) and a 2SID / 3SID tune's per-voice meter (vu/vumr.js).

One test per suite so a failure names it.  Skipped when Node is not
installed, or when every test of a suite skipped itself (voices_tab.test.mjs
needs Node 22.15 or later).
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")


def _count(out: str, what: str) -> int:
    m = re.search(rf"^\S*\s*{what} (\d+)\s*$", out, re.M)     # (node's "ℹ tests 5" summary)
    return int(m.group(1)) if m else -1


def _run_node_suite(name: str) -> None:
    proc = subprocess.run(
        [NODE, "--test", str(ROOT / "tests" / "js" / name)],
        cwd=ROOT, capture_output=True, text=True, timeout=300,
    )
    assert proc.returncode == 0, proc.stdout[-6000:] + proc.stderr[-2000:]
    tests, skipped = _count(proc.stdout, "tests"), _count(proc.stdout, "skipped")
    assert tests > 0, "no tests ran:\n" + proc.stdout[-3000:]
    if skipped == tests:
        # (voices_tab.test.mjs needs node:module registerHooks — Node 22.15
        # or later; Debian 13's packaged Node is 20.19)
        pytest.skip(f"{name}: every test skipped on this Node (it needs Node 22.15 or later)")


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_voices_mixer():
    _run_node_suite("voices_mixer.test.mjs")


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_voices_tab():
    _run_node_suite("voices_tab.test.mjs")


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_multisid_meter():
    _run_node_suite("multisid_meter.test.mjs")
