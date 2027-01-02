# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Audio metadata extraction via mutagen + lightweight parsers.

Supported: MP3, FLAC, ALAC/M4A, AAC, Ogg Vorbis, Opus, AIFF, WAV, WavPack, Musepack,
           SID/PSID (C64), MIDI, tracker modules (MOD/S3M/XM/IT and many more).
"""
from __future__ import annotations

import base64
import contextlib
import contextvars
import hashlib
import io
import json
import logging
import math
import os
import re
import struct
import subprocess
import tempfile
import time
import unicodedata
import zlib
from pathlib import Path
from typing import Callable

from mutagen import File as MutagenFile
from mutagen.mp3 import MP3
from mutagen.flac import FLAC
from mutagen.mp4 import MP4
from mutagen.oggvorbis import OggVorbis
from mutagen.oggopus import OggOpus
from mutagen.aiff import AIFF, AIFFInfo
from mutagen.id3 import ID3

from soniqboom.core import forksafe
from soniqboom.models.track import TrackMeta

log = logging.getLogger(__name__)

_EASY_GAME_REGISTERED = False


def register_easy_game_key() -> None:
    """Teach mutagen's easy interface the ``game`` key (process-wide, once):
    an ID3 ``TXXX:GAME`` frame and an MP4 ``----:com.apple.iTunes:GAME`` atom
    (Vorbis comments and APEv2 take any key as it is) — the keys the tag
    editor writes and ``_id3_game`` / ``_mp4`` read.  Run at import, so the
    generic easy-tag reader (``extract``'s fallback) sees a GAME tag in every
    process, not only in one that has written tags."""
    global _EASY_GAME_REGISTERED
    if _EASY_GAME_REGISTERED:
        return
    from mutagen.easyid3 import EasyID3
    from mutagen.easymp4 import EasyMP4Tags
    EasyID3.RegisterTXXXKey("game", "GAME")
    EasyMP4Tags.RegisterFreeformKey("game", "GAME")
    _EASY_GAME_REGISTERED = True


register_easy_game_key()

# Raw Dolby / DTS / TrueHD audio streams (``_extract_surround_stream``).
_SURROUND_STREAM_EXTS = (".ac3", ".eac3", ".ec3", ".dts", ".dtshd", ".thd", ".truehd", ".mlp")

# Tracker modules libopenmpt plays under these names too (it reads them by
# content): PolyTracker and ProTracker IFF ``.ptm`` (as the ``ptm.`` prefix
# name inside archives already was — ``archive._AMIGA_PREFIX_EXT``),
# OctaMED's ``.md0``–``.md3`` / ``.mmd3`` / ``.omed`` / ``.ocss``,
# ChipTracker's ``.chp`` / ``.chip``.
_TRACKER_ALT_EXTS = {
    ".ptm": "ProTracker IFF",
    ".md0": "OctaMED", ".md1": "OctaMED", ".md2": "OctaMED", ".md3": "OctaMED",
    ".mmd3": "OctaMED", ".omed": "OctaMED", ".ocss": "OctaMED",
    ".chp": "ChipTracker", ".chip": "ChipTracker",
}

SUPPORTED_EXTENSIONS = {
    ".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus",
    ".aiff", ".aif", ".wav", ".wv", ".mpc",
    # Windows Media Audio (1, 2, Pro, Lossless), MPEG audio layer 1 / 2, Ogg
    # Vorbis as ``.oga``, Amiga IFF samples (8SVX, also Fibonacci-delta
    # packed, and 16SV): converted by ffmpeg.
    ".wma", ".mp1", ".mp2", ".m2a", ".oga", ".8svx", ".16sv",
    # Dolby Digital (Plus), DTS and Dolby TrueHD / MLP elementary streams
    # (surround rips): converted by ffmpeg with all their channels.
    *_SURROUND_STREAM_EXTS,
    # SID (C64): PSID / RSID files, whatever the suffix (``SID_EXTS``)
    ".sid", ".psid", ".rsid",
    # MIDI
    ".mid", ".midi",
    # Tracker modules
    ".mod", ".s3m", ".xm", ".it", ".mtm", ".med", ".oct",
    ".669", ".dbm", ".ahx", ".hvl", ".ult", ".stm", ".far",
    ".amf", ".gdm", ".imf", ".okt", ".sfx", ".wow", ".dsm",
    # (libopenmpt too: PolyTracker / ProTracker IFF ``.ptm``, OctaMED's other
    # names, ChipTracker's)
    *_TRACKER_ALT_EXTS,
    # Retro chiptune via libgme (E-14): NES, SNES, Game Boy,
    # Master System / Genesis, ZX Spectrum, MSX.
    ".nsf", ".nsfe", ".spc", ".gbs", ".vgm", ".vgz",
    ".ay", ".kss", ".sap", ".gym", ".hes",
    # DSD (Direct Stream Digital).  Streamed via ffmpeg transcoding to PCM —
    # the audiophile bit-perfect-to-DAC story belongs to local players like
    # Roon/JRiver, but we can serve the audible content of any DSD library to
    # any browser/Subsonic client.  DFF requires the dsdiff demuxer which is
    # absent from some ffmpeg builds (notably Homebrew 8.x) — startup probe
    # warns if the user has DFF files but the demuxer isn't available.
    ".dsf", ".dff", ".wsd",
    # AdLib / OPL2 FM (AdPlug): id/Apogee IMF rides the ``.imf`` entry above
    # (disambiguated from Imago Orpheus by content), plus the wider family.
    # ``.amd`` = AMUSIC Adlib Tracker — Modland files it under ``Ad Lib/`` and
    # AdPlug plays it; note names like ``star.amd`` collide with uade's
    # ProWizard ``star`` prefix, so the AdLib extension must win (see extract()).
    ".rol", ".cmf", ".d00", ".rad", ".laa", ".sci", ".dro",
    ".hsc", ".rix", ".a2m", ".adl", ".bam", ".ksm", ".amd",
    # Atari ST: SNDH archive files (psgplay), YM register dumps (StSound),
    # native sc68 disks (sc68).
    ".sndh", ".ym", ".sc68",
    # PSF console-music family (zxtune123 renders via the reference cores —
    # Highly Experimental / Highly Theoretical / lazyusf2 / mGBA / vio2sf).
    # ``.dsf`` is ALREADY listed under DSD above — Dreamcast Sound Format
    # shares the extension and is disambiguated by magic ('PSF\x12' vs
    # 'DSD ') in extract() and the stream router.  *lib companions
    # (.psflib …) are fetched beside their mini file, never indexed.
    ".psf", ".minipsf", ".psf2", ".minipsf2",
    ".usf", ".miniusf", ".gsf", ".minigsf",
    ".2sf", ".mini2sf", ".ssf", ".minissf",
    ".minidsf", ".ncsf", ".minincsf",
    # zxtune123 too: S98 FM-chip dumps (PC-98, X68000 …) and Farbrausch V2
    # synth songs (``_ZXTUNE_EXTS``).
    ".s98", ".v2m",
    # Sharp X68000 MDX songs (mdxrender: MXDRV + X68Sound); their PDX sample
    # banks are companions, never listed.
    ".mdx",
    # SunVox projects (sunvoxrender) and MSX MGSDRV songs (kssrender); a
    # FamiTracker module (.ftm, Furnace) and a GoatTracker 2 song (.sng,
    # gt2reloc + sidplayfp) — both decided by content (``extract``): the
    # suffixes are Face The Music's (libopenmpt) and uade's too.
    ".sunvox", ".mgs", ".ftm", ".sng",
    # A DefleMask module (.dmf, Furnace) — by content too: the suffix is also
    # X-Tracker's / DSMI's / Software Visions' (libopenmpt).
    ".dmf",
    # A Furnace module (.fur, Furnace).
    ".fur",
    # (ZX Spectrum trackers, the AdLib formats AdPlug reads by its verdict and
    # the game MIDI formats: added below with their tables — ``ZX_FORMATS``,
    # ``_ADLIB_VERIFY_EXTS``, ``GAME_MIDI_EXTS``.)
}

FORMAT_NAMES = {
    # ``.m4a`` is intentionally unset to a codec name here — the actual
    # codec is filled in by ``_mp4`` after an ffprobe lookup so we never
    # mis-label an AAC file as "ALAC" or vice versa.  The legacy
    # "ALAC/AAC" combo string broke filtering on codec in the library UI.
    ".mp3": "MP3", ".flac": "FLAC", ".m4a": "M4A", ".aac": "AAC",
    ".ogg": "Ogg Vorbis", ".opus": "Opus", ".aiff": "AIFF", ".aif": "AIFF",
    ".wav": "WAV", ".wv": "WavPack", ".mpc": "Musepack",
    ".wma": "WMA", ".mp1": "MP1", ".mp2": "MP2", ".m2a": "MP2", ".oga": "Ogg Vorbis",
    ".8svx": "IFF 8SVX", ".16sv": "IFF 16SV",
    ".ac3": "AC-3", ".eac3": "E-AC-3", ".ec3": "E-AC-3", ".dts": "DTS", ".dtshd": "DTS-HD",
    ".thd": "TrueHD", ".truehd": "TrueHD", ".mlp": "MLP",
    # SID
    ".sid": "SID", ".psid": "SID", ".rsid": "SID",
    # MIDI
    ".mid": "MIDI", ".midi": "MIDI",
    # Tracker modules
    ".mod": "ProTracker", ".s3m": "ScreamTracker 3", ".xm": "FastTracker 2",
    ".it": "Impulse Tracker", ".mtm": "MultiTracker", ".med": "OctaMED",
    ".oct": "OctaMED", ".669": "Composer 669", ".dbm": "DigiBooster Pro",
    ".ahx": "AHX", ".hvl": "HivelyTracker", ".ult": "UltraTracker",
    ".stm": "ScreamTracker 2", ".far": "Farandole", ".amf": "ASYLUM/DMP",
    ".gdm": "General DigiMusic", ".imf": "Imago Orpheus",
    ".okt": "Oktalyzer", ".sfx": "SoundFX", ".wow": "Grave Composer",
    ".dsm": "DSIK",
    **_TRACKER_ALT_EXTS,
    # libgme-rendered (E-14)
    ".nsf":  "NSF",  ".nsfe": "NSFe", ".spc": "SPC", ".gbs": "GBS",
    ".vgm":  "VGM",  ".vgz":  "VGZ",  ".ay":  "AY",  ".kss": "KSS",
    ".sap":  "SAP",  ".gym":  "GYM",  ".hes": "HES",
    # DSD — actual quality tier (DSD64/128/256/...) is filled in at
    # extract time once the source sample rate is known.
    ".dsf":  "DSD",  ".dff":  "DSD",  ".wsd": "DSD",
    # AdLib / OPL2 FM (AdPlug)
    ".rol": "AdLib ROL", ".cmf": "Creative Music", ".d00": "EdLib",
    ".rad": "Reality AdLib", ".laa": "LucasArts AdLib", ".sci": "Sierra AdLib",
    ".dro": "DOSBox OPL", ".hsc": "HSC AdLib", ".rix": "RIX OPL",
    ".a2m": "AdLib Tracker 2", ".adl": "AdLib", ".bam": "Bob's AdLib",
    ".ksm": "Ken's AdLib", ".amd": "AMUSIC AdLib",
    # Atari ST
    ".sndh": "SNDH", ".ym": "YM", ".sc68": "SC68",
    # PSF console-music family (.dsf stays "DSD" here — the Dreamcast case
    # is rewritten by content in extract())
    ".psf": "PSF", ".minipsf": "PSF", ".psf2": "PSF2", ".minipsf2": "PSF2",
    ".usf": "USF", ".miniusf": "USF", ".gsf": "GSF", ".minigsf": "GSF",
    ".2sf": "2SF", ".mini2sf": "2SF", ".ssf": "SSF", ".minissf": "SSF",
    ".minidsf": "DSF (Dreamcast)", ".ncsf": "NCSF", ".minincsf": "NCSF",
    # zxtune123 (S98 dumps, Farbrausch V2)
    ".s98": "S98", ".v2m": "V2M",
    # mdxrender (Sharp X68000)
    ".mdx": "MDX",
    # sunvoxrender, kssrender (MGSDRV)
    ".sunvox": "SunVox", ".mgs": "MGSDRV",
}

_ATARI_EXTS = {".sndh", ".ym", ".sc68"}

# PSF family: extension set + the platform-version byte after the 'PSF' magic
# (spec v1.4 + per-format specs; verified against real files from each set).
_PSF_EXTS = {
    ".psf", ".minipsf", ".psf2", ".minipsf2", ".usf", ".miniusf",
    ".gsf", ".minigsf", ".2sf", ".mini2sf", ".ssf", ".minissf",
    ".minidsf", ".ncsf", ".minincsf",
}
_PSF_VERSION_NAMES = {
    0x01: "PSF", 0x02: "PSF2", 0x11: "SSF", 0x12: "DSF (Dreamcast)",
    0x21: "USF", 0x22: "GSF", 0x24: "2SF", 0x25: "NCSF",
}

# zxtune123-played files that are not PSF rips (no ``[TAG]`` block, no
# libraries): S98 register dumps and Farbrausch V2 songs.  The scan reads their
# length from the file (``_extract_zxtune``).
_ZXTUNE_EXTS = {".s98", ".v2m"}
# Sharp X68000 MDX songs (mdxrender); the length comes from mdxrender itself
# (``_extract_mdx``).
_MDX_EXTS = {".mdx"}

_DSD_EXTS = {".dsf", ".dff", ".wsd"}

# C64 SID tunes (sidplayfp): THE one list of their file extensions — the
# scanner, the stream router, cast and the HVSC detection all use it.  A
# RealSID tune (``RSID`` header) is often saved as ``.rsid``.
SID_EXTS = frozenset({".sid", ".psid", ".rsid"})
_SID_EXTS = SID_EXTS
# (Standard MIDI files: also a karaoke ``.kar`` and a RIFF MIDI ``.rmi`` —
# ``MIDI_VARIANT_FORMATS``)
_MIDI_EXTS = {".mid", ".midi", ".kar", ".rmi"}
_TRACKER_EXTS = {
    ".mod", ".s3m", ".xm", ".it", ".mtm", ".med", ".oct",
    ".669", ".dbm", ".ahx", ".hvl", ".ult", ".stm", ".far",
    ".amf", ".gdm", ".imf", ".okt", ".sfx", ".wow", ".dsm",
    *_TRACKER_ALT_EXTS,
}
# Tracker formats listed only when the installed libopenmpt reads them (its
# own list of extensions — Face The Music from libopenmpt 0.8; an older one
# leaves those out, so nothing is listed that can't play).  libopenmpt tells
# the format by content: a ``.dmf`` is an X-Tracker module or a Software
# Visions one (a MOD layout), a ``.umx`` an Unreal package holding a module.
_OPENMPT_OPTIONAL = {
    ".ftm": "Face The Music",
    ".xmf": "Astroidea XMF", ".dsym": "Digital Symphony", ".dtm": "Digital Tracker",
    ".dmf": "X-Tracker", ".mdl": "Digitrakker", ".umx": "Unreal Music",
    ".psm": "Epic MegaGames MASI", ".j2b": "Galaxy Music System", ".mo3": "MO3",
    ".oxm": "OggMod", ".mptm": "OpenMPT MPTM", ".rtm": "Real Tracker", ".stx": "STMIK",
    ".sfx2": "SoundFX",
}
# The formats of ``_OPENMPT_OPTIONAL`` whose suffix another format uses too —
# not indexed unless libopenmpt opens the file (``_extract_tracker``):
# DeFy AdLib Tracker ``.dtm``, ZX Spectrum Pro Sound Maker ``.psm``, the
# Extensible Music Format's ``.xmf`` (Modland files all three).
_OPENMPT_OPENS_ONLY = frozenset(set(_OPENMPT_OPTIONAL) - {".ftm"})


def _openmpt_extensions() -> frozenset:
    """The file extensions the installed libopenmpt reads (lower case, no
    dot); empty when it can't be loaded.  A plain library load and one call
    — no ``find_library`` process, no renderer run."""
    import ctypes
    import sys as _sys
    if _sys.platform == "darwin":
        cands = ["/opt/homebrew/lib/libopenmpt.dylib", "/usr/local/lib/libopenmpt.dylib",
                 "/opt/homebrew/lib/libopenmpt.0.dylib", "/usr/local/lib/libopenmpt.0.dylib"]
    elif _sys.platform.startswith("linux"):
        from soniqboom.core.openmpt_vu import PINNED_LINUX_LIB      # (install.sh's own, first)
        cands = [PINNED_LINUX_LIB, "libopenmpt.so.0", "/usr/lib/x86_64-linux-gnu/libopenmpt.so.0",
                 "/usr/lib/aarch64-linux-gnu/libopenmpt.so.0", "/usr/lib64/libopenmpt.so.0",
                 "/usr/lib/libopenmpt.so.0"]
    elif _sys.platform.startswith("win"):
        cands = ["libopenmpt.dll", "openmpt.dll"]
    else:
        cands = []
    for cand in cands:
        try:
            lib = ctypes.CDLL(cand)
            fn = lib.openmpt_get_supported_extensions
        except (OSError, AttributeError):
            continue
        fn.restype = ctypes.c_void_p
        ptr = fn()
        if not ptr:
            return frozenset()
        try:
            raw = ctypes.string_at(ptr).decode("ascii", "replace")
        finally:
            try:
                free = lib.openmpt_free_string
                free.argtypes = [ctypes.c_void_p]
                free(ptr)
            except AttributeError:
                pass
        return frozenset(e.strip().lower() for e in raw.split(";") if e.strip())
    return frozenset()


try:
    _OPENMPT_EXTS = _openmpt_extensions()
except Exception:                                           # noqa: BLE001
    _OPENMPT_EXTS = frozenset()
# The optional tracker formats this host plays (``_OPENMPT_OPTIONAL``): part
# of SUPPORTED_EXTENSIONS and of every module's tracker set (the stream
# router, cast, the scanner, Track Info's VU backfill).
OPENMPT_EXTRA_EXTS = frozenset(e for e in _OPENMPT_OPTIONAL if e[1:] in _OPENMPT_EXTS)
_TRACKER_EXTS |= OPENMPT_EXTRA_EXTS
SUPPORTED_EXTENSIONS |= OPENMPT_EXTRA_EXTS
for _e, _name in _OPENMPT_OPTIONAL.items():
    FORMAT_NAMES.setdefault(_e, _name)
del _e, _name

# libgme — Game Music Emu — covers chiptune formats from NES/SNES/
# Game Boy/Genesis/Master System/MSX/ZX Spectrum.  Rendered to WAV
# via the ``gme`` CLI when the user installs it.
_GME_EXTS = {
    ".nsf", ".nsfe", ".spc", ".gbs", ".vgm", ".vgz",
    ".ay", ".kss", ".sap", ".gym", ".hes",
}

# AdLib / OPL2 FM formats decoded by AdPlug (adplay).  ``.imf`` is NOT here —
# it's shared with the Imago Orpheus tracker and disambiguated by content (see
# ``_extract_imf`` / ``stream._render_imf``).
_ADLIB_EXTS = {
    ".rol", ".cmf", ".d00", ".rad", ".laa", ".sci", ".dro",
    ".hsc", ".rix", ".a2m", ".adl", ".bam", ".ksm", ".amd",
}
_ADLIB_DEFAULT_DURATION = 180   # seconds; the rendered WAV carries the real length
# The rest of AdPlug's formats (its player list, AdPlug 2.4): listed only when
# adplay reads the file (``adlib_header``'s "type"; none without adplay) — and,
# for a suffix other files use too, when the type is one of that suffix's
# players (``_ADLIB_TYPES``).
_ADLIB_VERIFY_NAMES = {
    ".wlf": "AdLib IMF", ".adlib": "AdLib IMF", ".a2t": "AdLib Tracker 2",
    ".xms": "XMS-Tracker", ".dfm": "Digital-FM", ".hsp": "HSC AdLib",
    ".mad": "Mlat AdLib Tracker", ".mdy": "AdLib MUS", ".mdi": "AdLib MIDIPlay",
    ".mkj": "MKJamz", ".cff": "BoomTracker", ".dmo": "TwinTeam",
    ".mtk": "MPU-401 Trakker", ".mtr": "Master Tracker", ".rac": "Raw AdLib",
    ".raw": "Raw AdLib", ".sat": "Surprise! AdLib Tracker", ".sa2": "Surprise! AdLib Tracker",
    ".xad": "XAD AdLib", ".bmf": "BMF AdLib Tracker", ".lds": "LOUDNESS",
    ".plx": "PALLADIX", ".m": "Ultima 6 Music", ".xsm": "eXtra Simple Music",
    ".pis": "Beni Tracker", ".msc": "AdLib MSC", ".mkf": "RIX OPL", ".jbm": "JBM AdLib",
    ".got": "God of Thunder", ".sop": "Note Sequencer", ".hsq": "HERAD", ".sqx": "HERAD",
    ".sdb": "HERAD", ".agd": "HERAD", ".ha2": "HERAD",
}
_ADLIB_VERIFY_EXTS = frozenset(_ADLIB_VERIFY_NAMES)
_ADLIB_EXTS |= _ADLIB_VERIFY_EXTS
SUPPORTED_EXTENSIONS |= _ADLIB_VERIFY_EXTS
FORMAT_NAMES.update(_ADLIB_VERIFY_NAMES)
# AdLib formats whose suffix another engine owns (uade: AMOS / UFO ``.mus``,
# Images Music System ``.ims``, ZoundMonitor / Richard Joseph ``.sng``;
# GoatTracker ``.sng``, C64 Sidplayer ``.mus``; libopenmpt: Digital Tracker
# ``.dtm``; DMX MUS ``.mus`` — ``GAME_MIDI_FORMATS``): that engine decides
# first, AdPlug when it refuses the file — the record's format then names
# it, and the stream router sends it to adplay by that name.
ADLIB_SHARED_FORMATS = {".mus": "AdLib MUS", ".ims": "AdLib IMS", ".sng": "AdLib SNG",
                        ".dtm": "DeFy AdLib Tracker"}
ADLIB_SHARED_FORMAT_NAMES = frozenset(ADLIB_SHARED_FORMATS.values())
SUPPORTED_EXTENSIONS |= set(ADLIB_SHARED_FORMATS)
# adplay's type (its "Type :" line) a file with one of these suffixes must
# have to be listed: suffixes other files use too.
_ADLIB_TYPES = {
    ".m": ("Ultima 6 Music",), ".raw": ("Raw AdLib Capture",), ".rac": ("Raw AdLib Capture",),
    ".msc": ("AdLib MSCplay",), ".sdb": ("HERAD System SDB",), ".agd": ("HERAD System AGD",),
    ".bmf": ("xad: BMF",), ".mad": ("Mlat Adlib Tracker",), ".got": ("God of Thunder",),
    ".cff": ("BoomTracker",), ".dmo": ("TwinTeam",), ".lds": ("LOUDNESS",),
    ".mus": ("AdLib Visual Composer: MIDI Format",), ".mdy": ("AdLib Visual Composer: MIDI Format",),
    ".ims": ("AdLib Visual Composer: IMPlay",),
    ".sng": ("SNG File Format", "Faust Music Creator", "Adlib Tracker 1"),
    ".dtm": ("DeFy Adlib Tracker",),
}

# ── ZX Spectrum trackers (zxtune123) ─────────────────────────────────────────
# Suffix → (the format name the scan stores, the zxtune plugin ids — its
# "Type" — a module under that suffix has).  zxtune123 tells the format by
# content; the scan lists a file only when its verdict names one of the
# suffix's types (``zx_verdict``).
ZX_FORMATS = {
    ".pt3": ("Pro Tracker 3", ("PT3", "TS")), ".pt2": ("Pro Tracker 2", ("PT2",)),
    ".pt1": ("Pro Tracker 1", ("PT1",)), ".stc": ("Sound Tracker", ("STC",)),
    ".st1": ("Sound Tracker", ("ST1",)), ".st3": ("Sound Tracker 3", ("ST3",)),
    ".stp": ("Sound Tracker Pro", ("STP",)), ".asc": ("ASC Sound Master", ("ASC", "AS0")),
    ".as0": ("ASC Sound Master", ("AS0",)), ".sqt": ("SQ-Tracker", ("SQT",)),
    ".psc": ("Pro Sound Creator", ("PSC",)), ".psm": ("Pro Sound Maker", ("PSM",)),
    ".gtr": ("Global Tracker", ("GTR",)), ".ftc": ("Fast Tracker (ZX)", ("FTC",)),
    ".vtx": ("VTX (AY)", ("VTX",)), ".psg": ("PSG (AY)", ("PSG",)),
    ".ayc": ("AYC (Amstrad CPC)", ("AYC",)), ".chi": ("Chip Tracker (ZX)", ("CHI",)),
    ".str": ("Sample Tracker", ("STR",)), ".dst": ("Digital Studio", ("DST",)),
    ".sqd": ("SQ Digital Tracker", ("SQD",)), ".dmm": ("Digital Music Maker", ("DMM",)),
    ".et1": ("Extreme Tracker", ("ET1",)), ".pdt": ("ProDigi Tracker", ("PDT",)),
    ".tf0": ("TFM Music Maker", ("TF0",)), ".tfe": ("TFM Music Maker", ("TFE",)),
    ".tfc": ("TurboFM", ("TFC",)), ".tfd": ("TurboFM", ("TFD",)),
    ".cop": ("E-Tracker (SAM Coupé)", ("COP",)),
}
ZX_EXTS = frozenset(ZX_FORMATS)
ZX_FORMAT_NAMES = frozenset(n for n, _types in ZX_FORMATS.values())
# Another engine's suffix too: uade (``.stp`` StarTrekker packer, ``.sqt``
# Quartet PSG — where uade is installed), libopenmpt (``.psm`` MASI), a
# Stereo Sidplayer song's second SID (``.str``) — that one decides first.
ZX_SHARED_EXTS = frozenset({".stp", ".sqt", ".psm", ".str"})
# Suffixes files of other kinds have (text, help indexes …): a module there
# must start the file (zxtune finds none at an offset — no "Container").
_ZX_STRICT = frozenset({".asc", ".chi", ".dst", ".pdt", ".psg", ".str", ".stp", ".sqt",
                        ".psm"})
SUPPORTED_EXTENSIONS |= ZX_EXTS
FORMAT_NAMES.update({e: n for e, (n, _t) in ZX_FORMATS.items() if e not in ZX_SHARED_EXTS})

# ── Game MIDI formats (midirender: libADLMIDI's sequencer) ───────────────────
# Standard MIDI variants the MIDI synth setting plays (``midi_synth``: the
# SoundFont, OPL3, OPN2 or MT-32) — a RIFF MIDI file and a karaoke ``.kar``
# hold a Standard MIDI file — and the game formats only midirender reads
# (``game_midi_synth``: OPL3, OPN2 or MT-32).  A DMX MUS (Doom) has uade's
# and C64 Sidplayer's ``.mus``: told apart by its "MUS\x1a" header — as a
# GMF song under the name its game gives it (``MOD<n>.MUS``) is by its
# "GMF\x01" (``is_gmf_song``).
MIDI_VARIANT_FORMATS = {".rmi": "RIFF MIDI", ".kar": "MIDI"}
GAME_MIDI_FORMATS = {".xmi": "XMIDI", ".hmi": "HMI MIDI", ".hmp": "HMP MIDI",
                     ".gmf": "GMF MIDI", ".klm": "KLM"}
DMX_MUS_FORMAT = "DMX MUS"
GAME_MIDI_EXTS = frozenset(GAME_MIDI_FORMATS)
GAME_MIDI_FORMAT_NAMES = frozenset({*GAME_MIDI_FORMATS.values(), DMX_MUS_FORMAT})
# (HMI's two formats are told apart by their header, not their suffix: a game
# may name its HMP songs ``.hmi`` — Witchaven does.)
_HMI_HEADS = {b"HMI-MIDISONG": "HMI MIDI", b"HMIMIDIP": "HMP MIDI"}
_GAME_MIDI_MAGIC = {".xmi": (b"FORM",), ".hmi": tuple(_HMI_HEADS), ".hmp": tuple(_HMI_HEADS),
                    ".gmf": (b"GMF\x01",), ".rmi": (b"RIFF",)}
SUPPORTED_EXTENSIONS |= GAME_MIDI_EXTS | set(MIDI_VARIANT_FORMATS)
FORMAT_NAMES.update({**GAME_MIDI_FORMATS, **MIDI_VARIANT_FORMATS, ".fur": "Furnace"})

# ── UADE — exotic Amiga formats (TFMX, Future Composer, SidMon, ...) ─────────
# uade's own eagleplayer.conf is the source of truth for which name tokens it
# claims (~350 tokens across ~175 players).  Modland-style SUFFIX naming
# (``song.fc13``) is registered below as ordinary extensions so every
# extension-keyed gate (scanner walk, zip/LHA members, remote walk, stream
# routing) works unchanged; Amiga PREFIX naming (``mdat.song``) can't be an
# extension and is handled by ``is_supported_music_name`` /
# ``uade_formats.classify`` at the scanner gates and extract dispatch.
# Ownership: tokens other engines already claim are excluded inside
# ``new_suffix_tokens`` — .mod/.med/.okt stay libopenmpt, .sid stays
# sidplayfp, .ahx/.hvl keep their dedicated routes.  No conf → empty set →
# everything degrades to exactly the pre-UADE behaviour.
from soniqboom.core import uade_formats as _uade
from soniqboom.core import soundmon1 as _soundmon1
from soniqboom.core import oktalyzer as _oktalyzer

def _register_uade_suffixes() -> set[str]:
    # Function scope (not module-level loop vars): with no eagleplayer.conf
    # the token dict is EMPTY, and a module-level ``del`` of never-bound loop
    # variables raised NameError at import — bricking every uade-less host
    # (QA C1, 2026-07-02).
    exts: set[str] = set()
    for tok, player in _uade.new_suffix_tokens().items():
        ext = f".{tok}"
        exts.add(ext)
        SUPPORTED_EXTENSIONS.add(ext)
        FORMAT_NAMES.setdefault(ext, _uade.display_name(player))
    return exts


_UADE_SUFFIX_EXTS: set[str] = _register_uade_suffixes()


def is_supported_music_name(name: str) -> bool:
    """Scanner gate: extension-supported OR a uade prefix-form candidate.

    Companion halves (``smpl.*`` / ``*.ins`` / ...) are excluded by
    ``classify`` — they are materialised next to their module at render
    time, never indexed as tracks.
    """
    import os as _os
    ext = _os.path.splitext(name)[1].lower()
    # Core (non-uade) extensions win outright — a song someone named
    # ``SMP.remix.mp3`` must never be swallowed by Amiga companion naming.
    if ext in SUPPORTED_EXTENSIONS and ext not in _UADE_SUFFIX_EXTS:
        return True
    # Companion halves next: a sample half's arbitrary body may collide with
    # a registered token (``smpl.fc13``) and sneak past the extension gate.
    if _uade.is_companion_half(name):
        return False
    if ext in _UADE_SUFFIX_EXTS:
        return True
    return _uade.classify(name) is not None

# ── General MIDI program names ────────────────────────────────────────────────

_GM_PROGRAMS = {
    0: "Acoustic Grand Piano", 1: "Bright Acoustic Piano", 2: "Electric Grand Piano",
    3: "Honky-tonk Piano", 4: "Electric Piano 1", 5: "Electric Piano 2",
    6: "Harpsichord", 7: "Clavinet", 8: "Celesta", 9: "Glockenspiel",
    10: "Music Box", 11: "Vibraphone", 12: "Marimba", 13: "Xylophone",
    14: "Tubular Bells", 15: "Dulcimer", 16: "Drawbar Organ", 17: "Percussive Organ",
    18: "Rock Organ", 19: "Church Organ", 20: "Reed Organ", 21: "Accordion",
    22: "Harmonica", 23: "Tango Accordion", 24: "Acoustic Guitar (nylon)",
    25: "Acoustic Guitar (steel)", 26: "Electric Guitar (jazz)",
    27: "Electric Guitar (clean)", 28: "Electric Guitar (muted)",
    29: "Overdriven Guitar", 30: "Distortion Guitar", 31: "Guitar Harmonics",
    32: "Acoustic Bass", 33: "Electric Bass (finger)", 34: "Electric Bass (pick)",
    35: "Fretless Bass", 36: "Slap Bass 1", 37: "Slap Bass 2",
    38: "Synth Bass 1", 39: "Synth Bass 2", 40: "Violin", 41: "Viola",
    42: "Cello", 43: "Contrabass", 44: "Tremolo Strings", 45: "Pizzicato Strings",
    46: "Orchestral Harp", 47: "Timpani", 48: "String Ensemble 1",
    49: "String Ensemble 2", 50: "Synth Strings 1", 51: "Synth Strings 2",
    52: "Choir Aahs", 53: "Voice Oohs", 54: "Synth Choir", 55: "Orchestra Hit",
    56: "Trumpet", 57: "Trombone", 58: "Tuba", 59: "Muted Trumpet",
    60: "French Horn", 61: "Brass Section", 62: "Synth Brass 1", 63: "Synth Brass 2",
    64: "Soprano Sax", 65: "Alto Sax", 66: "Tenor Sax", 67: "Baritone Sax",
    68: "Oboe", 69: "English Horn", 70: "Bassoon", 71: "Clarinet",
    72: "Piccolo", 73: "Flute", 74: "Recorder", 75: "Pan Flute",
    76: "Blown Bottle", 77: "Shakuhachi", 78: "Whistle", 79: "Ocarina",
    80: "Lead 1 (square)", 81: "Lead 2 (sawtooth)", 82: "Lead 3 (calliope)",
    83: "Lead 4 (chiff)", 84: "Lead 5 (charang)", 85: "Lead 6 (voice)",
    86: "Lead 7 (fifths)", 87: "Lead 8 (bass + lead)", 88: "Pad 1 (new age)",
    89: "Pad 2 (warm)", 90: "Pad 3 (polysynth)", 91: "Pad 4 (choir)",
    92: "Pad 5 (bowed)", 93: "Pad 6 (metallic)", 94: "Pad 7 (halo)",
    95: "Pad 8 (sweep)", 96: "FX 1 (rain)", 97: "FX 2 (soundtrack)",
    98: "FX 3 (crystal)", 99: "FX 4 (atmosphere)", 100: "FX 5 (brightness)",
    101: "FX 6 (goblins)", 102: "FX 7 (echoes)", 103: "FX 8 (sci-fi)",
    104: "Sitar", 105: "Banjo", 106: "Shamisen", 107: "Koto",
    108: "Kalimba", 109: "Bagpipe", 110: "Fiddle", 111: "Shanai",
    112: "Tinkle Bell", 113: "Agogo", 114: "Steel Drums", 115: "Woodblock",
    116: "Taiko Drum", 117: "Melodic Tom", 118: "Synth Drum",
    119: "Reverse Cymbal", 120: "Guitar Fret Noise", 121: "Breath Noise",
    122: "Seashore", 123: "Bird Tweet", 124: "Telephone Ring",
    125: "Helicopter", 126: "Applause", 127: "Gunshot",
}

# ── MOD channel magic bytes ───────────────────────────────────────────────────

_MOD_MAGIC_CHANNELS = {
    b"M.K.": 4, b"M!K!": 4, b"M&K!": 4, b"N.T.": 4,
    b"FLT4": 4, b"FLT8": 8, b"OCTA": 8,
    b"2CHN": 2, b"4CHN": 4, b"6CHN": 6, b"8CHN": 8,
    b"10CH": 10, b"12CH": 12, b"14CH": 14, b"16CH": 16,
    b"18CH": 18, b"20CH": 20, b"22CH": 22, b"24CH": 24,
    b"26CH": 26, b"28CH": 28, b"30CH": 30, b"32CH": 32,
    b"CD81": 8, b"TDZ1": 1, b"TDZ2": 2, b"TDZ3": 3,
    b"5CHN": 5, b"7CHN": 7, b"9CHN": 9,
    # (Digital Tracker / Octalyser)
    b"FA04": 4, b"FA06": 6, b"FA08": 8,
}


def _openmpt_opens(path: Path) -> bool:
    """Does libopenmpt open the file ``path``: in a scan worker libopenmpt
    in-process (``openmpt_vu.module_meta``), elsewhere ``openmpt123 --info``
    (it prints the module's "Type" line for one it reads — its exit status
    is 0 either way)?  True when neither is there to ask (the render then
    decides)."""
    if _LIBOPENMPT_IN_PROCESS:
        try:
            from soniqboom.core import openmpt_vu
            raw = _read_head(path, 64 * 1024 * 1024)
            return openmpt_vu.module_meta(raw) is not None
        except Exception:                               # noqa: BLE001
            return True
    try:
        from soniqboom.config import settings
        import shutil
        binary = settings.openmpt123_path or shutil.which("openmpt123")
    except Exception:                                   # noqa: BLE001
        binary = None
    if not binary:
        return True
    try:
        r = forksafe.run([binary, "--info", str(path)], capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return True
    return any(line.startswith(b"Type") for line in (r.stdout or b"").splitlines())


def _tracker_name(data: bytes) -> str:
    """A sample / instrument name of a module header: decoded, its control
    bytes dropped (a stray one used to drop the whole name)."""
    return "".join(c for c in _decode_tracker_str(data) if c.isprintable()).strip()

# ── Partial-fetch header budgets ──────────────────────────────────────────────
#
# Number of bytes from the START of a file that the scanner can fetch
# in lieu of the whole payload, and still extract complete metadata.
# A value of ``None`` means "must fetch entire file" — either the tag
# container is at the end (DSF's ID3 chunk position is implementation-
# defined; the Suara DFF files have it at file END), or the format
# uses random-access seeks (M4A/MP4 ``moov`` atom can be at start or
# end depending on the muxer) that can't be safely truncated.
#
# Numbers are deliberately generous — saving 2 KB by tightening the
# budget at the cost of a single fall-back full fetch is a bad trade
# (full fetch is 100× more expensive on a typical FLAC).  Each entry
# is sized to fit the largest realistic header for that container,
# including embedded album art:
#
#   * MP3:  ID3v2.4 frame headers ~10 bytes + APIC frame.  Most embedded
#           covers cap out at 50–100 KB.  Anything larger is rare.
#   * FLAC: STREAMINFO (42 B) + VORBIS_COMMENT (avg ~1 KB) + PICTURE
#           block (can hold embedded JPEG 50–200 KB).
#   * Ogg/Opus: vorbis comments in the second logical page, usually
#           within the first 32 KB; pad for embedded art.
#   * Tracker formats: header is tens to hundreds of bytes at offset 0;
#           we pad to KB-range for safety on unusual variants.
#   * SID/PSID: 128-byte header at offset 0; 256 B is overkill.
#   * SPC: 256-byte header + ID666 tag at offset 0x2E; the optional
#           extended (xid6) tag starts at 0x10200, past the 64 KB RAM image,
#           so SPC is always fetched whole (budget None below).
#
# All values are upper bounds — the partial fetch may stop earlier on
# EOF.  If extract returns a result whose ``title`` is just the
# filename stem and other fields are empty, the scanner treats that as
# "partial fetch undershot" and falls back to a full fetch.
HEADER_BUDGET: dict[str, int | None] = {
    # ID3-based / common audio
    #
    # FLAC bumped to 1.5 MB after observing a 10G-LAN re-index running
    # at ~1 MB/s instead of 600 MB/s: 88% of the user's FLACs (1014 /
    # 1147 sampled) fell back to full fetch because the 384 KB budget
    # cut off mid-PICTURE-block on Hi-Res rips with embedded album
    # covers (one sample: 549 KB cover, metadata ends at 553 KB).
    # 1.5 MB covers art up to ~1.3 MB with header padding — the long
    # tail of Hi-Res rips with bigger covers still gets caught by the
    # full-fetch fallback in _process_one.  Cost of the bump: ~4×
    # more bytes per partial fetch, still 33× less than full fetch
    # on a 50 MB file.
    ".mp3":  512 * 1024,
    ".flac": 1536 * 1024,
    ".ogg":  512 * 1024,
    ".opus": 512 * 1024,
    # AIFF: the tag is an ``ID3 `` chunk that ffmpeg / mutagen (and our own
    # ``write_lyrics``) place AFTER the ``SSND`` audio chunk, at the file END —
    # a front read parses cleanly (COMM gives the duration) but finds no tag,
    # and the "looks incomplete" check can't tell, so fetch the whole file.
    ".aiff": None,
    ".aif":  None,
    # Raw Dolby / DTS / TrueHD streams: no tags, and the length of a part of
    # one is that part's — read whole (``_extract_surround_stream``).
    **{e: None for e in _SURROUND_STREAM_EXTS},
    ".wav":  128 * 1024,
    # Tracker formats — header at start, small
    ".mod":  64 * 1024,    # MOD samples can inflate; 64 KB covers most
    ".s3m":  64 * 1024,
    ".it":   64 * 1024,
    ".xm":   64 * 1024,
    ".mtm":  64 * 1024,
    ".med":  64 * 1024,
    ".669":  64 * 1024,
    # Chiptune containers — tiny headers
    # SID files are 2–64 KB total; a full fetch is trivial AND required so the
    # whole-file MD5 (the HVSC Songlengths key) is computed over the real file,
    # not a truncated header.  See _extract_sid / hvsc.lookup_durations_by_md5.
    ".sid":  None,
    ".psid": None,
    ".rsid": None,
    ".nsf":  8 * 1024,
    ".nsfe": 64 * 1024,    # NSFe has chunks throughout — generous
    ".spc":  None,         # SPC files are 64-256 KB total; full fetch trivial
    ".gbs":  4 * 1024,
    ".vgm":  None,         # VGM headers vary; full fetch is cheap (small files)
    ".vgz":  None,         # gzip — must decompress whole stream
    ".ay":   4 * 1024,
    ".kss":  4 * 1024,
    ".sap":  4 * 1024,
    ".gym":  None,
    ".hes":  4 * 1024,
    # MUST fetch full file:
    ".m4a":  None,         # moov atom can be at start or end
    ".mp4":  None,
    ".aac":  None,
    ".dsf":  None,         # ID3 chunk position is mastering-tool dependent
    ".dff":  None,         # observed: Suara album has ID3 chunk at file END
    ".wsd":  None,         # no mutagen support; ffprobe needs full file
    ".mid":  None,         # SMF parsed sequentially
    ".midi": None,
}
# The remote scan's growing partial-fetch ladder (``scanner._process_one``):
# the front window is ``HEADER_BUDGET[ext]`` times each of these in turn,
# then the whole file.  The largest window a partial read can have been is
# therefore ``HEADER_BUDGET[ext] * max(HEADER_BUDGET_MULTIPLIERS)`` — the
# window-capped length backfill (``core/partial_length.py``) relies on that.
HEADER_BUDGET_MULTIPLIERS: tuple[int, ...] = (1, 4)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _decode_tracker_str(b: bytes, *, latin1_native: bool = False) -> str:
    """Decode a fixed-size text field from a tracker / chiptune header.

    Tracker formats (MOD/S3M/IT/XM) and chiptune containers (SID/NSF/SPC/
    GBS/etc.) store text in 8-bit encodings that predate UTF-8.  Bytes
    ≥ 0x80 are common — DOS-era CP437 box-drawing chars, ISO-8859-1
    Western European, occasional Shift-JIS for Japanese demoscene
    files.  Decoding such bytes as ``ascii`` with ``errors='replace'``
    (the original code's choice) produced the user-visible mojibake
    where titles like ``finality`` were padded with U+FFFD diamonds.

    Strategy: try strict UTF-8 first (modern files); fall back to
    CP437 (the DOS code page); finally Latin-1 (single-byte, lossless,
    never raises — guarantees we always return *some* text).  Strips
    NUL padding and surrounding whitespace at the end.

    ``latin1_native=True`` for formats whose header charset is ISO-8859-1
    by *specification* rather than DOS-scene convention — the PSID/RSID SID
    header is the case that matters: byte ``0xFC`` there is ``ü`` (Latin-1),
    NOT CP437's ``ⁿ`` (U+207F).  For those we skip the CP437 guess entirely so
    ``Chris Hülsbeck`` doesn't come out as ``Chris Hⁿlsbeck``.

    Returns ``""`` for empty / all-NUL inputs.
    """
    if not b:
        return ""
    # NUL-terminate the field at the first NUL byte (every tracker /
    # chiptune format pads with NULs, not spaces).
    b = b.split(b"\x00", 1)[0]
    if not b:
        return ""
    # Strict UTF-8 — wins for modern files.
    try:
        return b.decode("utf-8").strip()
    except UnicodeDecodeError:
        pass
    # CP437 — DOS code page, the de-facto tracker scene encoding from
    # the FastTracker / Impulse Tracker era.  Single-byte, can't fail
    # on any byte, but we keep the try/except for paranoia.  Skipped for
    # Latin-1-native formats (SID), where CP437 would corrupt accented
    # Western-European characters.
    if not latin1_native:
        try:
            return b.decode("cp437").strip()
        except (UnicodeDecodeError, LookupError):
            pass
    # Latin-1 catch-all: 256 distinct chars covering bytes 0x00–0xFF.
    # Never raises.  Visual output may be mojibake for Shift-JIS files,
    # but at least it's stable readable bytes the user can search on
    # and the round-trip is lossless if they ever need the raw text.
    return b.decode("latin-1").strip()


def _str(v) -> str:
    return str(v).strip() if v is not None else ""


# ── Multi-valued text tags ───────────────────────────────────────────────────
# A tag can hold several values: an ID3v2.4 text frame (its values are NUL-
# separated in the file — ``str(frame)`` joins them with "\x00"), repeated
# Vorbis comments (FLAC, Ogg, Opus) or MP4 atoms.  Genres are a list on the
# track, one entry per value.  The single-string fields join their values for
# display: names (artist, album artist, composer) with ``NAME_SEP`` — the
# separator the Subsonic API splits back into ``artists[]`` — and titles
# (title, album, label …) with ``TEXT_SEP``.  No value the extractor returns
# carries a NUL (rows stored by older builds: ``repair.repair_multi_values_once``).
NAME_SEP = " \u2022 "
TEXT_SEP = " / "
# Track fields written as one display string; the value is the separator.
MULTI_TEXT_FIELDS = {"artist": NAME_SEP, "album_artist": NAME_SEP,
                     "composer": NAME_SEP, "title": TEXT_SEP, "album": TEXT_SEP}


def _values(v) -> list[str]:
    """The non-empty values of a tag — a frame's ``text`` list, a list, a
    string — each split at NULs and stripped; duplicates dropped, order
    kept."""
    if v is None:
        return []
    raw = getattr(v, "text", None)
    if not isinstance(raw, (list, tuple)):
        raw = v if isinstance(v, (list, tuple)) else [v]
    out: list[str] = []
    for item in raw:
        if item is None:
            continue
        for part in str(item).split("\x00"):
            part = part.strip()
            if part and part not in out:
                out.append(part)
    return out


def join_values(v, sep: str = TEXT_SEP) -> str:
    """A multi-valued tag as one display string (see ``_values``)."""
    return sep.join(_values(v))


def split_genres(v) -> list[str]:
    """A genre tag (or a stored genre list) as one entry per genre: NUL-joined
    values split, blanks and exact duplicates dropped."""
    return _values(v)


def _id3_genres(frame) -> list[str]:
    """An ID3 ``TCON`` frame's genres: mutagen's ``genres`` reading (numeric
    ID3v1 references such as "(17)" or "17" become "Rock"), one per value."""
    if frame is None:
        return []
    try:
        return _values(list(frame.genres))
    except Exception:                                   # noqa: BLE001
        return _values(frame)


def normalise_multi_values(d: dict) -> dict:
    """``d`` (an extract, or a stored track's fields) with every NUL-joined
    value made readable: ``genre`` split into one entry per genre, the
    ``MULTI_TEXT_FIELDS`` joined with their separator.  Only fields that hold
    a NUL (or a genre list that splits differently) are changed; returns the
    changed fields (in place on ``d`` too)."""
    changed: dict = {}
    g = d.get("genre")
    if isinstance(g, (list, tuple)) and any(isinstance(x, str) and "\x00" in x for x in g):
        changed["genre"] = split_genres(g)
    elif isinstance(g, str) and g:
        changed["genre"] = split_genres(g)
    for f, sep in MULTI_TEXT_FIELDS.items():
        v = d.get(f)
        if isinstance(v, str) and "\x00" in v:
            changed[f] = join_values(v, sep)
    d.update(changed)
    return changed


def _psf_tag_text(blob: bytes) -> str:
    """A PSF ``[TAG]`` block's text: UTF-8 when it decodes as such (the spec's
    ``utf8=1`` sets) — unless, without ``utf8=1``, it reads as legacy bytes
    (``_unlikely_utf8``: a legacy "ß´" is valid UTF-8 for an NKo letter) and
    a legacy reading is plausible, or holds a C1 control; else whichever of
    Western (cp1252 — Latin-1 plus Windows punctuation) and Shift-JIS (cp932,
    the usual encoding of Japanese sets) reads more plausibly
    (``_legacy_text``)."""
    utf8 = b"utf8=1" in blob.lower()
    try:
        text: str | None = blob.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    if text is not None:
        if utf8 or not _unlikely_utf8(text):
            return text
        legacy = _legacy_text(blob)
        if legacy is not None and (legacy[1] > 0 or _has_c1(text)):
            return legacy[0]
        return text
    if utf8:
        return blob.decode("utf-8", "replace")
    legacy = _legacy_text(blob)
    return legacy[0] if legacy is not None else blob.decode("cp1252", "replace")


def _legacy_text(blob: bytes) -> tuple[str, float] | None:
    """The more plausible of the cp1252 and cp932 readings of ``blob`` with
    its score (``_western_score`` / ``_japanese_score``; a tie is Japanese:
    a lone kanji and a lone accented letter score alike), or None when
    neither decodes."""
    try:
        western = blob.decode("cp1252")
    except UnicodeDecodeError:
        western = None
    try:
        japanese = blob.decode("cp932")
    except UnicodeDecodeError:
        japanese = None
    ws = _western_score(western) if western is not None else None
    js = _japanese_score(japanese) if japanese is not None else None
    if ws is not None and (js is None or ws > js):
        return western, ws
    if js is not None:
        return japanese, js
    return None


def _has_c1(text: str) -> bool:
    return any(0x80 <= ord(c) <= 0x9F for c in text)


def _stray_mark(text: str) -> bool:
    """Does ``text`` hold a combining mark (U+0300–036F) on nothing it could
    mark: at the start of a line or of a ``key=value`` value (half-width
    katakana often decode as one), or after a character that is no letter,
    digit or math symbol (a decomposed "≠" is "=" + U+0338) — looking past
    marks stacked on one base."""
    base = ""
    in_value = False
    for c in text:
        if c == "\n":
            base, in_value = "", False
        elif 0x300 <= ord(c) <= 0x36F:
            if not base or not (base.isalnum() or unicodedata.category(base) == "Sm"):
                return True
        elif c == "=" and not in_value:
            base, in_value = "", True                   # the tag's own separator
        else:
            base = c
    return False


def _unlikely_utf8(text: str) -> bool:
    """Does ``text`` (a UTF-8 decode) read as legacy bytes: a C1 control or a
    combining mark on no letter or digit (half-width katakana often decode
    as one) anywhere; or, for all its non-ASCII, lone IPA letters and
    Armenian … NKo characters between ASCII — what two legacy bytes (a
    Latin-1 letter and a symbol) often decode as.  Such a letter beside
    other non-ASCII text ("Λsʜᴇs", "שלום", "ətˈæk") is real text, and so is
    a mark on a letter or digit (a decomposed "Garçon", "Z0̸NE")."""
    if _has_c1(text) or _stray_mark(text):
        return True
    n = len(text)
    lone = False
    for k, c in enumerate(text):
        o = ord(c)
        if o < 0x80:
            continue
        if not ((0x250 <= o <= 0x2AF or 0x530 <= o <= 0x7FF)
                and (k == 0 or text[k - 1].isascii()) and (k + 1 == n or text[k + 1].isascii())):
            return False
        lone = True
    return lone


# cp1252 letters of its 0x80–0x9F range (Czech, French …); as Shift-JIS bytes
# they lead a kanji ("ŠC" is 海).
_C1_LETTERS = frozenset("ŠŒŽšœžŸ")
# Windows punctuation (0x80–0x9F), each with the places it sits in Western
# text; and Latin-1 symbols and the no-break space.
_WESTERN_PUNCT = frozenset("‘’“”–—…•™€‚„‹›")
_WESTERN_SYMBOLS = frozenset("©®°±²³µ·¹º¼½¾¿×÷«»¡§¶£¥¢¬´¸¨\xa0")
_W_SYMBOL = 1.0


def _latin_letter(c: str) -> bool:
    return ((c.isascii() and c.isalpha()) or ("\xc0" <= c <= "\xff" and c not in "×÷")
            or c in _C1_LETTERS)


def _western_score(text: str) -> float:
    """How plausibly ``text`` (a cp1252 decode) is Western: accented letters
    inside words, Windows punctuation where it goes ("Don’t", " – ", "“Live”",
    "Game™"), symbols — against runs of odd characters, a capital inside a
    word ("žÙ", "šA"), and anything else — "ƒ" (the Shift-JIS katakana lead
    byte) among it."""
    score = 0.0
    n = len(text)
    i = 0
    while i < n:
        if text[i].isascii():
            i += 1
            continue
        j = i
        while j < n and not text[j].isascii():
            j += 1
        if j - i > 2:
            score -= j - i - 2                      # Western text: one or two at a time
        before = text[i - 1] if i else ""
        after = text[j] if j < n else ""
        # a run with no ASCII letter beside it is no part of a word
        anchored = (before.isascii() and before.isalpha()) or (after.isascii() and after.isalpha())
        for k in range(i, j):
            c = text[k]
            prev = text[k - 1] if k else ""
            nxt = text[k + 1] if k + 1 < n else ""
            in_word = anchored and ((bool(prev) and _latin_letter(prev))
                                    or (bool(nxt) and _latin_letter(nxt)))
            if c.isalpha() and c != "ß" and ((c.isupper() and prev.isalpha() and prev.islower())
                                             or (c.islower() and nxt.isalpha() and nxt.isupper())):
                score -= 2                          # a capital inside a word ("GRÜßE" is none)
            pa = bool(prev) and prev.isalnum()
            na = bool(nxt) and nxt.isalnum()
            if c in _C1_LETTERS:
                tail = text[k + 1:k + 3]
                if (c in "ŠŒŽ" and not prev.isalpha() and len(tail) == 2 and tail.isascii()
                        and tail.isalpha() and (tail.islower() or tail.isupper())):
                    score += 3                      # "Škoda", "Œuvre", "ŠKODA"
                elif c != "Ÿ":
                    score += 1.5 if in_word else 0.5
            elif _latin_letter(c):
                score += 3 if in_word else 1.5
            elif c in _WESTERN_PUNCT:
                if c == "’" and pa and (na or not nxt or nxt in " ,.!?;:)"):
                    score += 3                      # Don’t, Rock ‘n’ Roll
                elif c in "‘“„‚‹" and (not prev or prev in " ([/-") and na:
                    score += 2
                elif c in "’”›" and (pa or prev in ".!?") and (not nxt or nxt in " )],.!?:;/-"):
                    score += 2
                elif c in "–—" and prev == " " and na:
                    score += 3                      # "After Dark –prologue-"
                elif c in "–—" and ((prev == " " and nxt == " ") or (pa and (na or nxt == " "))):
                    score += 2
                elif c == "…" and (pa or prev in ".!?") and (not nxt or not nxt.isalnum()):
                    score += 2
                elif c == "™" and pa and (not nxt or not nxt.isalnum()):
                    score += 2
                elif c == "€" and (na or (bool(prev) and prev.isdigit())):
                    score += 2
                elif c == "•" and prev in (" ", "") and nxt == " ":
                    score += 2
                else:
                    score -= 1
            elif c == "¥":                          # a price: "¥500", "500 ¥"
                near = text[max(k - 2, 0):k] + text[k + 1:k + 3]
                score += 1 if any(d.isdigit() for d in near) else -1
            elif c in _WESTERN_SYMBOLS:
                score += _W_SYMBOL
            else:
                score -= 3
        i = j
    return score


# Half-width katakana (U+FF61–FF9F) — what Latin-1 symbols and capitals read
# as in cp932: a run with a voicing mark after a letter or a small kana after
# a full-size one ("ｼﾞ", "ﾛｯｸﾏﾝ"), or of three or more with two different
# letters ("ﾀｲﾄﾙ"), is Japanese; so, a little less, are two full-size letters
# standing alone ("ﾕﾒ") — beside Latin text ("CD³²" reads as "CDｳｲ") they say
# nothing either way; a run of middle dots ("･･･") is an ellipsis, a lone one
# a separator ("R･I･O･T"); anything else counts against it ("°°°°" reads as
# "ｰｰｰｰ", "·°·" as "ｷｰｷ").
_HW_WORD = 2.0
_HW_DOTS = 1.5
_HW_SEPARATOR = 0.5
_HW_OTHER = -2.5
_HW_VOICED = frozenset("ﾞﾟ")
_HW_SMALL = frozenset("ｧｨｩｪｫｬｭｮｯ")


def _half_width_scores(text: str) -> dict[int, float]:
    """The score of each half-width katakana in ``text``, by index."""
    out: dict[int, float] = {}
    n = len(text)
    i = 0
    while i < n:
        if not 0xFF61 <= ord(text[i]) <= 0xFF9F:
            i += 1
            continue
        j = i
        while j < n and 0xFF61 <= ord(text[j]) <= 0xFF9F:
            j += 1
        run = text[i:j]
        letters = {c for c in run if 0xFF66 <= ord(c) <= 0xFF9D and c != "ｰ"}
        # a voicing mark after a letter ("ｼﾞ"), or a small kana after a
        # full-size one ("ｼｮ", "ﾛｯｸ") — "ß´" reads as a mark first, "©®" as
        # two small kana, "«»" as a small one first
        marked = any(run[m - 1] in letters
                     and (run[m] in _HW_VOICED
                          or (run[m] in _HW_SMALL and run[m - 1] not in _HW_SMALL))
                     for m in range(1, len(run)))
        if letters and (marked or (len(run) >= 3 and len(letters) >= 2)):
            w = _HW_WORD
        elif len(run) == 2 and len(letters) == 2:
            # two letters: a word on its own ("ﾕﾒ"); beside Latin text ("CD³²"
            # reads as "CDｳｲ"), or small kana ("©®"), no evidence either way
            before = text[i - 1] if i else ""
            after = text[j] if j < n else ""
            alone = not (before.isascii() and before.isalnum()) and not (
                after.isascii() and after.isalnum())
            w = _HW_WORD * 0.75 if alone and _HW_SMALL.isdisjoint(run) else 0.0
        elif len(run) >= 2 and set(run) == {"･"}:
            w = _HW_DOTS
        elif run == "･":
            w = _HW_SEPARATOR
        else:
            w = _HW_OTHER
        for k in range(i, j):
            out[k] = w
        i = j
    return out


def _japanese_score(text: str) -> float:
    """How plausibly ``text`` (a cp932 decode) is Japanese: kana, common
    (JIS level-1) and rarer (level-2) kanji, full-width forms, half-width
    katakana words (``_half_width_scores``) — against anything else; a kanji
    beside a Latin letter counts less ("Dušan" read as cp932 puts one inside
    a word)."""
    score = 0.0
    n = len(text)
    half = _half_width_scores(text)
    for k, c in enumerate(text):
        if c.isascii():
            continue
        o = ord(c)
        if 0x3041 <= o <= 0x30FF:                   # hiragana, katakana, ー
            score += 4
            continue
        if 0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF or 0xF900 <= o <= 0xFAFF:
            try:
                code = int.from_bytes(c.encode("cp932"), "big")
            except UnicodeEncodeError:
                code = 0
            s = 3 if 0x889F <= code <= 0x9872 else (2.5 if 0x989F <= code <= 0xEAA4 else 0.5)
        elif 0x3000 <= o <= 0x303F or 0xFF01 <= o <= 0xFF5E:
            s = 2                                   # CJK punctuation, full-width forms
        elif 0xFF61 <= o <= 0xFF9F:
            score += half[k]                        # half-width katakana
            continue
        elif unicodedata.east_asian_width(c) in ("W", "F"):
            s = 0.5
        else:
            score -= 6                              # user-defined, control …
            continue
        for nb in (text[k - 1] if k else "", text[k + 1] if k + 1 < n else ""):
            if nb and nb.isascii() and nb.isalpha():
                s -= 1
        score += s
    return score


def _mp4_game(tags, g) -> str:
    """The GAME of an MP4 tag — the ``----:com.apple.iTunes:GAME`` freeform
    atom the tag editor writes, or one another tool wrote in another case."""
    v = (g("----:com.apple.iTunes:GAME", "") or "").strip()
    if v or not tags:
        return v
    for k in list(tags.keys()):
        if k.lower() == "----:com.apple.itunes:game":
            v = (g(k, "") or "").strip()
            if v:
                return v
    return ""


def _id3_game(tags) -> str:
    """The GAME of an ID3 tag — a ``TXXX:GAME`` user frame (there is no
    standard frame; this is the key the tag editor writes)."""
    getall = getattr(tags, "getall", None)
    for frame in (getall("TXXX") if getall else []):
        if (getattr(frame, "desc", "") or "").strip().upper() == "GAME":
            # A multi-value frame: its first value (they'd join with NULs).
            for v in (getattr(frame, "text", None) or [frame]):
                if _str(v):
                    return _str(v)
    return ""


def _list(v) -> list[str]:
    """A tag's values as a list (NUL-joined values split — ``_values``)."""
    return _values(v)


def _int(v, default=None) -> int | None:
    try:
        return int(str(v).split("/")[0].strip())
    except Exception:
        return default


def _year(v) -> int | None:
    """Extract a 4-digit year from any tag value.

    Handles mutagen ID3TimeStamp objects, ISO dates ("2025-04-04"),
    compact date integers ("20250404"), plain years ("2025"), and
    track-number-style "n/total" fractions.
    """
    if v is None:
        return None
    # mutagen ID3TimeStamp exposes a .year attribute
    if hasattr(v, "year") and v.year:
        try:
            y = int(v.year)
            if 1900 <= y <= 2100:
                return y
        except Exception:
            pass
    # Fall back to string parsing — take first 4 numeric characters
    s = str(v).strip()
    # Strip "n/total" notation
    s = s.split("/")[0].strip()
    # Strip ISO dashes: "2025-04-04" → first 4 chars = "2025"
    digits = s[:4]
    try:
        y = int(digits)
        if 1900 <= y <= 2100:
            return y
    except Exception:
        pass
    return None


def _total(v) -> int | None:
    """Extract the 'total' from a 'n/total' tag value."""
    try:
        parts = str(v).split("/")
        return int(parts[1].strip()) if len(parts) > 1 else None
    except Exception:
        return None


def _float(v, default=None) -> float | None:
    try:
        f = float(str(v).strip())
    except Exception:
        return default
    # Reject NaN/inf: a tag literally "nan"/"inf" parses as a float but is not a
    # valid bpm/gain, and NaN poisons sorted indexes (NaN != NaN makes
    # ``_sorted_bpm`` compare unequal to a rebuild forever — the integrity sweep
    # would flap and "auto-heal" endlessly).
    if f != f or f in (float("inf"), float("-inf")):
        return default
    return f


def _cover_b64(data: bytes, mime: str = "image/jpeg") -> str:
    return f"data:{mime};base64," + base64.b64encode(data).decode()


# Formats considered lossless.  Used to set the ``is_lossless`` flag on
# every track so the UI can badge appropriately and so smart-search
# filters like "show me only lossless rips" can build cleanly.
_LOSSLESS_FORMATS = {
    "FLAC", "ALAC", "WAV", "AIFF", "WavPack", "DSD",
    "DSD64", "DSD128", "DSD256", "DSD512", "TTA",
    "TrueHD", "MLP", "DTS-HD MA", "WMA Lossless",
    # (Amiga IFF samples: PCM — a Fibonacci-packed 8SVX says otherwise per file)
    "IFF 8SVX", "IFF 16SV",
}


def _is_lossless_format(fmt: str | None) -> bool:
    """True if ``fmt`` denotes a lossless audio container/codec.

    MPC is intentionally not in the lossless set — most MPC files are
    lossy SV7/SV8 streams.  WavPack (.wv) is lossless by spec.
    """
    if not fmt:
        return False
    return fmt.split("/", 1)[0].strip() in _LOSSLESS_FORMATS


def _parse_gain(raw) -> float | None:
    """Parse a ReplayGain tag value ("-6.32 dB" or "-6.32") to float dB."""
    if raw is None:
        return None
    if isinstance(raw, list):
        if not raw:
            return None
        raw = raw[0]
    s = str(raw).strip()
    if not s:
        return None
    # Strip the trailing "dB" if present.
    if s.lower().endswith("db"):
        s = s[:-2].strip()
    try:
        return float(s)
    except ValueError:
        return None


def _parse_peak(raw) -> float | None:
    """Parse a ReplayGain peak (linear float, 0–1)."""
    if raw is None:
        return None
    if isinstance(raw, list):
        if not raw:
            return None
        raw = raw[0]
    try:
        return float(str(raw).strip())
    except ValueError:
        return None


def _replaygain_from_vorbis(tags) -> dict:
    """Pull ReplayGain fields out of a Vorbis-comment-style tags object.

    Returns the four ``replaygain_*`` floats (in dB / linear peak) when
    present; missing keys are simply absent from the dict.  Works for
    FLAC, Ogg Vorbis, and Opus tag containers (all share the same
    string-keyed multi-value model).
    """
    out: dict = {}
    if tags is None:
        return out
    keys = (
        ("replaygain_track_gain", "REPLAYGAIN_TRACK_GAIN", "track_gain"),
        ("replaygain_album_gain", "REPLAYGAIN_ALBUM_GAIN", "album_gain"),
        ("replaygain_track_peak", "REPLAYGAIN_TRACK_PEAK", "track_peak"),
        ("replaygain_album_peak", "REPLAYGAIN_ALBUM_PEAK", "album_peak"),
    )
    for src1, src2, dst in keys:
        # mutagen Vorbis tags index by lowercase; tolerate either casing.
        raw = None
        try:
            raw = tags.get(src1) or tags.get(src1.lower()) or tags.get(src2)
        except Exception:
            raw = None
        parser = _parse_peak if "peak" in dst else _parse_gain
        val = parser(raw)
        if val is not None:
            out[f"replaygain_{dst}"] = val
    # Opus uses R128_TRACK_GAIN / R128_ALBUM_GAIN (RFC 7845: a Q7.8 integer
    # dB, the gain to EBU R128's −23 LUFS).  ReplayGain aims at −18 LUFS: the
    # same track's ReplayGain is the R128 gain + 5 dB.
    for key, dst in (("R128_TRACK_GAIN", "replaygain_track_gain"),
                     ("R128_ALBUM_GAIN", "replaygain_album_gain")):
        r128 = None
        try:
            r128 = tags.get(key) or tags.get(key.lower())
        except Exception:
            r128 = None
        if r128 is None:
            continue
        if isinstance(r128, list) and r128:
            r128 = r128[0]
        try:
            out.setdefault(dst, int(str(r128).strip()) / 256.0 + 5.0)
        except ValueError:
            pass
    return out


def _vorbis_total(g, pair: str, *keys: str) -> "int | None":
    """The total of a "n/total" value, else the first of the separate total
    comments (``TRACKTOTAL`` / ``TOTALTRACKS``, ``DISCTOTAL`` / ``TOTALDISCS``)."""
    t = _total(pair)
    if t is None:
        for k in keys:
            t = _int(g(k) or None)
            if t is not None:
                break
    return t


def soundcheck_of(raw) -> "tuple[float, float] | None":
    """``(gain dB, peak)`` of an iTunes Sound Check value (``iTunNORM``: 10
    hex words, Apple's undocumented layout as worked out by others).  Words
    1–2 are the left / right adjustment on a 1/1000 W scale (1000 = 0 dB,
    gain = −10·log₁₀(v / 1000); the larger — the quieter result — wins),
    words 7–8 the left / right peak as a 16-bit sample (32768 = full scale;
    0 when absent or not believable).  None for anything else."""
    try:
        w = [int(x, 16) for x in str(raw).split()]
    except (TypeError, ValueError):
        return None
    if len(w) < 10 or max(w[0], w[1]) <= 0:
        return None
    gain = round(-10 * math.log10(max(w[0], w[1]) / 1000), 2) + 0.0   # (no −0.0)
    peak = max(w[6], w[7]) / 32768
    if not -60.0 <= gain <= 30.0:                 # (not a level a player applies)
        return None
    if not 0.0 < peak <= 4.0:                     # (garbage: no peak — never a −60 dB cap)
        peak = 0.0
    return gain, round(peak, 6)


def _soundcheck_fields(raw) -> dict:
    sc = soundcheck_of(raw)
    return {} if sc is None else {"soundcheck_gain": sc[0],
                                  "soundcheck_peak": sc[1] if sc[1] > 0 else None}


def soundcheck_of_file(path) -> dict:
    """``{"soundcheck_gain", "soundcheck_peak"}`` read from an MP3's ID3 or an
    MP4's freeform ``iTunNORM``, or {} (none, unreadable).  Blocking."""
    out = _soundcheck_file_read(path)
    return {k: v for k, v in out.items() if k != "soundcheck_read"}


def _soundcheck_file_read(path) -> dict:
    try:
        ext = Path(path).suffix.lower()
        if ext in (".m4a", ".m4b", ".mp4"):
            from mutagen.mp4 import MP4
            tags = MP4(str(path)).tags or {}
            for k, v in tags.items():
                if (isinstance(k, str) and k.startswith("----:") and v
                        and k.split(":", 2)[-1].lower() == "itunnorm"):
                    x = v[0]
                    return {"soundcheck_read": True,
                            **_soundcheck_fields(bytes(x).decode("latin-1")
                                                 if isinstance(x, (bytes, bytearray)) else x)}
            return {"soundcheck_read": True}
        from mutagen.id3 import ID3, ID3NoHeaderError
        try:
            tags = ID3(str(path), load_v1=False)
        except ID3NoHeaderError:
            return {"soundcheck_read": True}
        return {k: v for k, v in _replaygain_from_id3(tags).items() if k.startswith("soundcheck_")}
    except Exception:                                   # noqa: BLE001
        return {}


def _replaygain_from_id3(tags) -> dict:
    """Pull ReplayGain fields out of an ID3 (MP3) tag object.

    ID3 carries ReplayGain as TXXX frames keyed on description (case-
    sensitive ``REPLAYGAIN_TRACK_GAIN``).  Some encoders also embed RVA2
    frames; we read those as a secondary source.
    """
    out: dict = {}
    if tags is None:
        return out
    try:
        # TXXX[REPLAYGAIN_TRACK_GAIN] etc.  mutagen exposes these via
        # ``getall("TXXX:NAME")`` or a flat ``tags.get("TXXX:NAME")``.
        for name, dst in (
            ("REPLAYGAIN_TRACK_GAIN", "track_gain"),
            ("REPLAYGAIN_ALBUM_GAIN", "album_gain"),
            ("REPLAYGAIN_TRACK_PEAK", "track_peak"),
            ("REPLAYGAIN_ALBUM_PEAK", "album_peak"),
        ):
            frame = tags.get(f"TXXX:{name}")
            if frame is None:
                continue
            try:
                raw = frame.text[0] if hasattr(frame, "text") else str(frame)
            except Exception:
                raw = str(frame)
            parser = _parse_peak if "peak" in dst else _parse_gain
            val = parser(raw)
            if val is not None:
                out[f"replaygain_{dst}"] = val
    except Exception:
        pass
    try:
        # iTunes Sound Check: a COMM (iTunes) or TXXX frame described
        # "iTunNORM" (any case).  ``soundcheck_read``: the tag was looked for.
        if hasattr(tags, "getall"):
            out["soundcheck_read"] = True
            for frame in [*tags.getall("COMM"), *tags.getall("TXXX")]:
                if str(getattr(frame, "desc", "")).lower() == "itunnorm" and frame.text:
                    out.update(_soundcheck_fields(frame.text[0]))
                    break
    except Exception:
        pass
    return out


# How far ``thumbnail`` may let the JPEG decoder shrink first (Pillow's
# ``reducing_gap``).  A JPEG is decoded at 1/2, 1/4 or 1/8 scale straight from
# its DCT data ("draft" decoding) as long as the result stays at least
# ``gap`` × the target size; LANCZOS does the rest.  Pillow's default, 2.0,
# already drafts.  1.0 was tried (2026-11-22) and REVERTED: up to 2.5× faster
# on smooth photo-like covers at equal PSNR, but on detailed covers (text,
# line art, pixel art — common here) 2–4 dB worse at 550 / 1024 px (3000 →
# 1024 px: 34.3 → 31.8 dB) — visible.  Quality wins: kept at the default.
_DRAFT_GAP = 2.0


def resize_cover(data: bytes, max_size: int, quality: int = 85) -> bytes:
    """Resize cover art to fit within max_size x max_size, returned as JPEG bytes."""
    from io import BytesIO
    try:
        from PIL import Image
        img = Image.open(BytesIO(data))
        img.thumbnail((max_size, max_size), Image.LANCZOS, reducing_gap=_DRAFT_GAP)
        if img.mode not in ("RGB", "L"):
            # (a JPEG holds RGB or grey: LA / I;16 / PA failed to save and the
            # FULL original came back as the "thumbnail"; CMYK was written as
            # a CMYK JPEG some browsers show inverted)
            img = img.convert("RGBA").convert("RGB") if "A" in img.mode or img.mode == "P" \
                else img.convert("RGB")
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        return buf.getvalue()
    except Exception:
        return data  # return original if resize fails


def cap_full_cover(data: bytes, max_size: int = 1024, min_bytes: int = 262_144) -> bytes:
    """Bound the size of a cached *full* cover.

    The UI only ever renders the sm/lg thumbnails; the ``full`` tier exists as
    the one-time resize source (and Subsonic ``getCoverArt`` at ``size > 600``),
    so a multi-MB original is wasted disk per track for something nothing
    displays.  Cap large covers to ``max_size`` px JPEG — still well above the
    550 px ``lg`` thumbnail, so quality for every real surface is unchanged.

    Covers already under ``min_bytes`` are returned VERBATIM to skip a pointless
    re-encode of an already-small image.  Falls back to the original on any
    error, or when the re-encoded result isn't actually smaller (already lean).
    """
    if len(data) < min_bytes:
        return data
    capped = resize_cover(data, max_size)
    return capped if (capped and len(capped) < len(data)) else data


# ── MP3 (ID3) ─────────────────────────────────────────────────────────────────

def id3_picture(tags):
    """The cover of an ID3 tag: its front-cover ``APIC`` (type 3), else its
    first ``APIC`` with image data, else None — never another frame that
    carries ``mime`` + ``data`` (a ``GEOB``, e.g. DJ software's Serato data).
    ID3v2.2 ``PIC`` frames load as ``APIC``.  Shared with ``api/art``."""
    pics = [f for f in (tags.getall("APIC") if tags is not None else []) if f.data]
    return next((f for f in pics if f.type == 3), pics[0] if pics else None)


def _id3_fields(tags) -> dict:
    """The track fields of an ID3 tag — shared by MP3 (a tag at the head of
    the file) and AIFF (an ``ID3 `` chunk inside the IFF container): text
    frames, the GAME (``_id3_game``), the cover (``id3_picture``), ReplayGain.
    ``tags`` None (a file with no ID3 tag) reads as an empty tag."""
    if tags is None:
        tags = ID3()
    trck = str(tags.get("TRCK", ""))
    tpos = str(tags.get("TPOS", ""))
    # ID3v2.4 text frames may hold several values (``join_values``).
    d: dict = {
        "title": join_values(tags.get("TIT2"), TEXT_SEP),
        "artist": join_values(tags.get("TPE1"), NAME_SEP),
        "album_artist": join_values(tags.get("TPE2"), NAME_SEP),
        "album": join_values(tags.get("TALB"), TEXT_SEP),
        "composer": join_values(tags.get("TCOM"), NAME_SEP),
        "comment": join_values(next(iter(tags.getall("COMM") or []), None), "\n"),
        "label": join_values(tags.get("TPUB"), TEXT_SEP),
        "isrc": join_values(tags.get("TSRC"), TEXT_SEP),
        "game": _id3_game(tags),
        "bpm": _float(tags.get("TBPM")),
        "genre": _id3_genres(tags.get("TCON")),
        "year": _year(tags.get("TDRC") or tags.get("TYER")),
        "track_number": _int(trck),
        "total_tracks": _total(trck),
        "disc_number": _int(tpos),
        "total_discs": _total(tpos),
    }
    pic = id3_picture(tags)
    if pic is not None:
        d["cover_art"] = _cover_b64(pic.data, pic.mime or "image/jpeg")
    d.update(_replaygain_from_id3(tags))
    return d


def _mp3(path: Path, track_id: str) -> dict:
    audio = MP3(path)
    d: dict = {
        "id": track_id,
        "path": str(path),
        "format": "MP3",
        "duration": audio.info.length,
        "bitrate": audio.info.bitrate,
        "channels": audio.info.channels,
        "sample_rate": audio.info.sample_rate,
    }
    d.update(_id3_fields(audio.tags))
    return d


# ── AIFF (ID3 chunk) ──────────────────────────────────────────────────────────

def _aiff(path: Path, track_id: str) -> dict:
    """AIFF: the tag is an ID3 ``ID3 `` chunk inside the IFF container, never
    at the head of the file — ``MP3`` / ``ID3(path)`` can't read it; the
    stream info comes from the COMM chunk."""
    try:
        audio = AIFF(path)
        info, tags = audio.info, audio.tags
    except Exception as exc:
        _swallow_io(exc)
        # A bad ID3 chunk (an unsupported version, a cut frame) fails the
        # whole load: keep the COMM stream info without tags.  A bad COMM
        # still raises here.
        with open(path, "rb") as fh:
            info, tags = AIFFInfo(fh), None
    d: dict = {
        "id": track_id,
        "path": str(path),
        "format": "AIFF",
        "duration": info.length,
        "bitrate": info.bitrate,
        "channels": info.channels,
        "sample_rate": info.sample_rate,
        "bit_depth": info.bits_per_sample,
    }
    d.update(_id3_fields(tags))
    # (the AIFF text chunks — NAME / AUTH / ANNO / "(c) " — where the ID3
    # chunk has no such field)
    texts = _iff_texts(path, (b"AIFF", b"AIFC"))
    for cid, field in (("NAME", "title"), ("AUTH", "artist")):
        if texts.get(cid) and not d.get(field):
            d[field] = texts[cid]
    if not d.get("comment") and (texts.get("ANNO") or texts.get("(c) ")):
        d["comment"] = " / ".join(t for t in (texts.get("ANNO"), texts.get("(c) ")) if t)
    return d


def _iff_texts(path: Path, form_types: "tuple[bytes, ...]") -> dict:
    """The text chunks of an IFF ``FORM`` file (AIFF: NAME / AUTH / ANNO /
    "(c) "), walked chunk by chunk (the sound data skipped, never read)."""
    out: dict = {}
    try:
        with open(path, "rb") as fh:
            head = fh.read(12)
            if head[:4] != b"FORM" or head[8:12] not in form_types:
                return out
            for _ in range(256):
                h = fh.read(8)
                if len(h) < 8:
                    break
                cid, size = h[:4], struct.unpack(">I", h[4:8])[0]
                if cid in (b"NAME", b"AUTH", b"ANNO", b"(c) ") and size <= 65536:
                    text = _decode_tracker_str(fh.read(size), latin1_native=True).strip()
                    if text:
                        out.setdefault(cid.decode(), text)
                    fh.seek(size & 1, 1)
                else:
                    fh.seek(size + (size & 1), 1)
    except OSError as exc:
        _swallow_io(exc)
    return out


# ── WAV (RIFF / RF64) ────────────────────────────────────────────────────────

# ``fmt `` format tags whose samples are stored as they are (lossless).
_WAV_PCM_TAGS = frozenset({1, 3})              # PCM, IEEE float
_WAV_INFO = {b"INAM": "title", b"IART": "artist", b"IPRD": "album", b"ICMT": "comment",
             b"ICRD": "year", b"IGNR": "genre", b"ITRK": "track", b"IPRT": "track",
             b"ICOP": "copyright", b"ISRC": "isrc_src"}


def _riff_text(data: bytes) -> str:
    data = data.split(b"\0", 1)[0]
    try:
        return data.decode("utf-8").strip()
    except UnicodeDecodeError:
        return data.decode("latin-1").strip()


def _wav_chunks(fh, size_on_disk: int) -> dict:
    """The RIFF / RF64 WAVE chunks of the open file ``fh`` (``size_on_disk``
    bytes — the whole file's, also when ``fh`` holds only its front): the
    ``fmt `` fields, the ``fact`` count, the ``data`` size and offset, the
    ``LIST/INFO`` texts and whether an ``id3 `` chunk is there.  Raises
    ValueError for no RIFF WAVE header."""
    fmt_tag = channels = rate = avg = align = bits = 0
    fact = None
    data_size = data_off = None
    info: dict = {}
    has_id3 = False
    rf64_data = None
    head = fh.read(12)
    if head[:4] not in (b"RIFF", b"RF64", b"BW64") or head[8:12] != b"WAVE":
        raise ValueError("not a RIFF WAVE file")
    for _ in range(512):
        h = fh.read(8)
        if len(h) < 8:
            break
        cid, size = h[:4], struct.unpack("<I", h[4:8])[0]
        body_at = fh.tell()
        skip = size
        if cid == b"ds64" and size >= 16:
            rf64_data = struct.unpack("<Q", fh.read(16)[8:16])[0]
        elif cid == b"fmt " and size >= 16:
            raw = fh.read(min(size, 64))
            if len(raw) >= 16:
                fmt_tag, channels, rate, avg, align, bits = struct.unpack("<HHIIHH", raw[:16])
                if fmt_tag == 0xFFFE and len(raw) >= 26:
                    fmt_tag = struct.unpack("<H", raw[24:26])[0]   # (the sub-format GUID)
        elif cid == b"fact" and size >= 4:
            raw = fh.read(4)
            if len(raw) == 4:
                fact = struct.unpack("<I", raw)[0]
        elif cid == b"data":
            data_off = body_at
            data_size = rf64_data if (size == 0xFFFFFFFF and rf64_data) else size
            skip = data_size
            if data_off + data_size >= size_on_disk:
                break                            # (the last chunk, or a cut file)
        elif cid == b"LIST" and 4 <= size <= 1 << 20:
            raw = fh.read(size)
            if raw[:4] == b"INFO":
                pos = 4
                while pos + 8 <= len(raw):
                    sid, ssz = raw[pos:pos + 4], struct.unpack("<I", raw[pos + 4:pos + 8])[0]
                    field = _WAV_INFO.get(sid)
                    if field:
                        text = _riff_text(raw[pos + 8:pos + 8 + ssz])
                        if text:
                            info.setdefault(field, text)
                    pos += 8 + ssz + (ssz & 1)
        elif cid in (b"id3 ", b"ID3 "):
            has_id3 = True
        fh.seek(body_at + skip + (skip & 1))
        if fh.tell() >= size_on_disk:
            break
    return {"fmt_tag": fmt_tag, "channels": channels, "rate": rate, "avg": avg,
            "align": align, "bits": bits, "fact": fact, "data_size": data_size,
            "data_off": data_off, "info": info, "has_id3": has_id3}


def _wav_seconds(c: dict, size_on_disk: int) -> float:
    """The length of a WAV of ``size_on_disk`` bytes whose chunks are ``c``
    (``_wav_chunks``): its samples (PCM / float: bytes ÷ block size; a
    compressed stream by its ``fact`` count, else its byte rate), only what
    the file holds."""
    data_size, rate = c["data_size"], c["rate"]
    avail = max(0, min(data_size, size_on_disk - (c["data_off"] or 0)))
    if c["fmt_tag"] in _WAV_PCM_TAGS and c["align"]:
        return avail // c["align"] / rate
    if c["fact"] is not None:
        # (a cut file: the samples it holds — in proportion)
        return c["fact"] / rate * (avail / data_size if data_size else 1.0)
    return avail / c["avg"] if c["avg"] else 0.0


def wav_window_length(head: bytes, size: int) -> "float | None":
    """The length of a ``size``-byte WAV file from its front ``head`` (a
    remote scan's window): the chunks there, the data chunk as long as the
    file is.  None when the window holds no ``fmt `` and ``data`` header."""
    import io
    try:
        c = _wav_chunks(io.BytesIO(head), size)
    except (ValueError, struct.error):
        return None
    if not c["rate"] or not c["channels"] or c["data_size"] is None:
        return None
    return _wav_seconds(c, size)


def _wav_or_none(path: Path, track_id: str) -> "dict | None":
    """``_wav``, or None for a file it can't read (mutagen then tries)."""
    try:
        return _wav(path, track_id)
    except OSError:
        raise
    except Exception:                                   # noqa: BLE001
        return None


def _wav(path: Path, track_id: str) -> dict:
    """WAV: the RIFF (or RF64) chunks read directly (``_wav_chunks``) — the
    ``fmt `` stream description, the ``fact`` sample count, the ``data``
    size (capped at what the file really holds: a cut file plays what it
    has), the ``LIST/INFO`` texts — and an ``id3 `` chunk's tags (mutagen),
    which win over INFO.  The length is ``_wav_seconds``'; only PCM / float
    is lossless and has a bit depth."""
    size_on_disk = path.stat().st_size
    with open(path, "rb") as fh:
        c = _wav_chunks(fh, size_on_disk)
    rate, channels, avg, bits = c["rate"], c["channels"], c["avg"], c["bits"]
    info, has_id3 = c["info"], c["has_id3"]
    if not rate or c["data_size"] is None or not channels:
        raise ValueError(f"a WAV file without a fmt or data chunk: {path.name}")
    lossless = c["fmt_tag"] in _WAV_PCM_TAGS
    duration = _wav_seconds(c, size_on_disk)
    d: dict = {
        "id": track_id,
        "path": str(path),
        "format": "WAV",
        "is_lossless": lossless,
        "duration": duration,
        "bitrate": avg * 8 if avg else None,
        "channels": channels,
        "sample_rate": rate,
        "bit_depth": bits if lossless and bits else None,
    }
    if info:
        d["title"] = info.get("title") or ""
        d["artist"] = info.get("artist") or ""
        d["album"] = info.get("album") or ""
        d["comment"] = info.get("comment") or info.get("copyright") or ""
        d["year"] = _year(info.get("year"))
        d["genre"] = split_genres([info["genre"]]) if info.get("genre") else []
        d["track_number"] = _int(info.get("track"))
        d["total_tracks"] = _total(info.get("track"))
        if info.get("isrc_src"):
            d["isrc"] = info["isrc_src"]
    if has_id3:
        try:
            from mutagen.wave import WAVE
            tags = WAVE(path).tags
        except Exception as exc:                       # noqa: BLE001
            _swallow_io(exc)
            tags = None
        if tags is not None:
            for k, v in _id3_fields(tags).items():
                if v not in (None, "", [], {}):
                    d[k] = v
    return d


# ── Raw AAC (ADTS) ───────────────────────────────────────────────────────────

def _adts(path: Path, track_id: str) -> dict:
    """A raw AAC stream (``.aac``: ADTS frames, an ID3 tag possibly before
    them): mutagen's AAC reader for the stream, the ID3 tag's fields."""
    from mutagen.aac import AAC
    audio = AAC(path)
    d: dict = {
        "id": track_id,
        "path": str(path),
        "format": "AAC",
        "duration": audio.info.length,
        "bitrate": getattr(audio.info, "bitrate", None),
        "channels": getattr(audio.info, "channels", None),
        "sample_rate": getattr(audio.info, "sample_rate", None),
    }
    try:
        tags = ID3(path)
    except Exception:                                  # noqa: BLE001
        tags = None
    if tags is not None:
        d.update({k: v for k, v in _id3_fields(tags).items() if v not in (None, "", [], {})})
    return d


# ── APEv2-tagged formats (WavPack, Musepack, Monkey's Audio, TTA) ───────────

def _apev2_fields(tags) -> dict:
    """The track fields of an APEv2 tag (keys are case-insensitive): text,
    "n/total" track and disc, ReplayGain, the front cover (``Cover Art
    (Front)``: a file name, a NUL, the image)."""
    def g(*keys: str) -> str:
        for k in keys:
            try:
                v = tags.get(k)
            except Exception:                          # noqa: BLE001
                v = None
            if v is not None and getattr(v, "kind", 0) == 0:     # (text)
                vals = [x.strip() for x in list(v) if str(x).strip()]
                if vals:
                    return vals
        return []

    def one(*keys: str) -> str:
        v = g(*keys)
        return v[0] if v else ""
    trck, disc = one("Track"), one("Disc")
    d: dict = {
        "title": join_values(g("Title"), TEXT_SEP),
        "artist": join_values(g("Artist"), NAME_SEP),
        "album_artist": join_values(g("Album Artist", "AlbumArtist"), NAME_SEP),
        "album": join_values(g("Album"), TEXT_SEP),
        "composer": join_values(g("Composer"), NAME_SEP),
        "comment": one("Comment", "Description"),
        "label": one("Label", "Publisher"),
        "isrc": one("ISRC"),
        "genre": split_genres(g("Genre")),
        "year": _year(one("Year", "Date") or None),
        "track_number": _int(trck or None),
        "total_tracks": _total(trck),
        "disc_number": _int(disc or None),
        "total_discs": _total(disc),
        "bpm": _float(one("BPM") or None),
    }
    d.update(_replaygain_from_vorbis({k.lower(): [str(x) for x in g(k)] for k in (
        "REPLAYGAIN_TRACK_GAIN", "REPLAYGAIN_ALBUM_GAIN",
        "REPLAYGAIN_TRACK_PEAK", "REPLAYGAIN_ALBUM_PEAK") if g(k)}))
    try:
        cov = tags.get("Cover Art (Front)")
        raw = bytes(cov.value) if cov is not None and getattr(cov, "kind", 0) == 1 else b""
        img = raw.split(b"\0", 1)[1] if b"\0" in raw[:256] else raw
        if img[:3] == b"\xff\xd8\xff" or img[:8] == b"\x89PNG\r\n\x1a\n":
            d["cover_art"] = _cover_b64(img, "image/png" if img[:4] == b"\x89PNG" else "image/jpeg")
    except Exception:                                  # noqa: BLE001
        pass
    return d


# The formats whose stored bitrate is the file's size over its length (the
# header states none, or an uncompressed rate): ``_flac``, ``_mp4`` (ALAC),
# ``_extract_wma`` (WMA Lossless), ``_apev2_audio`` (WavPack, APE, TTA — their
# headers state no bitrate).  A file read through a front window gets this
# from the whole file's size instead (``scanner``, ``repair``).
SIZE_RATE_FORMATS = frozenset(("FLAC", "ALAC", "WMA LOSSLESS", "WAVPACK", "APE", "TTA"))


def size_rate_format(fmt) -> bool:
    """Whether ``fmt``'s bitrate is the file's size over its length
    (``SIZE_RATE_FORMATS``)."""
    return isinstance(fmt, str) and fmt.upper() in SIZE_RATE_FORMATS


def _apev2_audio(path: Path, track_id: str, ext: str) -> "dict | None":
    """WavPack / Musepack / Monkey's Audio / TTA: the stream (mutagen) and an
    APEv2 tag's fields (an ID3 tag's on a TTA without one); None when
    mutagen can't open the file."""
    audio = MutagenFile(path)
    if audio is None:
        return None
    info = audio.info
    length = getattr(info, "length", 0) or 0
    bitrate = getattr(info, "bitrate", None)
    if not bitrate and length > 0:
        try:
            bitrate = int(path.stat().st_size * 8 / length)
        except OSError:
            bitrate = None
    d: dict = {
        "id": track_id,
        "path": str(path),
        "format": FORMAT_NAMES.get(ext, ext.lstrip(".").upper()),
        "duration": length,
        "bitrate": bitrate,
        "channels": getattr(info, "channels", None),
        "sample_rate": getattr(info, "sample_rate", None),
        "bit_depth": getattr(info, "bits_per_sample", None),
    }
    tags = audio.tags
    if tags is not None:
        from mutagen.apev2 import APEv2
        fields = (_apev2_fields(tags) if isinstance(tags, APEv2)
                  else _id3_fields(tags) if isinstance(tags, ID3) else {})
        d.update({k: v for k, v in fields.items() if v not in (None, "", [], {})})
    return d


# ── FLAC ──────────────────────────────────────────────────────────────────────

def _flac(path: Path, track_id: str) -> dict:
    audio = FLAC(path)
    tags = audio.tags or {}

    def g(key, default=""):
        vals = audio.get(key.lower(), [])
        return vals[0] if vals else default

    def gm(key, sep):
        """Every value of a repeated comment, joined (``join_values``)."""
        return join_values(audio.get(key.lower(), []), sep)

    trck = g("tracknumber")
    tpos = g("discnumber")
    # Bitrate: the uncompressed PCM bps figure mutagen advertises is
    # misleading — for FLAC users want the *actual* compressed bitrate
    # (which is what the file occupies on disk per second of playback).
    # Compute file-size × 8 / duration for the true number; fall back to
    # the uncompressed-PCM estimate only when duration is missing.
    duration = audio.info.length or 0
    flac_bitrate = audio.info.bits_per_sample * audio.info.sample_rate
    try:
        size = path.stat().st_size
        if duration and duration > 0:
            flac_bitrate = int(size * 8 / duration)
    except OSError:
        pass
    d: dict = {
        "id": track_id,
        "path": str(path),
        "format": "FLAC",
        "duration": duration,
        "bitrate": flac_bitrate,
        "channels": audio.info.channels,
        "sample_rate": audio.info.sample_rate,
        "bit_depth": audio.info.bits_per_sample,
        "title": gm("title", TEXT_SEP) or path.stem,
        "artist": gm("artist", NAME_SEP),
        "album_artist": gm("albumartist", NAME_SEP) or gm("album artist", NAME_SEP),
        "album": gm("album", TEXT_SEP),
        "composer": gm("composer", NAME_SEP),
        "comment": g("comment") or g("description"),
        "label": g("organization") or g("label"),
        "isrc": g("isrc"),
        "game": (g("game") or "").strip(),
        "bpm": _float(g("bpm", None)),
        "genre": split_genres(audio.get("genre", [])),
        "year": _year(g("date", None)),
        "track_number": _int(trck),
        "total_tracks": _vorbis_total(g, trck, "tracktotal", "totaltracks"),
        "disc_number": _int(tpos),
        "total_discs": _vorbis_total(g, tpos, "disctotal", "totaldiscs"),
    }
    if audio.pictures:
        pic = audio.pictures[0]
        d["cover_art"] = _cover_b64(pic.data, pic.mime)
    d.update(_replaygain_from_vorbis(tags))
    return d


# ── ALAC / AAC / M4A (MP4 container) ─────────────────────────────────────────

# Dolby Digital (AC-3) and Dolby Digital Plus (E-AC-3, which carries Dolby
# Atmos music) in an MP4 / M4A file: the codec mutagen reads from the sample
# entry, and the name ffprobe gives it.
_MP4_DOLBY = {"ac-3": "AC-3", "ec-3": "E-AC-3"}
_FFPROBE_DOLBY = {"ac3": "AC-3", "eac3": "E-AC-3"}


def _dolby_mp4_channels(path: Path) -> "int | None":
    """The channel count of the Dolby Digital (Plus) stream in the MP4 file
    at ``path``, read by ffprobe: the sample entry mutagen reads states 2
    whatever the stream holds (the real count is in its ``dac3`` / ``dec3``
    box).  None when ffprobe can't tell."""
    try:
        r = forksafe.run(["ffprobe", "-v", "quiet", "-select_streams", "a:0",
                          "-show_entries", "stream=channels", "-of", "csv=p=0", str(path)],
                         capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            return None
        return int((r.stdout or "").strip().splitlines()[0].split(",")[0])   # ("6," with side data)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError, ValueError, IndexError):
        return None


def _ogg_is_opus(path: Path) -> bool:
    """Does the Ogg file at ``path`` hold Opus (its first page's packet is
    ``OpusHead``) rather than Vorbis?  False when it can't be read."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(512)
    except OSError:
        return False
    return head[:4] == b"OggS" and b"OpusHead" in head[:300]


# A raw stream's format label by ffprobe's codec name (DTS by its profile:
# ``_dts_label``).
_SURROUND_CODEC_LABEL = {"ac3": "AC-3", "eac3": "E-AC-3", "truehd": "TrueHD", "mlp": "MLP"}
_PROBE_TIMEOUT_S = 30
# A scan worker that finishes nothing for 90 s is taken for hung
# (``scanner._EXTRACT_STUCK_S``): the walk stays well under that, and a
# stream it can't walk in time gets ``_head_rate_seconds``'s estimate.
_WALK_TIMEOUT_S = 60
_HEAD_SECONDS = 120


def _dts_label(profile: str) -> str:
    """The format label of a DTS stream by ffprobe's profile: "DTS-HD MA"
    (lossless — "DTS-HD MA + DTS:X" too), "DTS-HD HRA", else "DTS"."""
    p = (profile or "").upper()
    if p.startswith("DTS-HD MA"):
        return "DTS-HD MA"
    if p.startswith("DTS-HD HRA"):
        return "DTS-HD HRA"
    return "DTS"


def _stream_walk_seconds(path: Path) -> "float | None":
    """The length of the first audio stream of ``path``, read by copying it
    through ffmpeg (no decoding) — for a stream whose header states none
    (TrueHD, MLP) or only a bitrate estimate (DTS-HD).  None on failure."""
    from soniqboom.config import settings
    try:
        r = forksafe.run(
            [settings.ffmpeg_path or "ffmpeg", "-hide_banner", "-v", "error", "-nostats",
             "-i", str(path), "-map", "0:a:0", "-c", "copy", "-f", "null", "-",
             "-progress", "pipe:1"],
            capture_output=True, text=True, timeout=_WALK_TIMEOUT_S)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None
    secs = None
    for line in (r.stdout or "").splitlines():
        if line.startswith("out_time_us="):
            try:
                secs = int(line.split("=", 1)[1]) / 1_000_000
            except ValueError:
                pass
    return secs if secs and secs > 0 else None


def _head_rate_seconds(path: Path) -> "float | None":
    """The length of ``path``'s first audio stream estimated from the bytes
    per second of its first ``_HEAD_SECONDS`` (ffprobe's packet sizes and
    times) and the file's size — for a stream too long to walk in time.
    None on failure."""
    try:
        r = forksafe.run(
            ["ffprobe", "-v", "quiet", "-select_streams", "a:0",
             "-read_intervals", f"%+{_HEAD_SECONDS}",
             "-show_entries", "packet=pts_time,size", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=_PROBE_TIMEOUT_S)
        size = os.stat(path).st_size
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None
    total, last = 0, 0.0
    for line in (r.stdout or "").splitlines():
        parts = line.split(",")
        try:
            last = max(last, float(parts[0]))
            total += int(parts[1])
        except (ValueError, IndexError):
            continue
    if total <= 0 or last <= 0:
        return None
    return size / (total / last)


def _extract_surround_stream(path: Path, track_id: str) -> dict:
    """A raw Dolby Digital (Plus), DTS or Dolby TrueHD / MLP stream
    (``_SURROUND_STREAM_EXTS``), read with ffprobe: its codec (the format
    label), channels, sample rate, bit depth, bitrate and length.  Such a
    file has no tags: the title is its file name.  The length of a TrueHD,
    MLP or DTS-HD stream — or of one whose header states none — is read by
    walking the stream (``_stream_walk_seconds``)."""
    import json as _json
    try:
        r = forksafe.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format",
             "-show_streams", "-select_streams", "a:0", str(path)],
            capture_output=True, text=True, timeout=_PROBE_TIMEOUT_S)
    except FileNotFoundError as exc:            # (ffprobe itself: not the file missing)
        raise RuntimeError(f"ffprobe is not installed: {exc}") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"ffprobe timed out on {path}") from None
    info = _json.loads(r.stdout or "{}") if r.returncode == 0 else {}
    streams = info.get("streams") or []
    if not streams:
        raise ValueError(f"no audio stream ffprobe can read: {path}")
    st, fmt_info = streams[0], info.get("format") or {}
    codec = (st.get("codec_name") or "").lower()
    if codec == "dts":
        label = _dts_label(st.get("profile") or "")
    else:
        label = _SURROUND_CODEC_LABEL.get(codec) or FORMAT_NAMES.get(path.suffix.lower(), codec.upper())

    def _num(*vals):
        for v in vals:
            try:
                f = float(v)
            except (TypeError, ValueError):
                continue
            if f > 0:
                return f
        return None

    duration = _num(st.get("duration"), fmt_info.get("duration"))
    if duration is None or codec in ("truehd", "mlp") or label.startswith("DTS-HD"):
        duration = _stream_walk_seconds(path) or duration or _head_rate_seconds(path)
    bits = _num(st.get("bits_per_raw_sample"), st.get("bits_per_sample"))
    bitrate = _num(st.get("bit_rate"), fmt_info.get("bit_rate"))
    rate = _num(st.get("sample_rate"))
    ch = _num(st.get("channels"))
    return {
        "id": track_id,
        "path": str(path),
        "format": label,
        "duration": duration or 0.0,
        "bitrate": int(bitrate) if bitrate else None,
        "channels": int(ch) if ch else None,
        "sample_rate": int(rate) if rate else None,
        "bit_depth": int(bits) if bits else None,
        "title": title_from_filename(path.name),
    }


def _mp4(path: Path, track_id: str) -> dict:
    audio = MP4(path)
    tags = audio.tags or {}

    def g(key, default=""):
        v = tags.get(key, [default])
        if not v:
            return default
        # A freeform ``----:`` atom holds bytes (``str()`` would give "b'…'").
        return v[0].decode("utf-8", "replace") if isinstance(v[0], bytes) else str(v[0])

    def gm(key, sep):
        """Every value of a repeated text atom, joined (``join_values``)."""
        return join_values([x for x in (tags.get(key) or []) if not isinstance(x, bytes)], sep)

    # ``tags.get("trkn", default)`` returns the default only when the key is
    # absent — an explicit empty list, or a 1-element tuple from a malformed
    # atom, would still crash a later ``trkn[1]`` access.  Normalise to a
    # 2-tuple here so downstream code can index freely.
    def _pair(raw):
        v = raw[0] if raw else None
        if not isinstance(v, tuple):
            return (None, None)
        if len(v) < 2:
            return (v[0] if v else None, None)
        return v

    trkn = _pair(tags.get("trkn") or [(None, None)])
    disk = _pair(tags.get("disk") or [(None, None)])

    # Codec detection.  Mutagen reads the codec from the sample entry:
    # "alac", or "mp4a.<object type>[.<audio object type>]" ("mp4a.40.2" —
    # AAC), "ac-3" … — the same answer ffprobe gives, without a ~20 ms
    # process per file.  Only a bare "mp4a" (or no codec at all: an entry
    # mutagen couldn't read further, as some older iTunes Match exports
    # write) is ambiguous; ffprobe reads the elementary-stream header then.
    codec = (getattr(audio.info, "codec", "") or "").lower()
    fmt: str | None = None
    if codec.startswith("alac"):
        fmt = "ALAC"
    elif codec in _MP4_DOLBY:
        fmt = _MP4_DOLBY[codec]          # Dolby Digital (Plus): not AAC
    elif codec not in ("", "mp4a"):
        fmt = "AAC"
    else:
        try:
            probed = forksafe.run(
                ["ffprobe", "-v", "quiet",
                 "-select_streams", "a:0",
                 "-show_entries", "stream=codec_name",
                 "-of", "default=noprint_wrappers=1:nokey=1",
                 str(path)],
                capture_output=True, text=True, timeout=10,
            )
            if probed.returncode == 0:
                codec_name = (probed.stdout or "").strip().lower()
                if codec_name == "alac":
                    fmt = "ALAC"
                elif codec_name in _FFPROBE_DOLBY:
                    fmt = _FFPROBE_DOLBY[codec_name]
                elif codec_name == "aac":
                    fmt = "AAC"
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            pass

    if fmt is None:
        # Neither says ALAC: AAC.  Note we never produce the old "ALAC/AAC"
        # combo string — we pick one side and commit, so the column stays
        # canonical.
        fmt = "ALAC" if codec.startswith("alac") else "AAC"

    bitrate = getattr(audio.info, "bitrate", None)
    if fmt == "ALAC" and (audio.info.length or 0) > 0:
        # (mutagen states ALAC's uncompressed rate: the file's real one, as
        # for FLAC)
        try:
            bitrate = int(path.stat().st_size * 8 / audio.info.length)
        except OSError:
            pass
    d: dict = {
        "id": track_id,
        "path": str(path),
        "format": fmt,
        "duration": audio.info.length,
        "bitrate": bitrate,
        "channels": ((_dolby_mp4_channels(path) if fmt in ("AC-3", "E-AC-3") else None)
                     or audio.info.channels),
        "sample_rate": audio.info.sample_rate,
        # (a bit depth only for ALAC: a lossy codec has none — the sample
        # entry's 16 is no property of the audio)
        "bit_depth": getattr(audio.info, "bits_per_sample", None) if fmt == "ALAC" else None,
        "title": gm("\xa9nam", TEXT_SEP) or path.stem,
        "artist": gm("\xa9ART", NAME_SEP),
        "album_artist": gm("aART", NAME_SEP),
        "album": gm("\xa9alb", TEXT_SEP),
        "composer": gm("\xa9wrt", NAME_SEP),
        "comment": g("\xa9cmt"),
        "label": g("----:com.apple.iTunes:LABEL", "") or g("\xa9grp", ""),
        "isrc": g("----:com.apple.iTunes:ISRC", ""),
        "game": _mp4_game(tags, g),
        "bpm": _float(g("tmpo", None)),
        "genre": _list(tags.get("\xa9gen", [])),
        "year": _year(g("\xa9day", None)),
        "track_number": trkn[0] or None,
        "total_tracks": trkn[1] or None,            # (0: not stated)
        "disc_number": disk[0] or None,
        "total_discs": disk[1] or None,
    }
    covers = tags.get("covr", [])
    if covers:
        d["cover_art"] = _cover_b64(bytes(covers[0]))
    # ReplayGain as iTunes-style freeform atoms (any case of the name)
    freeform = {k.split(":", 2)[-1].lower(): v for k, v in tags.items()
                if isinstance(k, str) and k.startswith("----:")}
    d.update(_replaygain_from_vorbis(
        {k: [x.decode("utf-8", "replace") if isinstance(x, bytes) else str(x) for x in v]
         for k, v in freeform.items()}))
    norm = freeform.get("itunnorm")
    d["soundcheck_read"] = True
    if norm:                                    # iTunes Sound Check
        x = norm[0]
        d.update(_soundcheck_fields(x.decode("latin-1") if isinstance(x, bytes) else x))
    return d


# ── Vorbis comment (Ogg, Opus) ────────────────────────────────────────────────

def vorbis_picture(tags) -> "tuple[bytes, str] | tuple[None, None]":
    """The cover in a Vorbis comment block (Ogg Vorbis, Opus): a
    ``METADATA_BLOCK_PICTURE`` (a base64 FLAC picture block — the front cover,
    type 3, first, else the first with data), else the old ``COVERART``
    (base64 image bytes, ``COVERARTMIME``).  ``(bytes, mime)`` or
    ``(None, None)``.  Shared by the scan (``_vorbis``) and the cover
    endpoint (``api/art._extract_cover``) — until 2.1.2 only the endpoint
    read these pictures, so the scan stored no cover for such a file."""
    import base64 as _b64
    from mutagen.flac import Picture
    if not tags:
        return None, None
    pics = []
    for b64 in tags.get("metadata_block_picture", []) or []:
        try:
            pic = Picture(_b64.b64decode(b64))
        except Exception:                               # noqa: BLE001 — one bad block never hides another
            continue
        if pic.data and pic.mime != "-->":          # ("-->": a URL link, not an image)
            pics.append(pic)
    pic = next((p for p in pics if p.type == 3), pics[0] if pics else None)
    if pic is not None:
        return pic.data, (pic.mime or "image/jpeg")
    for b64 in tags.get("coverart", []) or []:
        try:
            data = _b64.b64decode(b64)
        except Exception:                               # noqa: BLE001
            continue
        if data:
            mime = (tags.get("coverartmime", []) or ["image/jpeg"])[0] or "image/jpeg"
            return data, mime
    return None, None


def _vorbis(path: Path, track_id: str, audio, fmt: str) -> dict:
    tags = audio.tags or {}

    def g(key, default=""):
        v = tags.get(key.lower(), [])
        return v[0] if v else default

    def gm(key, sep):
        """Every value of a repeated comment, joined (``join_values``)."""
        return join_values(tags.get(key.lower(), []), sep)

    trck = g("tracknumber")
    tpos = g("discnumber")
    # (a nominal bitrate of 0 stays none: the remote length check
    # — ``partial_length`` — takes such a file as one to read whole)
    bitrate = getattr(audio.info, "bitrate", None)
    out: dict = {
        "id": track_id,
        "path": str(path),
        "format": fmt,
        "duration": audio.info.length,
        "bitrate": bitrate,
        "channels": audio.info.channels,
        # (Opus has no sample-rate field: it always decodes at 48 kHz —
        # reading ``info.sample_rate`` raised and dropped every tag)
        "sample_rate": getattr(audio.info, "sample_rate", None) or (48000 if fmt == "Opus" else None),
        "title": gm("title", TEXT_SEP) or path.stem,
        "artist": gm("artist", NAME_SEP),
        "album_artist": gm("albumartist", NAME_SEP) or gm("album_artist", NAME_SEP),
        "album": gm("album", TEXT_SEP),
        "composer": gm("composer", NAME_SEP),
        "comment": g("comment") or g("description"),
        "label": g("organization") or g("label"),
        "isrc": g("isrc"),
        "game": (g("game") or "").strip(),
        "bpm": _float(g("bpm", None)),
        "genre": split_genres(tags.get("genre", [])),
        "year": _year(g("date", None)),
        "track_number": _int(trck),
        "total_tracks": _vorbis_total(g, trck, "tracktotal", "totaltracks"),
        "disc_number": _int(tpos),
        "total_discs": _vorbis_total(g, tpos, "disctotal", "totaldiscs"),
    }
    out.update(_replaygain_from_vorbis(tags))
    img, mime = vorbis_picture(tags)
    if img:
        out["cover_art"] = _cover_b64(img, mime)
    return out


# ── SID (C64) ────────────────────────────────────────────────────────────────

# Real SID files top out well under 64 KB; cap the whole-file read used for
# the HVSC MD5 so a mislabelled huge ``.sid`` can't exhaust memory.
_SID_MAX_BYTES = 1024 * 1024


def _psid_sid_address_ok(b: int) -> bool:
    """Is ``b`` a valid PSID v3/v4 second / third SID address byte ($Dxx0's
    middle part): even, in $42–$7F or $E0–$FE (the PSID spec)."""
    return b % 2 == 0 and (0x42 <= b <= 0x7F or 0xE0 <= b <= 0xFE)


def psid_chip_count(header: bytes) -> int:
    """SID chips a PSID / RSID tune plays (1..3), from its header: a valid
    ``secondSIDAddress`` (offset 0x7A, v3+) adds the second chip, a valid
    ``thirdSIDAddress`` (0x7B, v4+, another address) the third — the
    addresses sidplayfp maps the chips at, so this is what it plays.  (The
    flags' model bits for the extra chips mean nothing without an address.)
    Pure."""
    if len(header) < 0x7C or header[:4] not in (b"PSID", b"RSID"):
        return 1
    version = struct.unpack(">H", header[4:6])[0]
    if version < 3 or not _psid_sid_address_ok(header[0x7A]):
        return 1
    if version >= 4 and _psid_sid_address_ok(header[0x7B]) and header[0x7B] != header[0x7A]:
        return 3
    return 2


def _extract_sid(path: Path, track_id: str) -> dict:
    """Parse PSID/RSID binary header to extract SID metadata."""
    from soniqboom.config import settings

    # Read the whole file once: the header drives metadata, and the MD5 of the
    # ENTIRE file is the key HVSC's Songlengths database is indexed by.  SID
    # files are tiny (2–64 KB), so this is cheap — and for remote tracks the
    # ``path`` here is a temp file holding the full download (HEADER_BUDGET is
    # None for .sid), so the MD5 matches the real file.  Cap the read so a
    # mislabelled giant ``.sid`` can't be slurped into RAM — anything over the
    # cap isn't a real SID and won't match HVSC anyway.
    with open(path, "rb") as f:
        data = f.read(_SID_MAX_BYTES)
    header = data[:124]
    sid_md5 = hashlib.md5(data).hexdigest()

    if len(header) < 118 or header[0:4] not in (b"PSID", b"RSID"):
        return {
            "id": track_id, "path": str(path), "title": path.stem,
            "format": "SID", "duration": float(settings.sid_default_duration),
            "genre": ["Chiptune", "C64"], "sid_md5": sid_md5,
        }

    version = struct.unpack(">H", header[4:6])[0]

    # PSID/RSID header string fields are ISO-8859-1 by spec — decode as
    # Latin-1-native so accented names (Hülsbeck, Følner, …) aren't corrupted
    # by the CP437 fallback that trackers need.
    title_raw     = _decode_tracker_str(header[22:54], latin1_native=True)
    artist_raw    = _decode_tracker_str(header[54:86], latin1_native=True)
    copyright_raw = _decode_tracker_str(header[86:118], latin1_native=True)

    # Subsong info (bytes 14-17)
    subsongs = struct.unpack(">H", header[14:16])[0]
    default_song = struct.unpack(">H", header[16:18])[0]

    # SID model & channel count (PSID v2+, flags at offset 0x76 = 118)
    sid_model: str | None = None
    channels = 1
    if version >= 2 and len(header) >= 120:
        flags = struct.unpack(">H", header[0x76:0x78])[0]
        sid_bits = (flags >> 4) & 0x03
        sid_model = {0: None, 1: "6581", 2: "8580", 3: "6581/8580"}.get(sid_bits)
        # The second / third SID chips: their addresses (PSID v3 / v4) — what
        # sidplayfp plays, and what makes a stereo render (2.3.0; before, the
        # extra chips' model bits counted, address or not).
        channels = psid_chip_count(header)

    # Try to extract a 4-digit year from the copyright string
    year: int | None = None
    m = re.search(r"\b(19|20)\d{2}\b", copyright_raw)
    if m:
        year = int(m.group())

    d: dict = {
        "id": track_id,
        "path": str(path),
        "format": "SID",
        "title": title_raw or path.stem,
        "artist": artist_raw,
        "comment": copyright_raw,
        "year": year,
        "duration": float(settings.sid_default_duration),
        "genre": ["Chiptune", "C64"],
        "subsongs": subsongs if subsongs and subsongs > 1 else None,
        "channels": channels,
        "sid_md5": sid_md5,
    }
    if sid_model:
        d["sid_model"] = sid_model

    # ── HVSC enrichment ──────────────────────────────────────────────
    # When the user has pointed at the High Voltage SID Collection
    # documents folder, swap our default-duration estimate for the real
    # per-subsong durations and attach the STIL commentary blob.  Durations
    # match by the cached whole-file MD5 (works local OR remote); STIL is
    # path-keyed, so it resolves here only for LOCAL files at their canonical
    # HVSC paths — remote tracks pick up STIL in the re-apply pass, which has
    # the real remote path (this ``path`` is a temp file for remote scans).
    try:
        from soniqboom.core.hvsc import get_hvsc
        hvsc = get_hvsc()
        if hvsc.is_configured():
            durations = hvsc.lookup_durations_by_md5(sid_md5)
            if durations:
                d["duration"]    = durations[0]
                d["hvsc_lengths"] = durations
                # Update subsong count if HVSC disagrees with the PSID header.
                if len(durations) > 1:
                    d["subsongs"] = len(durations)
            stil = hvsc.lookup_stil(path, md5=sid_md5)
            if stil and stil.get("text"):
                d["stil"] = stil["text"]
    except Exception:
        log.exception("HVSC enrichment failed for %s", path)

    # The default tune (header start song, 1-based) when it isn't tune 1: the
    # bare track id plays it, so it is recorded (0-based) for the Subsonic tune
    # ids and the web picker, and the track's duration is ITS length.
    start = sid_default_tune(default_song, d.get("subsongs"))
    if start:
        d["start_subsong"] = start
        lengths = d.get("hvsc_lengths")
        if lengths and start < len(lengths) and lengths[start]:
            d["duration"] = lengths[start]

    return d


def sid_default_tune(start_song, count) -> int | None:
    """0-based index of a multi-tune file's default tune from its 1-based
    start song (PSID/RSID header word, SNDH ``!#``) and tune count — only when
    it is a valid tune other than tune 1, else None (the ``start_subsong``
    field's convention)."""
    if (isinstance(start_song, int) and isinstance(count, int)
            and 2 <= start_song <= count):
        return start_song - 1
    return None


# ── MIDI ─────────────────────────────────────────────────────────────────────

def _extract_midi(path: Path, track_id: str) -> dict:
    """Extract MIDI metadata via mido."""
    try:
        import mido
    except ImportError:
        log.warning("mido not installed — MIDI metadata will be minimal")
        return {
            "id": track_id, "path": str(path), "title": path.stem,
            "format": "MIDI", "duration": 0.0, "genre": ["MIDI"],
        }

    try:
        smf = riff_midi_data(_read_head(path, _RMI_MAX)) if path.suffix.lower() == ".rmi" else None
        mid = mido.MidiFile(file=io.BytesIO(smf)) if smf else mido.MidiFile(str(path))
    except Exception as exc:
        log.warning("Failed to parse MIDI file %s: %s", path, exc)
        return {
            "id": track_id, "path": str(path), "title": path.stem,
            "format": "MIDI", "duration": 0.0, "genre": ["MIDI"],
        }

    duration = mid.length  # seconds (float)

    # Look for track_name meta messages
    title = ""
    for track in mid.tracks:
        for msg in track:
            if msg.type == "track_name" and msg.name.strip():
                title = msg.name.strip()
                break
        if title:
            break

    # Collect distinct channels and program changes
    used_channels: set[int] = set()
    program_numbers: set[int] = set()
    for track in mid.tracks:
        for msg in track:
            if hasattr(msg, "channel"):
                used_channels.add(msg.channel)
            if msg.type == "program_change":
                program_numbers.add(msg.program)

    # Map General MIDI program numbers to names
    instruments = [_GM_PROGRAMS.get(p, f"Program {p}") for p in sorted(program_numbers)]

    return {
        "id": track_id,
        "path": str(path),
        "format": MIDI_VARIANT_FORMATS.get(path.suffix.lower(), "MIDI"),
        "title": title or path.stem,
        "duration": duration,
        "genre": ["MIDI"],
        "channels": len(used_channels) if used_channels else None,
        "instruments": instruments if instruments else None,
        "patterns": len(mid.tracks),  # stored as midi_tracks via patterns field
    }


_RMI_MAX = 16 * 1024 * 1024
_MIDIRENDER_INFO_TIMEOUT_S = 20


def riff_midi_data(raw: bytes) -> "bytes | None":
    """The Standard MIDI file a RIFF MIDI file (``RIFF`` … ``RMID``) holds —
    its ``data`` chunk; None when ``raw`` isn't one.  Pure."""
    if len(raw) < 20 or raw[:4] != b"RIFF" or raw[8:12] != b"RMID":
        return None
    pos = 12
    while pos + 8 <= len(raw):
        cid, size = raw[pos:pos + 4], struct.unpack_from("<I", raw, pos + 4)[0]
        if cid == b"data":
            body = raw[pos + 8:pos + 8 + size]
            return body if body[:4] == b"MThd" else None
        pos += 8 + size + (size & 1)
    return None


def find_midirender() -> "str | None":
    """midirender (soniqboom/native/midirender): ``renderers.midirender_path``
    or on PATH."""
    return _find_atari_binary("midirender_path", "midirender")


def midirender_info(path: "Path | str", binary: "str | None" = None,
                    timeout: float = _MIDIRENDER_INFO_TIMEOUT_S,
                    song: "int | None" = None) -> "dict[str, str]":
    """``midirender -i`` of the MIDI-family song ``path``: ``seconds`` (its
    length), ``loop_start`` / ``loop_end``, ``songs``, ``title``,
    ``copyright``; empty without midirender, for a file its sequencer can't
    load, or after ``timeout``.  ``song``: of that song (0-based, ``-n``) of
    a file holding several (XMIDI).  Blocking (a short subprocess)."""
    binary = binary or find_midirender()
    if not binary:
        return {}
    return _run_info([binary, "-i", *(["-n", str(int(song))] if song is not None else []),
                      str(path)], timeout)


# ── XMIDI files holding several songs ───────────────────────────────────────
# An XMIDI file is an IFF "FORM XDIR" (an INFO chunk: the song count, 16-bit
# little-endian) then a "CAT XMID" of one "FORM XMID" per song (TIMB, RBRN,
# EVNT chunks) — midirender's ``-n`` numbers them from 0 in that order.  A
# game keeps a scene's songs in one file, often with songs that play no note
# (The Legend of Kyrandia 2: initialisation stubs first): those are no tunes.
# Each song that plays a note is a tune of its own; the record lists them
# (``xmidi_tune_fields``): ``tune_slots`` the song each tune plays (also the
# mark "read" — a single-song file's is ``[0]``), with several ``subsongs``
# and each one's length as midirender gives it (``tune_lengths``).
_XMIDI_MAX_BYTES = 16 * 1024 * 1024


def _xmidi_varlen(ev: bytes, i: int) -> "tuple[int, int]":
    """A MIDI variable-length number at ``ev[i]``: ``(value, next index)``."""
    v = 0
    while i < len(ev):
        b = ev[i]
        i += 1
        v = (v << 7) | (b & 0x7F)
        if not b & 0x80:
            break
    return v, i


def _xmidi_plays_note(ev: bytes) -> bool:
    """Does an XMIDI EVNT chunk's event stream play a note (a note-on of
    non-zero velocity before its end-of-track — what midirender counts as
    one)?  XMIDI: a byte below 0x80 is a delay, no running status, a note-on
    carries its duration (a variable-length number).  (A song whose notes
    the synth plays silent — at volume 0 all through — would still count: a
    render tells, not this.)  Pure."""
    i, n = 0, len(ev)
    while i < n:
        b = ev[i]
        if b < 0x80:
            i += 1                                      # (a delay)
            continue
        hi = b & 0xF0
        if b == 0xFF:                                   # meta: type, length, data
            if i + 1 >= n or ev[i + 1] == 0x2F:
                return False                            # (the end of the track)
            ln, j = _xmidi_varlen(ev, i + 2)
            i = j + ln
        elif b in (0xF0, 0xF7):                         # SysEx: length, data
            ln, j = _xmidi_varlen(ev, i + 1)
            i = j + ln
        elif hi == 0x90:                                # note, velocity, duration
            if i + 2 < n and ev[i + 2] & 0x7F:
                return True
            i = _xmidi_varlen(ev, i + 3)[1]
        elif hi in (0xC0, 0xD0):
            i += 2
        elif hi in (0x80, 0xA0, 0xB0, 0xE0):
            i += 3
        else:
            i += 1
    return False


def xmidi_songs(data: bytes) -> "list[bool] | None":
    """The songs of the XMIDI file ``data`` in ``-n`` order: for each, does
    it play a note (``_xmidi_plays_note``)?  At most the INFO chunk's count
    of them.  None for bytes that aren't an XMIDI file read this way ("FORM"
    … "XDIR" then "CAT " … "XMID").  Pure."""
    if len(data) < 12 or data[:4] != b"FORM" or data[8:12] != b"XDIR":
        return None
    form_end = min(len(data), 8 + int.from_bytes(data[4:8], "big"))
    count = None
    pos = 12
    while pos + 8 <= form_end:
        size = int.from_bytes(data[pos + 4:pos + 8], "big")
        if data[pos:pos + 4] == b"INFO" and size >= 2 and pos + 10 <= len(data):
            count = int.from_bytes(data[pos + 8:pos + 10], "little")
        pos += 8 + size + (size & 1)
    pos = form_end + (form_end & 1)
    if data[pos:pos + 4] != b"CAT " or data[pos + 8:pos + 12] != b"XMID":
        return None
    cat_end = min(len(data), pos + 8 + int.from_bytes(data[pos + 4:pos + 8], "big"))
    pos += 12
    songs: list[bool] = []
    while pos + 12 <= cat_end and (count is None or len(songs) < count):
        if data[pos:pos + 4] != b"FORM" or data[pos + 8:pos + 12] != b"XMID":
            break
        size = int.from_bytes(data[pos + 4:pos + 8], "big")
        end = min(cat_end, pos + 8 + size)
        q, plays = pos + 12, False
        while q + 8 <= end:
            csize = int.from_bytes(data[q + 4:q + 8], "big")
            if data[q:q + 4] == b"EVNT":
                plays = _xmidi_plays_note(data[q + 8:min(end, q + 8 + csize)])
                break
            q += 8 + csize + (csize & 1)
        songs.append(plays)
        pos += 8 + size + (size & 1)
    return songs or None


def xmidi_tune_fields(path: "Path | str", info: "dict[str, str] | None" = None) -> dict:
    """The tune list of the XMIDI file ``path`` for its record (see above):
    ``tune_slots``; with several tunes ``subsongs`` and ``tune_lengths``
    (``midirender -i -n``; 0 where unknown); the length of its first tune as
    ``duration`` when that isn't the file's first song or there are several.
    ``info``: midirender's ``-i`` of the file's first song when at hand (the
    scan's).  {} for a file that can't be read as XMIDI, and — without
    midirender — for one whose tunes' lengths it would need.  Blocking (a
    short subprocess per tune, for a file with several or whose first song is
    none)."""
    try:
        if os.path.getsize(path) > _XMIDI_MAX_BYTES:
            return {}
        with open(path, "rb") as fh:
            songs = xmidi_songs(fh.read())
    except OSError:
        return {}
    if songs is None:
        return {}
    slots = [i for i, plays in enumerate(songs) if plays]
    out: dict = {"tune_slots": slots}
    if len(slots) > 1 or (slots and slots[0] != 0):
        binary = find_midirender()
        if not binary:
            return {}                   # (no list without its lengths: read once midirender is here)
        lens = [round(_info_seconds(info if (s == 0 and info) else
                                    midirender_info(path, binary, song=s)), 2)
                for s in slots]
        if len(slots) > 1:
            out["subsongs"] = len(slots)
            out["tune_lengths"] = lens
        if lens[0] > 0:
            out["duration"] = lens[0]
        elif slots[0] != 0:
            out["duration"] = 0.0       # (not its first song's: unknown until it renders)
    return out


def is_dmx_mus(head: bytes) -> bool:
    """Does ``head`` start a DMX MUS song (Doom and the games on its sound
    library): "MUS" + 0x1A, a score inside the file?  Its ``.mus`` is uade's
    UFO and the C64 Sidplayer's suffix too.  Pure."""
    if len(head) < 16 or head[:4] != b"MUS\x1a":
        return False
    score_len, score_start = struct.unpack_from("<HH", head, 4)
    return score_len > 0 and score_start >= 16


def is_gmf_song(head: bytes) -> bool:
    """Does ``head`` start a GMF song (Adventure Soft's: Simon the Sorcerer
    names its songs ``MOD<n>.MUS``)?  "GMF" + 0x01.  Pure."""
    return head[:4] == b"GMF\x01" and len(head) > 8


def _extract_game_midi(path: Path, track_id: str, fmt: str,
                       info: "dict[str, str] | None" = None) -> dict:
    """A game MIDI song (XMI, DMX MUS, HMI / HMP, GMF, KLM) or a RIFF MIDI
    file's metadata from midirender (``midirender_info``): its title, the
    length it plays (0 without midirender — backfilled from a render), the
    copyright as the comment.  An XMI file's songs: ``xmidi_tune_fields``
    (each that plays a note a tune of its own)."""
    name = Path(str(path).split("::")[-1]).stem
    if info is None:
        info = midirender_info(path) if "::" not in str(path) else {}
    d: dict = {
        "id": track_id,
        "path": str(path),
        "format": fmt,
        "title": _game_name(info.get("title") or "") or name,
        "duration": round(_info_seconds(info), 2),
        "genre": ["MIDI"],
    }
    if _game_name(info.get("copyright") or ""):
        d["comment"] = _game_name(info["copyright"])
    if fmt == GAME_MIDI_FORMATS[".xmi"] and "::" not in str(path):
        d.update(xmidi_tune_fields(path, info))
    return d


# ── libgme chiptune (NSF / SPC / GBS / VGM / AY / KSS / SAP / HES / GYM) ──

# Rippers fill unknown header fields with a placeholder rather than leaving
# them blank ("<?>" is the NSF/GBS convention).  Never an album, never an
# artist (``_extract_gme`` filters both through ``_game_name``).
_GAME_PLACEHOLDERS = frozenset({"<?>", "?", "??", "???", "unknown", "n/a", "-"})


def _game_name(raw: str) -> str:
    """A header's game-name field, trimmed with inner whitespace collapsed —
    or ``""`` when it is empty, a ripper placeholder, or not text at all
    (control characters ⇒ a binary/garbage field, never shown as an album)."""
    if not raw:
        return ""
    if any(ord(c) < 32 or ord(c) == 127 for c in raw):
        return ""
    s = " ".join(raw.split())
    if not s or s.lower() in _GAME_PLACEHOLDERS:
        return ""
    return s


def _nsfe_auth(path: Path) -> tuple[str, str]:
    """``(game, artist)`` from an NSFe file's ``auth`` chunk.

    NSFe is chunked (``[u32 LE size][4-byte id][data]`` after the ``NSFE``
    magic); ``auth`` holds four NUL-terminated strings — game title, artist,
    copyright, ripper.  Walks chunk HEADERS only (seeking past each body), so
    a large ``DATA`` chunk is never read; a truncated partial fetch simply
    ends the walk."""
    try:
        with open(path, "rb") as f:
            if f.read(4) != b"NSFE":
                return "", ""
            for _ in range(64):                    # a real file has < 10 chunks
                h = f.read(8)
                if len(h) < 8:
                    break
                size, cid = struct.unpack("<I4s", h)
                if cid == b"auth":
                    fields = f.read(min(size, 4096)).split(b"\x00")
                    game = _decode_tracker_str(fields[0]) if fields else ""
                    artist = _decode_tracker_str(fields[1]) if len(fields) > 1 else ""
                    return game, artist
                if cid == b"NEND":
                    break
                f.seek(size, 1)
    except (OSError, struct.error) as exc:
        _swallow_io(exc)
    return "", ""


# SPC extended ID666 ("xid6") — after the 64 KB RAM dump + DSP/extra RAM.
_SPC_XID6_OFFSET = 0x10200
_SPC_XID6_MAX = 0x4000          # the real chunk is a few hundred bytes


def _spc_xid6_year(path: Path) -> "int | None":
    """The year an SPC's extended ID666 (``xid6``) tag states (sub-chunk
    0x14: its value in the header's length field), or None."""
    try:
        with open(path, "rb") as f:
            f.seek(_SPC_XID6_OFFSET)
            blob = f.read(_SPC_XID6_MAX)
    except OSError as exc:
        _swallow_io(exc)
        return None
    if len(blob) < 8 or blob[:4] != b"xid6":
        return None
    end = min(8 + struct.unpack_from("<I", blob, 4)[0], len(blob))
    pos = 8
    while pos + 4 <= end:
        sid, typ = blob[pos], blob[pos + 1]
        length = struct.unpack_from("<H", blob, pos + 2)[0]
        pos += 4
        if typ == 0:
            if sid == 0x14 and 1980 <= length <= 2100:
                return length
            continue
        pos += (length + 3) & ~3
    return None


def _spc_xid6_game(path: Path) -> str:
    """The game name from an SPC's extended ID666 (``xid6``) chunk, or ``""``.

    The fixed ID666 game field is 32 bytes, so longer names are cut off
    ("Street Fighter 2 - The World Warr"); the extended tag's sub-chunk 0x02
    holds the full string.  Sub-chunk header: id u8, type u8, length u16 LE;
    type 0 keeps its value in the length field (no payload), otherwise the
    payload is ``length`` bytes padded to 4.  Anything malformed → ``""``."""
    try:
        with open(path, "rb") as f:
            f.seek(_SPC_XID6_OFFSET)
            blob = f.read(_SPC_XID6_MAX)
    except OSError as exc:
        _swallow_io(exc)
        return ""
    if len(blob) < 8 or blob[:4] != b"xid6":
        return ""
    end = min(8 + struct.unpack_from("<I", blob, 4)[0], len(blob))
    pos = 8
    while pos + 4 <= end:
        sid, typ = blob[pos], blob[pos + 1]
        length = struct.unpack_from("<H", blob, pos + 2)[0]
        pos += 4
        if typ == 0:
            continue
        if pos + length > end:
            break
        if sid == 0x02 and typ == 1:
            return _game_name(_decode_tracker_str(blob[pos:pos + length]))
        pos += (length + 3) & ~3
    return ""


# GD3 lives at the END of a VGM (after the command stream).  A .vgz is gzip, so
# reaching it means decompressing up to that point — capped so a corrupt or
# hostile offset can't make the scan worker inflate gigabytes.
_VGM_MAX_GD3_OFFSET = 64 * 1024 * 1024
_GD3_MAX_BYTES = 64 * 1024


def _vgm_gd3(path: Path) -> dict[str, str]:
    """``{"track", "game", "author"}`` from a VGM/VGZ GD3 tag (English field,
    Japanese fallback), or ``{}``.

    Reads the 0x18-byte header, then seeks straight to the GD3 block (a gzip
    stream's forward seek decompresses-and-discards without buffering the
    whole file).  GD3 strings are NUL-terminated UTF-16LE in a fixed order:
    track EN/JP, game EN/JP, system EN/JP, author EN/JP, date, ripper, notes."""
    import gzip
    try:
        with open(path, "rb") as raw:
            gz = raw.read(2) == b"\x1f\x8b"
            raw.seek(0)
            f = gzip.GzipFile(fileobj=raw) if gz else raw
            try:
                hdr = f.read(0x18)
                if len(hdr) < 0x18 or hdr[:4] != b"Vgm ":
                    return {}
                gd3_rel = struct.unpack_from("<I", hdr, 0x14)[0]
                off = 0x14 + gd3_rel
                if not gd3_rel or off > _VGM_MAX_GD3_OFFSET:
                    return {}
                f.seek(off)
                th = f.read(12)
                if len(th) < 12 or th[:4] != b"Gd3 ":
                    return {}
                length = struct.unpack_from("<I", th, 8)[0]
                body = f.read(min(length, _GD3_MAX_BYTES))
            finally:
                if gz:
                    f.close()
    except Exception as exc:               # corrupt gzip/zlib stream, short file…
        _swallow_io(exc)                   # — never fail the whole extract
        return {}
    body = body[: len(body) - (len(body) % 2)]
    fields = body.decode("utf-16-le", "replace").split("\x00")

    def pick(en: int, jp: int) -> str:
        for i in (en, jp):
            if i < len(fields):
                v = " ".join(fields[i].split())
                if v and "�" not in v:
                    return v
        return ""

    return {"track": pick(0, 1), "game": pick(2, 3), "author": pick(6, 7),
            "date": pick(8, 8)}


def _extract_gme(path: Path, track_id: str) -> dict:
    """Best-effort header read for libgme-rendered chiptune formats.

    Most of these formats have a small, well-documented header with a
    title + artist string.  We parse just enough to display in the UI;
    detailed track-list metadata (multi-song NSFs, SPC ID666) needs
    the actual gme library and is left to the renderer.

    The GAME a console rip belongs to is read into ``album`` (provenance
    ``album_source="tag"``) from the header field each format defines for it:
    SPC ID666 game title (0x4E; the extended ``xid6`` tag's full name when
    the 32-byte field is full), the NSF name / NSFe ``auth`` game title, the
    GBS title, and the VGM/VGZ GD3 game name."""
    from soniqboom.config import settings
    ext = path.suffix.lower()
    fmt = FORMAT_NAMES.get(ext, ext.lstrip(".").upper())
    title = path.stem
    artist = ""
    game = ""
    duration = float(getattr(settings, "sid_default_duration", 180))
    subsongs = None
    default_tune = None
    year = None
    comment = ""
    fades = None
    try:
        with open(path, "rb") as f:
            hdr = f.read(256)
            # The tune count and the default tune: NSF / NSFe / GBS / AY /
            # SAP state them (NSFe and SAP a little further in) — what the
            # tune picker lists and a bare play starts with.
            if ext in (".nsf", ".nsfe", ".gbs", ".ay", ".sap"):
                from soniqboom.core.gme_render import header_tunes
                more = f.read(64 * 1024 - 256)
                subsongs, default_tune = header_tunes(hdr + more)
                if ext == ".sap":
                    from soniqboom.core.gme_render import sap_header
                    sap = sap_header(hdr + more)
                    from soniqboom.core.gme_render import tune_fades
                    fades = tune_fades(hdr + more, subsongs or 1)
                    title = sap.get("name") or title
                    artist = sap.get("author") or ""
                    year = _year_in(sap.get("date") or "")
    except OSError as exc:
        _swallow_io(exc)
        hdr = b""

    # NSF header (NES Sound Format) — 0x80 bytes, fields at fixed offsets.
    # The "name" field is the game (or, for a homebrew release, the album).
    if ext in (".nsf", ".nsfe") and hdr[:5] == b"NESM\x1a":
        title  = _decode_tracker_str(hdr[0x0E:0x2E])
        artist = _decode_tracker_str(hdr[0x2E:0x4E])
        game   = _game_name(title)
        year = _year_in(_decode_tracker_str(hdr[0x4E:0x6E]))     # (the copyright)
    # NSFe — chunked; the game/artist live in the ``auth`` chunk.
    elif ext in (".nsf", ".nsfe") and hdr[:4] == b"NSFE":
        g, a = _nsfe_auth(path)
        game = _game_name(g)
        if _game_name(a):
            artist = a
    # SPC700 ID666 (SNES) — 0x100 byte SPC header + 0xD0-byte ID666 block.
    # Byte 0x23 = 27 means "no ID666 tag" (the fields are then garbage).
    elif ext == ".spc" and hdr[:33] == b"SNES-SPC700 Sound File Data v0.30":
        title  = _decode_tracker_str(hdr[0x2E:0x4E])
        # The ID666 tag comes as text (the seconds / fade fields digits: the
        # artist at 0xB1) or binary (the artist at 0xB0).  Its date (0x9E) is
        # the day the SPC was dumped — the game's year only in the extended
        # tag (xid6 0x14).
        text_tag = all(c in b"0123456789 \0" for c in hdr[0xA9:0xB1])
        artist = _decode_tracker_str(hdr[0xB1:0xD1] if text_tag else hdr[0xB0:0xD0])
        if hdr[0x23] != 27 and len(hdr) >= 0xD0:
            comment = _decode_tracker_str(hdr[0x7E:0x9E])
            year = _spc_xid6_year(path)
        if len(hdr) > 0x6E and hdr[0x23] != 27:
            game = _game_name(_decode_tracker_str(hdr[0x4E:0x6E]))
            if game and b"\x00" not in hdr[0x4E:0x6E]:
                # A full field may be a cut-off name — prefer the extended tag.
                game = _spc_xid6_game(path) or game
    # GBS (Game Boy Sound) — 0x70 byte header; the title field is the game.
    elif ext == ".gbs" and hdr[:3] == b"GBS":
        title  = _decode_tracker_str(hdr[0x10:0x30])
        artist = _decode_tracker_str(hdr[0x30:0x50])
        game   = _game_name(title)
        year = _year_in(_decode_tracker_str(hdr[0x50:0x70]))     # (the copyright)
    # VGM / VGZ — GD3 tag (track, game, author, date).
    elif ext in (".vgm", ".vgz"):
        gd3 = _vgm_gd3(path)
        if gd3.get("track"):
            title = gd3["track"]
        if gd3.get("author"):
            artist = gd3["author"]
        game = _game_name(gd3.get("game", ""))
        year = _year_in(gd3.get("date") or "")
    # GYM (Mega Drive register dump): a GYMX header names the song and the
    # game; its length is its frame count (60 per second) — read off the
    # unpacked dump (a packed GYMX is zlib inside), plus the 8 s fade a looped
    # one is rendered with (``stream._render_gme``).
    elif ext == ".gym":
        title, game, duration = _gym_meta(path, title, duration)
    # Other formats fall back to filename; gme renderer will surface
    # the proper metadata when streaming.
    tune_lens = None
    if ext != ".gym":
        stated_default = duration
        duration = _gme_stated_duration(path, duration)
        if subsongs and subsongs > 1:
            tune_lens = _gme_tune_lengths(path, subsongs)
        elif ext in _GME_STATED_EXTS:
            # One tune: its stated length (as played) recorded as such — a
            # first play may replace ``duration`` with its render's length —
            # ``[]`` when it states none ("Skip short tunes").
            tune_lens = [duration] if duration != stated_default else []
            if tune_lens and ext in (".vgm", ".vgz"):
                fades = _vgm_fades(path)

    # A ripper placeholder ("<?>") or a garbage field names nobody — left
    # empty, the Modland apply can credit the real composer.
    artist = _game_name(artist)
    d = {
        "id": track_id,
        "path": str(path),
        "format": fmt,
        "title": title or path.stem,
        "duration": duration,
        "genre": ["Chiptune"],
    }
    if artist:
        d["artist"] = artist   # TrackMeta.artist is str — never None
    if game:
        d["album"] = game
        d["album_source"] = "tag"
        d["game_by_tag"] = game                # the header's own game name
    if year:
        d["year"] = year
    if comment and _game_name(comment):
        d["comment"] = comment
    if subsongs and subsongs > 1:
        # (the header's default tune is no ``start_subsong``: that maps the
        # wire for SID / SNDH only — ``stream._header_tuned``; a bare play of
        # these plays the default its probe decides)
        d["subsongs"] = subsongs
        if tune_lens:
            d["tune_lengths"] = tune_lens
    elif tune_lens is not None and gme_render_available():
        d["tune_lengths"] = tune_lens
    if fades and d.get("tune_lengths"):
        # (a SAP tune that ends at its TIME, a VGM that ends with its data:
        # no fade in its length)
        d["tune_fades"] = fades
    return d


def gme_render_available() -> bool:
    from soniqboom.core import gme_render
    return gme_render.is_available()


def _vgm_fades(path: Path) -> "list[float] | None":
    """``gme_render.tune_fades`` of the VGM / VGZ file ``path``."""
    from soniqboom.core import gme_render
    try:
        return gme_render.tune_fades(path.read_bytes(), 1)
    except OSError as exc:
        _swallow_io(exc)
        return None


def _gme_tune_lengths(path: Path, count: int) -> "list[float] | None":
    """Each tune's length as it plays, for a multi-tune file of a format that
    states lengths (NSFe, AY, SAP — ``gme_render.tune_lengths``); None
    otherwise."""
    from soniqboom.core import gme_render
    if not gme_render.is_available() or path.suffix.lower() not in _GME_STATED_EXTS:
        return None
    try:
        if path.stat().st_size > _GME_LENGTH_MAX_BYTES:
            return None
        data = path.read_bytes()
    except OSError as exc:
        _swallow_io(exc)
        return None
    return gme_render.tune_lengths(data, count)


_GYM_MAX_BYTES = 64 * 1024 * 1024
_GME_LENGTH_MAX_BYTES = 32 * 1024 * 1024
# libgme formats that can state a length (SPC ID666, VGM, NSFe, AY); plain
# NSF / GBS / KSS / HES never do, and libgme reads no SAP TIME tag — not
# worth reading at scan.
_GME_STATED_EXTS = frozenset({".spc", ".vgm", ".vgz", ".nsfe", ".ay", ".sap"})


def _gme_stated_duration(path: Path, default: float) -> float:
    """The default tune's length as it will play: the length the file states
    (SPC ID666, NSFe, VGM intro + loops; a VGM ZXTune plays: once through)
    plus its fade — exactly what ``stream._render_gme`` renders
    (``gme_render.render_plan``) — else
    ``default``."""
    from soniqboom.core import gme_render
    ext = path.suffix.lower()
    if not gme_render.is_available() or ext not in _GME_STATED_EXTS:
        return default
    try:
        if path.stat().st_size > _GME_LENGTH_MAX_BYTES:
            return default
        data = path.read_bytes()
    except OSError as exc:
        _swallow_io(exc)
        return default
    total, _fade = gme_render.render_plan(data, 0, default)
    return total


def _gym_meta(path: Path, title: str, duration: float) -> tuple[str, str, float]:
    """``(title, game, duration)`` of a GYM file — the GYMX header's song and
    game names, the dump's own length — falling back to the given title /
    duration (and no game) for whatever can't be read."""
    from soniqboom.core import gme_render
    try:
        if path.stat().st_size > _GYM_MAX_BYTES:
            return title, "", duration
        data = path.read_bytes()
    except OSError as exc:
        _swallow_io(exc)
        return title, "", duration
    game = ""
    head = gme_render.gymx_fields(data)
    if head is not None:
        title = _decode_tracker_str(data[4:36]) or title
        game = _game_name(_decode_tracker_str(data[36:68]))
    try:
        secs = gme_render.gym_seconds(gme_render.unpack_gym(data))
    except ValueError:
        secs = None
    if secs:
        duration = round(secs + (8.0 if head and head["loop_start"] else 0.0), 2)
    return title, game, duration


# ── DSD (.dsf / .dff / .wsd) ────────────────────────────────────────────────

def _dsd_quality_label(sample_rate: int | None) -> str:
    """Return ``DSDxxx`` based on the source rate.  DSD64 = 64×CD =
    2.8224 MHz; DSD128 = 5.6448 MHz; DSD256 = 11.2896 MHz; DSD512 = 22.5792 MHz."""
    if not sample_rate:
        return "DSD"
    # Round to nearest 100 kHz so we don't trip on 2822399 vs 2822400.
    rate = round(sample_rate / 100_000)
    if rate >= 220:
        return "DSD512"
    if rate >= 110:
        return "DSD256"
    if rate >= 55:
        return "DSD128"
    if rate >= 27:
        return "DSD64"
    return "DSD"


def _extract_dsd(path: Path, track_id: str) -> dict:
    """Pull duration / sample-rate / channels from a DSD file via ffprobe.

    Mutagen's DSD support is limited (DSF only, and even then the
    tag-reading path is fragile) and we already require ffmpeg for the
    actual transcode — using ffprobe keeps the extractor path consistent
    across all three DSD containers (DSF/DFF/WSD)."""
    from soniqboom.config import settings
    import json
    import subprocess

    ext = path.suffix.lower()
    bin_ = settings.ffmpeg_path
    # ffprobe lives alongside ffmpeg; derive its path from the configured
    # ffmpeg binary so installations with a custom ffmpeg also find ffprobe.
    if bin_:
        probe = str(Path(bin_).parent / "ffprobe")
        if not Path(probe).exists():
            probe = "ffprobe"
    else:
        probe = "ffprobe"

    d: dict = {
        "id": track_id,
        "path": str(path),
        "title": path.stem,
        "format": "DSD",
    }
    try:
        out = forksafe.run(
            [probe, "-v", "error",
             "-show_entries",
             "stream=codec_name,sample_rate,channels,duration:format=duration,size,bit_rate:format_tags",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=15,
        )
        if out.returncode != 0:
            log.warning("ffprobe failed on %s (%s): %s",
                        path, ext, (out.stderr or "").strip()[:200])
            return d
        meta = json.loads(out.stdout or "{}")
        streams = meta.get("streams") or [{}]
        fmt_info = meta.get("format") or {}
        s = streams[0] if streams else {}
        sr = _int(s.get("sample_rate"))
        ch = _int(s.get("channels"))
        if sr and sr < 1_000_000 and str(s.get("codec_name") or "").startswith("dsd"):
            # (ffmpeg states a DSD stream's rate in bytes — the bit rate ÷ 8:
            # DSD64 is 2,822,400 Hz, not 352,800)
            sr *= 8

        # Duration fallback chain — DFF in particular often omits
        # format.duration in ffprobe output (no fixed-size header), so the
        # player ends up with a 0:00 timeline and no Range-target ceiling.
        # 1) format.duration   (DSF, well-formed DFF)
        # 2) streams[0].duration (some DFF builds expose it here)
        # 3) filesize ÷ (sample_rate × channels / 8) — DSD is 1 bit/sample
        #    so total bytes ≈ duration × sr × ch / 8.  Works for any of the
        #    three containers when ffprobe declines to compute it.
        #
        # Edge case still un-handled: very short DSD samples (<2 s test
        # tones) where the container header dwarfs the audio payload.  The
        # filesize fallback over-estimates duration by the header size in
        # that regime, but real music libraries don't contain sub-2-s
        # files so we don't pay the precision cost of subtracting a fixed
        # header constant.  If this surfaces, switch to ``size − DSD_HDR``
        # where DSD_HDR is ~92 bytes (DSF) or variable (DFF).
        duration = float(fmt_info.get("duration") or 0) or 0.0
        if duration <= 0:
            duration = float(s.get("duration") or 0) or 0.0
        if duration <= 0 and sr and ch:
            size = _int(fmt_info.get("size"))
            if not size:
                try:
                    size = path.stat().st_size
                except OSError:
                    size = 0
            if size:
                # DSD audio payload only — the container header is a few
                # KB, well inside the precision the UI needs.
                duration = size / (sr * ch / 8.0)

        d.update({
            "sample_rate": sr,
            "channels": ch,
            "duration": duration,
            "format": _dsd_quality_label(sr),
            "bit_depth": 1,
            "bitrate": sr * ch if sr and ch else None,
        })
        # Tags: prefer mutagen over ffprobe.
        #
        # ffprobe's text-tag decode mangles non-Latin-1 bytes — Japanese
        # DFF rips from Pyramix mastering software (Suara - キミガタメ
        # and friends) come back as ``"\x1bnK��"`` instead of
        # ``"キミガタメ"``.  Mutagen's DSDIFF / DSF readers parse the
        # embedded ID3v2 frames directly with the correct per-frame
        # encoding byte (0x03 = UTF-8, 0x01 = UTF-16+BOM, …) and
        # produce the right Unicode.  Fall back to ffprobe's tags only
        # if mutagen can't open the file at all (corrupt container).
        mutagen_tags: dict[str, str] = {}
        try:
            from mutagen import File as _MutagenFile
            mf = _MutagenFile(path)
            if mf is not None and getattr(mf, "tags", None):
                # ID3 frame → our field-name mapping.  Genre / track /
                # disc keep their multi-value / "N/M" semantics handled
                # below.
                _ID3_MAP = {
                    "TIT2": "title",
                    "TPE1": "artist",
                    "TALB": "album",
                    "TPE2": "album_artist",
                    "TCOM": "composer",
                    "TDRC": "year",
                    "TCON": "genre",
                    "TRCK": "track_number",
                    "TPOS": "disc_number",
                    "COMM": "comment",
                    "TPUB": "label",
                    "TSRC": "isrc",
                }
                for frame_id, dst in _ID3_MAP.items():
                    # (a COMM frame is keyed "COMM:<desc>:<lang>")
                    frame = (next(iter(mf.tags.getall("COMM") or []), None)
                             if frame_id == "COMM" and hasattr(mf.tags, "getall")
                             else mf.tags.get(frame_id))
                    if not frame:
                        continue
                    # ID3 frames expose ``.text`` as a list.  COMM has
                    # ``.text`` too but the value is a list of strings.
                    txt = getattr(frame, "text", None)
                    if txt is None:
                        continue
                    if dst == "genre":
                        val = _id3_genres(frame)        # one entry per genre
                    elif dst in MULTI_TEXT_FIELDS:
                        val = join_values(frame, MULTI_TEXT_FIELDS[dst])
                    else:
                        val = txt[0] if isinstance(txt, list) and txt else txt
                        val = str(val) if val else ""
                    if not val:
                        continue
                    mutagen_tags[dst] = val
                if hasattr(mf.tags, "getall"):
                    # (the ID3 tag's cover and ReplayGain)
                    pic = id3_picture(mf.tags)
                    if pic is not None:
                        d["cover_art"] = _cover_b64(pic.data, pic.mime or "image/jpeg")
                    d.update(_replaygain_from_id3(mf.tags))
        except Exception as exc:
            log.debug("DSD mutagen tag read failed for %s: %s", path, exc)

        # ffprobe tags as fallback (lowercased keys → our field names).
        # If mutagen produced a value we trust that; otherwise take
        # ffprobe's.
        ffprobe_tags = {k.lower(): v for k, v in (fmt_info.get("tags") or {}).items()}
        _FFPROBE_MAP = {
            "title": "title",
            "artist": "artist",
            "album": "album",
            "albumartist": "album_artist",
            "composer": "composer",
            "date": "year",
            "genre": "genre",
            "track": "track_number",
            "disc": "disc_number",
        }
        merged: dict[str, str] = {}
        for src, dst in _FFPROBE_MAP.items():
            if dst in mutagen_tags:
                merged[dst] = mutagen_tags[dst]
            elif ffprobe_tags.get(src):
                merged[dst] = ffprobe_tags[src]
        # Mutagen-only fields (comment / label / isrc) — pass through.
        for k in ("comment", "label", "isrc"):
            if k in mutagen_tags:
                merged[k] = mutagen_tags[k]

        for dst, v in merged.items():
            if dst == "year":
                d[dst] = _year(v)
            elif dst == "track_number":
                d[dst] = _int(v)
                d["total_tracks"] = _total(v)
            elif dst == "disc_number":
                d[dst] = _int(v)
                d["total_discs"] = _total(v)
            elif dst == "genre":
                d[dst] = split_genres(v)
            else:
                d[dst] = v
    except (subprocess.TimeoutExpired, FileNotFoundError, json.JSONDecodeError) as exc:
        log.warning("DSD extract fallback for %s: %s", path, exc)
    return d


# ── Tracker modules (MOD / S3M / XM / IT / …) ──────────────────────────────

# A player's / editor's stand-in for a missing song name — uade's MED player
# reports "<no songtitle>", OctaMED stores "<unnamed>" — is no title.
_PLACEHOLDER_TITLE_RE = re.compile(r"^<[a-z ]+>$")
# The stand-ins a module's own header may hold as its song name (The Mod
# Archive's MOD / XM uploads: "<unnamed>"), in any case — a tracker title is
# read as none only when it is one of these.
PLACEHOLDER_TITLES = frozenset({"<unnamed>", "<no songtitle>", "<untitled>", "<no name>"})


def is_placeholder_title(title) -> bool:
    """Is ``title`` one of ``PLACEHOLDER_TITLES`` (case and surrounding
    blanks ignored)?"""
    return isinstance(title, str) and title.strip().lower() in PLACEHOLDER_TITLES

# Tracker formats (of the ones without a parser of their own) whose title is
# the first bytes of the file: Scream Tracker 2, Grave's MOD, Imago Orpheus.
_TITLE_AT_ZERO_EXTS = frozenset({".stm", ".wow", ".imf"})


def _mmd_song_name(raw: bytes) -> str:
    """An OctaMED MMD0–MMD3 module's song name: the MMD0exp block (header
    offset 32) holds its offset (+44) and length (+48); "" when absent."""
    try:
        exp = struct.unpack_from(">I", raw, 32)[0]
        if not exp or exp + 52 > len(raw):
            return ""
        off, n = struct.unpack_from(">II", raw, exp + 44)
        if not off or not n or n > 1024 or off + n > len(raw):
            return ""
        name = _decode_tracker_str(raw[off:off + n])
        return "" if _PLACEHOLDER_TITLE_RE.match(name) else name
    except struct.error:
        return ""


def title_from_filename(name: str) -> str:
    """A track's title from its file name, when the file holds none: the stem,
    except for Amiga prefix naming — ``MOD.Space_Debris`` (and the
    ``MOD.Space_Debris.mod`` an archive member is listed as) → ``Space_Debris``.
    Only a known format prefix is stripped (``Dr.Awesome.mod`` →
    ``Dr.Awesome``, ``Fred.mod`` → ``Fred``).  Archive paths (``a.zip::b``,
    ``SUB\\b``) give the member's own name."""
    base = re.split(r"[\\/]", name.split("::")[-1])[-1]
    stem, ext = os.path.splitext(base)
    prefix, sep, rest = base.partition(".")
    if sep and rest:
        from soniqboom.core.archive import _AMIGA_PREFIX_EXT   # archive imports this module
        amap = _AMIGA_PREFIX_EXT.get(prefix.lower())
        ext = ext.lower()
        if amap and ext == amap:
            return os.path.splitext(rest)[0] or stem          # MOD.x.mod → x
        if amap and ext not in SUPPORTED_EXTENSIONS:
            return rest                                     # mdat.x → x
    return stem


def _extract_tracker(path: Path, track_id: str, *, as_ext: "str | None" = None) -> dict:
    """Extract tracker module metadata by parsing binary headers.

    Falls back gracefully if headers are malformed — uses filename as title.
    ``as_ext``: the extension to read it as (a cut Oktalyzer module named
    ``.okta`` is read as ``.okt`` — ``extract``).
    """
    ext = as_ext or path.suffix.lower()
    title = ""
    fmt = FORMAT_NAMES.get(ext, ext.lstrip(".").upper())
    instruments: list[str] = []
    channels: int | None = None
    patterns: int | None = None
    ftm_artist = ""
    tracker_subsongs: int | None = None  # (AHX / HivelyTracker: their header's count)
    file_bytes: bytes | None = None     # the file as read: duration + scene MD5 use it too

    try:
        with open(path, "rb") as f:
            raw = f.read()  # read full file for instrument headers
        file_bytes = raw
        if raw[:4] in (b"XPKF", b"PP20"):
            # An XPK- or PowerPacker-packed module: parse the unpacked one
            # (uade plays one unpacked too — ``api.stream._xpk_unpacked``;
            # openmpt unpacks both itself).
            from soniqboom.core import xpk as _xpk
            try:
                raw = _xpk.unpack(raw)
            except _xpk.XpkError as exc:
                log.debug("XPK unpack failed for %s: %s", path, exc)

        if ext == ".mod" and len(raw) >= 600:
            title = "".join(c for c in _decode_tracker_str(raw[0:20]) if c.isprintable()).strip()

            # Channel count from magic bytes at offset 1080; none there: an
            # original 15-sample Soundtracker module (4 channels)
            magic = raw[1080:1084] if len(raw) >= 1084 else b""
            channels = _MOD_MAGIC_CHANNELS.get(magic, 4)
            # (15 samples: no magic — nor any other four-letter tag there,
            # FEST, NSMS, LARD, xxCN … — and a song length + 128 orders right
            # after them; a 31-sample module without a tag has a sample
            # header there)
            tagged = len(magic) == 4 and all(0x20 < c < 0x7F for c in magic)
            n_samples = (15 if not tagged and 1 <= raw[470] <= 128
                         and max(raw[472:600]) < 128 else 31)
            orders_at = 20 + n_samples * 30          # (song length, restart, 128 orders)

            for i in range(n_samples):
                offset = 20 + i * 30
                if offset + 30 > len(raw):
                    break
                try:
                    name = _tracker_name(raw[offset:offset + 22])
                    if name:
                        instruments.append(name)
                except Exception:
                    pass

            # Pattern count: the highest pattern any of the 128 order slots
            # names + 1 (the patterns the file holds — orders past the song
            # length may name more)
            try:
                if raw[orders_at] > 0:
                    patterns = max(raw[orders_at + 2:orders_at + 2 + 128]) + 1
            except Exception:
                pass

        elif ext == ".s3m" and len(raw) >= 96:
            title = _decode_tracker_str(raw[0:28])

            # Header fields
            num_orders = struct.unpack("<H", raw[32:34])[0]
            num_instruments = struct.unpack("<H", raw[34:36])[0]
            patterns = struct.unpack("<H", raw[36:38])[0]

            # Channel count: count active channels from channel settings (offset 64, 32 bytes)
            ch_count = 0
            for i in range(32):
                if raw[64 + i] < 128:  # bit 7 clear = channel enabled
                    ch_count += 1
            channels = ch_count if ch_count > 0 else None

            # Instrument names: parapointers start after orders
            para_offset = 96 + num_orders
            for i in range(num_instruments):
                if para_offset + i * 2 + 2 > len(raw):
                    break
                try:
                    ptr = struct.unpack("<H", raw[para_offset + i * 2:para_offset + i * 2 + 2])[0] * 16
                    if ptr + 48 <= len(raw):
                        name = _tracker_name(raw[ptr + 48:ptr + 76])
                        if name:
                            instruments.append(name)
                except Exception:
                    pass

        elif ext == ".xm" and len(raw) >= 80:
            # XM starts with "Extended Module: " (17 bytes), then 20-byte title
            if raw[0:17] == b"Extended Module: ":
                title = _decode_tracker_str(raw[17:37])

            header_size = struct.unpack("<I", raw[60:64])[0]
            channels = struct.unpack("<H", raw[68:70])[0]
            patterns = struct.unpack("<H", raw[70:72])[0]
            num_instruments = struct.unpack("<H", raw[72:74])[0]

            # Walk instrument headers to get names — after the patterns:
            # each a header (its length first) and its packed data (size at
            # +7 of the header)
            inst_offset = 60 + header_size
            for _p in range(patterns):
                if inst_offset + 9 > len(raw):
                    break
                ph_len = struct.unpack("<I", raw[inst_offset:inst_offset + 4])[0]
                packed = struct.unpack("<H", raw[inst_offset + 7:inst_offset + 9])[0]
                inst_offset += ph_len + packed
            for i in range(num_instruments):
                if inst_offset + 29 > len(raw):
                    break
                try:
                    inst_hdr_size = struct.unpack("<I", raw[inst_offset:inst_offset + 4])[0]
                    if inst_hdr_size < 29:
                        break
                    name = _tracker_name(raw[inst_offset + 4:inst_offset + 26])
                    if name:
                        instruments.append(name)
                    num_samples = struct.unpack("<H", raw[inst_offset + 27:inst_offset + 29])[0]
                    if num_samples > 0 and inst_offset + inst_hdr_size <= len(raw):
                        # Skip sample headers and data
                        sample_hdr_size = struct.unpack("<I", raw[inst_offset + 29:inst_offset + 33])[0] if inst_offset + 33 <= len(raw) else 40
                        sample_offset = inst_offset + inst_hdr_size
                        total_sample_data = 0
                        for s in range(num_samples):
                            sh_off = sample_offset + s * sample_hdr_size
                            if sh_off + 4 <= len(raw):
                                total_sample_data += struct.unpack("<I", raw[sh_off:sh_off + 4])[0]
                        inst_offset = sample_offset + num_samples * sample_hdr_size + total_sample_data
                    else:
                        inst_offset += inst_hdr_size
                except Exception:
                    break

        elif ext == ".it" and len(raw) >= 192:
            if raw[0:4] == b"IMPM":
                title = _decode_tracker_str(raw[4:30])

                num_orders = struct.unpack("<H", raw[32:34])[0]
                num_instruments = struct.unpack("<H", raw[34:36])[0]
                num_samples = struct.unpack("<H", raw[36:38])[0]
                patterns = struct.unpack("<H", raw[38:40])[0]

                # Channel count from channel panning table (offset 64, 64 bytes)
                ch_count = 0
                for i in range(64):
                    if 64 + i < len(raw) and raw[64 + i] < 128:  # bit 7 clear = enabled
                        ch_count += 1
                channels = ch_count if ch_count > 0 else None

                # Instrument names from instrument pointer table
                inst_ptr_offset = 192 + num_orders
                for i in range(num_instruments):
                    ptr_off = inst_ptr_offset + i * 4
                    if ptr_off + 4 > len(raw):
                        break
                    try:
                        ptr = struct.unpack("<I", raw[ptr_off:ptr_off + 4])[0]
                        # (an IMPI header: its DOS file name at +4, the
                        # instrument's name — 26 bytes — at +0x20)
                        if ptr + 0x3A <= len(raw) and raw[ptr:ptr + 4] == b"IMPI":
                            name = _tracker_name(raw[ptr + 0x20:ptr + 0x3A])
                            if name:
                                instruments.append(name)
                    except Exception:
                        pass

                # If no instrument names, try sample names
                if not instruments:
                    smp_ptr_offset = inst_ptr_offset + num_instruments * 4
                    for i in range(num_samples):
                        ptr_off = smp_ptr_offset + i * 4
                        if ptr_off + 4 > len(raw):
                            break
                        try:
                            ptr = struct.unpack("<I", raw[ptr_off:ptr_off + 4])[0]
                            # (an IMPS header: the sample's name at +0x14)
                            if ptr + 0x2E <= len(raw) and raw[ptr:ptr + 4] == b"IMPS":
                                name = _tracker_name(raw[ptr + 0x14:ptr + 0x2E])
                                if name:
                                    instruments.append(name)
                        except Exception:
                            pass

        elif ext in (".hvl", ".ahx") and len(raw) >= 6:
            # AHX / HivelyTracker store the song name as a NUL-terminated
            # string at the big-endian offset in bytes 4-5 — per the
            # HivelyTracker replay (hvl2wav/replay.c):
            #   strncpy(ht_Name, &buf[(buf[4]<<8)|buf[5]], 128)
            # Offset 0 (the generic heuristic below) is the format MAGIC
            # ("HVL\0" / "THX\0"), so every module would get title "HVL"/"THX"
            # and distinct files collapse under duplicate-filtering.
            name_off = (raw[4] << 8) | raw[5]
            if 0 < name_off < len(raw):
                end = raw.find(b"\x00", name_off)
                if end == -1:
                    end = min(name_off + 128, len(raw))
                title = _decode_tracker_str(raw[name_off:end])
            if len(raw) >= 14 and raw[:3] in (b"THX", b"HVL"):
                # (byte 13: the subsongs besides the main song —
                # ``ht_SubsongNr``; HivelyTracker's channels: byte 8's top
                # six bits + 4 — ``ht_Channels``)
                if raw[13]:
                    tracker_subsongs = raw[13] + 1
                channels = (raw[8] >> 2) + 4 if raw[:3] == b"HVL" else 4

        elif ext == ".ftm" and raw[:4] == b"FTMN" and len(raw) >= 82:
            # Face The Music: title and artist at 16 / 48 (32 bytes each),
            # the sample names (30 of every 32 bytes) after the 82-byte header.
            title = _decode_tracker_str(raw[16:48])
            ftm_artist = _decode_tracker_str(raw[48:80])
            channels = 8
            for i in range(raw[5]):
                off = 82 + i * 32
                if off + 30 > len(raw):
                    break
                name = _decode_tracker_str(raw[off:off + 30])
                if name and name.isprintable():
                    instruments.append(name)

        elif raw[:4] == b"DSM\x10":
            # An early DSIK module (``core/milkyrender.header``): its title
            # (often in quotes), channel / pattern counts, instrument names.
            from soniqboom.core import milkyrender as _milky
            h = _milky.header(raw)
            if h:
                fmt = FORMAT_NAMES[".dsm"]
                title = _decode_tracker_str(h["name"])
                if len(title) > 1 and title[0] == title[-1] == '"':
                    title = title[1:-1].strip()
                channels = h["channels"] or None
                patterns = h["patterns"]
                for nb in h["instruments"]:
                    name = _decode_tracker_str(nb)
                    if name and name.isprintable():
                        instruments.append(name)

        elif raw[:3] == b"MMD" and raw[3:4] in (b"0", b"1", b"2", b"3"):
            # OctaMED: offset 0 is the magic "MMD0" — the song name is in the
            # MMD0exp block (GitHub #24).
            title = _mmd_song_name(raw)

        elif ext == ".ptm" and raw[44:48] == b"PTMF":
            # PolyTracker (a ".ptm" without "PTMF" is ProTracker IFF): the
            # song name at 0, the channel count at 38.
            fmt = "Poly Tracker"
            title = _decode_tracker_str(raw[0:28])
            channels = struct.unpack("<H", raw[38:40])[0] or None

        elif ext == ".dmf":
            # X-Tracker ("DDMF"), DSMI Compact ("DMF" + its version) or
            # Software Visions (a MOD layout: its title at 0)
            if raw[:4] == b"DDMF":
                fmt = "X-Tracker"
            elif raw[:3] == b"DMF":
                fmt = "DSMI Compact"
            else:
                fmt = "Software Visions"
                title = _decode_tracker_str(raw[0:20])

        elif ext in _TITLE_AT_ZERO_EXTS and len(raw) >= 20:
            # Other formats keep their title at offset 0 only in these; the
            # rest start with format magic ("OKTASONG", "if", "FAR\xfe" …),
            # which must never become a title — they fall back to the name.
            candidate = _decode_tracker_str(raw[0:20])
            if candidate and candidate.isprintable():
                title = candidate

    except Exception as exc:
        log.debug("Tracker header parse failed for %s: %s", path, exc)
    by_openmpt = (file_bytes is not None and ext not in (".ahx", ".hvl")
                  and file_bytes[:4] != b"DSM\x10")
    meta = None
    if by_openmpt and _LIBOPENMPT_IN_PROCESS:
        # What libopenmpt — the engine that plays these — reads (in a scan
        # worker, in-process): the channel count it plays (a header's own
        # counts can't tell: IT writers enable all 64 channels) and the
        # instrument / sample names, for every format; the title and artist
        # where the header parse found none.
        try:
            from soniqboom.core import openmpt_vu
            meta = openmpt_vu.module_meta(file_bytes)
        except Exception:                                   # noqa: BLE001
            meta = None
        if meta:
            title = title or meta.get("title") or ""
            ftm_artist = ftm_artist or meta.get("artist") or ""
            if meta.get("channels"):
                channels = meta["channels"]
            if meta.get("patterns"):
                patterns = meta["patterns"]
            names = [n for n in (_tracker_name(x.encode("latin-1", "replace"))
                                 if not x.isprintable() else x
                                 for x in meta.get("instruments") or []) if n]
            if names:
                instruments = names

    # Duration: in a scan worker, libopenmpt in-process
    # (``openmpt_vu.module_duration`` — the value ``openmpt123 --info``
    # prints, to the millisecond, at ~0.2 ms instead of a ~11 ms process; a
    # decoder crash there costs the worker, which the scan's pool survives);
    # elsewhere — the server's own threads — and without the library, the
    # CLI, its "mm:ss.mmm" read in full (the old parse dropped the fraction:
    # 30.72 s → 30).
    duration = 0.0
    lib_duration = None
    dsik_missing = 0
    if file_bytes is not None and file_bytes[:4] == b"DSM\x10":
        # An early DSIK module (libopenmpt can't read it): milkyrender's
        # length of the song to its natural end (``--length``, mixing off);
        # 0 without milkyrender or when it refuses the file.
        from soniqboom.core import milkyrender as _milky
        _mr = _milky.find()
        _secs, dsik_missing = (_milky.length_info(_mr, path, fade_ms=0) if _mr else (None, 0))
        lib_duration = _secs or 0.0
    elif file_bytes is not None and _LIBOPENMPT_IN_PROCESS:
        try:
            from soniqboom.core import openmpt_vu
            lib_duration = openmpt_vu.module_duration(file_bytes)
        except Exception:                                   # noqa: BLE001
            lib_duration = None
    if lib_duration is not None:
        duration = lib_duration
    # A module with several subsongs: each is a tune of its own (tune 0 its
    # first) — the count, each one's length, and the first one's as the
    # track's length (``openmpt_vu.plan``: what a render of a tune plays).
    tune_lens = None
    if file_bytes is not None and _LIBOPENMPT_IN_PROCESS and lib_duration:
        try:
            from soniqboom.core import openmpt_vu
            tune_lens = openmpt_vu.subsong_lengths(file_bytes)
        except Exception:                                   # noqa: BLE001
            tune_lens = None
    # (a plain ``.mod`` — not an Amiga prefix name, not packed — that
    # libopenmpt refuses: in a worker, no meta and no length from the loaded
    # library; in the server, openmpt123's "error loading".  No player here
    # reads it — another tracker's song under ``.mod``, or junk: not listed,
    # as ``_OPENMPT_OPENS_ONLY``'s suffixes; ``extract``'s catch-all passes
    # NotPlayableHere on.)
    plain_mod = (ext == ".mod" and file_bytes is not None
                 and file_bytes[:4] not in (b"XPKF", b"PP20")
                 and _uade.classify(path.name) is None)
    if plain_mod and _LIBOPENMPT_IN_PROCESS and meta is None and not lib_duration:
        try:
            from soniqboom.core import openmpt_vu
            refused = openmpt_vu.is_available()
        except Exception:                                   # noqa: BLE001
            refused = False
        if refused:
            raise NotPlayableHere(f"not a module libopenmpt reads: {path.name}")
    try:
        from soniqboom.config import settings
        import shutil
        binary = (None if lib_duration is not None
                  else settings.openmpt123_path or shutil.which("openmpt123"))
        if binary:
            # forksafe: this is THE hot fork site — it runs from scan and
            # drill-down worker threads (206 of the 219 segfault dumps on
            # 2026-07-02 crashed exactly here).
            result = forksafe.run(
                [binary, "--info", str(path)],
                capture_output=True, text=True, timeout=10,
            )
            if plain_mod and "error loading" in (result.stdout or ""):
                raise NotPlayableHere(f"not a module libopenmpt reads: {path.name}")
            # Parse "Duration" line from info output — and, in the server's
            # own threads (no libopenmpt in-process), the title and channel
            # count it reads, as a scan worker's ``module_meta`` would
            got_duration = False
            cli_subsongs = 0
            for line in result.stdout.splitlines():
                key, _sep, val = line.partition(":")
                key = key.strip(". ").lower()
                if key == "subsongs" and val.strip().isdigit():
                    cli_subsongs = int(val.strip())
                if by_openmpt and meta is None and _sep:
                    if key == "title" and not title and val.strip():
                        title = val.strip()
                    elif key == "channels" and val.strip().isdigit() and int(val) > 0:
                        channels = int(val)
                    elif key == "patterns" and val.strip().isdigit() and int(val) > 0:
                        patterns = int(val)
                if not got_duration and "duration" in line.lower():
                    # Try to find seconds value — formats vary
                    m = re.search(r"(?:(\d+):)?(\d+):(\d+)(?:\.(\d+))?", line)
                    if m:
                        # whole ms, as ``openmpt_vu.module_duration`` gives them
                        ms = ((int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60
                               + int(m.group(3))) * 1000 + int((m.group(4) or "").ljust(3, "0")[:3]))
                        duration = ms / 1000
                        got_duration = True
                        continue
                    m = re.search(r"([\d.]+)\s*s", line, re.IGNORECASE)
                    if m:
                        duration = float(m.group(1))
                        got_duration = True
            if cli_subsongs > 1 and tune_lens is None:
                tune_lens = _openmpt_cli_tune_lengths(binary, path, cli_subsongs)
    except NotPlayableHere:
        raise
    except Exception:
        pass  # openmpt123 not available or failed — duration stays 0

    # A stand-in stored as the song name ("<unnamed>", as The Mod Archive's
    # MOD / XM uploads carry it) is no title: the file name is used instead
    # (after openmpt123's Title line too).
    if is_placeholder_title(title):
        title = ""

    # Fallback title from the INNER filename for zip-virtual paths
    # ("a.zip::b.zip::song.hvl" → "song"); plain path.stem would otherwise
    # yield the mangled "a.zip::b.zip::song" string as the title.
    fallback = title_from_filename(str(path))
    d: dict = {
        "id": track_id,
        "path": str(path),
        "format": fmt,
        "title": title or fallback,
        "duration": duration,
        "genre": ["Tracker", "Module"],
    }
    if instruments:
        d["instruments"] = instruments
    if channels is not None:
        d["channels"] = channels
    if patterns is not None:
        d["patterns"] = patterns
    if tracker_subsongs:
        d["subsongs"] = tracker_subsongs
    elif tune_lens and len(tune_lens) > 1:
        d["subsongs"] = len(tune_lens)
        d["tune_lengths"] = tune_lens
        d["duration"] = tune_lens[0]
    if ftm_artist and ftm_artist.isprintable():
        d["artist"] = ftm_artist
    if dsik_missing:
        # milkyrender plays a module whose last sample data is cut short,
        # the missing part silent: it plays only in part.
        d["defect"] = "partial"
        d["defect_detail"] = f"sample data cut short ({dsik_missing} bytes missing)"
    if file_bytes is not None and len(file_bytes) <= _SCENE_MD5_MAX:
        # The scene MD5 ``extract`` would otherwise read the file again for.
        d["file_md5"] = hashlib.md5(file_bytes).hexdigest()
    return d


def _openmpt_cli_tune_lengths(binary: str, path: Path, count: int) -> "list[float] | None":
    """Each subsong's length (``openmpt123 --info --subsong N``, its
    "mm:ss.mmm" Duration) of a module with ``count`` > 1 subsongs, at most
    ``openmpt_vu.MAX_TUNES`` — the server's own threads, where libopenmpt
    isn't loaded in-process (``openmpt_vu.subsong_lengths`` elsewhere).
    None when one can't be read.  Blocking."""
    from soniqboom.core.openmpt_vu import MAX_TUNES
    out = []
    for k in range(min(int(count), MAX_TUNES)):
        try:
            r = forksafe.run([binary, "--info", "--subsong", str(k), str(path)],
                             capture_output=True, text=True, timeout=10)
        except Exception:                                   # noqa: BLE001
            return None
        m = next((re.search(r"(?:(\d+):)?(\d+):(\d+)(?:\.(\d+))?", ln)
                  for ln in (r.stdout or "").splitlines() if ln.lower().startswith("duration")), None)
        if not m:
            return None
        out.append(((int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + int(m.group(3))) * 1000
                    + int((m.group(4) or "").ljust(3, "0")[:3])) / 1000)
    return out


# ── UADE (exotic Amiga) extraction ────────────────────────────────────────────

_UADE123_INFO_TIMEOUT_S = 20


def _find_uade123() -> str | None:
    import shutil as _shutil
    try:
        from soniqboom.config import settings as _settings
        cand = getattr(_settings, "uade123_path", "") or ""
        if cand and Path(cand).exists():
            return cand
    except Exception:
        pass
    found = _shutil.which("uade123")
    if found:
        return found
    for cand in ("/opt/homebrew/bin/uade123", "/usr/local/bin/uade123",
                 "/usr/bin/uade123"):
        if Path(cand).exists():
            return cand
    return None


def uade_get_info(path: Path) -> dict:
    """Probe *path* with ``uade123 -g`` (boots the emulator, ~110 ms).

    Returns the parsed key/value lines (playername, modulename, subsongs, …)
    plus ``_ok``: True iff uade accepted the file.  ``_ok`` False covers
    unknown formats, corrupt modules, MISSING COMPANION halves (TFMX without
    its ``smpl.``), and uade123 not being installed at all.  An XPK-SQSH or
    PowerPacker packed module is probed unpacked (``xpk.stage_for_uade``);
    another XPK method, or damaged packed data, is ``_ok`` False.
    """
    import shutil as _shutil
    import subprocess as _sp
    from soniqboom.core import xpk as _xpk
    binary = _find_uade123()
    if not binary:
        return {"_ok": False, "_error": "uade123 not installed"}
    # uade refuses an XPK- or PowerPacker-packed module ("Please depack
    # first" / "module check failed"): probe an unpacked copy (in a temp
    # folder, with its companion halves linked).  Also staged: a module named
    # for the player that plays it (an Atari ST ``.soc``) and a YM-ST
    # module's replay routine spelled otherwise beside it
    # (``xpk.stage_for_uade``).
    probe = Path(path)
    unpacked = None
    stage_error = None
    try:
        unpacked = _xpk.stage_for_uade(probe, binary)
    except _xpk.XpkError as exc:
        return {"_ok": False, "_error": f"XPK: {exc}"}
    except OSError as exc:
        # (probed as it is — but uade's "module check failed" on it is then
        # no verdict that it isn't a module: a packed one that couldn't be
        # unpacked here says the same — ``_stage_error``)
        unpacked = None
        stage_error = exc
    if unpacked is not None:
        probe = unpacked
    try:
        r = forksafe.run(
            [binary, "-g", *_uade.player_args(probe, binary), str(probe)],
            # (errors="replace": a module name in Latin-1 — «« UFO »» — must
            # not fail the whole probe)
            capture_output=True, text=True, errors="replace",
            timeout=_UADE123_INFO_TIMEOUT_S,
        )
    except (_sp.TimeoutExpired, OSError) as exc:
        # (``_timed_out``: a tune uade never finishes reading — extract
        # raises ProbeTimedOut, which the scan remembers)
        return {"_ok": False, "_error": str(exc), "_timed_out": isinstance(exc, _sp.TimeoutExpired)}
    finally:
        if unpacked is not None:
            _shutil.rmtree(unpacked.parent, ignore_errors=True)
    info: dict = {"_ok": r.returncode == 0}
    if stage_error is not None:
        info["_stage_error"] = f"{type(stage_error).__name__}: {stage_error}"
    # uade prints "module check failed" to stderr ONLY when the input is
    # genuinely NOT an Amiga module (a PC ``.dat``/``.fc``, a Gravis ``.pat``
    # patch, a ``.jpg`` image that matched an eagleplayer token by name).  A
    # REAL module whose companion sample half is merely absent fails ``-g``
    # with "score died" instead — verified: TFMX ``mdat.X`` and RJP ``.sng``
    # sans companion → "score died"; MELLOW.DAT/MENTAL.FC/Star.jpg/bass.pat →
    # "module check failed".  Expose the distinction so the scanner's lenient
    # "remote loose module" admit (below) can refuse non-module data instead
    # of stamping it a bogus Amiga format that 422s at play (mirrors the
    # play-time guard in api/stream.py).
    _stderr = (r.stderr or "")
    info["_module_check_failed"] = "module check failed" in _stderr.lower()
    for line in r.stdout.splitlines():
        key, sep, val = line.partition(":")
        if sep:
            info[key.strip()] = val.strip()
    return info


_UADE_SUBSONGS_RE = re.compile(r"min\s+(-?\d+)\s+max\s+(-?\d+)")


# uade player names stored under another spelling: uade's own typo for the
# Ben Daglish players.  Tracks stored before are relabelled once
# (``repair.rename_formats_once``).
UADE_FORMAT_RENAMES = {"Benn Daglish": "Ben Daglish", "Benn Daglish SID": "Ben Daglish SID"}


def _amiga_header_tags(path: Path) -> dict:
    """``{"title", "artist", "year"}`` the header of an Amiga module states
    where uade reports none: a Sonix score's IFF ``NAME`` / ``AUTH`` chunks,
    an Art Of Noise module's ``NAME`` / ``AUTH`` / ``DATE`` chunks (after its
    "AON4" / "AON8" magic and the tracker's 42-byte credit line); empty for
    any other module.  Reads the first 4 KB (a Sonix score: its chunks up to
    ``NAME`` / ``AUTH``, ``_iff_texts``)."""
    head = _read_head(path, 4096)
    out: dict = {}
    if head[:4] == b"FORM" and head[8:12] == b"SMUS":
        tags = _iff_texts(path, (b"SMUS",))
        if tags.get("NAME"):
            out["title"] = tags["NAME"]
        if tags.get("AUTH"):
            out["artist"] = tags["AUTH"]
    elif head[:4] in (b"AON4", b"AON8"):
        pos = 46
        while pos + 8 <= len(head):
            cid, size = head[pos:pos + 4], struct.unpack(">I", head[pos + 4:pos + 8])[0]
            if cid not in (b"NAME", b"AUTH", b"DATE", b"RMRK") or size > 1024:
                break                            # (the song data starts)
            text = "".join(c for c in _decode_tracker_str(head[pos + 8:pos + 8 + size],
                                                          latin1_native=True)
                           if c.isprintable()).strip()
            if text and cid == b"NAME":
                out["title"] = text
            elif text and cid == b"AUTH":
                out["artist"] = text
            elif text and cid == b"DATE":
                y = _year_in(text)
                if y:
                    out["year"] = y
            pos += 8 + size
    return {k: v for k, v in out.items()
            if k == "year" or (_game_name(v) and not _PLACEHOLDER_TITLE_RE.match(v))}


def _extract_uade(path: Path, track_id: str, info: dict) -> dict:
    """Metadata for a uade-rendered Amiga module, from a prior ``-g`` probe;
    a title, artist and year the module's header states when uade reports
    none (``_amiga_header_tags``)."""
    name = Path(str(path).split("::")[-1]).name
    cls = _uade.classify(name)
    # Format: uade's own playername ("TFMX Pro", "SoundMon 2.0") is already
    # human-friendly and runtime-authoritative; fall back to the conf name.
    fmt = (info.get("playername") or "").strip()
    if not fmt and cls:
        fmt = _uade.display_name(cls[0])
    fmt = fmt or "Amiga"
    # Normalize playername variants that would split one format across two
    # library groups (suffix-.ahx files are labelled "AHX" by the tracker
    # extractor; uade's AbyssHighestExperience reports "AHX v1/v2").
    if fmt.startswith("AHX"):
        fmt = "AHX"
    fmt = UADE_FORMAT_RENAMES.get(fmt, fmt)
    # Title: embedded modulename when the format stores one, else the name
    # BODY (``mdat.acieed1`` → "acieed1"; ``legendcrack.fc`` → "legendcrack").
    title = (info.get("modulename") or "").strip()
    if _PLACEHOLDER_TITLE_RE.match(title):        # "<no songtitle>": none stored (GitHub #24)
        title = ""
    try:
        own = _amiga_header_tags(path) if "::" not in str(path) else {}
    except Exception:                                   # noqa: BLE001
        own = {}
    if not title:
        title = own.get("title") or title_from_filename(name)
    d: dict = {
        "id": track_id,
        "path": str(path),
        "format": fmt,
        "title": title or Path(name).stem,
        "duration": 0.0,          # render-only — backfilled from the WAV
        "genre": ["Amiga", "Module"],
    }
    if own.get("artist"):
        d["artist"] = own["artist"]
    if own.get("year"):
        d["year"] = own["year"]
    # A Delta Music 2 module's length is worked out from the song itself (the
    # length its render is stopped at — ``stream._render_uade``).
    from soniqboom.core import dm2_length as _dm2
    _dm2_s = _dm2.song_seconds(path) if "::" not in str(path) else None
    if _dm2_s:
        d["duration"] = _dm2_s
        # (the render is capped at exactly this length: a current-revision one)
        from soniqboom.core.conversion_cache import _RENDER_REVS
        d["duration_rev"] = int(_RENDER_REVS.get("uade", 0))
    if cls and cls[0] == "Tronic":
        # EaglePlayer's "Tronic" format is the Delta Packer format (packed
        # Delta Music 2.0 songs — ``core.deltapacker``); uade's player says
        # "TronicTracker(?)".  Named so for every such file — an archive
        # member too, whose length is learned at its first play.
        from soniqboom.core import deltapacker as _deltapacker
        d["format"] = _deltapacker.FORMAT_NAME
    m = _UADE_SUBSONGS_RE.search(info.get("subsongs", ""))
    if m:
        lo, hi = int(m.group(1)), int(m.group(2))
        if hi > lo:
            d["subsongs"] = hi - lo + 1
            # Numbering starts at ``lo`` (Hippel families report min 1): keep
            # it, so picker index N can map to replayer subsong N + lo.
            if lo:
                d["subsong_base"] = lo
    # A known damaged rip that plays only in part once repaired (``rip_repairs``).
    from soniqboom.core import rip_repairs as _rip_repairs
    known = _rip_repairs.known_defect(path)
    if known:
        d["defect"], d["defect_detail"] = known
    # A Hippel COSO song played with a shared instrument file plays the tunes
    # left in its cut tune table (``rip_repairs.coso_with_bank``), whatever
    # uade's probe of the song alone counted (a catalogue tune is read
    # without the file beside it).
    tunes = _rip_repairs.coso_song_tunes(path)
    if tunes and 1 <= tunes[0] < tunes[1]:
        if tunes[0] == 1:
            d.pop("subsongs", None)
            d.pop("subsong_base", None)
        else:
            d["subsongs"] = tunes[0]
    return d


# ── Atari ST extraction (SNDH / YM / SC68) ────────────────────────────────────

_ATARI_DEFAULT_DURATION = 180.0   # SNDH stating no length (FRMS / TIME) renders this long


def _find_atari_binary(setting_name: str, binary: str) -> str | None:
    import shutil as _shutil
    try:
        from soniqboom.config import settings as _settings
        cand = getattr(_settings, setting_name, "") or ""
        if cand and Path(cand).exists():
            return cand
    except Exception:
        pass
    return _shutil.which(binary)


# SNDH replay timers, in the order psgplay looks for them
# (lib/psgplay/sndh.c ``sndh_tag_timer``): the first one present sets the rate
# FRMS frames are counted at; none → 50 Hz.
_SNDH_TIMER_TAGS = frozenset({"TA", "TB", "TC", "TD", "!V"})
# The longest SNDH length trusted — the renderer's own cap.
_SNDH_MAX_S = 3600.0


def _int_or_none(v: str):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def parse_sndh_info(text: str) -> dict:
    """The tags of ``psgplay -i`` output that SoniqBoom uses.

    Returns ``title``, ``artist``, ``year``, ``count`` (``##``, 0 = unknown),
    ``default_track`` (``!#``, 1-based, default 1) and ``lengths``
    ({track: seconds}) for every track whose length the file states.

    A track's length follows psgplay's own ``sndh_tag_subtune_time``: the
    FRMS tag (frames, SNDH 2.2 — what the SNDH archive uses) divided by the
    replay timer's rate (to the whole second psgplay renders), else the older
    TIME tag (seconds).  0 means unknown in both.  Both psgplay output styles are read:

        tag field FRMS 18804                    (one line per track, in order)
        tag field FRMS 1  3071  15.355  00:15   (indexed, newer psgplay)
        tag field TIME 1 95                     tag field TIME 1 261 04:21
    """
    title, artist, year = "", "", None
    count, default_track = 0, 1
    frames: dict[int, int] = {}
    seconds: dict[int, int] = {}
    frms_seen = 0
    rate = None
    for line in text.splitlines():
        parts = line.split(None, 3)
        if parts[:2] != ["tag", "field"] or len(parts) < 3:
            continue
        tag = parts[2]
        val = parts[3].strip() if len(parts) > 3 else ""
        toks = val.split()
        if tag == "TITL" and val:
            title = val
        elif tag == "COMM" and val:
            artist = val
        elif tag == "YEAR":
            year = _int_or_none(val[:4]) or year
        elif tag == "##":
            n = _int_or_none(toks[0]) if toks else None
            if n is not None:
                count = max(0, n)
        elif tag == "!#":
            n = _int_or_none(toks[0]) if toks else None
            if n is not None:
                default_track = max(1, n)
        elif tag in _SNDH_TIMER_TAGS and rate is None:
            rate = (_int_or_none(toks[0]) if toks else None) or 0
        elif tag == "FRMS" and toks:
            if len(toks) >= 2:
                idx, n = _int_or_none(toks[0]), _int_or_none(toks[1])
            else:
                frms_seen += 1
                idx, n = frms_seen, _int_or_none(toks[0])
            if idx and n is not None:
                frames[idx] = max(0, n)
        elif tag == "TIME" and len(toks) >= 2:
            idx, n = _int_or_none(toks[0]), _int_or_none(toks[1])
            if idx and n is not None:
                seconds[idx] = max(0, n)
    hz = rate or 50
    lengths: dict[int, float] = {}
    for t in set(frames) | set(seconds):
        if frames.get(t, 0) > 0:
            # Whole seconds, rounded half up: psgplay plays ``--length`` to
            # the nearest second (268.63 → 269 s), so this is what renders.
            lengths[t] = float(max(1, int(frames[t] / hz + 0.5)))
        elif seconds.get(t, 0) > 0:
            lengths[t] = float(seconds[t])
        if t in lengths:
            lengths[t] = min(lengths[t], _SNDH_MAX_S)    # an absurd tag (FRMS 0x7fffffff)
    return {"title": title, "artist": artist, "year": year, "count": count,
            "default_track": default_track, "lengths": lengths}


def sndh_info(path: Path, binary: str | None = None) -> dict | None:
    """``parse_sndh_info`` of ``psgplay -i path``; None when psgplay is
    missing or fails.  Blocking."""
    import subprocess as _sp
    binary = binary or _find_atari_binary("psgplay_path", "psgplay")
    if not binary:
        return None
    try:
        r = forksafe.run([binary, "-i", str(path)], capture_output=True,
                         timeout=20)
    except (_sp.TimeoutExpired, OSError):
        return None
    # Tag text is UTF-8 from psgplay; a stray byte must not cost the lengths.
    return parse_sndh_info(r.stdout.decode("utf-8", "replace")
                           if isinstance(r.stdout, bytes) else (r.stdout or ""))


def _extract_sndh(path: Path, track_id: str) -> dict:
    """SNDH metadata via ``psgplay -i`` (``parse_sndh_info``).

    Duration = the default track's length (FRMS / TIME tag); none →
    the Atari default (that's exactly how long the renderer will play it).
    """
    name = Path(str(path).split("::")[-1]).stem
    info = sndh_info(path) or parse_sndh_info("")
    default_track = info["default_track"]
    subsongs = info["count"]
    dur = float(info["lengths"].get(default_track, 0) or 0)
    d: dict = {
        "id": track_id,
        "path": str(path),
        "format": "SNDH",
        "title": info["title"] or name,
        "duration": dur if dur > 0 else _ATARI_DEFAULT_DURATION,
        "genre": ["Chiptune", "Atari ST"],
    }
    if info["artist"]:
        d["artist"] = info["artist"]   # TrackMeta.artist is str — never None
    if info["year"]:
        d["year"] = info["year"]
    if subsongs and subsongs > 1:
        d["subsongs"] = subsongs
        start = sid_default_tune(default_track, subsongs)
        if start:
            d["start_subsong"] = start      # the default tune (``!#``), 0-based
        lens = sndh_tune_lengths(info, subsongs)
        if lens:
            d["tune_lengths"] = lens
    return d


def sndh_tune_lengths(info: dict, count: int) -> "list[float] | None":
    """The tunes' lengths an SNDH states (``parse_sndh_info`` ``lengths``,
    1-based) as a list in tune order, 0 for a tune with none; None when no
    tune states one."""
    lens = info.get("lengths") or {}
    out = [float(lens.get(k + 1, 0) or 0) for k in range(max(0, min(int(count or 0), 1024)))]
    return out if any(v > 0 for v in out) else None


# Raw YM magics StSound's ymDecode accepts (mirrors Ymload.cpp's enum); every
# other real YM is LHA-wrapped with an ``-lh5-`` payload.  Kept in sync with the
# play-time gate in api/stream.py, which imports ``ym_is_decodable`` from here.
# (StSound refuses YM4! — "No more YM4! support" — so it isn't one)
_YM_RAW_MAGICS = (b"YM2!", b"YM3!", b"YM3b", b"YM5!", b"YM6!",
                  b"MIX1", b"YMT1", b"YMT2")


def _close_quietly(arc) -> None:
    close = getattr(arc, "close", None)
    if callable(close):
        try:
            close()
        except Exception:                                   # noqa: BLE001
            pass


def _ym_payload_magic(path: Path) -> bytes | None:
    """The first 4 bytes of an LHA-wrapped YM's payload, or None when it
    can't be unpacked here."""
    lf = None
    try:
        from soniqboom.core import archive as _archive
        lf = _archive.open_lha(path)
        names = lf.namelist()
        return lf.read(names[0])[:4] if names else None
    except Exception:
        return None
    finally:
        _close_quietly(lf)


def ym_is_decodable(path: Path, payload_magic: bytes | None = None) -> bool:
    """Cheap pre-flight: can StSound actually load this ``.ym``?

    StSound accepts only a raw YM magic or an ``-lh5-`` LZH-wrapped payload.
    A handful of files carry a corrupt ``-lh5-`` header (binary bytes clobber
    the LHA level-0 header, which ``lha``/``7z`` reject too) or are a foreign
    Atari format ("YMST") mislabelled ``.ym`` — the vendored depacker then
    yields garbage and ymDecode fails.

    The LHA level-0 header checksum (byte 1 == sum(header[2:2+size]) & 0xFF) is
    used as a cheap *corruption heuristic* — NOTE StSound's own ``depackFile``
    does not validate it (it gates only on ``size!=0 && id=="-lh5-"``); a file
    whose payload is intact but whose checksum byte is wrong would decode in
    StSound yet be rejected here.  Over this library that never happens: all
    files that fail the checksum are also payload-corrupt and fail ym2wav, so
    the heuristic has zero real false-rejects — but it is deliberately stricter
    than the engine.  Used to reject at play (honest 415) and to stamp
    ``defect="corrupt"`` at scan.  Returns True on I/O error (real error at play).

    A wrapped payload must start with a magic StSound plays too (a YM4! inside
    the wrapper is refused like a raw one): ``payload_magic`` when the caller
    already unpacked it, else unpacked here (when it can't be, the wrapper's
    checksum decides as before).
    """
    try:
        with open(path, "rb") as fh:
            head = fh.read(4096)
    except OSError:
        return True
    if head[:4] in _YM_RAW_MAGICS:
        return True
    if head[2:7] == b"-lh5-":
        hsize = head[0]
        if hsize == 0 or 2 + hsize > len(head):
            return False
        if (sum(head[2:2 + hsize]) & 0xFF) != head[1]:
            return False
        magic = payload_magic if payload_magic is not None else _ym_payload_magic(path)
        return magic is None or magic in _YM_RAW_MAGICS
    return False        # unknown magic (e.g. "YMST") — not a YM StSound reads


def _extract_ym(path: Path, track_id: str) -> dict:
    """YM metadata parsed straight from the (usually LHA-wrapped) header.

    YM5!/YM6! carry frame count + play rate (duration = frames/rate,
    verified to 0.1 s against a StSound render) plus NT-terminated
    title/author/comment strings.  Older YM2!/YM3! have no header —
    duration ≈ (size-4)/14 frames at 50 Hz.
    """
    import struct as _struct
    name = Path(str(path).split("::")[-1]).stem
    raw = b""
    unpacked: bytes | None = None       # the wrapped payload's magic
    lf = None
    try:
        from soniqboom.core import archive as _archive
        lf = _archive.open_lha(path)
        names = lf.namelist()
        if names:
            raw = lf.read(names[0])
            unpacked = raw[:4]
    except Exception:
        try:
            raw = path.read_bytes()       # uncompressed YM
        except OSError:
            raw = b""
    finally:
        _close_quietly(lf)
    title, artist, comment, dur = "", "", "", 0.0
    magic = raw[:4]
    try:
        if magic in (b"YM5!", b"YM6!") and raw[4:12] == b"LeOnArD!":
            nb = _struct.unpack(">I", raw[12:16])[0]
            nd = _struct.unpack(">H", raw[20:22])[0]
            rate = _struct.unpack(">H", raw[26:28])[0] or 50
            extra = _struct.unpack(">H", raw[32:34])[0]
            dur = min(nb / float(rate), 86400.0)   # untrusted header — clamp
            off = 34 + extra
            for _ in range(nd):
                sz = _struct.unpack(">I", raw[off:off + 4])[0]
                off += 4 + sz
            def _nts(b: bytes, o: int) -> tuple[str, int]:
                e = b.find(b"\x00", o)
                if e == -1:
                    return "", o
                return b[o:e].decode("latin-1", "replace").strip(), e + 1
            title, off = _nts(raw, off)
            artist, off = _nts(raw, off)
            comment, off = _nts(raw, off)
        elif magic in (b"YM2!", b"YM3!", b"YM3b"):
            dur = max(0.0, (len(raw) - 4) / 14.0 / 50.0)
    except (_struct.error, IndexError):
        pass
    d: dict = {
        "id": track_id,
        "path": str(path),
        "format": "YM",
        "title": title or name,
        "duration": round(dur, 2),
        "genre": ["Chiptune", "Atari ST"],
    }
    if artist:
        d["artist"] = artist   # TrackMeta.artist is str — never None
    if comment:
        d["comment"] = comment
    # Flag files no engine can render (foreign "YMST", corrupt -lh5-) so the UI
    # can badge them instead of the user hitting a bare 415 at play.  Same
    # predicate as the play-time gate, so the badge appears iff play 415s.
    if not ym_is_decodable(path, unpacked):
        d["defect"] = "corrupt"
        d["defect_detail"] = (
            "YM4 file — the YM player plays YM2, YM3, YM5, YM6, MIX and YMT files"
            if magic == b"YM4!" else
            "Not a YM register dump any available engine can decode "
            "(foreign Atari format or corrupt LHA wrapper)")
    return d


def _extract_sc68(path: Path, track_id: str) -> dict:
    """SC68 metadata, as ``info68`` reads the file: the track count, the
    disk's name (the title), its author and each track's length (the time
    the file states — what the renderer plays: the first track's is the
    duration, a bare play renders track 1; all of them the tune lengths).
    The file name and 0 (backfilled from the WAV on first play) without
    info68."""
    import subprocess as _sp
    name = Path(str(path).split("::")[-1]).stem
    subsongs = None
    binary = _find_atari_binary("sc68_path", "sc68")
    info68 = None
    if binary:
        sib = Path(binary).with_name("info68")
        info68 = str(sib) if sib.exists() else _find_atari_binary("", "info68")
    d: dict = {
        "id": track_id,
        "path": str(path),
        "format": "SC68",
        "title": name,
        "duration": 0.0,          # render-only; backfilled from the WAV
        "genre": ["Chiptune", "Atari ST"],
    }
    if info68:
        try:
            # (one line each: count, default track (unused), disk name,
            # author, then every track's seconds)
            r = forksafe.run([info68, str(path), "-#", "-L", "-?", "-L", "-N", "-L", "-A", "-L",
                              "-1-0", "-t", "-L"],
                             capture_output=True, timeout=15)
            lines = (r.stdout or b"").decode("latin-1", "replace").splitlines()
            n = int(lines[0])
            if n > 1:
                subsongs = n
            disk, author = lines[2].strip(), lines[3].strip()
            if _game_name(disk):
                d["title"] = disk
            if _game_name(author):
                d["artist"] = author
            secs = [int(x) for x in lines[4:4 + n] if x.strip().isdigit()]
            if len(secs) == n and any(secs):
                if n > 1:
                    d["tune_lengths"] = [float(x) for x in secs]
                # (the first track's: a bare play renders track 1 —
                # ``start_subsong`` maps the wire for SID / SNDH only)
                if secs[0] > 0:
                    d["duration"] = float(secs[0])
        except (ValueError, IndexError, _sp.TimeoutExpired, OSError):
            pass
    if subsongs:
        d["subsongs"] = subsongs
    return d


# ── PSF console-music family extraction ──────────────────────────────────────

def _psf_parse_length(val: str) -> float:
    """PSF length/fade tag → seconds.  Formats: 'ss', 'ss.ddd', 'mm:ss',
    'h:mm:ss.ddd' (spec v1.4)."""
    try:
        parts = val.strip().split(":")
        secs = float(parts[-1])
        if len(parts) >= 2:
            secs += int(parts[-2]) * 60
        if len(parts) >= 3:
            secs += int(parts[-3]) * 3600
        return max(0.0, secs)
    except (ValueError, IndexError):
        return 0.0


_PSF_MAX_S = 3600.0         # a length past an hour is no length
_PSF_MAX_FADE_S = 60.0      # a fade is clamped to this


def psf_play_plan(tags: dict) -> "tuple[float, float]":
    """``(seconds, fade)`` a PSF-family rip plays, from its ``[TAG]`` block
    (``tags``: lower-case keys): its ``length``, then its ``fade`` (spec
    v1.4), the fade clamped to ``_PSF_MAX_FADE_S`` and to the hour.
    ``(0, 0)`` with no length, or one that is not finite or over an hour;
    fade 0 with no fade, or one that is not finite or not positive.  Both
    the scan's duration and the render (``api.stream._psf_render_plan``)
    come from here."""
    length = _psf_parse_length(tags["length"]) if "length" in tags else 0.0
    if not (math.isfinite(length) and 0 < length <= _PSF_MAX_S):
        return 0.0, 0.0
    fade = _psf_parse_length(tags["fade"]) if "fade" in tags else 0.0
    if not (math.isfinite(fade) and fade > 0):
        fade = 0.0
    fade = min(fade, _PSF_MAX_FADE_S, _PSF_MAX_S - length)
    return length + fade, fade


def psf_tags(raw: bytes) -> "dict[str, str]":
    """A PSF-family file's ``[TAG]`` block (lower-case keys, first wins).
    Per the PSF v1.4 spec the block sits at EOF — only the last 64 KB is
    searched, so '[TAG]' bytes inside the zlib-compressed program can't fake
    one."""
    tags: dict[str, str] = {}
    idx = raw.rfind(b"[TAG]", max(0, len(raw) - 65536))
    if idx != -1:
        for line in _psf_tag_text(raw[idx + 5:]).splitlines():
            k, sep, v = line.partition("=")
            if sep:
                tags.setdefault(k.strip().lower(), v.strip())
    return tags


def _extract_psf(path: Path, track_id: str) -> dict:
    """PSF-family metadata from the header version byte + the [TAG] block.

    The tag block sits at EOF after the compressed program: ``[TAG]`` then
    ``key=value`` lines (title/artist/game/year/length/fade/_lib...).
    Duration = length + fade when tagged (``psf_play_plan``); else 0
    (backfilled from the WAV).
    """
    name = Path(str(path).split("::")[-1]).stem
    raw = b""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        _swallow_io(exc)
    version = raw[3] if len(raw) >= 4 and raw[:3] == b"PSF" else None
    fmt = _PSF_VERSION_NAMES.get(version or -1) or FORMAT_NAMES.get(
        path.suffix.lower(), "PSF")
    tags = psf_tags(raw)
    dur, fade = psf_play_plan(tags)
    d: dict = {
        "id": track_id,
        "path": str(path),
        "format": fmt,
        "title": tags.get("title") or name,
        "duration": round(dur, 2),
        "genre": ["Chiptune", "Game Rip"],
    }
    # TrackMeta's artist/album are plain ``str`` — a None fails validation
    # and DROPS the track (QA 2026-07-02: every untagged SSF/DSF vanished).
    if tags.get("artist"):
        d["artist"] = tags["artist"]
    if tags.get("game"):
        d["album"] = tags["game"]
        d["album_source"] = "tag"
        d["game_by_tag"] = tags["game"]        # the header's own game name
    year = tags.get("year", "")[:4]
    if year.isdigit():
        d["year"] = int(year)
    if tags.get("comment"):
        d["comment"] = tags["comment"]
    if fade > 0:
        d["fade_s"] = round(fade, 2)        # (the duration includes it — "Skip short tunes")
    return d


# ── S98 / Farbrausch V2 (zxtune123) ──────────────────────────────────────────

_ZXTUNE_FILE_MAX = 64 * 1024 * 1024     # (S98 / V2M files are KBs; a cap all the same)


def _s98_header(raw: bytes) -> "tuple[float, int, int] | None":
    """``(seconds per sync, tag offset, dump offset)`` of an S98 file, None
    when ``raw`` isn't one (no ``S98`` + version, or a dump that starts
    inside the 32-byte header).  The timer is TIMER INFO / TIMER INFO2
    seconds (10 / 1000 when 0; version 1 has no TIMER INFO2)."""
    if len(raw) < 0x20 or raw[:3] != b"S98" or raw[3:4] not in (b"0", b"1", b"2", b"3"):
        return None
    num, den, _comp, tag, dump = struct.unpack_from("<5I", raw, 4)
    if dump < 0x20:
        return None
    if raw[3:4] in (b"0", b"1") or den == 0:
        den = 1000
    return (num or 10) / den, tag, dump


def s98_seconds(raw: bytes) -> float:
    """The length of the S98 dump ``raw`` in seconds: its waits (``FF`` one
    sync, ``FE`` + a 7-bit little-endian count n for n + 2 syncs) up to its
    end mark (``FD``) or the end of the data — the length zxtune123 renders
    (it plays the dump once; a loop point is not repeated).  0 when ``raw``
    isn't an S98 file.  Pure."""
    head = _s98_header(raw)
    if head is None:
        return 0.0
    per_sync, _tag, i = head
    syncs = 0
    end = len(raw)
    while i < end:
        c = raw[i]
        if c == 0xFF:
            syncs += 1
            i += 1
        elif c == 0xFE:
            i += 1
            n = shift = 0
            while i < end:
                b = raw[i]
                i += 1
                n |= (b & 0x7F) << shift
                shift += 7
                if not b & 0x80 or shift > 35:
                    break
            syncs += n + 2
        elif c == 0xFD:
            break
        else:
            i += 3                      # device/port, register, value
    secs = syncs * per_sync
    return secs if math.isfinite(secs) and 0 < secs <= _PSF_MAX_S else 0.0


def s98_tags(raw: bytes) -> "dict[str, str]":
    """An S98 file's tags (lower-case keys, first wins): version 3's
    ``[S98]`` block of ``key=value`` lines, or the title earlier versions
    store at the tag offset.  The text is UTF-8 when it starts with a BOM or
    decodes as UTF-8, else Shift-JIS; control characters are dropped.  A tag
    offset inside the header is no tag.  Pure."""
    head = _s98_header(raw)
    if head is None:
        return {}
    tag = head[1]
    if not 0x20 <= tag < len(raw):
        return {}
    end = raw.find(b"\0", tag)
    blob = raw[tag:end if end != -1 else len(raw)][:65536]

    def _text(b: bytes) -> str:
        if b.startswith(b"\xef\xbb\xbf"):
            t = b[3:].decode("utf-8", "replace")
        else:
            try:
                t = b.decode("utf-8")
            except UnicodeDecodeError:
                t = b.decode("cp932", "replace")
        return "".join(c for c in t if c in "\n\r" or not unicodedata.category(c).startswith("C"))

    if not blob.startswith(b"[S98]"):
        title = _text(blob).strip()
        return {"title": title} if title and raw[3:4] != b"3" else {}
    tags: dict[str, str] = {}
    for line in _text(blob[5:]).splitlines():
        k, sep, v = line.partition("=")
        if sep and v.strip():
            tags.setdefault(k.strip().lower(), v.strip())
    return tags


def v2m_seconds(raw: bytes) -> float:
    """The length of the Farbrausch V2 song ``raw`` in seconds: its last tick
    (``maxtime``) at its tempo map — the header's ticks per beat
    (``timediv``), then ``gdnum`` tempo events (their tick deltas as three
    byte columns, then each event's µs per beat as 32 bits) — the length
    zxtune123 renders.  Ticks before the first event (real songs start at
    tick 0) are counted at its tempo.  0 when ``raw`` isn't one it can read.
    Pure."""
    if len(raw) < 12:
        return 0.0
    timediv, maxtime, n = struct.unpack_from("<3I", raw, 0)
    if not timediv or not maxtime or not 0 < n <= 65536 or len(raw) < 12 + 10 * n:
        return 0.0
    g = raw[12:12 + 10 * n]
    secs = 0.0
    pos = 0
    tempo = struct.unpack_from("<I", g, 3 * n)[0]       # (before the first event)
    for k in range(n):
        nxt = min(pos + (g[k] | g[n + k] << 8 | g[2 * n + k] << 16), maxtime)
        secs += (nxt - pos) * tempo / timediv / 1e6
        pos = nxt
        tempo = struct.unpack_from("<I", g, 3 * n + 4 * k)[0]
    secs += (maxtime - pos) * tempo / timediv / 1e6
    return secs if math.isfinite(secs) and 0 < secs <= _PSF_MAX_S else 0.0


def _extract_zxtune(path: Path, track_id: str) -> dict:
    """S98 / V2M metadata: the length read from the file (``s98_seconds`` /
    ``v2m_seconds``; 0 when it can't be read — backfilled from the render),
    and an S98 file's tags (``s98_tags``: title, artist, game, year,
    comment).  A V2M song has no tags (title = file name)."""
    name = Path(str(path).split("::")[-1]).stem
    ext = path.suffix.lower()
    raw = b""
    try:
        with open(path, "rb") as fh:
            raw = fh.read(_ZXTUNE_FILE_MAX)
    except OSError as exc:
        _swallow_io(exc)
    s98 = ext == ".s98"
    tags = s98_tags(raw) if s98 else {}
    dur = s98_seconds(raw) if s98 else v2m_seconds(raw)
    d: dict = {
        "id": track_id,
        "path": str(path),
        "format": FORMAT_NAMES[ext],
        "title": tags.get("title") or name,
        "duration": round(dur, 2),
        "genre": ["Chiptune", "Game Rip"] if s98 else ["Chiptune"],
    }
    if tags.get("artist"):
        d["artist"] = tags["artist"]
    if tags.get("game"):
        d["album"] = tags["game"]
        d["album_source"] = "tag"
        d["game_by_tag"] = tags["game"]
    year = tags.get("year", "")[:4]
    if year.isdigit():
        d["year"] = int(year)
    if tags.get("comment"):
        d["comment"] = tags["comment"]
    return d


# ── ZX Spectrum trackers (zxtune123): the scan's verdict and metadata ────────

_ZX_INFO_TIMEOUT_S = 10
# zxtune123's null output plays the module through; its info (type, title,
# author, length) is printed when it ends.  The length comes from the module
# data, not the sound: chips clocked as low as zxtune accepts and an 8 kHz
# output make the play-through ~10× cheaper, the length identical (measured
# on 53 modules of 29 formats: the same "Time" to the hundredth).
_ZX_INFO_ARGS = ("--quiet", "--null", "--frequency", "8000", "--core-options",
                 "aym.clockrate=100000,saa.clockrate=100000,fm.clockrate=100000")


def _zx_clock(text: str) -> float:
    """Seconds of a zxtune123 time ("1:39.20", "1:02:03.04"); 0 when unreadable."""
    secs = 0.0
    try:
        for part in text.strip().split(":"):
            secs = secs * 60 + float(part)
    except ValueError:
        return 0.0
    return secs if math.isfinite(secs) and secs > 0 else 0.0


def parse_zxtune_info(text: str) -> dict:
    """The first module of zxtune123's ``--null`` output ``text``:
    ``{"type", "container", "program", "title", "author", "seconds",
    "loop_seconds"}``; empty when it found none.  Pure."""
    out: dict = {}
    for line in text.splitlines():
        if line.startswith("Playing:") and "type" in out:
            break                       # (the next module of the file)
        for field in line.split("\t"):
            key, sep, val = field.partition(":")
            if not sep:
                continue
            key, val = key.strip().lower(), val.strip()
            if key in ("type", "container", "program", "title", "author") and key not in out:
                out[key] = val
            elif key == "time" and "seconds" not in out:
                out["seconds"] = _zx_clock(val)
            elif key == "loop duration" and "loop_seconds" not in out:
                out["loop_seconds"] = _zx_clock(val)
    return out if out.get("type") else {}


def zxtune_info(path: "Path | str", binary: "str | None" = None,
                timeout: float = _ZX_INFO_TIMEOUT_S) -> dict:
    """``parse_zxtune_info`` of zxtune123 playing ``path`` to its null output
    (``_ZX_INFO_ARGS``); empty without zxtune123, for a file it finds no
    module in, or after ``timeout``.  Blocking (a short subprocess; zxtune
    exits 0 whatever it found)."""
    binary = binary or _find_atari_binary("zxtune123_path", "zxtune123")
    if not binary:
        return {}
    try:
        r = forksafe.run([binary, *_ZX_INFO_ARGS, "--file", str(path)],
                         capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return {}
    return parse_zxtune_info((r.stdout or b"").decode("utf-8", "replace"))


def zx_verdict(ext: str, info: dict) -> bool:
    """Does zxtune123's ``info`` (``zxtune_info``) make the file a module of
    its suffix ``ext`` (``ZX_FORMATS``): a type of that suffix, a length, and
    — for a suffix other files have too (``_ZX_STRICT``) — at the file's
    start, not found inside it?  Pure."""
    entry = ZX_FORMATS.get(ext)
    if not entry or not info:
        return False
    if info.get("type") not in entry[1] or not info.get("seconds"):
        return False
    return not (ext in _ZX_STRICT and info.get("container"))


def _zx_probe(path: Path, ext: str) -> "dict | None":
    """zxtune123's info of ``path`` when its verdict makes it a module of its
    suffix (``zx_verdict``); None otherwise or without zxtune123.
    Blocking."""
    info = zxtune_info(path)
    return info if zx_verdict(ext, info) else None


def _zx_scan(path: Path, ext: str) -> dict:
    """The scan's verdict on a file with a ZX tracker suffix only zxtune
    plays: its info (``_zx_probe``); without zxtune123, ``{}`` for a suffix
    only these modules use (listed by its name — its play says zxtune123 is
    missing) or ``NotPlayableHere`` for one other files have too
    (``_ZX_STRICT``).  A file zxtune123 doesn't read as one is not listed:
    ``ValueError`` (``NotPlayableHere`` for a strict suffix — most such
    files are something else).  Blocking."""
    fmt = ZX_FORMATS[ext][0]
    if not _find_atari_binary("zxtune123_path", "zxtune123"):
        if ext in _ZX_STRICT:
            raise NotPlayableHere(f"a {ext} file is a {fmt} module only by its content, "
                                  f"which zxtune123 (not installed here) reads: {path.name}")
        return {}
    info = _zx_probe(path, ext)
    if info is not None:
        return info
    if ext in _ZX_STRICT:
        raise NotPlayableHere(f"not a {fmt} module zxtune123 reads: {path.name}")
    raise ValueError(f"not a {fmt} module zxtune123 reads: {path.name}")


def _extract_zx(path: Path, track_id: str, info: dict) -> dict:
    """ZX Spectrum tracker module metadata from zxtune123 (``zxtune_info``):
    title (the file name when it names none), author, the length it plays (0
    without zxtune123 — backfilled from a render) and the program it was made
    with as the comment."""
    ext = path.suffix.lower()
    name = Path(str(path).split("::")[-1]).stem
    d: dict = {
        "id": track_id,
        "path": str(path),
        "format": ZX_FORMATS[ext][0],
        "title": _game_name(info.get("title") or "") or name,
        "duration": round(float(info.get("seconds") or 0.0), 2),
        "genre": ["Chiptune"],
    }
    if _game_name(info.get("author") or ""):
        d["artist"] = _game_name(info["author"])
    if info.get("program"):
        d["comment"] = info["program"]
    return d


# ── Sharp X68000 MDX (mdxrender) ──────────────────────────────────────────────

MDX_LOOPS = 2                      # loops an MDX song plays before MXDRV fades it out
_MDX_INFO_TIMEOUT_S = 10


def mdx_header(raw: bytes) -> "tuple[str, str] | None":
    """``(title, PDX file name)`` of the MDX song ``raw``: its title (the
    bytes up to the first CR or LF, Shift-JIS — UTF-8 when it decodes as
    UTF-8 —, control characters dropped, runs of white space as one space)
    and the PDX sample file it names after the ``1A`` that follows (``""``
    for none; ".PDX" added to a name without an extension, a DOS path in it
    dropped, as mdxrender does).  None when the title doesn't end within the
    first 4 KB or no ``1A`` and NUL follow it.  Pure."""
    ends = [i for i in (raw.find(b"\r", 0, 4096), raw.find(b"\n", 0, 4096)) if i != -1]
    if not ends:
        return None
    end = min(ends)
    mark = raw.find(b"\x1a", end, end + 512)
    if mark == -1:
        return None
    stop = raw.find(b"\0", mark + 1, mark + 1 + 512)
    if stop == -1:
        return None
    try:
        title = raw[:end].decode("utf-8")
    except UnicodeDecodeError:
        title = raw[:end].decode("cp932", "replace")
    title = " ".join("".join(c if not unicodedata.category(c).startswith("C") else " "
                             for c in title).split())
    pdx = raw[mark + 1:stop].decode("cp932", "replace")
    pdx = re.split(r"[\\/:]", pdx)[-1]
    if pdx and not pdx.lower().endswith(".pdx"):
        pdx += ".PDX"
    return title, pdx


def find_mdx_renderer() -> "str | None":
    """The mdxrender binary: the ``mdxrender_path`` setting, else on PATH."""
    return _find_atari_binary("mdxrender_path", "mdxrender")


def mdx_info(path: "Path | str", binary: "str | None" = None,
             timeout: float = _MDX_INFO_TIMEOUT_S) -> "dict[str, str]":
    """``mdxrender -i -l MDX_LOOPS`` of the MDX file ``path``: its
    ``seconds`` (MXDRV's measure: ``MDX_LOOPS`` loops, its fade-out, 2 s for
    the release), ``pdx`` (decoded as Shift-JIS) and ``pdx_found``; empty
    when mdxrender isn't installed, fails or times out.  Blocking (a short
    subprocess)."""
    binary = binary or find_mdx_renderer()
    if not binary:
        return {}
    try:
        r = forksafe.run([binary, "-i", "-l", str(MDX_LOOPS), str(path)],
                         capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return {}
    if r.returncode != 0:
        return {}
    out: dict[str, str] = {}
    # (the PDX name is printed as the song spells it: Shift-JIS)
    for line in (r.stdout or b"").decode("cp932", "replace").splitlines():
        k, sep, v = line.partition("=")
        if sep:
            out[k.strip()] = v.strip()
    return out


# What MXDRV's measure says of a song it found no end of (it gives up there).
MDX_ENDLESS_S = 1200.0


def mdx_cap(info: "dict[str, str]") -> int:
    """Where a render of the song ``mdx_info`` measured is cut, in seconds:
    just past its length when that is longer than the SID duration setting;
    else — and for a song that never ends — that setting."""
    secs = _info_seconds(info)
    return _song_cap(secs if secs < MDX_ENDLESS_S else 0.0)


def mdx_seconds(info: "dict[str, str]") -> float:
    """The length a render of the song ``mdx_info`` measured plays (cut at
    ``mdx_cap`` — ``api.stream._render_mdx``); 0 for none."""
    return min(_info_seconds(info), float(mdx_cap(info)))


def _extract_mdx(path: Path, track_id: str) -> dict:
    """MDX metadata: the title from the song's header (``mdx_header``; the
    file name when it has none or no header) and the length mdxrender
    measures (``mdx_info``; 0 without mdxrender or for a file it can't read —
    backfilled from a render)."""
    name = Path(str(path).split("::")[-1]).stem
    raw = b""
    try:
        with open(path, "rb") as fh:
            raw = fh.read(8192)
    except OSError as exc:
        _swallow_io(exc)
    head = mdx_header(raw) if raw else None
    title = head[0] if head else ""
    dur = 0.0
    if head and "::" not in str(path):
        dur = mdx_seconds(mdx_info(path))
    return {
        "id": track_id,
        "path": str(path),
        "format": "MDX",
        "title": title or name,
        "duration": round(dur, 2),
        "genre": ["Chiptune"],
    }


# ── GoatTracker 2, FamiTracker, SunVox, MGSDRV ────────────────────────────────
# Four one-tune-per-play formats on the PSF route (``api.stream``):
#   GoatTracker 2 .sng (a "GTS" header — the suffix is also uade's Amiga
#     ZoundMonitor / RJP name): gt2reloc converts it to a C64 .sid, sidplayfp
#     plays that; it loops, so it plays for the SID duration setting, or the
#     whole song once when that is longer (``goattracker_play_s``).
#   FamiTracker .ftm (a "FamiTracker Module" header — the suffix is also Face
#     The Music's, libopenmpt's): Furnace's headless player renders it; the
#     length is the render's (it plays once and its loop once more).
#   SunVox .sunvox: sunvoxrender (the SunVox Library) — the project's length.
#   MGSDRV .mgs (MSX): kssrender with libkss's MGSDRV driver, ``MGS_LOOPS``
#     loops then a fade (a song that never ends: the SID duration setting).
# A GoatTracker song / FamiTracker module is named by the record's ``format``
# (these two strings) wherever routing has no file to read.

GOATTRACKER_FORMAT = "GoatTracker"
FAMITRACKER_FORMAT = "FamiTracker"
DEFLEMASK_FORMAT = "DefleMask"
FURNACE_FORMAT = "Furnace"
_SUNVOX_EXTS = {".sunvox"}
_MGS_EXTS = {".mgs"}
_GOAT_IDENTS = (b"GTS!", b"GTS2", b"GTS3", b"GTS4", b"GTS5")
_FAMI_MAGIC = b"FamiTracker Module"
_DEFLE_MAGIC = b".DelekDefleMask."
_DEFLE_HEAD_MAX = 64 * 1024         # the compressed head read for the magic, title and author
MGS_LOOPS = 2                       # loops an MGSDRV song plays before its fade
_ONE_TUNE_INFO_TIMEOUT_S = 20
_SUNVOX_MAX_S = 1800                # the longest SunVox project rendered (then cut)


# The start of a song saved in the Fred Editor's own format (not its compiled
# replay modules, which uade plays): not indexed (``extract``).
FRED_EDITOR_MAGIC = b"Fred Editor "


class ProbeTimedOut(ValueError):
    """Reading a file's details took a player longer than its time limit
    (``uade123 -g`` on a tune it never finishes, GitHub #49) and the file
    isn't indexed otherwise (a lone module whose name classifies is indexed
    from its name, as before; one with its companion files beside it, or
    one whose name doesn't classify, raises this).  The scan counts it as an
    error and remembers the file (``scanner._GiveUps``, kind "timeout"):
    an automatic scan doesn't read it again until it changed or a growing
    wait passed; a Re-Index does."""


class NotPlayableHere(ValueError):
    """A file whose format this install has no player for — an Amiga
    ``.sng`` without uade, a Face The Music ``.ftm`` with a libopenmpt older
    than 0.8 (the suffix is also GoatTracker's / FamiTracker's, so the name
    alone can't tell).  The scan skips it without counting an error, as it
    skips a suffix the install doesn't play (``scanner._not_playable_here``
    reads the error text's ``NOT_PLAYABLE_HERE`` prefix)."""


NOT_PLAYABLE_HERE = "NotPlayableHere: "
# What a NotPlayableHere for a file libopenmpt refuses says — a judgement of
# the bytes it was given: a remote scan's front window of a module can be
# refused where the whole file is read (a 15-sample module cut before its
# samples), so the scan fetches more on it (``scanner``).
LIBOPENMPT_REFUSAL = "module libopenmpt reads: "
# What a NotPlayableHere for a file uade's module check refuses says — also a
# judgement of the bytes it was given, so a remote scan's front window of it
# gets the bigger fetch too (``scanner._window_refusal``).
UADE_CHECK_REFUSAL = "uade's module check refuses: "


def is_goattracker_song(head: bytes) -> bool:
    """Does ``head`` (a file's first bytes) start a GoatTracker 2 song —
    "GTS5" / "GTS4" / "GTS3" (2.x), "GTS2" or "GTS!" (1.x, which GoatTracker
    2 imports)?  Pure."""
    return head[:4] in _GOAT_IDENTS


def is_famitracker_module(head: bytes) -> bool:
    """Does ``head`` start a FamiTracker module ("FamiTracker Module")?"""
    return head[:len(_FAMI_MAGIC)] == _FAMI_MAGIC


# DefleMask's system byte → the system it writes for (the DMF format's codes).
_DEFLE_SYSTEMS = {
    0x02: "Sega Genesis", 0x42: "Sega Genesis (extended channel 3)",
    0x03: "Sega Master System", 0x43: "Sega Master System + FM", 0x04: "Game Boy",
    0x05: "PC Engine", 0x06: "NES", 0x46: "NES + Konami VRC7", 0x86: "Famicom Disk System",
    0x07: "Commodore 64 (8580)", 0x47: "Commodore 64 (6581)", 0x08: "Arcade (YM2151)",
    0x09: "Neo Geo", 0x49: "Neo Geo (extended channel 2)",
}


def _deflemask_plain(raw: bytes) -> bytes:
    """The start of the DefleMask module ``raw`` uncompressed (a saved module
    is zlib data; a plain one is taken as is), at most ``_DEFLE_HEAD_MAX``
    bytes — b"" for data that is neither.  Pure, bounded."""
    if raw[:len(_DEFLE_MAGIC)] == _DEFLE_MAGIC:
        return raw[:_DEFLE_HEAD_MAX]
    if len(raw) < 2 or raw[0] & 0x0F != 8 or (raw[0] << 8 | raw[1]) % 31:
        return b""                      # (no zlib header)
    import zlib
    try:
        return zlib.decompressobj().decompress(raw, _DEFLE_HEAD_MAX)
    except zlib.error:
        return b""


def is_deflemask_module(head: bytes) -> bool:
    """Does ``head`` (a file's first bytes) start a DefleMask module — zlib
    data whose start is ".DelekDefleMask."?  Pure."""
    return _deflemask_plain(head[:4096])[:len(_DEFLE_MAGIC)] == _DEFLE_MAGIC


def deflemask_header(raw: bytes) -> "dict | None":
    """``{"title", "author", "system", "version"}`` of the DefleMask module
    ``raw`` (its compressed head): the version byte after the 16-byte magic,
    then (version 9 on) the system byte, then the song name and author, each
    a length byte and its text — as Furnace reads them (``loadDMF``).  An
    old Yamaha YMU759 module (before version 9, or that system before version
    16) carries more texts first: its name and author are the 4th and 5th.
    ``system`` is the system's name ("" for a code not in ``_DEFLE_SYSTEMS``).
    None for data that isn't a DefleMask module.  Pure."""
    d = _deflemask_plain(raw)
    if d[:len(_DEFLE_MAGIC)] != _DEFLE_MAGIC or len(d) < 18:
        return None
    version, pos, system = d[16], 17, ""
    ymu = version < 0x09
    if not ymu:
        sys_code = d[17]
        pos = 18
        ymu = sys_code == 0x01
        system = "Yamaha YMU759" if ymu else _DEFLE_SYSTEMS.get(sys_code, "")
    else:
        system = "Yamaha YMU759"
    texts = []
    for _ in range(5 if ymu and version < 0x10 else 2):
        if pos >= len(d):
            break
        n = d[pos]
        texts.append(d[pos + 1:pos + 1 + n])
        pos += 1 + n
    texts = texts[3:5] if ymu and version < 0x10 else texts

    def _txt(b: bytes) -> str:
        t = b.decode("latin-1", "replace")
        return "".join(c for c in t if c.isprintable()).strip()
    return {"title": _txt(texts[0]) if texts else "",
            "author": _txt(texts[1]) if len(texts) > 1 else "",
            "system": system, "version": version}


def goattracker_header(raw: bytes) -> "dict | None":
    """``{"title", "author", "copyright", "tunes"}`` of the GoatTracker song
    ``raw`` (its first 101 bytes suffice): the three 32-byte info texts after
    the 4-byte ident (Latin-1, as the C64 tools write them; empty when
    unset) and the song's subtune count (the byte after them).  None for a
    file that isn't one.  Pure."""
    if not is_goattracker_song(raw) or len(raw) < 101:
        return None
    title, author, copyright_ = (_decode_tracker_str(raw[o:o + 32], latin1_native=True)
                                 for o in (4, 36, 68))
    return {"title": title, "author": author, "copyright": copyright_,
            "tunes": max(1, raw[100])}


_GOAT_FIRSTNOTE, _GOAT_LASTNOTE = 0x60, 0xBC     # GoatTracker 2's note range (C-0 … G#7)
_GOAT_V1_LASTNOTE = _GOAT_LASTNOTE - _GOAT_FIRSTNOTE   # a 1.x note is stored 0-based


def goattracker_has_notes(raw: bytes) -> bool:
    """Does the GoatTracker song ``raw`` (the whole file) hold a note in one
    of its patterns?  Walks the layout GoatTracker 2's loader reads
    (gsong.c ``loadsong``): the info texts, the order lists, the
    instruments, the tables (4 from GTS3 on, 3 in GTS2; a 1.x "GTS!" song
    keeps its wavetables inside its 31 instruments), then the patterns —
    4-byte rows (3-byte in 1.x) whose first byte is the note.  False for an
    empty or truncated song with no note before its end, or a file that
    isn't one.  Pure."""
    ident = raw[:4]
    if ident not in _GOAT_IDENTS:
        return False
    pos = 100
    n = len(raw)

    def u8() -> int:                              # (read into a local first: ``pos += u8()``
        nonlocal pos                              # would add to the pos read before the call)
        if pos >= n:
            raise IndexError
        pos += 1
        return raw[pos - 1]

    try:
        for _ in range(u8() * 3):                 # each subtune's 3 order lists
            k = u8()
            pos += k + 1
        if ident == b"GTS!":
            for _ in range(31):                   # ADSR, pulse, filter: 7 bytes; wavetable; name
                pos += 7
                pairs = u8() // 2
                pos += 16 + pairs * 2
            for _ in range(u8()):
                rows = u8() // 3
                for i in range(rows):
                    if pos + i * 3 < n and raw[pos + i * 3] <= _GOAT_V1_LASTNOTE:
                        return True
                pos += rows * 3
        else:
            k = u8()
            pos += k * (9 + 16)                   # instruments: 9 parameters + name
            for _ in range(4 if ident != b"GTS2" else 3):
                k = u8()
                pos += k * 2                      # each table's left and right sides
            for _ in range(u8()):
                rows = u8()
                for i in range(rows):
                    if pos + i * 4 < n and _GOAT_FIRSTNOTE <= raw[pos + i * 4] <= _GOAT_LASTNOTE:
                        return True
                pos += rows * 4
    except IndexError:
        pass
    return False


_PAL_FRAME_S = 19656 / 985248        # the C64's frame: a GoatTracker song's tick


def goattracker_seconds(raw: bytes, tune: int = 0) -> "float | None":
    """How long subtune ``tune`` (0-based) of the GoatTracker song ``raw``
    (the whole file) plays before it starts over: until each of its three
    voices has come to the loop at the end of its order list.  Walks the
    order lists (repeats, transposes) and the patterns' rows at the tempo
    set by then (one tempo, one per voice, "funk tempo" — two in turn —, and
    instrument 63's as the first), as GoatTracker's player does.  None for a
    damaged song, one over an hour long and one this can't tell (a funk
    tempo without its values).  Pure."""
    ident, v1 = raw[:4], raw[:4] == b"GTS!"
    if ident not in _GOAT_IDENTS or tune < 0:
        return None
    pos = 100

    def take(k: int) -> bytes:
        nonlocal pos
        if pos + k > len(raw):
            raise IndexError
        pos += k
        return raw[pos - k:pos]

    def count() -> int:
        return take(1)[0]

    # The file (``goattracker_has_notes`` has its layout): each pattern as its
    # rows' tempo commands, (0xE / 0xF / 0, value).
    try:
        orders = [take(count() + 1) for _ in range(count() * 3)][tune * 3:tune * 3 + 3]
        insts, tables = [], []
        if v1:
            for _ in range(31):
                take(7)
                take(count() // 2 * 2 + 16)
        else:
            insts = [take(25) for _ in range(count())]
            for _ in range(3 if ident == b"GTS2" else 4):
                k = count()
                tables.append((take(k), take(k)))
        pats = []
        for _ in range(count()):
            k, w = count(), 4
            if v1:
                k, w = k // 3, 3
            body, rows = take(k * w), []
            for i in range(0, k * w, w):
                if body[i] == 0xFF:                     # (the pattern's end)
                    break
                if v1:
                    rows.append((0xF if body[i + 1] & 7 == 7 else 0, body[i + 2]))
                else:
                    rows.append((body[i + 2], body[i + 3]))
            pats.append(rows)
    except IndexError:
        return None
    if len(orders) < 3:
        return None
    # A tempo is kept as the player does: frames per row less one; 0 and 1
    # stand for the funk tempo's two, in turn.
    tempo = [5, 5, 5]
    if len(insts) >= 63 and insts[62][0] >= 2 and not insts[62][2]:
        tempo = [insts[62][0] - 1] * 3
    funk = [8, 5]
    at, repeat, row, left = [0] * 3, [0] * 3, [0] * 3, [0] * 3
    rows: "list[list]" = [[], [], []]
    ended: "list[int | None]" = [None] * 3
    frame, limit = 0, int(3600 / _PAL_FRAME_S)
    while frame < limit:
        due = [c for c in range(3) if not left[c]]
        for c in due:
            if row[c] >= len(rows[c]):                  # the next pattern
                order = orders[c]
                for _ in range(len(order) + 2):
                    if at[c] >= len(order):
                        return None
                    b = order[at[c]]
                    if b == 0xFF:                       # the loop: its target follows
                        if ended[c] is None:
                            ended[c] = frame
                        if at[c] + 1 >= len(order):
                            return None
                        at[c] = order[at[c] + 1]
                        continue
                    if b < 0xD0:
                        break
                    if b < 0xE0:
                        repeat[c] = b - 0xD0
                    at[c] += 1                          # (from 0xE0 on: a transpose)
                else:
                    return None
                if b >= len(pats) or not pats[b]:
                    return None
                if repeat[c]:
                    repeat[c] -= 1
                else:
                    at[c] += 1
                rows[c], row[c] = pats[b], 0
            cmd, val = rows[c][row[c]]
            row[c] += 1
            if cmd == 0xE:
                if not val or (len(tables) > 3 and val > len(tables[3][0])):
                    return None
                a, b = (tables[3][0][val - 1], tables[3][1][val - 1]) if len(tables) > 3 \
                    else (val >> 4, val & 15)
                if not a or not b:
                    return None
                funk, tempo = [a - 1, b - 1], [0] * 3
            elif cmd == 0xF:
                t = val & 0x7F
                t -= t >= 3
                if val & 0x80:
                    tempo[c] = t
                else:
                    tempo = [t] * 3
        if None not in ended:
            return round(max(ended) * _PAL_FRAME_S, 2)  # type: ignore[type-var]
        for c in due:                                   # (after every voice's commands)
            if tempo[c] >= 2:
                left[c] = tempo[c] + 1
            else:
                left[c] = funk[tempo[c]] + 1
                tempo[c] ^= 1
        step = min(left)
        left = [x - step for x in left]
        frame += step
    return None


GOAT_FADE_S = 8.0                    # the fade at the end of a GoatTracker render


def goattracker_play_s(raw: bytes, tune: int = 0) -> int:
    """How long a render of subtune ``tune`` plays, in seconds: a song loops,
    so the SID duration setting — or the whole song once and the fade, when
    that is longer."""
    cap, secs = _one_tune_cap(), goattracker_seconds(raw, tune)
    return cap if not secs or secs <= cap else min(3600, math.ceil(secs + GOAT_FADE_S))


def famitracker_header(raw: bytes) -> "dict | None":
    """``{"title", "author", "copyright", "tracks"}`` of the FamiTracker
    module ``raw``: its INFO block's three 32-byte texts and the track count
    its HEADER block states (version 2 on: the first byte, count − 1; 1
    before).  Walks the blocks after the 22-byte file header (16-byte id,
    version, size) until "END", the end of ``raw`` or a block that doesn't
    fit.  None for a file that isn't one.  Pure."""
    if not is_famitracker_module(raw) or len(raw) < 22:
        return None
    out = {"title": "", "author": "", "copyright": "", "tracks": 1}
    pos = 22
    while pos + 24 <= len(raw):
        bid = raw[pos:pos + 16].split(b"\0", 1)[0]
        if bid == b"END":
            break
        ver, size = struct.unpack("<II", raw[pos + 16:pos + 24])
        body = raw[pos + 24:pos + 24 + size]
        if len(body) < size:
            break
        if bid == b"INFO" and size >= 96:
            out["title"], out["author"], out["copyright"] = (
                _decode_tracker_str(body[o:o + 32], latin1_native=True) for o in (0, 32, 64))
        elif bid == b"HEADER" and ver >= 2 and size >= 1:
            out["tracks"] = body[0] + 1
        pos += 24 + size
    return out


def _year_in(text: str) -> "int | None":
    """A four-digit year (19xx / 20xx) in ``text``, as a SID's ``released``
    field is read (``_extract_sid``); None."""
    m = re.search(r"\b(19|20)\d{2}\b", text or "")
    return int(m.group()) if m else None


def _one_tune_cap() -> int:
    """The SID duration setting, 5 s – 1 h: what a one-tune song that loops
    (GoatTracker) or whose end isn't known (MGSDRV, MDX) plays to."""
    try:
        from soniqboom.config import settings as _settings
        return max(5, min(int(_settings.sid_default_duration), 3600))
    except Exception:                                   # noqa: BLE001
        return 180


def _song_cap(seconds: float) -> int:
    """Where a render of a one-tune song ``seconds`` long (0: not known) is
    cut: the SID duration setting, or just past its end when the song is
    longer."""
    cap = _one_tune_cap()
    return cap if seconds <= cap else min(3600, math.ceil(seconds) + 1)


def _run_info(cmd: list[str], timeout: float, encoding: str = "utf-8",
              env: "dict | None" = None) -> "dict[str, str]":
    """``key=value`` lines a renderer's info mode prints; empty when it
    fails, isn't there or times out.  Blocking (a short subprocess)."""
    try:
        r = forksafe.run(cmd, capture_output=True, timeout=timeout,
                         **({"env": env} if env is not None else {}))
    except (OSError, subprocess.SubprocessError):
        return {}
    if r.returncode != 0:
        return {}
    out: dict[str, str] = {}
    for line in (r.stdout or b"").decode(encoding, "replace").splitlines():
        k, sep, v = line.partition("=")
        if sep:
            out.setdefault(k.strip(), v.strip())
    return out


def _info_seconds(info: "dict[str, str]") -> float:
    try:
        secs = float(info.get("seconds") or 0)
    except ValueError:
        return 0.0
    return secs if math.isfinite(secs) and secs > 0 else 0.0


def sunvox_info(path: "Path | str", binary: "str | None" = None,
                timeout: float = _ONE_TUNE_INFO_TIMEOUT_S) -> "dict[str, str]":
    """``sunvoxrender -i`` of the SunVox project ``path``: ``seconds`` (the
    project's length) and ``title`` (its name); empty when sunvoxrender isn't
    installed, can't load it or times out."""
    binary = binary or _find_atari_binary("sunvoxrender_path", "sunvoxrender")
    return _run_info([binary, "-i", str(path)], timeout, env=sunvox_env()) if binary else {}


def sunvox_env() -> dict:
    """The environment sunvoxrender runs in: its TMPDIR — where it makes the
    SunVox Library's temp home — the render temp folder
    (``core.render_tmp``), which the server removes, so a run that was
    stopped leaves nothing behind."""
    from soniqboom.core import render_tmp
    return {**os.environ, "TMPDIR": render_tmp.tmp_dir()}


def sunvox_seconds(info: "dict[str, str]") -> float:
    """The length a render of the project plays (``sunvox_info``'s, cut at
    ``_SUNVOX_MAX_S``); 0 for none."""
    return min(_info_seconds(info), float(_SUNVOX_MAX_S))


# How far an MGSDRV song is measured (its loops and the fade; kssrender has to
# play it for that, about 45 times as fast here): one that hasn't ended by
# then counts as endless, as with MXDRV's measure (``MDX_ENDLESS_S``).
MGS_MEASURE_S = 1200
_MGS_MEASURE_TIMEOUT_S = 60
# What was measured, by the song's content (a play measures again what the
# scan did): its seconds, inf for an endless song.
_MGS_MEASURED: "dict[str, float]" = {}


def _mgs_measure(path: "Path | str", binary: str, timeout: float) -> "float | None":
    """The MGSDRV song's length, inf when it is still playing at
    ``MGS_MEASURE_S``, None when that can't be told (kssrender fails, or is
    too slow here to get that far)."""
    try:
        key = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None
    if key in _MGS_MEASURED:
        return _MGS_MEASURED[key]
    secs = _info_seconds(_run_info([binary, "-i", *_mgs_args(MGS_MEASURE_S), str(path)], timeout))
    if not secs:
        return None
    if len(_MGS_MEASURED) >= 4096:
        _MGS_MEASURED.clear()
    _MGS_MEASURED[key] = secs if secs < MGS_MEASURE_S else math.inf
    return _MGS_MEASURED[key]


def mgs_info(path: "Path | str", binary: "str | None" = None,
             timeout: float = _MGS_MEASURE_TIMEOUT_S) -> "dict[str, str]":
    """``kssrender -i`` of the MGSDRV song ``path``: ``seconds``, the length
    its render has — ``MGS_LOOPS`` loops and the fade, also past the SID
    duration setting; that setting for a song still playing at
    ``MGS_MEASURE_S`` (or too slow to measure that far).  Empty when
    kssrender isn't installed (or is older than 1.2, which has no ``-i``),
    fails or times out."""
    binary = binary or _find_atari_binary("kssrender_path", "kssrender")
    if not binary:
        return {}
    cap = _one_tune_cap()
    if cap < MGS_MEASURE_S:
        secs = _mgs_measure(path, binary, timeout)
        if secs:
            return {"seconds": str(min(secs, cap) if math.isinf(secs) else secs)}
    return _run_info([binary, "-i", *_mgs_args(cap), str(path)], timeout)


MGS_FADE_MS = 8000                   # an MGSDRV song's fade (as a KSS song's)


def _mgs_args(max_s: int) -> list[str]:
    return ["-l", str(MGS_LOOPS), "-m", str(max_s), "-f", str(MGS_FADE_MS), "-r", "44100"]


def mgs_render_args(seconds: float = 0.0) -> list[str]:
    """The kssrender options an MGSDRV song ``seconds`` long (``mgs_info``; 0:
    not known) is rendered with: ``MGS_LOOPS`` loops, its cut (``_song_cap``),
    ``MGS_FADE_MS``, 44.1 kHz — the render has exactly the measured length."""
    return _mgs_args(_song_cap(seconds))


def mgs_title(raw: bytes) -> str:
    """The title text of the MGSDRV song ``raw`` ("MGS" + a version + CR LF,
    then the text up to its 1A): Shift-JIS (UTF-8 when it decodes as such),
    control characters and runs of white space as one space; "" when there
    is none.  Pure."""
    if raw[:3] != b"MGS":
        return ""
    start = raw.find(b"\n", 0, 16)
    end = raw.find(b"\x1a", 0, 4096)
    if start == -1 or end == -1 or end <= start:
        return ""
    text = raw[start + 1:end]
    try:
        title = text.decode("utf-8")
    except UnicodeDecodeError:
        title = text.decode("cp932", "replace")
    return " ".join("".join(c if not unicodedata.category(c).startswith("C") else " "
                            for c in title).split())


def _read_head(path: Path, size: int) -> bytes:
    try:
        with open(path, "rb") as fh:
            return fh.read(size)
    except OSError as exc:
        _swallow_io(exc)
        return b""


_GOAT_FILE_MAX = 1024 * 1024         # (a song is a few KB)


def _extract_goattracker(path: Path, track_id: str) -> dict:
    """GoatTracker 2 song metadata from its header (``goattracker_header``):
    the title (the file name when unset), the author, the copyright text as
    the comment and a year in it; the length is the one a render has
    (``goattracker_play_s``).  A song
    with several subtunes lists each as a tune of its own (``subsongs``; a
    bare play plays the first)."""
    name = Path(str(path).split("::")[-1]).stem
    raw = _read_head(path, _GOAT_FILE_MAX)
    head = goattracker_header(raw) or {}
    d = {
        "id": track_id,
        "path": str(path),
        "format": GOATTRACKER_FORMAT,
        "title": head.get("title") or name,
        "duration": float(goattracker_play_s(raw)),
        "genre": ["Chiptune", "C64"],
    }
    if int(head.get("tunes") or 1) > 1:
        d["subsongs"] = int(head["tunes"])
        d["tune_lengths"] = [float(goattracker_play_s(raw, k)) for k in range(d["subsongs"])]
    if head.get("author"):
        d["artist"] = head["author"]
    if head.get("copyright"):
        d["comment"] = head["copyright"]
        if _year_in(head["copyright"]):
            d["year"] = _year_in(head["copyright"])
    return d


_FAMI_HEAD_MAX = 256 * 1024          # the module's head read for its INFO / HEADER blocks


def _extract_famitracker(path: Path, track_id: str) -> dict:
    """FamiTracker module metadata from its INFO block
    (``famitracker_header``): title (the file name when unset), author,
    copyright as the comment and a year in it.  The length is 0 until the
    first play (Furnace's render is the length — backfilled).  A module with
    several tracks (songs) lists each as a tune of its own (``subsongs``; a
    bare play plays the first)."""
    name = Path(str(path).split("::")[-1]).stem
    head = famitracker_header(_read_head(path, _FAMI_HEAD_MAX)) or {}
    d = {
        "id": track_id,
        "path": str(path),
        "format": FAMITRACKER_FORMAT,
        "title": head.get("title") or name,
        "duration": 0.0,
        "genre": ["Chiptune"],
    }
    if int(head.get("tracks") or 1) > 1:
        d["subsongs"] = int(head["tracks"])
    if head.get("author"):
        d["artist"] = head["author"]
    if head.get("copyright"):
        d["comment"] = head["copyright"]
        if _year_in(head["copyright"]):
            d["year"] = _year_in(head["copyright"])
    return d


def _extract_deflemask(path: Path, track_id: str) -> dict:
    """DefleMask module metadata from its header (``deflemask_header``): the
    song name (the file name when unset), the author and the system it was
    written for as the comment.  The length is 0 until the first play
    (Furnace's render is the length — backfilled)."""
    name = Path(str(path).split("::")[-1]).stem
    head = deflemask_header(_read_head(path, _DEFLE_HEAD_MAX)) or {}
    d = {
        "id": track_id,
        "path": str(path),
        "format": DEFLEMASK_FORMAT,
        "title": head.get("title") or name,
        "duration": 0.0,
        "genre": ["Chiptune"],
    }
    if head.get("author"):
        d["artist"] = head["author"]
    if head.get("system"):
        d["comment"] = head["system"]
    return d


_FUR_MAGIC = b"-Furnace module-"
_FUR_HEAD_MAX = 64 * 1024          # the (inflated) head read for the INFO block


def _furnace_plain(raw: bytes) -> bytes:
    """The start of a Furnace module, inflated (Furnace saves them zlib
    compressed; an uncompressed one as is) — at most ``_FUR_HEAD_MAX`` bytes;
    b"" when ``raw`` is neither.  Pure."""
    if raw[:16] == _FUR_MAGIC:
        return raw[:_FUR_HEAD_MAX]
    if len(raw) < 2 or raw[0] & 0x0F != 8 or (raw[0] << 8 | raw[1]) % 31:
        return b""
    try:
        return zlib.decompressobj().decompress(raw, _FUR_HEAD_MAX)
    except zlib.error:
        return b""


def is_furnace_module(head: bytes) -> bool:
    """Does ``head`` (the file's first bytes) start a Furnace module
    ("-Furnace module-", zlib compressed or not)?  Pure."""
    return _furnace_plain(head)[:16] == _FUR_MAGIC


def furnace_header(raw: bytes) -> "dict | None":
    """``{"version", "title", "author"}`` of the Furnace module ``raw`` (its
    head): the format version, and the song name and author of its INFO
    block (the block every version Furnace 0.6 writes; a newer block leaves
    them empty); None when ``raw`` isn't one.  Pure."""
    d = _furnace_plain(raw)
    if d[:16] != _FUR_MAGIC or len(d) < 32:
        return None
    version, _res, info_at = struct.unpack_from("<HHI", d, 16)
    out = {"version": version, "title": "", "author": ""}
    if d[info_at:info_at + 4] != b"INFO":
        return out
    q = info_at + 256           # (after the 24 bytes of timing / counts and 4 × 32 chip bytes)
    end = d.find(b"\0", q)
    end2 = d.find(b"\0", end + 1) if end != -1 else -1
    if end2 == -1:
        return out
    out["title"] = _game_name(d[q:end].decode("utf-8", "replace"))
    out["author"] = _game_name(d[end + 1:end2].decode("utf-8", "replace"))
    return out


def _extract_furnace(path: Path, track_id: str) -> dict:
    """Furnace module metadata from its INFO block (``furnace_header``): the
    song name (the file name when unset) and author.  The length is 0 until
    the first play (Furnace's render is the length — backfilled); its first
    song is the one played."""
    name = Path(str(path).split("::")[-1]).stem
    head = furnace_header(_read_head(path, 512 * 1024)) or {}
    d = {
        "id": track_id,
        "path": str(path),
        "format": FURNACE_FORMAT,
        "title": head.get("title") or name,
        "duration": 0.0,
        "genre": ["Chiptune"],
    }
    if head.get("author"):
        d["artist"] = head["author"]
    return d


def _extract_sunvox(path: Path, track_id: str) -> dict:
    """SunVox project metadata: its name and length from ``sunvox_info``
    (the file name and 0 — backfilled from a render — without sunvoxrender,
    for a project it can't load, or inside an archive)."""
    name = Path(str(path).split("::")[-1]).stem
    info = sunvox_info(path) if "::" not in str(path) else {}
    return {
        "id": track_id,
        "path": str(path),
        "format": "SunVox",
        "title": info.get("title") or name,
        "duration": round(sunvox_seconds(info), 2),
        "genre": ["Tracker"],
    }


def _extract_mgs(path: Path, track_id: str) -> dict:
    """MGSDRV song metadata: the title text after its header (``mgs_title``;
    the file name when there is none) and the length kssrender measures
    (``mgs_info``; 0 — backfilled from a render — without kssrender or inside
    an archive)."""
    name = Path(str(path).split("::")[-1]).stem
    raw = _read_head(path, 4096)
    dur = _info_seconds(mgs_info(path)) if "::" not in str(path) else 0.0
    return {
        "id": track_id,
        "path": str(path),
        "format": "MGSDRV",
        "title": mgs_title(raw) or name,
        "duration": round(dur, 2),
        "genre": ["Chiptune"],
    }


# ── libxmp (xmprender), ProWizard packers, C64 Sidplayer, IFF samples ────────
# Modules libxmp plays that no other engine here reads, by suffix (libxmp
# tells the module by content; a file it can't load is not indexed):
XMP_EXT_NAMES = {
    ".musx": "Archimedes Tracker", ".coco": "Coconizer", ".flx": "FlexTrax",
    ".fnk": "Funktracker", ".liq": "Liquid Tracker", ".mgt": "Megatracker",
    ".tip": "Titanics Player", ".sti": "STIM", ".tdd": "The Dark Demon",
    ".eureka": "Eureka Packer",
}
_XMP_EXTS = frozenset(XMP_EXT_NAMES)
XMP_MAX_S = 1800                    # the longest module xmprender plays (then cut)
XMP_FADE_MS = 8000
# Packed Amiga modules ``core/prowizard`` converts to a ProTracker module,
# which xmprender plays: their suffixes (a file whose content isn't the
# packer's is not indexed).
from soniqboom.core import prowizard as _prowizard   # noqa: E402
PW_EXT_NAMES = {f".{tok}": name for name, toks in _prowizard.FORMATS.items() for tok in toks}
PW_EXTS = frozenset(PW_EXT_NAMES)
# C64 Sidplayer songs (Compute!'s Sidplayer, Craig Chamberlain): a ``.mus``
# — also uade's Amiga UFO suffix, told apart by content (``is_c64_sidplayer``)
# — that sidplayfp plays, with a ``.str`` of the same name beside it for a
# Stereo Sidplayer song's second SID.
C64_SIDPLAYER_FORMAT = "C64 Sidplayer"
SIDPLAYER_MAX_S = 1800              # the longest Sidplayer song rendered (then cut)
_MUS_HLT = b"\x01\x4f"              # a Sidplayer voice's last command (HLT)
_IFF_SAMPLE_EXTS = frozenset({".8svx", ".16sv"})
_MPEG_LOCAL_EXTS = frozenset({".mp1", ".mp2", ".m2a"})
# Sawteeth songs (Jonas Norberg's software-synth tracker; ``.st`` — also
# uade's SynTracker suffix, which isn't scanned: a file is a Sawteeth song
# by its "SWTD" (binary) / "SWTT" (text) start), played by sawteethrender.
SAWTEETH_FORMAT = "Sawteeth"
_SAWTEETH_IDENTS = (b"SWTD", b"SWTT")
SAWTEETH_MAX_S = 1800               # the longest Sawteeth song rendered (then cut)
SAWTEETH_FADE_MS = 8000
SUPPORTED_EXTENSIONS |= _XMP_EXTS | PW_EXTS | {".mus", ".st"}    # (.mus: Sidplayer, uade's UFO)
FORMAT_NAMES.setdefault(".st", SAWTEETH_FORMAT)
for _e, _name in {**XMP_EXT_NAMES, **PW_EXT_NAMES}.items():
    FORMAT_NAMES.setdefault(_e, _name)
del _e, _name


def xmp_info(path: "Path | str", binary: "str | None" = None,
             timeout: float = _ONE_TUNE_INFO_TIMEOUT_S) -> "dict[str, str]":
    """``xmprender -i`` of the module ``path`` with the options its render
    uses (``xmp_render_args``): ``seconds`` (the render's length),
    ``sequences``, ``channels``, ``format`` (libxmp's name) and ``title``;
    empty when xmprender isn't installed, libxmp can't load the file or it
    times out."""
    binary = binary or _find_atari_binary("xmprender_path", "xmprender")
    if not binary:
        return {}
    return _run_info([binary, "-i", *xmp_render_args(), str(path)], timeout,
                     encoding="latin-1")


def is_sawteeth_song(head: bytes) -> bool:
    """Does ``head`` (a file's first bytes) start a Sawteeth song — "SWTD"
    (saved by the editor) or "SWTT" (its text form)?  Pure."""
    return head[:4] in _SAWTEETH_IDENTS


def sawteeth_render_args() -> list[str]:
    """The sawteethrender options a song is measured and rendered with: to
    its end (one pass of its loop), cut at ``SAWTEETH_MAX_S`` with a
    ``SAWTEETH_FADE_MS`` fade, 44.1 kHz — the same for ``sawteeth_info`` and
    ``api.stream._render_sawteeth``, so the measure is the render's length."""
    return ["-l", "1", "-m", str(SAWTEETH_MAX_S), "-f", str(SAWTEETH_FADE_MS), "-r", "44100"]


def sawteeth_info(path: "Path | str", binary: "str | None" = None,
                  timeout: float = _ONE_TUNE_INFO_TIMEOUT_S) -> "dict[str, str]":
    """``sawteethrender -i`` of the Sawteeth song ``path`` with the options
    its render uses: ``seconds`` (the render's length), ``title``, ``author``
    and ``channels``; empty when sawteethrender isn't installed, can't load
    the song or times out."""
    binary = binary or _find_atari_binary("sawteethrender_path", "sawteethrender")
    if not binary:
        return {}
    return _run_info([binary, "-i", *sawteeth_render_args(), str(path)], timeout,
                     encoding="latin-1")


def _extract_sawteeth(path: Path, track_id: str, info: "dict[str, str]") -> dict:
    """Metadata of a Sawteeth song: its name, author, channel count and the
    length of its render (``sawteeth_info``, read by ``_extract`` before — the
    file name and 0, backfilled from a render, inside an archive)."""
    name = Path(str(path).split("::")[-1]).stem

    def _txt(key: str) -> str:
        t = _decode_tracker_str((info.get(key) or "").encode("latin-1", "replace"))
        return "" if not any(c.isalnum() for c in t) or is_placeholder_title(t) else t
    d = {
        "id": track_id,
        "path": str(path),
        "format": SAWTEETH_FORMAT,
        "title": _txt("title") or name,
        "duration": round(_info_seconds(info), 2),
        "genre": ["Chiptune"],
    }
    if _txt("author"):
        d["artist"] = _txt("author")
    try:
        ch = int(info.get("channels") or 0)
    except ValueError:
        ch = 0
    if ch > 0:
        d["channels"] = ch
    return d


def xmp_render_args() -> list[str]:
    """The xmprender options a module is measured and rendered with: one
    pass of its first sequence, cut at ``XMP_MAX_S`` with a ``XMP_FADE_MS``
    fade, 44.1 kHz — the same for ``xmp_info`` and ``api.stream._render_xmp``,
    so the measure is the render's length."""
    return ["-l", "1", "-m", str(XMP_MAX_S), "-f", str(XMP_FADE_MS), "-r", "44100"]


def prowizard_module(path: "Path | str") -> "tuple[str, bytes] | None":
    """``(format name, ProTracker module)`` for a file one of
    ``core.prowizard``'s packers made; None for any other file or one it
    can't convert.  Reads the whole file (packed modules are small; one
    above 4 MB is no packed module)."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read(4 * 1024 * 1024 + 1)
    except OSError:
        return None
    if len(raw) > 4 * 1024 * 1024:
        return None
    name = _prowizard.identify(raw)
    if name is None:
        return None
    try:
        return name, _prowizard.convert(raw)
    except ValueError:
        return None


def _xmp_meta(path: Path, track_id: str, fmt: str, info: "dict[str, str]") -> dict:
    name = Path(str(path).split("::")[-1]).stem
    title = _decode_tracker_str((info.get("title") or "").encode("latin-1", "replace"))
    if not any(c.isalnum() for c in title) or is_placeholder_title(title):
        title = ""                      # (a title of dots or blanks is none)
    d = {
        "id": track_id,
        "path": str(path),
        "format": fmt,
        "title": title or name,
        "duration": round(_info_seconds(info), 2),
        "genre": ["Tracker", "Module"],
    }
    try:
        ch = int(info.get("channels") or 0)
    except ValueError:
        ch = 0
    if ch > 0:
        d["channels"] = ch
    return d


def _extract_xmp(path: Path, track_id: str, info: "dict[str, str]") -> dict:
    """Metadata of a module xmprender plays: its title and channel count as
    libxmp reads them and the length of its render (``xmp_info``, read by
    ``_extract`` before — the file name and 0, backfilled from a render,
    inside an archive)."""
    return _xmp_meta(path, track_id, XMP_EXT_NAMES.get(path.suffix.lower(), "Module"), info)


def _extract_prowizard(path: Path, track_id: str, fmt: str, module: bytes) -> dict:
    """Metadata of a packed module ``core.prowizard`` converts: the
    ProTracker module's title, sample names, channel count (libxmp's, else
    the module's mark: 8 for ``CD81``, 4) and the length xmprender plays it
    for (``xmp_info`` of the converted module, in a temp file)."""
    from soniqboom.core import render_tmp
    info: dict = {}
    binary = _find_atari_binary("xmprender_path", "xmprender")
    if binary:
        fd, tmp = tempfile.mkstemp(suffix=".mod", dir=render_tmp.tmp_dir())
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(module)
            info = xmp_info(tmp, binary)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
    d = _xmp_meta(path, track_id, fmt, info)
    d.setdefault("channels", 8 if module[1080:1084] == b"CD81" else 4)
    names = [n for n in (_decode_tracker_str(module[20 + i * 30:42 + i * 30]) for i in range(31))
             if n and n.isprintable()]
    if names:
        d["instruments"] = names
    title = _decode_tracker_str(module[:20])
    if title and title.isprintable() and not is_placeholder_title(title):
        d["title"] = title
    return d


def is_kefrens_module(head: bytes) -> bool:
    """Does ``head`` start a Kefrens Sound Machine module ("M." then the
    title, an "a" at 15 — the check libxmp's ProWizard loader starts with)?
    Its ``.ksm`` is Ken Silverman's AdLib suffix too.  Pure."""
    return head[:2] == b"M." and head[15:16] == b"a"


def is_c64_sidplayer(raw: bytes) -> bool:
    """Is ``raw`` (the whole file) a C64 Sidplayer song: a load address,
    three voice lengths (little-endian) whose voices fit in the file, each
    ending in the HLT command — the check libsidplayfp's MUS loader makes?
    Pure."""
    if len(raw) < 8:
        return False
    l1, l2, l3 = struct.unpack_from("<HHH", raw, 2)
    if min(l1, l2, l3) < 2:
        return False
    v1, v2, v3 = 8 + l1, 8 + l1 + l2, 8 + l1 + l2 + l3
    return (v3 <= len(raw) and raw[v1 - 2:v1] == _MUS_HLT and raw[v2 - 2:v2] == _MUS_HLT
            and raw[v3 - 2:v3] == _MUS_HLT)


def c64_sidplayer_credits(raw: bytes) -> "list[str]":
    """The credit lines after a Sidplayer song's three voices (PETSCII text,
    lines ended by 0x0D, the block by 0x00), as plain text; empty for none.
    Pure."""
    if not is_c64_sidplayer(raw):
        return []
    l1, l2, l3 = struct.unpack_from("<HHH", raw, 2)
    block = raw[8 + l1 + l2 + l3:].split(b"\0", 1)[0][:2048]
    lines = []
    for chunk in block.split(b"\r"):
        out = []
        for b in chunk:
            if 0x41 <= b <= 0x5A:
                out.append(chr(b + 0x20))       # PETSCII unshifted letters: lower case
            elif 0xC1 <= b <= 0xDA:
                out.append(chr(b - 0x80))       # shifted letters: upper case
            elif 0x20 <= b <= 0x3F:
                out.append(chr(b))
        text = " ".join("".join(out).split())
        if text:
            lines.append(text)
    return lines[:8]


def _extract_c64_sidplayer(path: Path, track_id: str, raw: bytes) -> dict:
    """C64 Sidplayer song metadata: the file name as title (the song names
    no title of its own), its credit lines as the comment, length 0 — the
    song plays to its end, which only a render finds (its first play stores
    it: ``api.stream._render_sidplayer``) — and two channels for a Stereo
    Sidplayer song (a ``.str`` of the same name beside a local file; 1
    otherwise — SID chips, as a SID tune's ``channels``)."""
    name = Path(str(path).split("::")[-1]).stem
    credits = c64_sidplayer_credits(raw)
    d = {
        "id": track_id,
        "path": str(path),
        "format": C64_SIDPLAYER_FORMAT,
        "title": name,
        "duration": 0.0,
        "genre": ["Chiptune", "C64"],
    }
    if credits:
        d["comment"] = " / ".join(credits)
    d["channels"] = 1               # (SID chips, as a SID tune's ``channels``)
    if "::" not in str(path):
        want = f"{path.stem}.str".lower()
        with contextlib.suppress(OSError):
            if any(e.name.lower() == want for e in os.scandir(path.parent)):
                d["channels"] = 2
    return d


def _extract_iff_sample(path: Path, track_id: str) -> dict:
    """An Amiga IFF sample (``FORM`` … ``8SVX`` / ``16SV``): its NAME / AUTH
    / ANNO texts, rate (VHDR), channels (a CHAN chunk of 6: stereo) and
    length (the BODY's samples — two per byte for a Fibonacci-delta packed
    8SVX, after its two-byte header per channel)."""
    raw = _read_head(path, 4 * 1024 * 1024)
    if raw[:4] != b"FORM" or raw[8:12] not in (b"8SVX", b"16SV"):
        raise ValueError(f"not an IFF 8SVX / 16SV sample: {path.name}")
    kind = raw[8:12].decode()
    rate, comp, channels, body = 0, 0, 1, None
    texts: dict[str, str] = {}
    pos = 12
    while pos + 8 <= len(raw):
        cid, size = raw[pos:pos + 4], struct.unpack(">I", raw[pos + 4:pos + 8])[0]
        data = raw[pos + 8:pos + 8 + size]
        if cid == b"VHDR" and len(data) >= 20:
            rate, comp = struct.unpack(">H", data[12:14])[0], data[15]
        elif cid == b"CHAN" and len(data) >= 4:
            channels = 2 if struct.unpack(">I", data[:4])[0] == 6 else 1
        elif cid in (b"NAME", b"AUTH", b"ANNO", b"(c) "):
            texts[cid.decode()] = _decode_tracker_str(data, latin1_native=True)
        elif cid == b"BODY":
            body = size                          # (the real size, if the file is cut)
            break
        pos += 8 + size + (size & 1)
    if not rate or body is None:
        raise ValueError(f"an IFF {kind} sample without a VHDR or BODY: {path.name}")
    width = 2 if kind == "16SV" else 1
    if comp == 1 and kind == "8SVX":
        frames = max(0, body // channels - 2) * 2
    else:
        frames = body // (width * channels)
    # (a NAME is often the sample's file name: its ".iff" / ".8svx" is dropped)
    name_text = re.sub(r"\.(iff|8svx|16sv|snd|smp)$", "", texts.get("NAME") or "", flags=re.I)
    d = {
        "id": track_id,
        "path": str(path),
        "format": FORMAT_NAMES[path.suffix.lower()],
        # (plain PCM is lossless; a Fibonacci-delta packed 8SVX is not)
        "is_lossless": not (comp == 1 and kind == "8SVX"),
        "bit_depth": 8 * width,
        "title": name_text.strip() or Path(str(path).split("::")[-1]).stem,
        "duration": round(frames / rate, 3),
        "channels": channels,
        "sample_rate": rate,
        "genre": ["Sample"],
    }
    if texts.get("AUTH"):
        d["artist"] = texts["AUTH"]
    if texts.get("ANNO") or texts.get("(c) "):
        d["comment"] = " / ".join(t for t in (texts.get("ANNO"), texts.get("(c) ")) if t)
    return d


def _extract_mpeg_local(path: Path, track_id: str) -> dict:
    """MPEG audio layer 1 / 2 (``.mp1`` / ``.mp2`` / ``.m2a``): its ID3 tags
    and stream (mutagen's MPEG reader), else ffprobe's length, rate and
    channels for a stream mutagen finds no frame sync in; the format named
    by the first frame's layer."""
    from mutagen.mp3 import EasyMP3
    from soniqboom.core.online_aminet import mpeg_audio_layer
    layer = mpeg_audio_layer(path)
    fmt = {1: "MP1", 2: "MP2", 3: "MP3"}.get(layer or 0, FORMAT_NAMES[path.suffix.lower()])
    d = {"id": track_id, "path": str(path), "format": fmt,
         "title": Path(str(path).split("::")[-1]).stem, "duration": 0.0}
    audio = None
    try:
        audio = EasyMP3(path)
    except Exception:                                   # noqa: BLE001
        audio = None
    if audio is not None and getattr(audio.info, "length", 0):
        d.update({"duration": audio.info.length, "bitrate": getattr(audio.info, "bitrate", None),
                  "channels": getattr(audio.info, "channels", None),
                  "sample_rate": getattr(audio.info, "sample_rate", None)})
        tags = audio.tags or {}
        for key, field, sep in (("title", "title", TEXT_SEP), ("artist", "artist", NAME_SEP),
                                ("album", "album", TEXT_SEP)):
            v = join_values(tags.get(key), sep)
            if v:
                d[field] = v
        d["year"] = _year((tags.get("date") or [None])[0])
        return d
    probe = _ffprobe_audio(path)
    d.update(probe)
    return d


def _extract_wma(path: Path, track_id: str) -> dict:
    """Windows Media Audio: its ASF tags and stream (mutagen), the format
    named by the codec — "WMA Lossless", "WMA Pro", else "WMA"."""
    from mutagen.asf import ASF
    audio = ASF(path)
    codec = f"{getattr(audio.info, 'codec_name', '')} {getattr(audio.info, 'codec_type', '')}"
    fmt = ("WMA Lossless" if "lossless" in codec.lower()
           else "WMA Pro" if "professional" in codec.lower() else "WMA")
    tags = audio.tags or {}
    by_lower = {str(k).lower(): k for k in (tags.keys() if hasattr(tags, "keys") else [])}

    def tag(*keys: str) -> str:
        for k in keys:
            real = by_lower.get(k.lower(), k)            # (any case of the name)
            vals = [str(v).strip() for v in tags.get(real) or [] if str(v).strip()]
            if vals:
                return vals[0]
        return ""

    trck = tag("WM/TrackNumber", "WM/Track")
    disc = tag("WM/PartOfSet")
    length = getattr(audio.info, "length", 0.0) or 0.0
    bitrate = getattr(audio.info, "bitrate", None)
    if fmt == "WMA Lossless" and length > 0:
        # (the header states a nominal rate: a lossless file's real one)
        try:
            bitrate = int(path.stat().st_size * 8 / length)
        except OSError:
            pass
    d = {
        "id": track_id,
        "path": str(path),
        "format": fmt,
        "duration": length,
        "bitrate": bitrate,
        "channels": getattr(audio.info, "channels", None),
        "sample_rate": getattr(audio.info, "sample_rate", None),
        "title": tag("Title") or Path(str(path).split("::")[-1]).stem,
        "artist": tag("Author", "WM/AlbumArtist"),
        "album_artist": tag("WM/AlbumArtist"),
        "album": tag("WM/AlbumTitle"),
        "composer": tag("WM/Composer"),
        "comment": tag("Description", "WM/Description"),
        "label": tag("WM/Publisher"),
        "isrc": tag("WM/ISRC"),
        "genre": split_genres([tag("WM/Genre")] if tag("WM/Genre") else []),
        "year": _year(tag("WM/Year") or None),
        "track_number": _int(trck or None),
        "total_tracks": _total(trck),
        "disc_number": _int(disc or None),
        "total_discs": _total(disc),
    }
    d.update(_replaygain_from_vorbis({k.lower(): [tag(k)] for k in (
        "REPLAYGAIN_TRACK_GAIN", "REPLAYGAIN_ALBUM_GAIN",
        "REPLAYGAIN_TRACK_PEAK", "REPLAYGAIN_ALBUM_PEAK") if tag(k)}))
    try:
        for pic in tags.get("WM/Picture") or []:
            raw = bytes(pic.value)
            # (WM/Picture: picture type, data length, MIME, description —
            # UTF-16 strings ending in two NULs —, then the image)
            if len(raw) < 6:
                continue
            pos = 5
            mime_end = raw.find(b"\0\0", pos)
            while mime_end != -1 and (mime_end - pos) % 2:
                mime_end = raw.find(b"\0\0", mime_end + 1)
            desc_end = raw.find(b"\0\0", mime_end + 2) if mime_end != -1 else -1
            while desc_end != -1 and (desc_end - mime_end - 2) % 2:
                desc_end = raw.find(b"\0\0", desc_end + 1)
            if desc_end == -1:
                continue
            img = raw[desc_end + 2:]
            if img[:3] == b"\xff\xd8\xff" or img[:4] == b"\x89PNG":
                d["cover_art"] = _cover_b64(img, "image/png" if img[:4] == b"\x89PNG"
                                            else "image/jpeg")
                break
    except Exception:                                   # noqa: BLE001
        pass
    return d


def _ffprobe_audio(path: Path) -> dict:
    """``duration`` / ``channels`` / ``sample_rate`` of the first audio
    stream ffprobe reads in ``path``; empty when ffprobe isn't installed or
    reads none."""
    import shutil as _sh
    probe = _sh.which("ffprobe")
    if not probe:
        return {}
    try:
        r = forksafe.run([probe, "-v", "error", "-select_streams", "a:0", "-show_entries",
                          "stream=channels,sample_rate:format=duration", "-of", "json",
                          str(path)], capture_output=True, timeout=20)
        j = json.loads(r.stdout or b"{}")
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    out: dict = {}
    st = (j.get("streams") or [{}])[0]
    try:
        out["duration"] = float((j.get("format") or {}).get("duration") or 0)
    except ValueError:
        pass
    if st.get("channels"):
        out["channels"] = int(st["channels"])
    if st.get("sample_rate"):
        out["sample_rate"] = int(st["sample_rate"])
    return out


_SCENE_MD5_MAX = 8 * 1024 * 1024    # no bigger file is hashed for the scene joins
# Set in scan worker processes (``scanner._worker_init``): tracker durations
# come from libopenmpt in-process there — never in the server itself.
_LIBOPENMPT_IN_PROCESS = False


def _wants_scene_md5(ext: str, name: str, d: dict) -> bool:
    """Should this file's MD5 be cached for the scene joins (Modland, the
    UADE song database)?

    Chiptune/tracker-family formats Modland hosts.  A C64 ``.sid`` is
    excluded — it already carries ``sid_md5`` for the HVSC join; an Amiga
    SidMon module named ``.sid`` (no ``sid_md5``) is not.
    """
    if ext in _SID_EXTS:
        return "sid_md5" not in d
    if (ext in _TRACKER_EXTS or ext in _UADE_SUFFIX_EXTS
            or ext in _ATARI_EXTS or ext in _GME_EXTS
            or ext in _ADLIB_EXTS or ext in _PSF_EXTS or ext in _ZXTUNE_EXTS
            or ext in _MDX_EXTS or ext in _SUNVOX_EXTS or ext in _MGS_EXTS
            or ext in (".ftm", ".sng", ".dmf", ".st")):
        return True
    return _uade.classify(name) is not None


# ── Lyrics extraction ─────────────────────────────────────────────────────────

def extract_lyrics(path: Path) -> str | None:
    """Return embedded lyrics text from an audio file, or None if not found."""
    ext = path.suffix.lower()
    try:
        if ext == ".mp3":
            from mutagen.id3 import ID3
            tags = ID3(path)
            # USLT = Unsynchronised Lyrics, pick first available
            for key in tags:
                if key.startswith("USLT"):
                    return str(tags[key].text).strip() or None
            return None
        elif ext == ".flac":
            audio = FLAC(path)
            for key in ("lyrics", "unsyncedlyrics", "unsynchronisedlyrics"):
                vals = audio.get(key, [])
                if vals:
                    return str(vals[0]).strip() or None
            return None
        elif ext in (".m4a", ".aac", ".mp4"):
            audio = MP4(path)
            tags = audio.tags or {}
            for key in ("\xa9lyr", "----:com.apple.iTunes:LYRICS"):
                v = tags.get(key)
                if v:
                    text = str(v[0]).strip()
                    return text or None
            return None
        elif ext in (".ogg",):
            audio = OggOpus(path) if _ogg_is_opus(path) else OggVorbis(path)
            for key in ("lyrics", "unsyncedlyrics"):
                vals = audio.get(key, [])
                if vals:
                    return str(vals[0]).strip() or None
            return None
        elif ext in (".opus",):
            audio = OggOpus(path)
            for key in ("lyrics", "unsyncedlyrics"):
                vals = audio.get(key, [])
                if vals:
                    return str(vals[0]).strip() or None
            return None
        elif ext in (".aiff", ".aif"):
            # The ID3 tag is a chunk of the IFF container, not the file head.
            tags = AIFF(path).tags
            for key in (tags or {}):
                if key.startswith("USLT"):
                    return str(tags[key].text).strip() or None
            return None
    except Exception:
        pass
    return None


def write_lyrics(path: Path, lyrics: str) -> bool:
    """Embed *lyrics* into a LOCAL audio file that has NO lyrics yet.

    Mirrors :func:`extract_lyrics`'s per-format tag choice — ID3 ``USLT`` for
    MP3/AIFF, the ``lyrics`` Vorbis comment for FLAC/Ogg/Opus, the ``\\xa9lyr``
    atom for MP4/M4A.  Returns True only when it actually wrote; False when the
    file is missing/remote, the format can't carry lyrics, the write failed, or
    — the key guarantee — the file ALREADY has lyrics (existing lyrics are never
    overwritten).
    """
    text = (lyrics or "").strip()
    if not text:
        return False
    try:
        if not path.is_file():
            return False
        # Never clobber lyrics that are already embedded (belt-and-suspenders:
        # the caller only reaches here on a miss, but re-check at the write).
        if extract_lyrics(path):
            return False
    except Exception:
        return False

    ext = path.suffix.lower()
    try:
        if ext == ".mp3":
            from mutagen.id3 import ID3, USLT, ID3NoHeaderError
            try:
                tags = ID3(path)
            except ID3NoHeaderError:
                tags = ID3()
            tags.setall("USLT", [USLT(encoding=3, lang="eng", desc="", text=text)])
            tags.save(path)
            return True
        if ext in (".aiff", ".aif"):
            # Through the container: its ID3 chunk.  ``ID3().save(path)``
            # would prepend a tag before ``FORM`` — an unreadable file.
            from mutagen.id3 import USLT
            audio = AIFF(path)
            if audio.tags is None:
                audio.add_tags()
            audio.tags.setall("USLT", [USLT(encoding=3, lang="eng", desc="", text=text)])
            audio.save()
            return True
        if ext == ".flac":
            audio = FLAC(path)
            audio["lyrics"] = text
            audio.save()
            return True
        if ext in (".m4a", ".aac", ".mp4"):
            audio = MP4(path)
            audio["\xa9lyr"] = [text]
            audio.save()
            return True
        if ext == ".ogg":
            audio = OggOpus(path) if _ogg_is_opus(path) else OggVorbis(path)
            audio["lyrics"] = text
            audio.save()
            return True
        if ext == ".opus":
            audio = OggOpus(path)
            audio["lyrics"] = text
            audio.save()
            return True
    except Exception as exc:                    # never let a tag write 500 a request
        log.warning("write_lyrics failed for %s: %s", path.name, exc)
        return False
    return False                                 # format not in the write-supported set


def _extract_adlib(path: Path, track_id: str, head: "dict | None" = None,
                   fmt: "str | None" = None) -> dict:
    """Minimal metadata for an AdLib / OPL2 FM tune (id IMF, ROL, CMF, …).

    AdPlug renders these at play time; we don't bind libadplug at scan time, so
    the title is the filename and the duration is a sensible default — the
    rendered WAV carries the real length once the track is played.  ``head``:
    the file's ``adlib_header`` when the caller read it already; ``fmt``: the
    format name (an AdLib format whose suffix another engine owns —
    ``ADLIB_SHARED_FORMATS``).
    """
    ext = path.suffix.lower()
    if head is None:
        head = adlib_header(path) if "::" not in str(path) else {}
    title = head.get("title") or ""
    if fmt == "AdLib IMS" and not title.isascii():
        # (IMPlay is Korean: its song names are Johab — adplay printed the bytes)
        try:
            title = title.encode("latin-1").decode("johab")
        except (UnicodeError, LookupError):
            title = ""
    return {
        "id": track_id, "path": str(path),
        "format": fmt or FORMAT_NAMES.get(ext, "AdLib"),
        "title": title or path.stem, "artist": head.get("author") or "",
        "album": "", "album_artist": "",
        "duration": float(_ADLIB_DEFAULT_DURATION),
    }


def adlib_header(path: Path) -> dict:
    """``{"title", "author", "type"}`` AdPlug reads in the AdLib tune ``path``
    (the "Title :" / "Author:" lines adplay prints — it reads them from the
    formats that hold them: A2M, RAD, D00, … — and "Type  :", the player that
    loaded it: none for a file AdPlug doesn't read); empty without adplay.
    adplay with its null output (no rendering — about 10 ms); blocking."""
    binary = _find_atari_binary("adplay_path", "adplay")
    if not binary:
        return {}
    try:
        r = forksafe.run([binary, "-O", "null", "-o", "-q", str(path)],
                         capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return {}
    out: dict = {}
    # (adplay prints them to stderr)
    for line in ((r.stderr or b"") + b"\n" + (r.stdout or b"")).decode(
            "latin-1", "replace").splitlines():
        key, sep, val = line.partition(":")
        key, val = key.strip().lower(), " ".join(val.split())
        if sep and key in ("title", "author", "type") and _game_name(val) and key not in out:
            out[key] = val
    return out


def adlib_verdict(ext: str, head: dict) -> bool:
    """Does adplay's ``head`` (``adlib_header``) make the file an AdLib tune
    of its suffix: a player loaded it, and — for a suffix other files have
    too (``_ADLIB_TYPES``) — one of that suffix's?  Pure."""
    kind = (head or {}).get("type") or ""
    if not kind:
        return False
    want = _ADLIB_TYPES.get(ext)
    return not want or kind.startswith(want)


def _adlib_scan(path: Path, ext: str) -> dict:
    """The scan's verdict on a file of an AdLib format AdPlug reads by its
    verdict (``_ADLIB_VERIFY_EXTS``): its ``adlib_header`` when adplay reads
    it as one (``adlib_verdict``), else ``NotPlayableHere`` (also without
    adplay — the suffix alone says too little).  Blocking."""
    head = adlib_header(path)
    if not adlib_verdict(ext, head):
        raise NotPlayableHere(f"not an AdLib tune AdPlug reads (or adplay isn't installed "
                              f"here): {path.name}")
    return head


def _other_engine(path: Path, ext: str) -> "tuple[str, dict] | None":
    """The engine that plays ``path`` when its suffix's usual engine doesn't
    (or isn't here): ``("zx", zxtune123's info)`` for a ZX Spectrum module
    (``ZX_SHARED_EXTS``: ``_zx_probe``), ``("adlib", adplay's header)`` for
    an AdLib tune (``ADLIB_SHARED_FORMATS``: ``adlib_verdict``); None.
    Blocking."""
    if ext in ZX_SHARED_EXTS:
        info = _zx_probe(path, ext)
        if info is not None:
            return "zx", info
    if ext in ADLIB_SHARED_FORMATS:
        head = adlib_header(path)
        if adlib_verdict(ext, head):
            return "adlib", head
    return None


def _game_midi_scan(path: Path, ext: str) -> dict:
    """The scan's check of a game MIDI song / RIFF MIDI file: its header
    (``_GAME_MIDI_MAGIC``; a KLM file has none — midirender must load it),
    then ``{"info": midirender's}`` (empty without midirender) — with
    ``"format"`` for an HMI / HMP song, which its header names
    (``_HMI_HEADS``).  A file whose header isn't one is not listed
    (``ValueError``).  Blocking."""
    fmt = GAME_MIDI_FORMATS.get(ext) or MIDI_VARIANT_FORMATS.get(ext, "MIDI")
    head = _read_head(path, 16)
    magic = _GAME_MIDI_MAGIC.get(ext)
    if magic and not head.startswith(magic):
        raise ValueError(f"not a {fmt} file: {path.name}")
    if ext == ".xmi" and head[8:12] != b"XDIR":         # (what libADLMIDI reads)
        raise ValueError(f"not a {fmt} file: {path.name}")
    if ext == ".rmi":
        if riff_midi_data(_read_head(path, _RMI_MAX)) is None:
            raise ValueError(f"not a {fmt} file: {path.name}")
        return {}
    info = midirender_info(path) if "::" not in str(path) else {}
    if not info and ext != ".klm" and find_midirender():
        raise ValueError(f"a {fmt} file midirender can't load: {path.name}")
    if ext == ".klm" and not info:
        raise NotPlayableHere(f"a {ext} file is a KLM song only by its content, which "
                              f"midirender (not installed here, or it didn't load it) "
                              f"reads: {path.name}")
    by_head = next((name for h, name in _HMI_HEADS.items() if head.startswith(h)), None)
    if by_head and ext in (".hmi", ".hmp"):
        return {"info": info, "format": by_head}
    return {"info": info}


def _extract_imf(path: Path, track_id: str) -> dict:
    """Disambiguate the overloaded ``.imf`` extension.

    Imago Orpheus modules carry an ``IM10`` signature at offset 0x3C (60) and
    are decoded by openmpt123; id Software / Apogee AdLib IMF files do not and
    are decoded by AdPlug.  Route extraction (and the displayed format label)
    accordingly.
    """
    try:
        with open(path, "rb") as fh:
            head = fh.read(64)
    except OSError:
        head = b""
    if len(head) >= 64 and head[60:64] == b"IM10":
        return _extract_tracker(path, track_id)       # Imago Orpheus
    d = _extract_adlib(path, track_id)
    d["format"] = "AdLib IMF"                          # id / Apogee
    return d


# ── Public API ────────────────────────────────────────────────────────────────

def _is_io_error(exc: BaseException) -> bool:
    """Is ``exc`` (or what it wraps — mutagen re-raises an ``OSError`` as a
    ``MutagenError``) an I/O error rather than an unparsable file?  Only an
    ``OSError`` with an ``errno`` counts: mutagen reports a short read of a
    truncated file as an errno-less ``IOError``."""
    seen = 0
    e: BaseException | None = exc
    while e is not None and seen < 8:
        if isinstance(e, OSError) and e.errno is not None:
            return True
        e = e.__cause__ or e.__context__
        seen += 1
    return False


# Set for the duration of ``extract(strict_io=True)``: the helpers that read
# an unreadable file as "no tags" (``_swallow_io``) let an I/O error through.
_STRICT_IO: contextvars.ContextVar[bool] = contextvars.ContextVar("_STRICT_IO", default=False)


def _swallow_io(exc: BaseException) -> None:
    """Called by a helper that treats a file it can't read as having no tags:
    re-raises ``exc`` when it is an I/O error (``_is_io_error``) inside
    ``extract(strict_io=True)``, so it can't pass for an empty tag."""
    if _STRICT_IO.get() and _is_io_error(exc):
        raise exc


def extract(
    path: Path, track_id: str,
    *, pc_program_check: Callable[[], bool] | None = None,
    strict_io: bool = False,
) -> TrackMeta:
    """Extract full metadata from any supported audio file.

    A file that fails to parse is returned as a stub (the file name as title,
    no tags) so a scan still lists it.  ``strict_io``: an I/O error while
    reading (``_is_io_error``) raises instead — also one a format helper
    would otherwise read as "no tags" (``_swallow_io``) — for a re-extract,
    whose stub would replace stored fields.
    """
    token = _STRICT_IO.set(bool(strict_io))
    try:
        return _extract(path, track_id, pc_program_check=pc_program_check,
                        strict_io=strict_io)
    finally:
        _STRICT_IO.reset(token)


def _extract(
    path: Path, track_id: str,
    *, pc_program_check: Callable[[], bool] | None = None,
    strict_io: bool = False,
) -> TrackMeta:
    """``extract``'s body.

    ``pc_program_check`` is an optional, lazily-evaluated veto used only by the
    uade lenient fallback below: callers that materialise a module from an
    archive pass a callable that returns True when that archive is a PC program
    bundle (a DOS ``MZ`` ``.exe``/``.com`` sibling).  It is invoked at most
    once, and ONLY when a ``uade123 -g`` rejection would otherwise be
    leniently overridden — so a normal scan never pays for it.  See the
    ``QA C1`` block for why.
    """
    ext = path.suffix.lower()
    file_size = path.stat().st_size if path.exists() else None

    # PC AdLib/OPL formats (incl. id/Apogee .imf) are never Amiga executables, so
    # a file with one of these extensions whose first bytes are the AmigaDOS HUNK
    # magic (0x000003F3) is an EXTENSION-ONLY misdetection — e.g. demoscene ".SCI"
    # members of Amiga demo archives that are HUNK binaries, not Sierra AdLib tunes
    # (AdPlug reports "unknown filetype", UADE too).  Reject so the scanner records
    # an error instead of indexing an unplayable binary as music.  The raise is
    # BEFORE the catch-all below, so it propagates to _extract_one → skip.
    if ext in _ADLIB_EXTS or ext == ".imf":
        try:
            with open(path, "rb") as _fh:
                _magic = _fh.read(4)
        except OSError:
            _magic = b""
        if _magic == b"\x00\x00\x03\xf3":
            raise ValueError(
                f"Amiga HUNK executable misdetected as "
                f"{FORMAT_NAMES.get(ext, 'AdLib')} by extension; not a playable "
                f"tune: {path.name}"
            )

    # ``.ftm`` is two formats, told apart by content: a FamiTracker module
    # ("FamiTracker Module" — Furnace plays it) or a Face The Music module
    # ("FTMN"), which plays only when saved with its samples (flag bit 0 at
    # offset 13 — libopenmpt loads no other kind) and libopenmpt here reads
    # the format (0.8 on); anything else under that name is not indexed —
    # without such a libopenmpt, skipped like an unsupported suffix
    # (``NotPlayableHere``).
    _fami = False
    if ext == ".ftm":
        try:
            with open(path, "rb") as _fh:
                _ftm_head = _fh.read(len(_FAMI_MAGIC))
        except OSError:
            _ftm_head = b""
        _fami = is_famitracker_module(_ftm_head)
        if not _fami and ext not in OPENMPT_EXTRA_EXTS:
            raise NotPlayableHere(f"not a FamiTracker module, and the libopenmpt here "
                                  f"doesn't read Face The Music (0.8 does): {path.name}")
        if not _fami:
            if _ftm_head[:4] != b"FTMN":
                raise ValueError(f"neither a FamiTracker nor a Face The Music module: "
                                 f"{path.name}")
            if len(_ftm_head) < 14 or not _ftm_head[13] & 1:
                raise ValueError(f"a Face The Music module saved without its samples "
                                 f"(libopenmpt doesn't load one): {path.name}")
    # ``.sng``: a GoatTracker 2 song by its "GTS" header (gt2reloc), else
    # uade's (Amiga ZoundMonitor / Richard Joseph) — where uade is installed —
    # else AdPlug's (``_other_engine``: an AdLib SNG it reads).
    # ``_alt``: a file another engine plays than its suffix's usual one, by
    # content — (kind, its info): "zx" (zxtune123), "adlib" (AdPlug) or
    # "gmidi" (a game MIDI song: midirender).
    _alt: "tuple[str, dict] | None" = None
    _goat = False
    if ext == ".sng":
        try:
            with open(path, "rb") as _fh:
                _goat = is_goattracker_song(_fh.read(4))
        except OSError:
            _goat = False
        if not _goat and ext not in _UADE_SUFFIX_EXTS and _uade.classify(path.name) is None:
            _alt = _other_engine(path, ext)
            if _alt is None:
                raise NotPlayableHere(f"not a GoatTracker song (and no Amiga or AdLib player "
                                      f"here reads this .sng file): {path.name}")
    elif path.name.lower().startswith("sng."):
        # A GoatTracker song saved under an Amiga prefix name (``sng.NAME``)
        # is no uade module (a ZoundMonitor / Richard Joseph name): say so
        # rather than uade's "unknown module".
        try:
            with open(path, "rb") as _fh:
                _gts_head = _fh.read(4)
        except OSError:
            _gts_head = b""
        if is_goattracker_song(_gts_head):
            raise ValueError(f"a GoatTracker song with an Amiga name — rename it "
                             f"{path.name[4:]}.sng to play it: {path.name}")
    # A SunVox project / an MGSDRV song is one by its header, else not indexed
    # (before the permissive try below, which would list junk as a stub).
    if ext == ".fur" and not is_furnace_module(_read_head(path, 4096)):
        raise ValueError(f"not a Furnace module: {path.name}")
    if ext in _SUNVOX_EXTS or ext in _MGS_EXTS:
        try:
            with open(path, "rb") as _fh:
                _h4 = _fh.read(4)
        except OSError:
            _h4 = b""
        if ext in _SUNVOX_EXTS and _h4 != b"SVOX":
            raise ValueError(f"not a SunVox project: {path.name}")
        if ext in _MGS_EXTS and _h4[:3] != b"MGS":
            raise ValueError(f"not an MGSDRV song: {path.name}")
    # Read by content, before the permissive try below (which would list a
    # file under these names that isn't one as a stub) — a miss is skipped
    # like a suffix the install doesn't play (``NotPlayableHere``):
    #   * a module xmprender plays (libxmp loads it; inside an archive it
    #     is measured at its render);
    #   * a packed module ``core.prowizard`` converts;
    #   * a libopenmpt format whose suffix another format shares
    #     (``_OPENMPT_OPENS_ONLY``: libopenmpt must open the file).
    # A C64 Sidplayer ``.mus`` (uade's UFO suffix too) and a Kefrens Sound
    # Machine ``.ksm`` (Ken Silverman's AdLib suffix) are told by content.
    _xmp_inf: "dict | None" = None
    _pw: "tuple[str, bytes] | None" = None
    # ``.dmf``: a DefleMask module by content (Furnace), else one of
    # libopenmpt's (``_OPENMPT_OPENS_ONLY``) where it reads the suffix.
    _defle = ext == ".dmf" and is_deflemask_module(_read_head(path, 4096))
    if ext == ".dmf" and not _defle and ext not in OPENMPT_EXTRA_EXTS:
        raise NotPlayableHere(f"not a DefleMask module, and the libopenmpt here doesn't "
                              f"read X-Tracker modules: {path.name}")
    if _defle:
        pass                            # (Furnace plays it: ``_extract_deflemask``)
    elif ext in _XMP_EXTS:
        _xmp_inf = xmp_info(path) if "::" not in str(path) else {"seconds": "0"}
        if not _xmp_inf:
            raise NotPlayableHere(f"not a {XMP_EXT_NAMES[ext]} module xmprender (libxmp) "
                                  f"plays here: {path.name}")
    elif ext in PW_EXTS:
        if not _find_atari_binary("xmprender_path", "xmprender"):
            raise NotPlayableHere(f"a packed module xmprender plays (it isn't installed "
                                  f"here): {path.name}")
        _pw = prowizard_module(path)
        if _pw is None:
            raise NotPlayableHere(f"not a packed module this server converts: {path.name}")
    elif ext in _OPENMPT_OPENS_ONLY and (ext not in OPENMPT_EXTRA_EXTS
                                         or not _openmpt_opens(path)):
        # (a ZX Spectrum Pro Sound Maker ``.psm`` / a DeFy AdLib Tracker
        # ``.dtm``: zxtune123's / AdPlug's — ``_other_engine``)
        _alt = _other_engine(path, ext)
        if _alt is None and ext in OPENMPT_EXTRA_EXTS:
            raise NotPlayableHere(f"not a {FORMAT_NAMES.get(ext, 'tracker')} module libopenmpt "
                                  f"reads: {path.name}")
        if _alt is None:
            raise NotPlayableHere(f"not a module any player here reads: {path.name}")
    if ext in _IFF_SAMPLE_EXTS:
        _iff = _read_head(path, 12)
        if _iff[:4] != b"FORM" or _iff[8:12] not in (b"8SVX", b"16SV"):
            raise ValueError(f"not an IFF 8SVX / 16SV sample: {path.name}")
    # ``.st``: a Sawteeth song by content; an Amiga module under a uade prefix
    # name (``jam.title.st``) is probed with uade (``st`` is an owned suffix a
    # verified Amiga module may override — ``uade_formats.
    # _NAME_OVERRIDABLE_SUFFIXES``); anything else isn't listed.
    _saw_inf: "dict | None" = None
    if ext == ".st":
        if is_sawteeth_song(_read_head(path, 4)):
            _saw_inf = sawteeth_info(path) if "::" not in str(path) else {"seconds": "0"}
            if not _saw_inf:
                raise NotPlayableHere(f"a Sawteeth song sawteethrender doesn't play here "
                                      f"(or isn't installed): {path.name}")
        elif _uade.classify(path.name) is None:
            raise NotPlayableHere(f"not a Sawteeth song (and no Amiga player here reads "
                                  f".st files): {path.name}")
    _c64mus_raw = None
    if ext == ".mus":
        _mus = _read_head(path, 64 * 1024 + 8)
        if is_c64_sidplayer(_mus):
            _c64mus_raw = _mus
        elif is_dmx_mus(_mus):
            _alt = ("gmidi", {"format": DMX_MUS_FORMAT})     # (Doom's: midirender)
        elif is_gmf_song(_mus):
            # (a GMF song under its own name: checked as a ``.gmf`` file is)
            _alt = ("gmidi", {**_game_midi_scan(path, ".gmf"), "format": GAME_MIDI_FORMATS[".gmf"]})
        elif ext not in _UADE_SUFFIX_EXTS:
            _alt = _other_engine(path, ext)
            if _alt is None:
                raise NotPlayableHere(f"not a C64 Sidplayer, DMX, GMF or AdLib MUS song (and no "
                                      f"Amiga player here reads .mus files): {path.name}")
    _kefrens = ext == ".ksm" and is_kefrens_module(_read_head(path, 16))
    if _kefrens and not _uade.player_map():
        raise NotPlayableHere(f"a Kefrens Sound Machine module (uade plays it; it isn't "
                              f"installed here): {path.name}")

    # ── UADE candidates: authoritative content probe BEFORE the permissive
    # try below (mirrors the HUNK guard — the catch-all would otherwise index
    # rejected files with junk fallback metadata).  Candidates are:
    #   * suffix-form registered uade extensions  (song.fc13)
    #   * Amiga prefix-form eagleplayer names     (mdat.song → classify)
    #   * bare ``.sid`` WITHOUT PSID/RSID magic — Modland stores Amiga
    #     SidMon modules as ``*.sid``; only C64 files carry the PSID header.
    _uade_probe: dict | None = None
    _uade_cls = _uade.classify(path.name)
    # A file with a known AdLib extension is AdLib, not uade — even when its
    # NAME collides with a uade token.  AMUSIC ``star.amd`` files (Modland
    # ``Ad Lib/…``) collide with uade's ProWizard ``star`` prefix; uade's -g
    # then rejects them ("module check failed") but the lenient-index path
    # below would still stamp them "ProTracker (packed)" and they fail at
    # play.  AdPlug plays them.  (Archive members arrive here already stripped
    # to their ``.amd`` name, so this covers the ``star.amd``/``STAR.AMD.star``
    # zip forms too.)
    if ext in _ADLIB_EXTS or ext == ".imf":
        _uade_cls = None
    # A PREFIX token never overrides an extension another engine owns — the
    # playback routing rule (``stream._uade_name_routes``): ``One.mp3`` /
    # ``Two.wav`` / ``P10.mp3`` are plain audio (never probed with uade — it
    # rejected them and they were never indexed), ``ONE.IT`` / ``UFO.XM`` are
    # tracker modules.  Tracker extensions and ``.sid`` can still BE Amiga
    # modules: those are probed, and a rejection falls back to the normal
    # extractor instead of failing the file.
    _owned_prefix = False
    if (_uade_cls is not None and ext not in _UADE_SUFFIX_EXTS
            and _uade.ext_owned_elsewhere(ext)):
        if _uade.owned_ext_can_be_amiga(ext):
            _owned_prefix = True
        else:
            _uade_cls = None
    _is_uade = ext in _UADE_SUFFIX_EXTS or _uade_cls is not None or _kefrens
    if _alt is not None:
        pass
    elif ext in GAME_MIDI_EXTS or ext == ".rmi":
        _alt = ("gmidi", _game_midi_scan(path, ext))
    elif ext in _ADLIB_VERIFY_EXTS:
        _alt = ("adlib", _adlib_scan(path, ext))
    elif ext in ZX_EXTS and ext not in ZX_SHARED_EXTS:
        _alt = ("zx", _zx_scan(path, ext))
    elif ext == ".str":
        if is_c64_sidplayer(_read_head(path, 64 * 1024 + 8)):
            raise NotPlayableHere(f"the second SID of a Stereo Sidplayer song (it plays with "
                                  f"the .mus of the same name): {path.name}")
        _alt = ("zx", _zx_scan(path, ext))
    elif ((ext in ZX_SHARED_EXTS or ext in ADLIB_SHARED_FORMATS) and not _is_uade
          and not (_goat or _c64mus_raw is not None) and ext not in _OPENMPT_OPENS_ONLY):
        # (uade isn't here to have its say: zxtune123's / AdPlug's)
        _alt = _other_engine(path, ext)
        if _alt is None:
            raise NotPlayableHere(f"not a module or tune any player here reads: {path.name}")
    if (_goat or _fami or _defle or _c64mus_raw is not None or _xmp_inf is not None
            or _pw is not None or _saw_inf is not None or _alt is not None):
        _is_uade = False                # (its own engine — never probed with uade)
        _uade_cls = None
    if _is_uade and _read_head(path, len(FRED_EDITOR_MAGIC)) == FRED_EDITOR_MAGIC:
        # A song saved in the Fred Editor's own format (uade's Fred player
        # plays the compiled replay modules only): no player here reads it.
        raise NotPlayableHere(f"a song in the Fred Editor's own format (no player here "
                              f"reads it): {path.name}")
    if ext in _SID_EXTS:
        # ``.sid`` is decided by content, whatever the name: a PSID/RSID header
        # is a C64 tune (no uade boot); anything else must pass uade's strict
        # check — ``Fred.sid`` junk is not indexed as a C64 tune.
        try:
            with open(path, "rb") as _fh:
                _sid_magic = _fh.read(4)
        except OSError:
            _sid_magic = b""
        _is_c64 = _sid_magic in (b"PSID", b"RSID")
        _is_uade = not _is_c64
        _owned_prefix = False
        if _is_c64:
            _uade_cls = None
    elif ext == ".psf":
        # ``.psf`` is Amiga SoundFactory's suffix too (Modland
        # ``SoundFactory/*.psf``): without the 'PSF' magic of a console rip
        # the file must pass uade's strict check (``stream._psf_has_magic``
        # routes playback the same way).
        try:
            with open(path, "rb") as _fh:
                _psf_magic = _fh.read(3)
        except OSError:
            _psf_magic = b"PSF"
        if _psf_magic != b"PSF":
            _is_uade = True
            _owned_prefix = False
    _okt_cut = None
    if _is_uade and _read_head(path, len(_oktalyzer.MAGIC)) == _oktalyzer.MAGIC:
        # An Oktalyzer module cut short (core/oktalyzer.py, GitHub #49):
        # uade's player never starts on one (its -g probe and a render run
        # until killed) — libopenmpt reads and plays it, the missing parts
        # silent (``stream._render_ident`` routes it there too).
        _okt_cut = _oktalyzer.file_damage(path)
        if _okt_cut is not None:
            _is_uade = False
            _uade_cls = None
    _sm1_inf: "dict | None" = None
    if (_is_uade and _uade_cls and _uade_cls[0] in _soundmon1.UADE_PLAYERS
            and _soundmon1.file_is_module(path)):
        # A SoundMon 1.0 module ("BPSM", core/soundmon1.py; packed too):
        # uade's SoundMon players refuse one — soundmonrender plays it (the
        # uade route, ``stream._render_uade``).
        _sm1_inf = _soundmon1.info(path) if "::" not in str(path) else {"seconds": "0"}
        if not _sm1_inf:
            raise NotPlayableHere(f"a SoundMon 1.0 module soundmonrender doesn't play here "
                                  f"(or isn't installed): {path.name}")
        _is_uade = False
        _uade_cls = None
    if _is_uade:
        # Cheap binary sniff first (QA M1): Amiga modules are binary; a file
        # whose head is pure printable text (README.md next to the music,
        # docs named like tokens — ``custom.js`` matches the ``custom.``
        # prefix) is silently NOT music — no uade boot, no scan-error noise:
        # NotPlayableHere, which the scan skips without counting an error.
        # (Empty bytes stay an error: a remote scan's front window that came
        # back empty is fetched again whole.)
        try:
            with open(path, "rb") as _fh:
                _head = _fh.read(256)
        except OSError:
            _head = b""
        _texty = _head and all(
            32 <= b < 127 or b in (9, 10, 13) for b in _head)
        if _texty and not _owned_prefix:
            raise NotPlayableHere(
                f"not an Amiga module (text content): {path.name}")
        if not _head and not _owned_prefix:
            raise ValueError(
                f"not an Amiga module (text or empty content): {path.name}")
        _uade_probe = uade_get_info(path) if not (_texty or not _head) else {"_ok": False}
        if (not _uade_probe.get("_ok") and not _owned_prefix
                and (ext in ZX_SHARED_EXTS or ext in ADLIB_SHARED_FORMATS)):
            _alt = _other_engine(path, ext)     # (uade refused it: zxtune123's / AdPlug's?)
        if _alt is not None:
            _uade_probe = None
        elif not _uade_probe.get("_ok") and _owned_prefix:
            if ext == ".st":            # (no Sawteeth song either: not listed)
                raise NotPlayableHere(f"neither a Sawteeth song nor an Amiga module uade "
                                      f"plays: {path.name}")
            _uade_probe = None          # not Amiga after all: its own extension decides
        elif not _uade_probe.get("_ok"):
            # QA C1: remote loose modules are scanned from a LONE temp copy —
            # a companion-needing format (TFMX mdat/smpl, RJP sng/ins) always
            # fails -g here even though play-time materialization fetches the
            # sibling and works.  When the NAME classifies and the file sits
            # alone (no companion beside it), index leniently from the
            # classification; genuinely corrupt files fail at play with a
            # clear 422.  Local files WITH their companions present keep the
            # strict content verdict.
            # D1: uade's "module check failed" verdict is authoritative — the
            # file is NOT a module (PC .dat/.fc, Gravis .pat, .jpg image, etc.
            # that matched an eagleplayer token purely by name/extension).  It
            # must NEVER be admitted leniently, even when it sits alone with no
            # companion — "lone file" is the shape of BOTH a remote loose
            # module AND a mis-classified PC data file, so it can't be the
            # discriminator.  A genuine companion-needing module reports "score
            # died" instead (``_module_check_failed`` False) and stays eligible
            # for the lenient path.  This is the systemic fix for the ~540
            # non-music files mis-indexed as Paul Tonge/Paul Robotham/Zound
            # Monitor/Future Composer/ProTracker(packed)/... buckets.
            _lenient = False
            if _uade_cls is not None and not _uade_probe.get(
                    "_module_check_failed"):
                _sibs = _uade.companion_sibling_names(path.name)
                _here = {p.name.lower() for p in path.parent.glob("*")}
                if not any(s.lower() in _here for s in _sibs):
                    _lenient = True
            if not _lenient:
                # (a probe that ran out of time — uade123 never finishes
                # reading the tune, GitHub #49 — says so: the scan doesn't
                # read it again each time.  A lone one is indexed leniently
                # above, as before, and never re-read.)
                if _uade_probe.get("_timed_out"):
                    raise ProbeTimedOut(
                        f"uade123 didn't finish reading {path.name} in "
                        f"{_UADE123_INFO_TIMEOUT_S} s")
                if _uade_probe.get("_stage_error"):
                    # (the copy uade reads couldn't be made — an I/O error,
                    # a full disk: its "module check failed" on the file as
                    # it is says nothing — a packed module reads so too.  A
                    # scan error, counted and logged.)
                    raise ValueError(
                        f"uade123 rejected {path.name}: its staged copy could "
                        f"not be made ({_uade_probe['_stage_error']})")
                if _uade_probe.get("_module_check_failed"):
                    # (D1 above: uade's verdict that the file is no module at
                    # all — a PC ``.dat`` named like a player's token.  Skipped
                    # like a file nothing here plays, not a scan error.)
                    raise NotPlayableHere(
                        f"not an Amiga module ({UADE_CHECK_REFUSAL}{path.name})")
                raise ValueError(
                    f"uade123 rejected {path.name}: unknown/corrupt Amiga "
                    f"module or missing companion sample file"
                )
            # QA C1b: "no companion beside it" is NOT proof of a remote
            # loose module — a lone PC data file (a demo's ``X.dat`` that
            # matched PaulRobotham purely by the ``.dat`` extension) also
            # sits alone, and the lenient path above would stamp it an
            # Amiga module that 502s at play.  A DOS ``MZ`` ``.exe``/``.com``
            # sibling in the SAME archive proves the archive is a PC program
            # bundle, not an Amiga module scanned without its sample half —
            # so refuse rather than admit.  Checked here (not eagerly) so the
            # cost lands only on the rare ``-g`` rejection, never a clean scan.
            if pc_program_check is not None and pc_program_check():
                _fmt = _uade.display_name(_uade_cls[0]) if _uade_cls else "an Amiga module"
                raise ValueError(
                    f"{path.name} matched {_fmt} by extension, but its archive "
                    f"contains a DOS/PC executable (MZ header) — PC program "
                    f"data, not a playable Amiga module"
                )
            _uade_probe = {"_ok": False}   # classify-only metadata below

    try:
        if _alt is not None and _alt[0] == "zx":
            d = _extract_zx(path, track_id, _alt[1])
        elif _alt is not None and _alt[0] == "adlib":
            d = _extract_adlib(path, track_id, head=_alt[1], fmt=ADLIB_SHARED_FORMATS.get(ext))
        elif _alt is not None and ext in _MIDI_EXTS:
            d = _extract_midi(path, track_id)            # (a RIFF MIDI file)
        elif _alt is not None:
            d = _extract_game_midi(path, track_id,
                                   _alt[1].get("format") or GAME_MIDI_FORMATS[ext],
                                   _alt[1].get("info"))
        elif _goat:
            d = _extract_goattracker(path, track_id)
        elif _fami:
            d = _extract_famitracker(path, track_id)
        elif _defle:
            d = _extract_deflemask(path, track_id)
        elif ext == ".fur":
            d = _extract_furnace(path, track_id)
        elif _saw_inf is not None:
            d = _extract_sawteeth(path, track_id, _saw_inf)
        elif _pw is not None:
            d = _extract_prowizard(path, track_id, *_pw)
        elif _xmp_inf is not None:
            d = _extract_xmp(path, track_id, _xmp_inf)
        elif _c64mus_raw is not None:
            d = _extract_c64_sidplayer(path, track_id, _c64mus_raw)
        elif _okt_cut is not None:
            # (libopenmpt's metadata; badged: ``corrupt`` — the play answers
            # 415 — when none of its sample data is in it, else ``partial``)
            d = _extract_tracker(path, track_id, as_ext=".okt")
            d["defect"] = "corrupt" if _okt_cut.silent else "partial"
            d["defect_detail"] = _okt_cut.detail()
        elif _sm1_inf is not None:
            d = _soundmon1.extract(path, track_id, _sm1_inf)
        elif _uade_probe is not None:
            d = _extract_uade(path, track_id, _uade_probe)
        elif ext in _SID_EXTS:
            d = _extract_sid(path, track_id)
        elif ext in _MIDI_EXTS:
            d = _extract_midi(path, track_id)
        elif ext == ".imf":
            d = _extract_imf(path, track_id)       # Imago Orpheus vs AdLib IMF
        elif ext in _ADLIB_EXTS:
            d = _extract_adlib(path, track_id)
        elif ext in _TRACKER_EXTS:
            d = _extract_tracker(path, track_id)
        elif ext in _GME_EXTS:
            d = _extract_gme(path, track_id)
        elif ext in _PSF_EXTS:
            d = _extract_psf(path, track_id)
        elif ext in _ZXTUNE_EXTS:
            d = _extract_zxtune(path, track_id)
        elif ext in _MDX_EXTS:
            d = _extract_mdx(path, track_id)
        elif ext in _SUNVOX_EXTS:
            d = _extract_sunvox(path, track_id)
        elif ext in _MGS_EXTS:
            d = _extract_mgs(path, track_id)
        elif ext in _DSD_EXTS:
            # ``.dsf`` collision: Sony DSD Stream File ('DSD ') vs Sega
            # Dreamcast Sound Format ('PSF' + version 0x12) share the
            # extension — content decides the pipeline.
            if ext == ".dsf":
                try:
                    with open(path, "rb") as _fh:
                        _m4 = _fh.read(4)
                except OSError as exc:
                    _swallow_io(exc)
                    _m4 = b""
                if _m4[:3] == b"PSF":
                    d = _extract_psf(path, track_id)
                else:
                    d = _extract_dsd(path, track_id)
            else:
                d = _extract_dsd(path, track_id)
        elif ext == ".sndh":
            d = _extract_sndh(path, track_id)
        elif ext == ".ym":
            d = _extract_ym(path, track_id)
        elif ext == ".sc68":
            d = _extract_sc68(path, track_id)
        elif ext == ".mp3":
            d = _mp3(path, track_id)
        elif ext == ".flac":
            d = _flac(path, track_id)
        elif ext == ".aac" and _read_head(path, 8)[4:8] != b"ftyp":
            d = _adts(path, track_id)                  # (raw ADTS, not an MP4)
        elif ext in (".m4a", ".aac", ".mp4"):
            d = _mp4(path, track_id)
        elif ext in _SURROUND_STREAM_EXTS:
            d = _extract_surround_stream(path, track_id)
        elif ext in _IFF_SAMPLE_EXTS:
            d = _extract_iff_sample(path, track_id)
        elif ext in _MPEG_LOCAL_EXTS:
            d = _extract_mpeg_local(path, track_id)
        elif ext == ".wma":
            d = _extract_wma(path, track_id)
        elif ext in (".ogg", ".oga"):
            # An Ogg file holds Vorbis or Opus: read it as the one it is.
            if _ogg_is_opus(path):
                d = _vorbis(path, track_id, OggOpus(path), "Opus")
            else:
                d = _vorbis(path, track_id, OggVorbis(path), "Ogg Vorbis")
        elif ext == ".opus":
            d = _vorbis(path, track_id, OggOpus(path), "Opus")
        elif ext in (".aiff", ".aif"):
            d = _aiff(path, track_id)
        elif (ext == ".wav" and _read_head(path, 4) in (b"RIFF", b"RF64", b"BW64")
              and (d := _wav_or_none(path, track_id))):
            pass
        elif ext in (".wv", ".mpc", ".ape", ".tta") and (d := _apev2_audio(path, track_id, ext)):
            pass
        else:
            # Generic fallback via mutagen auto-detect (easy=True gives Vorbis-like keys)
            audio = MutagenFile(path, easy=True)
            if audio is None:
                raise ValueError(f"Unsupported format: {path}")
            trck = (audio.get("tracknumber") or [None])[0]
            d = {
                "id": track_id,
                "path": str(path),
                "format": FORMAT_NAMES.get(ext, ext.lstrip(".").upper()),
                "duration": getattr(audio.info, "length", 0),
                "bitrate": getattr(audio.info, "bitrate", None),
                "channels": getattr(audio.info, "channels", None),
                "sample_rate": getattr(audio.info, "sample_rate", None),
                "title": join_values(audio.get("title"), TEXT_SEP) or path.stem,
                "artist": join_values(audio.get("artist"), NAME_SEP),
                "album_artist": join_values(audio.get("albumartist"), NAME_SEP),
                "album": join_values(audio.get("album"), TEXT_SEP),
                "game": str((audio.get("game") or [""])[0] or "").strip(),
                "genre": split_genres(audio.get("genre") or []),
                "year": _year((audio.get("date") or [None])[0]),
                "track_number": _int(trck),
                "total_tracks": _total(trck),
            }
    except Exception as exc:
        if isinstance(exc, NotPlayableHere) or (strict_io and _is_io_error(exc)):
            raise
        d = {"id": track_id, "path": str(path), "title": title_from_filename(path.name),
             "format": FORMAT_NAMES.get(ext, ""), "duration": 0.0}

    # Fill common fields
    d.setdefault("format", FORMAT_NAMES.get(ext, ""))
    d["file_size"] = file_size
    d["added_at"] = int(time.time())
    d.setdefault("embedding", [])
    # Lossless flag — derived from the format string AFTER any per-extractor
    # rewrite (e.g. _extract_dsd may rewrite "DSD" to "DSD128").  Down-
    # stream filters use this to badge the track and to drive the
    # "lossless only" smart-search filter.
    d.setdefault("is_lossless", _is_lossless_format(d.get("format")))

    # No NUL-joined multi-value reaches the store, whatever the extractor
    # (``normalise_multi_values``).
    normalise_multi_values(d)

    # Normalise title fallback
    if not d.get("title"):
        d["title"] = title_from_filename(path.name)

    # Scene-enrichment MD5 (Modland join key) — chiptune/tracker-family
    # files only, capped so no big PCM file is ever hashed.  Mirrors the
    # HVSC ``sid_md5`` pattern; costs one small read at scan time.
    if "file_md5" not in d and _wants_scene_md5(ext, path.name, d):
        try:
            if path.stat().st_size <= _SCENE_MD5_MAX:
                import hashlib as _hashlib
                d["file_md5"] = _hashlib.md5(path.read_bytes()).hexdigest()
        except OSError:
            pass

    valid = TrackMeta.model_fields.keys()
    return TrackMeta(**{k: v for k, v in d.items() if k in valid})
