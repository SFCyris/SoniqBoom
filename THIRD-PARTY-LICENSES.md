# Third-Party Software Licenses

SoniqBoom uses the following third-party software and data. We gratefully
acknowledge the work of these projects and their contributors.


## Python Dependencies

Installed from PyPI by `install.sh` and in the Docker image (`pyproject.toml`).
The packages these pull in themselves (e.g. uvloop, httptools, watchfiles, h11,
httpcore, certifi, idna, pydantic-core, click) come under their own licences.

| Package | License | Usage |
|---------|---------|-------|
| [FastAPI](https://github.com/tiangolo/fastapi) | MIT | Web framework powering the SoniqBoom REST API |
| [Starlette](https://github.com/encode/starlette) | BSD-3-Clause | ASGI toolkit FastAPI is built on (also used directly for responses and middleware) |
| [AnyIO](https://github.com/agronholm/anyio) | MIT | Async I/O helpers (internet-radio relay) |
| [Uvicorn](https://github.com/encode/uvicorn) | BSD-3-Clause | ASGI server used to run the FastAPI application |
| [websockets](https://github.com/python-websockets/websockets) | BSD-3-Clause | WebSocket support (live updates, multi-room) |
| [Mutagen](https://github.com/quodlibet/mutagen) | GPL-2.0-or-later | Audio metadata reading and tag writing |
| [lhafile](https://github.com/FrodeSolheim/python-lhafile) | BSD-3-Clause | Reading tracks inside Amiga LHA/LZH archives |
| [aiofiles](https://github.com/Tinche/aiofiles) | Apache-2.0 | Asynchronous file I/O |
| [Pydantic](https://github.com/pydantic/pydantic) | MIT | Data validation for API models |
| [pydantic-settings](https://github.com/pydantic/pydantic-settings) | MIT | Configuration management |
| [python-multipart](https://github.com/Kludex/python-multipart) | Apache-2.0 | Multipart form parsing for uploads |
| [httpx](https://github.com/encode/httpx) | BSD-3-Clause | HTTP client for metadata sources, downloads and internet radio |
| [orjson](https://github.com/ijl/orjson) | MPL-2.0 AND (Apache-2.0 OR MIT) | Fast JSON serialization for track lists and search results |
| [Pillow](https://github.com/python-pillow/Pillow) | MIT-CMU (HPND) | Album art extraction and thumbnails |
| [mido](https://github.com/mido/mido) | MIT | MIDI file reading and metadata parsing |
| [smbprotocol](https://github.com/jborean93/smbprotocol) | MIT | SMB network shares without mounting |
| [cryptography](https://github.com/pyca/cryptography) | Apache-2.0 OR BSD-3-Clause | Encryption of stored share credentials and secrets |
| [defusedxml](https://github.com/tiran/defusedxml) | PSF-2.0 | Safe XML parsing (WebDAV shares) |
| [watchdog](https://github.com/gorakhargosh/watchdog) | Apache-2.0 | Watching library folders for changes |
| [PyYAML](https://github.com/yaml/pyyaml) | MIT | Declared dependency |
| [python-dotenv](https://github.com/theskumar/python-dotenv) | BSD-3-Clause | Reading settings from `~/.soniqboom.env` (through pydantic-settings) |

macOS only (menu-bar app, installed by `install.sh` on macOS):

| Package | License | Usage |
|---------|---------|-------|
| [rumps](https://github.com/jaredks/rumps) | BSD-3-Clause | macOS menu-bar icon |
| [PyObjC](https://github.com/ronaldoussoren/pyobjc) (Cocoa, WebKit) | MIT | macOS menu-bar window |

For casting (Beta) — pyproject's `cast` extra: installed in the Docker image; with `install.sh`, optional (`.venv/bin/pip install -e '.[cast]'` in the SoniqBoom folder):

| Package | License | Usage |
|---------|---------|-------|
| [PyChromecast](https://github.com/home-assistant-libs/pychromecast) | MIT | Chromecast targets |
| [pyatv](https://github.com/postlund/pyatv) | MIT | AirPlay targets |
| [async-upnp-client](https://github.com/StevenLooman/async_upnp_client) | Apache-2.0 | DLNA / UPnP renderer targets |
| [python-zeroconf](https://github.com/python-zeroconf/python-zeroconf) | LGPL-2.1-or-later | mDNS discovery for PyChromecast and pyatv. The Docker image installs version 0.154.0 (its modules compiled with Cython from its `.py` sources, which the image holds too); that release's source is in each release's third-party sources archive. |

Their other dependencies (aiohttp, protobuf, miniaudio, srptools, chacha20poly1305-reuseable, casttube, tinytag, python-didl-lite, voluptuous, ifaddr, tabulate and others) are under MIT, Apache-2.0, BSD-3-Clause or similar permissive licences — and certifi, already a dependency of SoniqBoom, under MPL-2.0; each package's licence file is in its `*.dist-info` folder in the image's `site-packages`.


## External Tools (invoked via subprocess)

These players and tools run as separate processes. Where each comes from
(`install.sh` — from the system package manager or built from upstream source —
and/or the Docker image) is given per row. The Docker image's source-built
renderers are built from the upstream sources and versions named in the
[Dockerfile](Dockerfile); the rest of the image comes from Debian packages.
After a start, a release-ZIP or `git clone` install builds the players of
`soniqboom/native` that are missing or older than its version uses on the
user's own machine, from the same upstream sources and versions as
`install.sh`, into its data folder.

| Tool | License | Usage |
|------|---------|-------|
| [FFmpeg](https://ffmpeg.org/) | LGPL-2.1-or-later / GPL (depending on build configuration) | Transcoding, DSD and modern-codec playback. The Docker image uses Debian's `ffmpeg` package; `install.sh` also downloads a static GPL build (macOS: [Martin Riedl's builds](https://ffmpeg.martin-riedl.de/); Linux: [BtbN/FFmpeg-Builds](https://github.com/BtbN/FFmpeg-Builds)) into the data directory, which `soniqboom fetch-ffmpeg` refreshes. |
| [sidplayfp / libsidplayfp / libresidfp](https://github.com/libsidplayfp/sidplayfp) | GPL-2.0-or-later | Commodore 64 SID playback (reSIDfp engine). `install.sh` and the Docker image build libresidfp 1.3.0, libsidplayfp 3.1.2 and the sidplayfp 3.2.3 CLI from upstream source (on Linux, unless a sidplayfp with libsidplayfp 3.1 or newer is already installed; the distribution package is used when that build fails). On macOS, when Homebrew's [libusb](https://libusb.info) (LGPL-2.1-or-later) is installed, that libsidplayfp build links it and `install.sh` copies it next to the binary. libsidplayfp includes the hashlib MD5 code (MIT, © 2025 Cra3z) and sidplayfp includes [ghc::filesystem](https://github.com/gulrak/filesystem) (MIT, © 2018 Steffen Schümann); in the Docker image these notices are under `/usr/local/share/doc/third-party/libsidplayfp/` and `…/sidplayfp/` with the GPL texts. The `sidmix` tool (`soniqboom/native/sidmix`, GPL-2.0-or-later), which makes a SID tune's Mute / Solo mixes, links its own static copy of the same libresidfp and libsidplayfp releases (libsidplayfp with the patch in `soniqboom/native/sidmix/patches/`) and contains the mixer of the sidplayfp 3.2.3 CLI (`mixer.h`, `mixer.cpp`); `install.sh` and the Docker image build it from that source. |
| [FluidSynth](https://github.com/FluidSynth/fluidsynth) | LGPL-2.1-or-later | MIDI rendering with SoundFonts. The Docker image builds FluidSynth 2.6.4 (as a shared library) from the upstream release, unmodified, with [GCE-Math](https://github.com/kthohr/gcem) (Apache-2.0, © Keith O'Hara; compile-time math for its tables) at the revision FluidSynth pins; their licence texts are under `/usr/local/share/doc/third-party/fluidsynth/` and `/usr/local/share/doc/third-party/gcem/`, the General-MIDI SoundFont is Debian's `fluid-soundfont-gm`. `install.sh`: on Linux the same FluidSynth 2.6.4 and GCE-Math, built from the same upstream sources into `/usr/local` (the distribution package when that build fails); on macOS Homebrew's `fluid-synth`, upgraded when older than 2.6.4. |
| [libopenmpt / openmpt123](https://lib.openmpt.org/libopenmpt/) | BSD-3-Clause | Tracker module playback (MOD, XM, S3M, IT, …) via `openmpt123`; libopenmpt is also loaded as a shared library (ctypes) for module lengths, the per-channel VU meters and the pattern view. The Docker image builds libopenmpt and openmpt123 0.8.10 from the upstream release; its licence texts (BSD-3-Clause; the `mpt` library it includes is BSL-1.0 or BSD-3-Clause, and its FFT code is adapted from Ryuhei Mori's [TinyFFT](https://github.com/ryuhei-mori/tinyfft), BSD-2-Clause) are under `/usr/local/share/doc/third-party/libopenmpt/`. `install.sh`: on Linux the same libopenmpt and openmpt123 0.8.10, built from the same upstream release into `/usr/local` (without openmpt123's PortAudio and PulseAudio outputs; the distribution package when that build fails); on macOS Homebrew's `libopenmpt`, upgraded when older than 0.8.10. |
| [UADE / uade123](https://gitlab.com/uade-music-player/uade) | GPL-2.0 (Amiga player files under `players/` carry their own licences; the `score` sound core is LGPL) | AHX and ~175 Amiga "exotica" formats via the original Amiga player code. Homebrew package on macOS (upgraded when older than 3.05); on Linux UADE 3.05 with bencodetools and libzakalwe, built from the same sources as in the Docker image (the distribution package, where there is one, when that build fails). |
| [bencodetools](https://gitlab.com/heikkiorsila/bencodetools) and [libzakalwe](https://gitlab.com/hors/libzakalwe) | BSD-2-Clause | Libraries a source-built UADE uses (Linux source build and the Docker image). |
| [libao](https://xiph.org/ao/) | GPL-2.0-or-later | Audio output library a source-built UADE links (Linux source build and the Docker image, Debian `libao4`). |
| [AdPlay](https://github.com/adplug/adplay-unix) with the [AdPlug](https://github.com/adplug/adplug) library | AdPlay: GPL-2.0-or-later; AdPlug: LGPL-2.1-or-later, its bundled aPLib depacker (`src/depack.c`) included, as Debian's AdPlug 2.4 package ([`2.4+dfsg-2`](https://sources.debian.org/src/adplug/2.4%2Bdfsg-2/debian/copyright/)) licenses it | AdLib / OPL FM formats (IMF, ROL, CMF, D00, RAD, and the rest of AdPlug's formats), rendered with AdPlug's Nuked OPL3 emulator. The Docker image builds AdPlug 2.4 (as a shared library) and AdPlay 1.9 from the upstream releases, unmodified, linked against Debian's libbinio; their licence texts are under `/usr/local/share/doc/third-party/adplug/` and `/usr/local/share/doc/third-party/adplay/`. `install.sh`: on Linux the same AdPlug 2.4 and AdPlay 1.9, built from the same upstream releases into `/usr/local` against the distribution's libbinio (the distribution package when that build fails); on macOS Homebrew's `adplug` and `adplay`, upgraded when older than 2.4 / 1.9. The `oplvoices` tool (`soniqboom/native/oplvoices`, AGPL-3.0-or-later) — the renders, per-channel meters and voice mixer of AdLib tunes — contains a static copy of libadplug built from the AdPlug 2.4 release with the patch in `soniqboom/native/oplvoices/patches/` (a fix from AdPlug's own repository, same licence), and links [libbinio](https://github.com/adplug/libbinio) (LGPL-2.1-or-later) dynamically; `install.sh`, SoniqBoom's own player updates and the Docker image build it from source. |
| [psgplay](https://github.com/frno7/psgplay) | GPL-2.0 (some files LGPL-2.1 / MIT; see its `licence/` folder) | Atari ST SNDH playback. Built by `install.sh` and the Docker build from a pinned source revision. |
| [libkss](https://github.com/digital-sound-antiques/libkss) (in `kssrender`) | ISC (libkss); MIT (its emu2149, emu2212, emu2413, emu8950 and emu76489 sound-chip cores); public domain (its kmz80 Z80 core). Of its kss-drivers only MGSDRV is included (below). Each licence text is in the image under `/usr/local/share/doc/third-party/libkss/`. | MSX and Sega Master System KSS playback, and MSX MGSDRV songs' voices and register log for the Logic Pro export, through `kssrender` (`soniqboom/native/kssrender`, AGPL-3.0-or-later). Built by `install.sh` and the Docker build from a pinned libkss revision, unmodified: `kssrender` uses its API (channel masks, device mute, I/O write handler, device register read). |
| [MGSDRV](https://www.gigamix.jp/mgsdrv/) (in `kssrender`) | MGSDRV (C) Ain./Gigamix. Free software; its embedding licence allows building the driver, unmodified, into other software, paid or free, with that credit, and counts libkss's driver header used unmodified as unmodified. The notice is in the image under `/usr/local/share/doc/third-party/libkss/MGSDRV-NOTICE.txt`. | MSX MGSDRV songs (`.mgs`) through `kssrender`. Built in from libkss's `kss-drivers` header `mgsdrv.h` at a pinned revision, checked by its SHA-256, unmodified. |
| [Highly Theoretical](https://github.com/kode54/Highly_Theoretical) and [psflib](https://github.com/kode54/psflib) (in `dsfrender`) | Highly Theoretical: GPL-3.0 (its Dreamcast sound core — AICA and ARM7 — and, since dsfrender 1.4, its Saturn sound core — SCSP and `satsound.c` — with the C68K 68000 core (Stéphane Dallongeville, GPL-2.0-or-later, built unchanged and used under GPL-3.0 through its "or later" clause) are built; the Musashi and Starscream 68000 cores, under their own licences, are neither built nor included); SoniqBoom's patch to it is GPL-3.0 too; psflib: MIT (© Christopher Snowhill). Each licence text is in the image under `/usr/local/share/doc/third-party/dsfrender/`. | Sega Dreamcast / Naomi DSF playback (`.dsf`, `.minidsf` with `.dsflib`) through `dsfrender` (`soniqboom/native/dsfrender`, AGPL-3.0-or-later), and the instruments and notes of the Logic Pro export of Dreamcast DSF and Sega Saturn SSF rips. Built by `install.sh` and the Docker build from pinned revisions of both, with one change to Highly Theoretical (`soniqboom/native/dsfrender/patches/highly-theoretical-instruments.patch`: a key-on/key-off log for the AICA and the SCSP, each instrument's own output — its slots alone, with the DSP run apart for it (restarted when a Saturn driver moves the DSP's delay memory) or dry — for the Logic Pro export; the play's render is unchanged; described in `soniqboom/native/dsfrender/README.md`). |
| [MilkyPlay](https://github.com/milkytracker/MilkyTracker/tree/master/src/milkyplay) (in `milkyrender`) | BSD-3-Clause (MilkyPlay, the playback library of MilkyTracker, whose other parts are GPL and are not included). Its licence text is in the image under `/usr/local/share/doc/third-party/milkyplay/`; `soniqboom/native/milkyrender/README.md` lists every MilkyPlay file the build compiles. | Early Digital Sound Interface Kit modules (DSIK v1, `.dsm` files starting with `DSM\x10`) through `milkyrender` (`soniqboom/native/milkyrender`, AGPL-3.0-or-later). Built by `install.sh` and the Docker build from a pinned MilkyTracker revision. |
| [musicline_playback](https://github.com/spotUP/DEViLBOX/tree/57b3e19d2f312c70501f9675436062b947f94acb/third-party/musicline_playback-main) (in `mlrender`) | The port carries no licence statement of its own. The third-party notices (`THIRD_PARTY_NOTICES.md`) of [DEViLBOX](https://github.com/spotUP/DEViLBOX), which publishes it, give its licence as GPL-2.0-or-later by inheritance from UADE, which it embeds; DEViLBOX's own licence is GPL-3.0. Only the port's C++ replayer files are built — not the uade copy the port embeds (`musicline/uade`), nor any other part of DEViLBOX. The port follows the 68000 Musicline Editor 1.16 replayer (`Mline116.asm`, which DEViLBOX does not publish); uade publishes an earlier source of that replayer (`mlineplayer102.asm`, © John Carehag, in `amigasrc/players/other/musicline_editor`) under the LGPL. DEViLBOX's licence text and notices are in the image under `/usr/local/share/doc/third-party/musicline_playback/`. | Musicline Editor tunes that uade renders only as silence, through `mlrender` (`soniqboom/native/mlrender`, AGPL-3.0-or-later). Built by `install.sh` and the Docker build from the port's replayer sources at a pinned DEViLBOX revision, with its tick buffers enlarged and SoniqBoom's bounds checks applied (`musicline_playback.patch`, `ml_bounds.h` in `soniqboom/native/mlrender`; `build.sh`). |
| [portable_mdx](https://github.com/yosshin4004/portable_mdx) (in `mdxrender`) | Mixed, as its readme ("ライセンス") states: the files Yosshin wrote — `include/mxdrv_context.h`, `include/x68sound_context.h`, `include/mdx_util.h`, `src/mdx_util` and the examples — are Apache-2.0. `include/mxdrv.h` and `src/mxdrv/*` derive from MXDRV.X 2.06+17 (milk., K.MAEKAWA, Missy.M, Yatsube), converted to C by GORRY as MXDRVg; Yosshin's changes follow their licence, of which there is no written statement (the readme calls it freeware by X68000 convention). `include/x68sound.h` and `src/x68sound/*` derive from X68Sound.dll (© m_puusan), whose terms allow modifying it, publishing the modified code, building it into other software and distributing that software; Yosshin's changes follow them. The readme and the Apache-2.0 text are in the image under `/usr/local/share/doc/third-party/portable_mdx/`. | Sharp X68000 MDX songs, with the PDX sample file they name, through `mdxrender` (`soniqboom/native/mdxrender`, AGPL-3.0-or-later). Built by `install.sh` and the Docker build from a pinned portable_mdx revision: MXDRV's files and Yosshin's unmodified; X68Sound's files with SoniqBoom's patch `soniqboom/native/mdxrender/patches/x68sound-channel-mask.patch` (a channel mask, for the Logic Pro export's channel tracks), which X68Sound's terms permit (modifying it, publishing the modified code, distributing it in other software). |
| [GoatTracker 2](https://sourceforge.net/projects/goattracker2/) (`gt2reloc`) | GPL-2.0-or-later (GoatTracker, © Lasse Öörni and its authors; the reSID / reSIDfp it includes are GPL too). Its licence text and author notes are in the image under `/usr/local/share/doc/third-party/goattracker/`. | GoatTracker songs (`.sng`): `gt2reloc` converts them to a C64 SID tune that sidplayfp plays. Built by `install.sh` and the Docker build from the pinned GoatTracker 2.77 release archive, unmodified; linked with `soniqboom/native/goattracker/sdlstub.c` (GPL-2.0-or-later) in place of the SDL library. |
| [SunVox Library](https://warmplace.ru/soft/sunvox/sunvox_lib.php) (in `sunvoxrender`) | MIT (its source, © Alexander Zolotov, WarmPlace.ru; the SunDog engine too). Its use terms ask that this line be included in the documentation of software using it: "Powered by SunVox (modular synth & tracker) Copyright (c) 2008 - 2026, Alexander Zolotov <nightradio@gmail.com>, WarmPlace.ru", with the licence texts of the libraries it includes — libFLAC's and Tremor's (BSD-3-Clause, © Josh Coalson, Xiph.Org Foundation). Every text is in the image under `/usr/local/share/doc/third-party/sunvox/`. | SunVox projects (`.sunvox`) through `sunvoxrender` (`soniqboom/native/sunvoxrender`, AGPL-3.0-or-later) — also for the Logic Pro export's per-voice tracks (sunvoxrender mutes modules by setting SunVox's own Mute flag in a copy of the project it loads) and notes (the library's public API). Built by `install.sh` and the Docker build from the source in the pinned SunVox Library 2.1.4d release archive, unmodified. |
| [Furnace](https://github.com/tildearrow/furnace) (`furnace-headless`) | GPL-2.0-or-later (© tildearrow and contributors); its FamiTracker importer is partly derived from FamiTracker (GPL-2.0-or-later); its emulation cores and libraries carry their own licences in their source files. Its licence text is in the image under `/usr/local/share/doc/third-party/furnace/`. | Furnace modules (`.fur`), FamiTracker modules (`.ftm`) and DefleMask modules (`.dmf`) through Furnace's headless player. Built by `install.sh` and the Docker build from the pinned v0.6.8.3 commit, unmodified, without its GUI. |
| [libxmp](https://github.com/libxmp/libxmp) (in `xmprender`) | MIT (© Claudio Matsuoka, Hipolito Carraro Jr and contributors; its ProWizard loaders also © Sylvain "Asle" Chipaux, MIT); a few of its depackers and its Vorbis decoder are in the public domain, its bunzip2 depacker is 0BSD, its bundled miniz is under the Unlicense, and its fnmatch fallback (built only where the C library has none) is BSD-3-Clause, as their source files state. Its licence texts are in the image under `/usr/local/share/doc/third-party/libxmp/`. | The modules only libxmp plays here (Archimedes Tracker, Coconizer, FlexTrax, Funktracker, Liquid Tracker, Megatracker, and the Titanics Player, STIM, The Dark Demon and Eureka packers), and the ProTracker modules `soniqboom/core/prowizard.py` converts packed modules to, through `xmprender` (`soniqboom/native/xmprender`, AGPL-3.0-or-later) — also for the Logic Pro export's per-channel tracks and notes (xmprender's `-k` / `-g`, calling libxmp's own `xmp_channel_mute` and `xmp_get_frame_info`). Built by `install.sh` and the Docker build from the pinned libxmp 4.7.4 release archive, unmodified, as a static library. |
| [libADLMIDI](https://github.com/Wohlstand/libADLMIDI) (in `midirender`) | Its parts: LGPL-2.1-or-later (the Nuked OPL3 emulator, the chip interfaces), LGPL-2.0-or-later (the XMI converter), GPL-2.0-or-later (the DOSBox OPL3 emulator), MIT (the file reader, the MIDI sequencer, the WOPL reader, the OPL models), the Boost Software License 1.0 (its list container) and GPL-3.0-or-later (its other parts) — every one "or later", so the library as built is GPL-3.0-or-later, which may be combined with AGPL-3.0 code (GPL-3.0 section 13). Built with `BUILD_NO_GREY_BANKS`: its "grey zone" FM banks (game banks used without their authors' explicit permission) are neither built in nor in the source bundle; the banks built in are under their own terms — MIT (DMXOPL3, © Shannon Freeman; Jamie O'Connell's; The Fat Man's tone libraries, © The Fat Man; the Apogee IMF bank, © Vitaliy Novichkov), and John Miles' AIL release ("usable by anyone for any purpose"). Its licence texts, the per-part list and the banks' notices are in the image under `/usr/local/share/doc/third-party/libadlmidi/`. | MIDI-family songs on an emulated OPL3 (Nuked OPL3) through `midirender` (`soniqboom/native/midirender`, AGPL-3.0-or-later): Standard MIDI files when Settings → Renderers → MIDI synths picks OPL3, and the game MIDI formats (XMI, DMX MUS, HMI / HMP, GMF, KLM), whose events its MIDI sequencer also plays on OPN2 and the MT-32. Built by `install.sh` and the Docker build from the pinned 1.6.2.1 release archive as a static library, with one change (`soniqboom/native/midirender/patches/libadlmidi-durated-notes.patch`, 2026-12-05: the sequencer reports an HMI song's notes to its event hook; described in `soniqboom/native/midirender/README.md`). |
| [libOPNMIDI](https://github.com/Wohlstand/libOPNMIDI) (in `midirender`) | Its parts as built: LGPL-2.1-or-later (the Nuked OPN2 emulator, the chip interfaces), BSD-3-Clause (the YMFM emulator, © Aaron Giles), MIT (the file reader, the MIDI sequencer) and GPL-3.0-or-later (its other parts): GPL-3.0-or-later as a whole. Its MAME emulators are not built: the YM2608 one compiles a GPL-2.0-only resampler, which can't be combined with AGPL-3.0 code, and the YM2612 one's source file states no licence of its own. Its `xg.wopn` bank, compiled into `midirender`, is MIT (© Vitaliy Novichkov); its other banks are neither built in nor in the source bundle. Its licence texts and notices are in the image under `/usr/local/share/doc/third-party/libopnmidi/`. | MIDI-family songs on an emulated OPN2 (YM2612 / YM3438, Nuked OPN2) through `midirender`, when Settings → Renderers → MIDI synths picks OPN2. Built by `install.sh` and the Docker build from the pinned 1.6.2 release archive, unmodified, as a static library. |
| [libmt32emu](https://github.com/munt/munt) (munt, in `midirender`) | LGPL-2.1-or-later (© Dean Beeler, Jerome Fisher, Sergey V. Mikayev); its SHA-1 code is BSD-3-Clause (© Micael Hildenborg); munt's applications (GPL) are not built. No Roland ROM image is included, downloaded or copied: the emulation plays only with the control and PCM ROMs a user puts in a folder of their own (Settings → Renderers → MIDI synths). Its licence texts are in the image under `/usr/local/share/doc/third-party/munt/`. | MIDI-family songs on an emulated Roland MT-32 / CM-32L through `midirender`, when Settings → Renderers → MIDI synths picks the MT-32. Built by `install.sh` and the Docker build from the pinned munt 2.8.4 release archive (libmt32emu 2.8.6), unmodified, as a static library with its C interface. |
| [sc68](https://sourceforge.net/projects/sc68/) | GPL-2.0-or-later (sc68 2.2.1) | Native Atari ST `.sc68` disks. Homebrew package on macOS (upgraded when older than 2.2.1); sc68 2.2.1 built from the same source on Linux and in the Docker image (on Linux the distribution package, where there is one, when that build fails). Its libraries (api68, io68, emu68, file68, unice68), unmodified and built from the same pinned 2.2.1 archive, are also linked statically into SoniqBoom's own `sc68render` (`soniqboom/native/sc68render`, AGPL-3.0-or-later; GPL-2.0-or-later code may be combined with it through GPL-3.0): a voice mask and a YM-2149 register log for the Logic Pro export. |
| [zxtune / zxtune123](https://github.com/vitamin-caig/zxtune) | zxtune's own code: LGPL-3.0. The `zxtune123` binary also contains third-party code under GPL-3.0 (Highly Experimental), GPL-2.0 (DeSmuME in vio2sf, Mupen64Plus in lazyusf2), GPL-2.0-or-later (libsidplayfp), MPL-2.0 (mGBA), LGPL, BSD/MIT-style licences, the Boost Software License (Boost.Program_options, linked statically) and the unRAR licence, whose source may not be used to re-create the RAR compression algorithm. Each licence text is in the image under `/usr/local/share/doc/third-party/zxtune/`. | PSF console-music family (PSF/PSF2, USF, GSF, 2SF, NCSF, SSF, DSF), S98 and Farbrausch V2 files, the ZX Spectrum (SAM Coupé, Amstrad CPC) tracker modules (Pro Tracker, Sound Tracker, ASC Sound Master, SQ-Tracker and the others in `docs/SUPPORTED-FORMATS.md`), MED 2–4 modules, and VGM / VGZ files that use sound chips libgme does not play. Official prebuilt r5112 on Linux and in the Docker image; built from source on macOS against Homebrew's [Boost](https://www.boost.org) (BSL-1.0), whose libraries are copied next to the binary. |
| [lhasa](https://github.com/fragglet/lhasa) (`lha`) | ISC | Last resort for an LHA archive the in-process readers cannot read. The Docker image builds lhasa 0.6.0 from the upstream release, unmodified (its licence text under `/usr/local/share/doc/third-party/lhasa/`). `install.sh`: on Linux the same lhasa 0.6.0, built from the same release into `/usr/local` (the distribution package when that build fails); on macOS Homebrew's `lhasa`, upgraded when older than 0.6.0. |
| [tini](https://github.com/krallin/tini) | MIT | Init process (PID 1) of the Docker image. |
| [Python](https://www.python.org) (CPython) | PSF-2.0 | Runtime of the Docker image (`python:3.12-slim-trixie`). |
| [metaflac](https://xiph.org/flac/) (FLAC tools) | GPL-2.0-or-later (the tools; libFLAC: BSD-3-Clause) | Adds a seek table to FLAC files cached from network shares. Debian's `flac` package in the Docker image; `install.sh` installs the distribution's `flac` package on Linux and Homebrew's `flac` on macOS (upgraded when older than 1.5.0). |


## Shared Libraries (loaded via ctypes)

| Library | License | Usage |
|---------|---------|-------|
| [Game_Music_Emu (libgme)](https://github.com/libgme/game-music-emu) | LGPL-2.1-or-later (GPL-2.0-or-later when built with its MAME YM2612 emulator) | Console chiptunes (NSF, SPC, GBS, VGM, AY, KSS, SAP, HES, GYM, …). The Docker image builds libgme 0.6.6 from its upstream release with its default Nuked OPN2 YM2612 emulator (LGPL-2.1-or-later). `install.sh`: on Linux the same libgme 0.6.6, built from the same release into `/usr/local` (the distribution package when that build fails); on macOS Homebrew's `game-music-emu`, upgraded when older than 0.6.6. |
| [libopenmpt](https://lib.openmpt.org/libopenmpt/) | BSD-3-Clause | Module lengths, per-channel VU meters and pattern view for tracker modules (see above). |


## Vendored & Compiled-In Code

| Component | License | Usage |
|------|---------|-------|
| [HivelyTracker replayer](https://github.com/pete-gordon/hivelytracker), (c) 2006-2018 Pete Gordon | BSD-3-Clause | Vendored under `soniqboom/native/hvl/` with its `LICENSE` (`hvl2wav.c`, `replay.c` and `replay.h` modified for SoniqBoom — a song-length option, a voice mute mask and a step log; see `NOTICE.md` there); built into the `hvl2wav` helper for `.hvl` playback, the Logic Pro export's per-channel tracks and notes, and for finding where AHX tunes end (pre-built in the Docker image, compiled on first use otherwise). |
| [ST-Sound (StSound) by Arnaud Carré](https://github.com/arnaud-carre/StSound) | MIT (repository licence) / BSD-2-Clause (per-file headers, (c) 1995-1999 Arnaud Carré) | Vendored under `soniqboom/native/stsound/` with its `LICENSE`; includes the LZH depacking code by Haruhiko Okumura and Kerwin F. Medina. Built into the `ym2wav` helper for Atari ST `.ym` playback (pre-built in the Docker image, compiled on first use otherwise). |
| [libsidplayfp](https://github.com/libsidplayfp/libsidplayfp) 3.1.2 with [libresidfp](https://github.com/libsidplayfp/libresidfp) 1.3.0 (the reSIDfp engine), compiled to WebAssembly | GPL-2.0-or-later; libsidplayfp's hashlib MD5 code: MIT (© 2025 Cra3z) | `soniqboom/frontend/js/vendor/sidwasm.js` + `sidwasm.wasm`; renders C64 SID tunes in the browser for the per-voice VU meter and for the optional *Play SID in browser* setting. Built from the source, patches (to libresidfp) and build script in `soniqboom/native/sidwasm/`, which also holds the hashlib licence text (`hashlib-LICENSE`). libsidplayfp and libresidfp include code derived from [VICE](https://vice-emu.sourceforge.io/) (GPL-2.0-or-later); see `AUTHORS.md` in libsidplayfp's source and `AUTHORS` in libresidfp's. |
| [Emscripten](https://emscripten.org) runtime, with [musl](https://musl.libc.org) libc and LLVM libc++ / libc++abi / compiler-rt | Emscripten: MIT / University of Illinois-NCSA; musl: MIT; LLVM runtimes: Apache-2.0 WITH LLVM-exception | Compiled into `sidwasm.js` + `sidwasm.wasm`. |
| [libxmp XPK-SQSH depacker](https://github.com/libxmp/libxmp/blob/master/src/depackers/unsqsh.c) by Claudio Matsuoka (algorithm by Bert Jahn; checksum by Sipos Attila) | MIT | Ported to Python in `soniqboom/core/xpk.py` (licence notice in the module); unpacks XPK-SQSH packed Amiga modules. The same module's PowerPacker decoder follows the PowerPacker 2.0 data format as Stuart Caie's public-domain decruncher reads it. |
| [NostalgicPlayer DeltaMusic20 player](https://github.com/neumatho/NostalgicPlayer) by Thomas Neumann | MIT | Its sequencer and song-end logic ported to Python in `soniqboom/core/dm2_length.py` (licence notice in the module); works out how long a Delta Music 2 song plays. |
| [NostalgicPlayer Delta Packer converter](https://github.com/neumatho/NostalgicPlayer/blob/v3.6.0/Source/Agents/ModuleConverters/ModuleConverter/Formats/DeltaPackerFormat.cs) by Oliver Ickler (NostalgicPlayer, Thomas Neumann) | MIT | Ported to Python in `soniqboom/core/deltapacker.py` (licence notice in the module); it rebuilds a Delta Packer module's Delta Music 2.0 song so its length can be worked out. |
| [NostalgicPlayer ProWizard converters](https://github.com/neumatho/NostalgicPlayer/tree/main/Source/Agents/ModuleConverters/ProWizardConverter) by Thomas Neumann | MIT | Fifteen of its packed-module converters (Ben Replay, Binary Packer, Devils Replay, GnoiPacker, Gnu Protected Module, GnuPlayer, HCD Protector, Newtron Packer 1.0 / 2.0, Perfect Song 1 / 2, Module-Patterncompressor, NoiseTracker Compressed, The Player 2.2A / 3.0A) ported to Python in `soniqboom/core/prowizard.py` (licence notice in the module); they turn those modules into ProTracker modules, which `xmprender` plays. |
| [NostalgicPlayer Sawteeth player](https://github.com/neumatho/NostalgicPlayer/tree/main/Source/Agents/Players/Sawteeth) by Thomas Neumann | MIT | Ported to C as `sawteethrender` (`soniqboom/native/sawteethrender/`, licence text in `NostalgicPlayer-LICENSE` beside it, and in the image under `/usr/local/share/doc/third-party/sawteethrender/`); plays Sawteeth songs. |
| [NostalgicPlayer SoundMon player](https://github.com/neumatho/NostalgicPlayer/tree/v3.6.0/Source/Agents/Players/SoundMon) by Thomas Neumann | MIT | Ported to C as `soundmonrender` (`soniqboom/native/soundmonrender/`, licence text in `NostalgicPlayer-LICENSE` beside it, and in the image under `/usr/local/share/doc/third-party/soundmonrender/`); plays SoundMon 1.0 modules. |
| [LogicProFormatWriter](https://github.com/jonkubis/LogicProFormatWriter) (the `logicx` package), (c) 2026 Jon Kubis | MIT | Vendored unchanged under `soniqboom/vendor/logicx/` with its `LICENSE` (commit and notes in `NOTICE.md` there); writes the Logic Pro project of the *Logic Pro project (ZIP)* export. Its `data/` files are derived by its author from Logic Pro sessions. Not affiliated with or endorsed by Apple. |


## Data / Assets

Included with SoniqBoom:

| Asset | License | Usage |
|-------|---------|-------|
| [Wikidata](https://www.wikidata.org) video-game titles (`soniqboom/data/game_titles/wikidata.tsv.gz`) | [CC0 1.0](https://www.wikidata.org/wiki/Wikidata:Licensing) | Game titles per retro platform, matched against archive names. Data from Wikidata. |
| [No-Intro](https://no-intro.org) DAT game titles (`soniqboom/data/game_titles/nointro.tsv.gz`) | [DAT-o-MATIC Data Usage License](https://datomatic.no-intro.org/terms.html) | Game titles per retro platform, matched against archive names. |
| [MAME software lists](https://github.com/mamedev/mame/tree/master/hash) titles (`soniqboom/data/game_titles/mame.tsv.gz`) | CC0 1.0 | Game titles per retro platform, matched against archive names. |
| [ZXDB](https://github.com/zxdb/ZXDB) ZX Spectrum game titles (`soniqboom/data/game_titles/zxdb.tsv.gz`) | [ODbL 1.0](https://opendatacommons.org/licenses/odbl/1-0/) | ZX Spectrum game titles, matched against archive names. Contains information from ZXDB, made available under the ODbL; the derived title file is available under the ODbL. |
| [FluidR3_GM SoundFont](https://packages.debian.org/trixie/fluid-soundfont-gm) (Debian `fluid-soundfont-gm`) | MIT | General-MIDI SoundFont in the Docker image. |

Downloaded by the user (not included with SoniqBoom):

| Source | License | Usage |
|--------|---------|-------|
| [HVSC (High Voltage SID Collection)](https://www.hvsc.c64.org/) | Free archive of SID music | `Songlengths.md5` (`Songlengths.txt` in older releases) and `STIL.txt` from the user's own HVSC `DOCUMENTS` folder: per-tune SID lengths and credits. |
| [audacious-uade-tools](https://github.com/mvtiaine/audacious-uade-tools) song database by Matti Tiainen | [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/) | Module artists, publishers, albums, years and song lengths, matched by checksum. Downloaded under gear → Metadata from a pinned commit of the repository (raw.githubusercontent.com), or, when that commit is no longer available, from its `master` branch, shown as "latest files from GitHub (not validated)"; the download also asks api.github.com whether newer data exists. |
| [Modland](https://ftp.modland.com/) | — | Checksum list (`allmods_md5.zip`) for Scene origin; the index (`allmods.zip`), daily changelogs and tune files for the Modland catalogue. Downloaded under gear → Metadata → Scene origin (Modland) and gear → Online collections → Modland. |
| [Demozoo](https://demozoo.org) database export | — | Composers' scene groups, release years, game soundtracks, productions and party competitions; the composer profiles (notes, location, links), productions and releases of Track Info's Scene tab. Downloaded under gear → Metadata. |
| [TOSEC](https://www.tosecdev.org) and [Redump](http://redump.org) DAT game titles | — | Game titles per retro platform. Downloaded under gear → Metadata (Redump over plain HTTP), and by a new Docker deployment at its first start (`SONIQBOOM_GAME_TITLES`); never bundled. |
| SoundFonts (GeneralUser GS, FluidR3_GM, MuseScore_General, Timbres of Heaven, TimGM6mb, SC-55, Salamander Grand Piano) | Each SoundFont's own licence, shown next to it in the list | Optional SoundFonts for MIDI, downloaded from the list under gear → Renderers → Soundfonts, and by a new Docker deployment at its first start (`SONIQBOOM_SOUNDFONTS`); never bundled but FluidR3_GM (Debian's package, in the image). The server fetches GeneralUser GS, FluidR3_GM, MuseScore_General and TimGM6mb (from dropbox.com, sourceforge.net, ftp.osuosl.org and raw.githubusercontent.com — the copy the pretty-midi project ships —, following their redirects to those sites' download servers, e.g. SourceForge mirrors); for Timbres of Heaven, SC-55 and Salamander Grand Piano the list links to their pages (midkar.com, musical-artifacts.com), whose files only a browser can download, to add with Upload. |

Online services contacted at runtime:

| Service | Usage |
|---------|-------|
| [MusicBrainz](https://musicbrainz.org), [Wikidata](https://www.wikidata.org) and [Wikipedia](https://en.wikipedia.org) | Artist biographies and portraits. |
| [MusicBrainz](https://musicbrainz.org) + [Cover Art Archive](https://coverartarchive.org), and [Discogs](https://www.discogs.com) when a Discogs token is configured (`discogs_token` in `SoniqBoom.conf`) | Cover art for the song playing on an internet-radio station (`SoniqBoom.conf` setting `radio_art_lookup`, on by default), and for library tracks with no embedded picture and no folder art (*Look up missing covers online* under gear → Metadata → Covers and lookups, on by default). |
| [CSDb](https://csdb.dk) (The C64 Scene Database) web service | For a SID tune whose CSDb entry is known from the Demozoo index: the releases that use it (groups, year, party placing, ratings) and one release screenshot, asked when Track Info opens for the tune — once per tune (kept two weeks), with the User-Agent `SoniqBoom/<version>`; *Show CSDb data for SID tunes* (gear → Metadata → Covers and lookups, on by default) switches it off. |
| [IGDB](https://www.igdb.com) through [Twitch](https://dev.twitch.tv) | Game box covers for retro tracks, only with the user's own Twitch application (client id and secret saved under gear → Metadata → IGDB game covers; off until then): the track's game name is sent when the track is played or its Track Info opened, never for a list row; covers are kept in the art cache. |
| [LRCLib](https://lrclib.net) and [lyrics.ovh](https://lyrics.ovh) | Lyrics for tracks without embedded lyrics (MIDI and ordinary audio; other retro formats are not looked up). Both are timed at server start, and again on a lyrics request once the last timing is more than 30 minutes old; the faster one is asked first. |
| [Radio Browser](https://www.radio-browser.info/) | Worldwide internet-radio directory: the country list (fetched at server start when the cached copy is more than 7 days old), country station lists, station searches — including every search-box query of 2 or more characters — station lookups by ID when a directory station that is not in a cached country list is played, hovered or added to Favorites, and a click report when a directory station is played. |
| [last.fm](https://www.last.fm/api) and [ListenBrainz](https://listenbrainz.org) | Scrobbling, when a user saves a ListenBrainz token or a last.fm session key. last.fm also needs the server environment variables `SONIQBOOM_LASTFM_API_KEY` and `SONIQBOOM_LASTFM_API_SECRET`. |
| Scene radio stations (SceneSat Radio, Nectarine Demoscene Radio, SLAY Radio, Kohina, Radio PARALAX, CVGM.net, Rainwave Chiptunes, Rainwave Game Music, OverClocked ReMix Radio, Keygen-FM, CGM UK DemoScene) | Station streams in the built-in scene station pack. |
| Other internet-radio stations (Radio Browser directory stations, Favorites, and stations added from a Subsonic app) | Station streams from each station's own server, fetched through the server's relay; the mobile page plays a station straight from its server first and uses the relay when the browser can't. Station logos come from each station's own logo address: the browser loads them directly, and the server fetches a Favorite's logo once to show it in Subsonic apps. |
| [GitHub](https://github.com/SFCyris/SoniqBoom/releases) | Once a day, the latest release's version (*Check for updates daily* under gear → About switches it off); an upgrade an admin starts downloads the release from there. |
| The players' source hosts named in the Dockerfile (GitHub, SourceForge, warmplace.ru, …), and Homebrew on a Mac | A release-ZIP or `git clone` install with a player that is missing or older than its version uses: its pinned source, after a start (*Update players automatically* under gear → About switches it off). |
| Online collections: [Modland](https://ftp.modland.com/) (ftp.modland.com), [HVSC](https://www.hvsc.c64.org/) via [6581.nl](https://6581.nl/), [Aminet](https://aminet.net/) and [scene.org](https://www.scene.org/) (archive.scene.org) | Only for the collections switched on under gear → Online collections: each archive's index (when switched on, on the chosen schedule, with **Refresh now**, and after a start that finds it missing or out of date), and the tunes that are played, about to play or opened in Track Info (with Modland's *For tunes shown in lists*, also those a list shows). HVSC's song lengths and STIL also come from 6581.nl with *Download from the internet* under gear → Renderers → HVSC SID database, then are checked weekly. |

With `SONIQBOOM_OFFLINE=1` (or `"offline": true` in `SoniqBoom.conf`) the server contacts none of these. The browser itself still loads station logos from the stations' sites and artist photos from Wikimedia, and with the meters off the phone page plays a station straight from its own address.


---

The tools in *External Tools* run as separate processes (bencodetools,
libzakalwe and libao are libraries linked into uade; libresidfp and
libsidplayfp into sidplayfp and sidmix; on macOS, Boost into zxtune123 and, when
installed, libusb into libsidplayfp). libgme and libopenmpt are loaded at
runtime as shared libraries. The vendored components listed above are
included under their own licences.


## Source Code for Distributed Binaries

**Docker image.** Every [GitHub release](https://github.com/SFCyris/SoniqBoom/releases)
carries, next to the SoniqBoom source zip:

- `soniqboom-<version>-third-party-sources.tar` — the upstream source code of
  the programs the image builds or downloads (psgplay with its submodules,
  libkss with the submodules it is built with, the MGSDRV driver header,
  Highly Theoretical, psflib, MilkyTracker, musicline_playback (from
  DEViLBOX), portable_mdx, GoatTracker, the SunVox Library, libxmp, Furnace (with the
  submodules it is built with, without its demo songs), libADLMIDI and libOPNMIDI
  (without the FM banks the build doesn't use whose terms are unclear), munt,
  zxtune, libgme, sc68, UADE,
  bencodetools, libzakalwe, libresidfp, libsidplayfp, sidplayfp, libopenmpt,
  AdPlug, AdPlay, lhasa, FluidSynth with GCE-Math, and python-zeroconf)
  at the exact versions pinned
  in the [Dockerfile](Dockerfile), and of the libresidfp and libsidplayfp the
  browser SID engine is built from at the versions pinned in
  `soniqboom/native/sidwasm/build.sh` (one copy of each archive when the two
  pin the same release), collected by
  [`scripts/collect_third_party_sources.sh`](scripts/collect_third_party_sources.sh).
  The build steps, including the changes applied to sc68's build files, are in
  the Dockerfile.
- `soniqboom-<version>-third-party-sources.txt` — origin and SHA-256 of each
  archive.
- `soniqboom-<version>-debian-packages-linux-amd64.txt` and `…-linux-arm64.txt`
  — every Debian package in the image with its version and source package.
- `soniqboom-<version>-debian-sources.tar` — the Debian source packages of
  those packages at those versions, collected by
  [`scripts/collect_debian_sources.sh`](scripts/collect_debian_sources.sh), with
  the list in `soniqboom-<version>-debian-sources.txt`.

Inside the image, the licence and copyright files of the programs built or
downloaded by the Dockerfile are in `/usr/local/share/doc/third-party/`, the
Debian packages' in `/usr/share/doc/`, the Python packages' in their
`*.dist-info` folders under `/usr/local/lib/python3.12/site-packages/`, the
licences of the HivelyTracker replayer, ST-Sound and the browser SID engine
next to their sources under `/app/soniqboom/native/` (`hvl/LICENSE`,
`stsound/LICENSE`, `sidwasm/COPYING` with `sidwasm/hashlib-LICENSE`, `sidmix/COPYING`), the XPK-SQSH depacker's notice in
`/app/soniqboom/core/xpk.py`, NostalgicPlayer's notice in
`/app/soniqboom/core/dm2_length.py` and `/app/soniqboom/core/prowizard.py`, and SoniqBoom's `LICENSE` and this file in
`/app`. UADE's Amiga player files and sc68's replay routines ship as binaries
for the emulated Amiga and Atari ST, as their upstream releases distribute
them; the licences that apply to them are in those upstream `COPYING` files.

**Browser SID engine.** `soniqboom/native/sidwasm/` holds the wrapper source,
the patches to libresidfp, the pinned upstream tarballs of libresidfp and
libsidplayfp (URL and SHA-256) and the build script that produces `sidwasm.js`
and `sidwasm.wasm`; the libresidfp and libsidplayfp releases it builds are in
the third-party sources archive above.

**SID voice mixer.** `soniqboom/native/sidmix/` holds the `sidmix` source, the
sidplayfp mixer it contains, the patch to libsidplayfp and the build script;
the libresidfp and libsidplayfp it links are the releases in the third-party
sources archive above.

**`install.sh`.** Programs installed by `install.sh` are downloaded from their
upstream projects or package managers, or built from upstream source, on the
machine they run on.

---

SoniqBoom itself is copyright (c) 2026, 2027 S.F. Cyris and is distributed under the
**GNU Affero General Public License v3.0 or later (AGPL-3.0-or-later)**. See
the project [LICENSE](LICENSE) file for the full text.

Source code: <https://github.com/SFCyris/SoniqBoom>

A running server links the source code of its own version as *Source code of
this version*, under gear → About (admin accounts) and in the About
section of Settings on the mobile page.

Commercial licensing for use cases that cannot comply with AGPL-3.0 (e.g.,
embedding SoniqBoom inside a closed-source product or running it as a
proprietary hosted service) is available on request &mdash; contact
scyris (at) outlook.com.
