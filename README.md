<p align="center">
  <img src="images/logo-banner.png" alt="SoniqBoom" width="600">
</p>

<p align="center"><strong>The self-hosted music server that actually plays the formats every other server forgot.</strong></p>

<p align="center">
  SID &bull; MOD &bull; XM &bull; IT &bull; AHX &bull; HivelyTracker &bull; NSF &bull; SPC &bull; VGM &bull; MIDI<br>
  &mdash; plus FLAC, DSD, and every modern codec.
</p>

<p align="center">
  Self-hosted &bull; Browser-based &bull; Zero cloud &bull; Zero telemetry &bull; AGPL-3.0
</p>

<p align="center">
  <a href="https://github.com/SFCyris/SoniqBoom/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0--or--later-blue.svg" alt="License: AGPL-3.0-or-later"></a>
  <a href="https://github.com/SFCyris/SoniqBoom/releases/latest"><img src="https://img.shields.io/badge/release-v2.5.1-blue.svg" alt="Latest release: v2.5.1"></a>
  <a href="https://github.com/SFCyris/SoniqBoom/pkgs/container/soniqboom"><img src="https://img.shields.io/badge/ghcr.io-soniqboom-2496ED?logo=docker&logoColor=white" alt="Docker image on GHCR"></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.11%2B-blue.svg" alt="Python 3.11+"></a>
</p>

<p align="center">
  <strong><a href="https://github.com/SFCyris/SoniqBoom/releases/latest/download/soniqboom-latest.zip">⬇&nbsp; Download the latest release</a></strong>
  &nbsp;·&nbsp; <a href="https://github.com/SFCyris/SoniqBoom/releases/latest">release notes</a>
  &nbsp;·&nbsp; <a href="https://sfcyris.github.io/SoniqBoom/manual/index.html">user guide</a>
  &nbsp;·&nbsp; <a href="https://sfcyris.github.io/SoniqBoom/manual/use-cases.html">use cases</a>
</p>

---

## What is SoniqBoom?

A free music server you run at home and play from any browser on your network.

- **Plays your whole library:** FLAC, ALAC, MP3, DSD and the rest, plus SID, tracker modules, Amiga, console chip music, AdLib and MIDI.
- **Takes tunes apart:** mute or solo voices, and save stems, MIDI or a Logic Pro project.
- **Private:** no cloud, no account, no telemetry.
- **Runs on** macOS and Linux, or in Docker (Raspberry Pi, home server, Windows).

<p align="center">
  <img src="images/demo-player.gif" alt="SoniqBoom in action in the Retro hi-fi style — browsing and playing a music library in the browser" width="820">
</p>

---

## Install (macOS / Linux)

```bash
curl -LO https://github.com/SFCyris/SoniqBoom/releases/latest/download/soniqboom-latest.zip
unzip soniqboom-latest.zip && cd soniqboom-*/
bash install.sh     # installs Python, ffmpeg and the retro players; asks for your admin login
                    # (or create it later in the browser with the setup code from the log)
bash run.sh         # starts the server
```

