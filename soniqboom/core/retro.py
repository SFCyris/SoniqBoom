# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Retro / chip / tracker format taxonomy for retro-aware similarity.

Retro music (SID, tracker modules, console chip rips, AdLib/OPL, Amiga custom
players, MIDI) is a different universe from modern recorded audio: it barely
shares genre tags, its "bpm"/"year" are unreliable, and its perceived similarity
runs along composer / sound-chip / replayer / sample-set lineage — as the
canonical archives organise it (Modland = format→author, Demozoo/AMP =
composer + scene-group + platform).  This module gives the similarity engine:

  * ``is_retro_format`` — the segregation gate (retro seeds match retro only)
  * ``chip_family``     — the "same sound chip" axis (SID ≠ Paula ≠ 2A03 ≠ SPC …)
  * ``instrument_tokens`` — normalised sample/instrument names for the tracker
    lineage signal (shared samples / a composer's copied signature block reveal
    the same hands / scene / sample library)

Format NAMES mirror the frontend taxonomy (frontend/js/utils.js) so client and
server agree; SID and MIDI are added (they aren't in the frontend chip sets).
"""
from __future__ import annotations

import re as _re

# ── Format-name → chip family ────────────────────────────────────────────────
# Sample-based trackers (Amiga/PC): one sonic family — PCM samples via Paula/SB.
_TRACKER = {
    "ProTracker", "ScreamTracker 3", "ScreamTracker 2", "FastTracker 2",
    "Impulse Tracker", "MultiTracker", "OctaMED", "Composer 669",
    "DigiBooster Pro", "UltraTracker", "Farandole", "ASYLUM/DMP",
    "General DigiMusic", "Imago Orpheus", "Oktalyzer", "SoundFX",
    "Grave Composer", "DSIK", "Face The Music",
    # (libopenmpt, also under other names)
    "Astroidea XMF", "Digital Symphony", "Digital Tracker", "X-Tracker", "DSMI Compact", "Software Visions",
    "Digitrakker", "Unreal Music", "Epic MegaGames MASI", "Galaxy Music System", "MO3",
    "OggMod", "OpenMPT MPTM", "Real Tracker", "STMIK", "Poly Tracker", "ProTracker IFF",
    "ChipTracker",
    # (xmprender: libxmp, and the packed modules core.prowizard converts)
    "Archimedes Tracker", "Coconizer", "FlexTrax", "Funktracker", "Liquid Tracker",
    "Megatracker", "Titanics Player", "STIM", "The Dark Demon", "Eureka Packer",
}
from soniqboom.core import prowizard as _prowizard  # noqa: E402  (pure: no package imports)
_TRACKER |= set(_prowizard.FORMATS)
_AHX = {"AHX", "HivelyTracker"}                       # Amiga synth (not sample)
_ADLIB = {
    "AdLib IMF", "AdLib ROL", "Creative Music", "EdLib", "Reality AdLib",
    "LucasArts AdLib", "Sierra AdLib", "DOSBox OPL", "HSC AdLib", "RIX OPL",
    "AdLib Tracker 2", "AdLib", "Bob's AdLib", "Ken's AdLib", "AMUSIC AdLib",
}
from soniqboom.core import metadata as _md  # noqa: E402
# (the rest of AdPlug's formats, and those whose suffix another engine owns)
_ADLIB |= set(_md._ADLIB_VERIFY_NAMES.values()) | set(_md.ADLIB_SHARED_FORMAT_NAMES)
_ATARI = {"SNDH", "YM", "SC68"}                       # Atari ST YM2149
_PSF = {"PSF", "PSF2", "USF", "GSF", "2SF", "SSF", "DSF (Dreamcast)", "NCSF"}
_SID = {"SID", "GoatTracker", "C64 Sidplayer"}   # (GoatTracker 2 songs play as SID tunes)
_MIDI = {"MIDI", "General MIDI", "RIFF MIDI", *_md.GAME_MIDI_FORMAT_NAMES}
# Distinct single-chip console/computer formats — each its OWN family.
_SINGLE = {
    "NSF": "nes", "NSFe": "nes", "SPC": "snes", "GBS": "gameboy",
    "AY": "ay", "KSS": "ay", "SAP": "pokey", "GYM": "genesis",
    "HES": "pce", "VGM": "vgm", "VGZ": "vgm",
    # zxtune123: S98 FM / PSG register dumps (PC-98, X68000 …), Farbrausch V2
    # (a software synth)
    "S98": "s98", "V2M": "v2",
    # mdxrender: Sharp X68000 (YM2151 OPM + MSM6258 ADPCM)
    "MDX": "x68000",
    # Furnace: FamiTracker (NES 2A03 + expansion chips), DefleMask (the chips
    # of several consoles: a family of its own); kssrender: MGSDRV (MSX PSG / FM
    # / SCC, as KSS); sunvoxrender: SunVox (a software synth)
    "FamiTracker": "nes", "DefleMask": "deflemask", "MGSDRV": "ay", "SunVox": "sunvox",
    # sawteethrender: Sawteeth (a software-synth tracker, no chip)
    "Sawteeth": "sawteeth",
    # Furnace's own modules: the chips of many systems (as DefleMask)
    "Furnace": "deflemask",
}
# zxtune123: the ZX Spectrum trackers — the AY-3-8910 ones as AY, the
# beeper / Covox sample players (CHI, STR, DST, SQD, DMM, ET1, PDT) "zxdac",
# TurboFM (two YM2203) "turbofm", the SAM Coupé's SAA1099 (E-Tracker) "saa".
for _e, (_n, _t) in _md.ZX_FORMATS.items():
    _SINGLE[_n] = ("zxdac" if _e in (".chi", ".str", ".dst", ".sqd", ".dmm", ".et1", ".pdt")
                   else "turbofm" if _e in (".tf0", ".tfe", ".tfc", ".tfd")
                   else "saa" if _e == ".cop" else "ay")
del _e, _n, _t


def _build_family() -> dict[str, str]:
    m: dict[str, str] = {}
    for f in _TRACKER:
        m[f] = "tracker"
    for f in _AHX:
        m[f] = "ahx"
    for f in _ADLIB:
        m[f] = "adlib"
    for f in _ATARI:
        m[f] = "atari"
    for f in _PSF:
        m[f] = "psf"
    for f in _SID:
        m[f] = "sid"
    for f in _MIDI:
        m[f] = "midi"
    m.update(_SINGLE)
    return m


_FAMILY = _build_family()
RETRO_FORMATS = frozenset(_FAMILY.keys())

# ── uade / Amiga exotica (Paula) ──────────────────────────────────────────────
# uade renders ~175 exotic Amiga formats, each stored under uade's RUNTIME
# playername ("TFMX Pro", "SoundMon 2.0", "Rob Hubbard", "Jochen Hippel ST", …).
# They're not a clean static family — the runtime playername varies (version
# suffixes, spacing) from uade's conf-derived labels — so we recognise them from
# uade's own label table (``uade_formats.format_labels()``) UNIONed with a
# curated supplement for the runtime variants that table misses.  All map to the
# Paula chip family.  (A durable per-track family marker stamped at scan time
# would be fully robust; this string match is best-effort but covers the classic
# composers + every uade format observed in a large real library.)
_AMIGA_EXOTICA = frozenset({
    "Paul Tonge", "Paul Robotham", "DIGI Booster", "Zound Monitor", "PreTracker",
    "Musicline Editor", "MusiclineEditor", "Protracker and family",
    "ProTracker (packed)", "ArtOfNoise (4ch)", "UFO", "Future Composer",
    "FutureComposer 1.3", "FutureComposer 1.4", "Core Design", "Protracker4",
    "Tronic", "Amiga Custom", "Sonix Music Driver", "Forgotten Worlds Game",
    "Speedy System", "Jochen Hippel", "Jochen Hippel ST", "Hippel-COSO",
    "Sonic Arranger", "Mike Davies", "AMOS", "Ashley Hogg", "Ben Daglish",
    "Benn Daglish", "Ben Daglish SID", "Benn Daglish SID", "David Whittaker", "Rob Hubbard", "TFMX Pro", "SoundMon 2.0",
    "DeltaMusic 2.0", "FredMonitor", "Amiga",
    # Amiga Paula formats whose scanner NAME matches neither uade's runtime label
    # table nor the list above (observed in a real library falling through to
    # non-retro). SIDMon is an AMIGA editor, not C64 SID.
    "JamCracker", "CustomMade", "SIDMon 1.0", "SIDMon 2.0",
    # uade's runtime labels the conf-derived table doesn't hold (Tronic's,
    # Maniacs Of Noise's, SoundMon 2.2's), a Delta Packer module's
    # (``core.deltapacker``), and SoundMon 1.0 modules' (soundmonrender, reached
    # by uade's names; the scan names them so).
    "TronicTracker(?)", "MON", "SoundMon 2.2", "Delta Packer", "SoundMon 1.0",
})

_uade_retro_cache: frozenset[str] | None = None


def _uade_retro_formats() -> frozenset[str]:
    """uade/Amiga-exotica format labels recognised as retro — the curated
    supplement UNIONed with uade's own conf-derived labels (lazy + cached, so a
    missing uade install just yields the curated set; no import-time I/O)."""
    global _uade_retro_cache
    if _uade_retro_cache is None:
        labels = set(_AMIGA_EXOTICA)
        try:
            from soniqboom.core import uade_formats as _uf
            labels |= _uf.format_labels()
        except Exception:                               # noqa: BLE001
            pass
        _uade_retro_cache = frozenset(labels)
    return _uade_retro_cache


def is_retro_format(fmt: str | None) -> bool:
    """True when *fmt* is a chip/tracker/synth/Amiga-exotica format (its own
    similarity universe).  Covers the static families AND uade's Amiga formats
    (TFMX, Hippel, Hubbard, Whittaker, ProWizard …), whose dynamic playernames
    aren't in the static set."""
    return bool(fmt) and (fmt in RETRO_FORMATS or fmt in _uade_retro_formats())


