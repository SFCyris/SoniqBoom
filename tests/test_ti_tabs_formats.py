# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Track Info's tabs agree with the server for EVERY format it knows.

For each extension in ``core.metadata.FORMAT_NAMES``, the web client's rule
(``frontend/js/ti_tabs.js``, run in node) must match the server's:

* Lyrics  ⇔ ``core.retro.lyrics_lookup_ok`` (regular audio, Standard MIDI);
* Scene   ⇔ retro and not the MIDI family (the scene lookup's own gate);
* Voices  ⇔ ``api.voices._voice_family`` (the mixer that plays the tune).

A uade module carries the genre "Amiga, Module" (the scan stamps it), as the
client sees it.  Skipped where node isn't installed.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
_JS = ("(async () => { const { tiTabs } = await import(process.argv[1]);"
       " const rows = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
       " console.log(JSON.stringify(rows.map((r) => tiTabs({ format: r.format, genre: r.genre })))); })()")


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_every_format_gets_the_tabs_the_server_agrees_with():
    from soniqboom.api import voices
    from soniqboom.core import metadata as md
    from soniqboom.core import retro

    rows, server = [], []
    for ext, name in sorted(md.FORMAT_NAMES.items()):
        uade = ((name not in retro.RETRO_FORMATS and name in retro._uade_retro_formats())
                or ext in md._UADE_SUFFIX_EXTS)
        genre = ["Amiga", "Module"] if uade else []
        rows.append({"ext": ext, "format": name, "genre": genre})
        t = types.SimpleNamespace(format=name, path=f"/x/tune{ext}", genre=genre)
        server.append({
            "lyrics": retro.lyrics_lookup_ok(name),
            "scene": retro.is_retro_format(name) and retro.chip_family(name) != "midi",
            "voices": voices._voice_family(t) is not None,
        })
    proc = subprocess.run([NODE, "--input-type=commonjs", "-e", _JS,
                           str(ROOT / "soniqboom/frontend/js/ti_tabs.js")],
                          input=json.dumps(rows), capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    client = json.loads(proc.stdout)
    assert len(client) == len(rows) > 400
    bad = [(r["ext"], r["format"], k, s[k], c[k])
           for r, s, c in zip(rows, server, client) for k in ("lyrics", "scene", "voices")
           if s[k] != c[k]]
    assert bad == [], f"{len(bad)} disagreements, first: {bad[:10]}"


def test_the_server_lyrics_rule():
    from soniqboom.core.retro import lyrics_lookup_ok
    for fmt in ("MP3", "FLAC", "AAC", "MIDI", "RIFF MIDI", None, ""):
        assert lyrics_lookup_ok(fmt), fmt
    for fmt in ("Creative Music", "GBS", "NSF", "SID", "ProTracker", "XMIDI", "DMX MUS", "SNDH"):
        assert not lyrics_lookup_ok(fmt), fmt