- Open **<http://localhost:8080>** and sign in.
- `install.sh` may ask for your computer password to install packages.
- It also offers the **online collections** (Modland, HVSC, Aminet, scene.org) and the **scene information** (HVSC song lengths, Modland checksums, UADE song database, Demozoo; about 250 MB). Press Enter for yes. Run without a terminal, a new install adds both without asking; `--no-collections --no-scene-info` leaves them out.
- Bare Linux box? Install `curl unzip git` first.
- Re-running `bash install.sh` is safe: it adds what's missing. libopenmpt, uade, sc68, AdPlug, FluidSynth, lhasa and libgme get the Docker image's versions (Linux: built from source, else the distribution's package, where there is one, with a warning; macOS: an older Homebrew package is upgraded).
- **Update:** gear → About → **Upgrade** (ZIP and git installs; services and modified clones update by hand). It checks the release's SHA-256 and rolls back by itself if the new version doesn't start.

## Docker

```bash
docker run -d --name soniqboom \
  -p 8080:8080 \
  -v /path/to/your/music:/music:ro \
  -v soniqboom-data:/data \
  --restart unless-stopped \
  --stop-timeout 90 \
  ghcr.io/sfcyris/soniqboom:latest

# create the admin login (it asks for a name and a password):
# until an administrator exists, SoniqBoom refuses everything but its first-run page
docker exec -it soniqboom soniqboom-setadm --setup-admin
```

- Open **<http://localhost:8080>** and sign in. Or skip the last command: the first page then creates the administrator with the one-time setup code from `docker logs soniqboom 2>&1 | grep "First-run setup code"`.
- Multi-arch image (x86-64 and ARM64). Tags: `latest`, `<major>.<minor>`, `<major>.<minor>.<patch>`.
- Everything that must persist lives on `/data`.
- First start switches on the online collections and downloads the scene information, SoundFonts and game-title lists. Opt out with `-e SONIQBOOM_COLLECTIONS=no`, `-e SONIQBOOM_SCENE_INFO=no`, `-e SONIQBOOM_SOUNDFONTS=no` or `-e SONIQBOOM_GAME_TITLES=no`.
- **Update:** `docker pull`, then re-create the container with the same command. With [Watchtower](DEPLOY.md#updating-to-a-newer-version) in your compose file, gear → About upgrades in one click.
- Compose, HTTPS, backups and every option: **[DEPLOY.md](DEPLOY.md)**.

## First steps

1. Sign in with the admin login you created.
2. Gear icon → add a music folder: local, or an **FTP / SMB / WebDAV** share or web folder (no mounting).
3. Wait for the scan (about 2 minutes per 50,000 tracks).

The full guide is built in: **📖** in the header, or <http://localhost:8080/manual/>. Press **?** for keyboard shortcuts.

---

## Features

### Retro, first-class

- **Retro formats:** SID, 50+ tracker formats, ~175 Amiga players (UADE), AHX/HivelyTracker, Atari ST, ZX Spectrum, MSX, the PSF family, NSF/SPC/GBS/VGM, X68000 MDX, AdLib/OPL, game MIDI.
- **Correct metadata:** HVSC song lengths and STIL, Demozoo credits, module credits from the audacious-uade-tools song database, game names.
- **SID your way:** pick the 6581 or 8580 chip and the filter. Every subtune is listed.
- **Archives in place:** ZIP, LHA, `.d64` and `.adf` contents play without unpacking.
- **Online collections:** HVSC, Modland, Aminet and scene.org appear in the library. A tune downloads when you play it or open its Track Info.
- **Scene browsing:** by composer, group, party, platform or sound chip. Retro genres too (Game, Demo, Cracktro, Music Disk …).

### See it, take it apart

- **Per-channel VU meters** and a live pattern view.
- **Voices tab:** mute or solo the voices of SID, console chip, AdLib and tracker tunes (up to 64 channels), with a scope per voice.
- **Piano tab:** each SID voice's note and the chip's registers, with ½× and ¼× slow play.
- **Save audio and stems:** a lossless FLAC of the render, or a ZIP with a sample-aligned FLAC per voice.
- **MIDI and Logic Pro export** (most retro formats; the rest get one full-mix track): a track per voice cut at its notes, the notes as MIDI, and the tune's own instruments in Logic Samplers. Example projects are on the [v2.4.0 release](https://github.com/SFCyris/SoniqBoom/releases/tag/v2.4.0).

<p align="center">
  <img src="docs/manual/img/42-piano-retro.png" alt="Track Info's Piano tab in the Retro hi-fi style for Rob Hubbard's Monty on the Run playing at half speed: a keyboard with a marker on each voice's key, and the SID registers" width="58%">
  <img src="docs/manual/img/40-voices-mod-retro.png" alt="Track Info's Voices tab in the Retro hi-fi style for a 4-channel ProTracker module: a row per channel with its oscilloscope and M and S keys" width="39.5%">
  <br>
  <img src="images/demo-subsong.gif" alt="Track Info in the Retro hi-fi style: a SID tune's individually-addressable subsongs as numbered keys, and STIL commentary from HVSC" width="58%">
  <img src="images/demo-tracker.gif" alt="Track Info in the Retro hi-fi style: live per-channel LED level columns on a tracker module, with module metadata, the pattern grid and the decode signal path" width="39.5%">
</p>

### A complete music server

- **Fast:** the whole library is held in RAM for browsing and search.
- **Plays your files untouched:** MP3, FLAC, WAV, Ogg and Opus stream as they are, AAC and ALAC wherever the browser decodes them; the rest is converted.
- **Listening:** 10-band EQ, ReplayGain levelling, crossfade, smart playlists, Instant Mix radio, "more like this", synced lyrics.
- **Internet radio:** a curated scene station pack (SceneSat, Nectarine, SLAY Radio, Kohina …) plus the Radio Browser directory.
- **Everywhere:** phone and iPad page, OpenSubsonic API (Amperfy, Symfonium, DSub …), multi-room sync, AirPlay / Chromecast / DLNA casting *(Beta)*, a DLNA Media Server *(Beta)*.
- **Sharing:** share links with an embeddable player, and [channels](https://sfcyris.github.io/SoniqBoom/manual/use-cases.html#web-radio) (a playlist as a 24/7 radio stream).
- **Accounts:** roles, per-account library access, single sign-on (reverse proxy or OpenID Connect).
- **Library tools:** in-browser tag editing (Docker: mount the music without `:ro`), FTP/SMB/WebDAV shares without mounting, `.sbz` backups.
- **Two looks:** Modern and Retro hi-fi, which shows the tune on its floppy, tape or cartridge.

<p align="center">
  <img src="images/ui-modern.png" alt="The library in the Modern style, with the player bar playing a 22-channel tracker module and the Pulse level meter under the title" width="490">
  <img src="images/ui-retro.png" alt="The same view in the Retro hi-fi style, with the module on a 3½-inch floppy in the player bar's corner" width="490">
</p>

---

## Supported formats

| Family | Examples | Engine |
|---|---|---|
| Everyday | FLAC, ALAC, MP3, AAC, Ogg, Opus, WavPack, WAV, AIFF, DSD, Dolby/DTS | native / ffmpeg |
| C64 | SID, GoatTracker, C64 Sidplayer | sidplayfp (reSIDfp) |
| Trackers | MOD, XM, S3M, IT, MPTM, MED and 50+ more | libopenmpt, libxmp |
| Amiga | AHX, HivelyTracker, TFMX, Future Composer, Hippel … (~175 players) | uade, HivelyTracker |
| Atari ST | SNDH, YM, SC68 | psgplay, ST-Sound, sc68 |
| Consoles | NSF, SPC, GBS, VGM, KSS, HES, AY, SAP | libgme, zxtune, libkss |
| Console rips | PSF, PSF2, USF, GSF, 2SF, SSF, DSF | zxtune, Highly Theoretical |
| Other chips & trackers | Furnace, FamiTracker, DefleMask, ZX Spectrum trackers, MDX, S98, V2M, SunVox | Furnace, zxtune, portable_mdx, SunVox |
| AdLib / MIDI | IMF, ROL, CMF, RAD …; MIDI, XMIDI, HMI, DMX MUS | AdPlug; FluidSynth, OPL3 / OPN2 / MT-32 |

- Every format, extension and engine: **[docs/SUPPORTED-FORMATS.md](docs/SUPPORTED-FORMATS.md)**.
- The history behind them: **[docs/FORMATS.md](docs/FORMATS.md)**.

---

## Comparison

Snapshot from each project's own docs, September 2026.

| | **SoniqBoom** | Navidrome | Jellyfin | Plexamp | Music Assistant | Lyrion |
|---|:---:|:---:|:---:|:---:|:---:|:---:|
| Retro / tracker / chiptune formats | ✅ 40+ | ❌ | ❌ | ❌ | ❌ | ⚠ plugin (beta) |
| Everyday formats incl. DSD | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| Free, no paid tier | ✅ | ✅ | ✅ | 💰 Plex Pass | ✅ | ✅ |
| No account, no telemetry | ✅ | ✅ | ✅ | ❌ | ✅ | ✅ |
| Multi-room sync | ✅ browsers | ❌ | ⚠ SyncPlay | ❌ | ✅ via HA | ✅ Squeezebox |
| AirPlay · Chromecast · DLNA | ✅ *(Beta)* | ❌ | ⚠ partial | ✅ AirPlay · Chromecast | ✅ | ⚠ plugins |
| Subsonic / OpenSubsonic API | ✅ | ✅ | ❌ | ❌ | ❌ | ⚠ plugin |
| Internet radio directory | ✅ + scene pack | ⚠ manual | ❌ | ❌ | ✅ | ✅ plugin |
| Scene metadata (HVSC, Demozoo, module DB) | ✅ | ❌ | ❌ | ❌ | ❌ | ⚠ HVSC via plugin |
| Plays inside ZIP archives | ✅ | ❌ | ❌ | ❌ | ❌ | ❌ |
| Shares without mounting | ✅ FTP · SMB · WebDAV | ❌ | ❌ | ❌ | ✅ SMB · NFS · WebDAV | ❌ |
| Tag editing in the browser | ✅ writes files | ❌ | ⚠ DB only | ⚠ DB only | ❌ | ❌ |
| Graphic EQ in the web player | ✅ 10-band | ❌ | ❌ | 💰 | ❌ | ❌ |
| Per-channel VU · pattern view | ✅ | ❌ | ❌ | ❌ | ❌ | ❌ |
| Per-voice stems, MIDI, Logic export | ✅ | ❌ | ❌ | ❌ | ❌ | ❌ |

---

## Handy commands

Run from the SoniqBoom folder.

| Task | Command |
|---|---|
| Start / stop / restart | `bash run.sh` · `bash shutdown.sh` · `bash restart.sh` |
| Other port | `bash run.sh --port 9090`, or `"server": {"port": 9090}` in `SoniqBoom.conf` |
| Create / reset a login | `bash setup-admin.sh` (or `-user alice -passwd '…'`) |
| Disable an account | `bash setup-admin.sh -user bob -disable` |
| Rebuild the players | `bash install.sh --rebuild` |
| Install without collections / scene info | `bash install.sh --no-collections --no-scene-info` |
| Skip zxtune (no PSF family, S98, V2M, Spectrum trackers, MED 2–4, some VGM) | `bash install.sh --slim` |
| Online collections on / off | `.venv/bin/soniqboom collections add` · `… collections remove aminet` |
| Scene information on / off | `.venv/bin/soniqboom scene-info add` · `… scene-info remove demozoo` |
| Services (Subsonic, multi-room, casting, sharing …) | `.venv/bin/soniqboom services list` · `… services enable dlna_server`, then `bash restart.sh` |
| Back up / restore | `.venv/bin/soniqboom export backup.sbz` · `… import backup.sbz` (server stopped), or gear → **Storage & backup → Backup** |
| Server log | gear → **Log**, or `log/soniqboom.log` in the data folder |

---

## Configuration

Most settings are in Settings (the gear icon); the search field at the top of its page list finds any of them. The config file is created on first run:

| Platform | `SoniqBoom.conf` |
|---|---|
| macOS | `~/Library/Application Support/SoniqBoom/` |
| Linux | `${XDG_DATA_HOME:-~/.local/share}/soniqboom/` |
| Docker | `/data/soniqboom/` |

- Most settings can also be given as `SONIQBOOM_<NAME>` environment variables, which win over the file.
- `SONIQBOOM_OFFLINE=1`: the server makes no requests to internet hosts.
- Native installs also read `~/.soniqboom.env`. `SONIQBOOM_HOST` / `SONIQBOOM_PORT` (or `soniqboom --host … --port …`) set the address.
- `SONIQBOOM_DATA_DIR`, `SONIQBOOM_CONF`, CORS, frame ancestors, last.fm keys and the rest: **[DEPLOY.md → Configuration](DEPLOY.md#configuration)**.

## Requirements

- x86-64 or ARM64: Raspberry Pi 4/5, Apple Silicon, Intel/AMD.
- Native install: Python 3.11+ (`install.sh` sets it up on macOS).
- About 125 MB idle with an empty library. The index lives in RAM, so memory grows with the library. The Modland catalogue adds about 1 GB.
- Docker image: about 400 MB to pull, 1.3 GB on disk.

---

## Contributing

- **A format that won't play?** Open an [issue](https://github.com/SFCyris/SoniqBoom/issues) with a sample file.
- Ideas go in [Discussions](https://github.com/SFCyris/SoniqBoom/discussions).

## License

- **AGPL-3.0-or-later**: see [LICENSE](LICENSE). Run, study, modify and share freely. If you distribute a modified version, or run one as a network service, you must publish its source under the same licence.
- Commercial licensing is available on request: scyris (at) outlook.com.
- For music you own or have the right to use; you are responsible for complying with copyright law.
- Third-party components, data sources and the online services SoniqBoom contacts: **[THIRD-PARTY-LICENSES.md](THIRD-PARTY-LICENSES.md)**.

<p align="center"><sub>Copyright &copy; 2026 S.F. Cyris</sub></p>