def lyrics_lookup_ok(fmt: str | None, genre=None) -> bool:
    """Whether an online lyrics lookup ("artist + title") makes sense for a
    track of *fmt*: regular audio, and Standard MIDI files (a karaoke file
    carries lyrics).  Chip tunes, trackers, SID, rips, AdLib and game MIDI
    (XMI, DMX MUS, HMI …) have none — a lookup only ever misses, sending tune
    titles to third parties.  A track whose ``genre`` holds both "Amiga" and
    "Module" is a uade module whatever label uade gave it (the scanner stamps
    that genre).  Track Info shows its Lyrics tab by the same rule
    (frontend/js/ti_tabs.js lyricsOffered)."""
    g = genre if isinstance(genre, (list, tuple)) else ()
    if "Amiga" in g and "Module" in g:
        return False
    if not is_retro_format(fmt):
        return True
    return chip_family(fmt) == "midi" and fmt not in _md.GAME_MIDI_FORMAT_NAMES


def chip_family(fmt: str | None) -> str | None:
    """Coarse sound-chip family for *fmt* (``sid``/``tracker``/``paula``/…), or None."""
    if not fmt:
        return None
    fam = _FAMILY.get(fmt)
    if fam is not None:
        return fam
    return "paula" if fmt in _uade_retro_formats() else None


