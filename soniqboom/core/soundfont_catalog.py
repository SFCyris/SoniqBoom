# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The SoundFonts SoniqBoom offers to download (Settings → Renderers →
Soundfonts lists the same ones — ``frontend/js/admin.js`` ``KNOWN_SOUNDFONTS``,
kept in step by ``tests/test_first_start_downloads.py``), each under its own
licence, fetched from its own site — none is bundled.  A new Docker
deployment downloads the ones the server can (``downloadable``) at its first start (``core/setup_requests``,
``SONIQBOOM_SOUNDFONTS``); ``soniqboom soundfonts add|remove`` at any time.

Keys are the short names the setup requests and the CLI use; ``name`` is the
file in the SoundFonts folder; an entry with ``page`` and no ``url`` is one
only a browser can get (Settings links to it)."""
from __future__ import annotations

CATALOG: "dict[str, dict]" = {
    "generaluser": {"name": "GeneralUser_GS.sf2", "label": "GeneralUser GS", "size": "30 MB",
                    "url": "https://www.dropbox.com/s/4x27l49kxcwamp5/GeneralUser_GS_v1.471.sf2?dl=1",
                    "license": "Free (attribution)"},
    "fluidr3": {"name": "FluidR3_GM.sf2", "label": "FluidR3 GM", "size": "148 MB",
                "url": "https://sourceforge.net/projects/pianobooster/files/pianobooster/1.0.0/FluidR3_GM.sf2/download",
                "license": "MIT"},
    "musescore": {"name": "MuseScore_General.sf2", "label": "MuseScore General", "size": "216 MB",
                  "url": "https://ftp.osuosl.org/pub/musescore/soundfont/MuseScore_General/MuseScore_General.sf2",
                  "license": "MIT"},
    # Entries with ``page`` and no ``url``: only a browser can get them
    # (Settings links to the page; Upload adds the file) — never downloaded by
    # the server.  Timbres of Heaven: archive.org's direct .sf2 is Vorbis-packed
    # ("sfpk"), which FluidSynth refuses; its author publishes .7z archives.
    # SC-55, Salamander: musical-artifacts.com's bot check (403); Salamander's
    # FreePats SF2 is 1.27 GB.
    "timbres": {"name": "Timbres_of_Heaven.sf2", "label": "Timbres of Heaven", "size": "a 299 MB .7z",
                "page": "https://midkar.com/SoundFonts/TOH.html", "license": "Free"},
    # (MuseScore 1.3's, as the pretty-midi project ships it: musical-artifacts.com
    # answers a server's download with a bot check — 403)
    "timgm6mb": {"name": "TimGM6mb.sf2", "label": "TimGM6mb", "size": "6 MB",
                 "url": "https://raw.githubusercontent.com/craffel/pretty-midi/main/pretty_midi/TimGM6mb.sf2",
                 "license": "GPL"},
    "sc55": {"name": "SC-55.sf2", "label": "Roland SC-55 (Patch95)", "size": "32 MB",
             "page": "https://musical-artifacts.com/artifacts/2986",
             "license": "Free (non-commercial)"},
    "salamander": {"name": "Salamander_Grand_Piano.sf2", "label": "Salamander Grand Piano",
                   "size": "120 MB", "page": "https://musical-artifacts.com/artifacts/1281",
                   "license": "CC-BY"},
}


def downloadable() -> "dict[str, dict]":
    """The SoundFonts the server can download itself (the others: ``page``)."""
    return {k: e for k, e in CATALOG.items() if e.get("url")}