# ── Coarse user-facing family (library "Galaxy" browse-by-family filter) ──────
# Every rule reads ONLY chip_family(fmt) plus a PCM compression check, so the
# /api/library/formats endpoint can label a format from its NAME alone — no
# per-track work.  Buckets: trackers | chiptune | lossless | lossy | other.
# Lossless is decided by metadata._is_lossless_format (the single source of truth
# — covers the DSD quality tiers DSD64/128/256/512, WavPack, TTA — imported
# lazily in coarse_family so this never re-declares/drifts from it).  Every other
# chip_family==None format the scanner can stamp is recorded LOSSY audio.
_LOSSY_NAMES = frozenset({"MP3", "AAC", "Ogg Vorbis", "Opus", "Musepack", "M4A", "WMA", "WMA Pro",
                          "MP2", "MP1", "MPEG audio",      # (Aminet's .mpg uploads)
                          "AC-3", "E-AC-3", "DTS", "DTS-HD HRA"})
# fine chip_family -> coarse family.  Anything chip-ish not listed defaults to
# chiptune (a new console chip should read as chiptune, never leak to "other").
_COARSE_BY_CHIP = {
    "tracker": "trackers",          # classic SAMPLE-based multichannel modules
    "paula": "chiptune",            # Amiga exotica (custom players dominate; real
                                    # Amiga trackers already ride fine="tracker")
    "ahx": "chiptune",              # Amiga synth-trackers (waveform synthesis)
    "adlib": "chiptune",            # AdPlug OPL2/OPL3 FM (incl. AdLib Tracker 2)
    "atari": "chiptune",            # Atari ST YM2149 PSG (YM/SNDH/SC68)
    "sid": "chiptune",              # C64 MOS 6581/8580
    "psf": "chiptune",              # sequenced console rips (PS1/N64/GBA/DS/…)
    "sunvox": "trackers",           # SunVox: a modular-synth tracker (patterns of
                                    # synth and sampler modules), no chip
    "midi": "other",                # no fixed sound source
}


def coarse_family(fmt: str | None) -> str:
    """Coarse user-facing family for the library Galaxy family filter:
    ``trackers`` | ``chiptune`` | ``lossless`` | ``lossy`` | ``other``.

    Derived purely from the format NAME (via :func:`chip_family` plus a PCM
    compression name set), so ``/api/library/formats`` can label every format
    without touching individual tracks.  trackers = classic sample-based module
    trackers, and SunVox (a modular-synth tracker with no chip); chiptune = every synth/chip/console/Amiga-exotica format; lossless
    / lossy = modern PCM split by compression; other = MIDI and anything with no
    fixed sound source.  A retro/chip family not in the table still resolves to
    chiptune (never "other")."""
    if not fmt:
        return "other"
    fam = chip_family(fmt)
    if fam is not None:
        return _COARSE_BY_CHIP.get(fam, "chiptune")
    # PCM / recorded audio.  Reuse metadata's canonical lossless authority so the
    # DSD quality tiers (DSD64/128/256/512), WavPack and TTA stay in lock-step
    # with is_lossless and can never drift from it again.  (Lazy import: retro is
    # a low-level module and metadata pulls in heavier deps.)
    from soniqboom.core.metadata import _is_lossless_format
    if _is_lossless_format(fmt):
        return "lossless"
    if fmt in _LOSSY_NAMES:
        return "lossy"
    return "other"


_TOK = _re.compile(r"[^a-z0-9]+")


def instrument_tokens(instruments) -> frozenset[str]:
    """Normalised WHOLE instrument/sample names for the tracker lineage signal.

    Whole (not word-split) names keep the signal specific: two modules sharing
    ``syntom1 snd`` share a sample, and a composer's copied signature block
    (``tune made by mace warp inc``) matches verbatim across their modules —
    both strong "same hands / scene / sample library" evidence.  Names shorter
    than 3 chars after normalising are dropped as noise.
    """
    if not isinstance(instruments, (list, tuple)):
        return frozenset()
    out: set[str] = set()
    for name in instruments:
        if not isinstance(name, str):
            continue
        n = " ".join(_TOK.sub(" ", name.lower()).split())
        if len(n) >= 3:
            out.add(n)
    return frozenset(out)
