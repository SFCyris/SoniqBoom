<p align="center">
  <img src="images/logo-banner.png" alt="SoniqBoom" width="600">
</p>

<p align="center"><strong>The self-hosted music server that actually plays the formats every other server forgot.</strong></p>

<p align="center">
  SID &bull; MOD &bull; XM &bull; IT &bull; AHX &bull; HivelyTracker &bull; NSF &bull; SPC &bull; VGM &bull; MIDI<br>
  &mdash; plus FLAC, DSD, and every modern codec, rendered with the same obsessive care.
</p>

<p align="center">
  Self-hosted &bull; Browser-based &bull; Zero cloud &bull; Zero telemetry &bull; AGPL-3.0
</p>

<p align="center">
  <a href="https://github.com/SFCyris/SoniqBoom/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0--or--later-blue.svg" alt="License: AGPL-3.0-or-later"></a>
  <a href="https://github.com/SFCyris/SoniqBoom/releases/latest"><img src="https://img.shields.io/github/v/release/SFCyris/SoniqBoom?include_prereleases&sort=semver" alt="Latest release"></a>
  <a href="https://github.com/SFCyris/SoniqBoom/pkgs/container/soniqboom"><img src="https://img.shields.io/badge/ghcr.io-soniqboom-2496ED?logo=docker&logoColor=white" alt="Docker image on GHCR"></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.11%2B-blue.svg" alt="Python 3.11+"></a>
</p>

<p align="center">
  <strong><a href="https://github.com/SFCyris/SoniqBoom/releases/latest/download/soniqboom-latest.zip">⬇&nbsp; Download the latest release</a></strong>
  &nbsp;·&nbsp; <a href="https://github.com/SFCyris/SoniqBoom/releases/latest">release notes</a>
</p>

---

## What is SoniqBoom?

**SoniqBoom is a free music server you run on your own computer.**

Install it on a **Mac or Linux** machine, point it at your music folders, and listen from any web browser on your network — phone, laptop, tablet, anything.

It plays your everyday files (FLAC, MP3, ALAC, and the rest) **and** the retro formats most servers can't: SID, MOD, chiptunes, AdLib, dozens more. No cloud, no account, no tracking — it all stays on your machine.

<p align="center">
  <img src="images/demo-player.gif" alt="SoniqBoom in action in the Retro hi-fi style — browsing and playing a music library in the browser" width="820">
</p>
<p align="center"><sub>Your whole library, in the browser — browse the folders, play, open Track Info (with a SID's Piano) and a playlist, with a live now-playing bar — the music's medium in its corner (shown in the Retro hi-fi style).</sub></p>

---

## Install &amp; run it

The steps are **identical on macOS and Linux**. Three commands: download, install, run.

> **On Windows, or want to run it in a container** (Raspberry Pi, a home server)? This native installer is macOS/Linux only — use the Docker guide instead → **[DEPLOY.md](DEPLOY.md)**.

> **Before you start:** open the **Terminal** app. Copy the block below, paste it in, and press Enter. That's the whole install.

```bash
# 1 — Download and unpack
curl -LO https://github.com/SFCyris/SoniqBoom/releases/latest/download/soniqboom-latest.zip
unzip soniqboom-latest.zip
cd soniqboom-*/        # opens the folder you just unzipped

# 2 — Install everything (same command on macOS and Linux)
bash install.sh

# 3 — Start it
bash run.sh
```

Then open **<http://localhost:8080>** in any browser. That's it. 🎉

> Macs and most Linux desktops already include `curl` and `unzip`; on Linux the installer also needs `git`. On a bare-bones Linux box that's missing them, install them once first — e.g. `sudo apt install -y curl unzip git` (or `dnf` / `pacman` / `zypper`).

**What each step does:**

1. **Download** — grabs the latest release and unzips it.
2. **`bash install.sh`** — installs Python, ffmpeg, and the retro-format players for you (Homebrew on macOS; apt / dnf / pacman / zypper on Linux). On a fresh machine it may ask for your **computer password** so it can install those. On an interactive terminal it then **asks you to create your admin login** — pick a username and a password; this is the account you'll sign in with. (If it doesn't prompt — it runs without a terminal — `bash run.sh` asks when it is started from a terminal, or create the login with `bash setup-admin.sh`. Until the first account exists, the web page only shows how to create it, and the server doesn't check sign-ins, so create it right away.) It then asks, once (an update too), whether to add the **online collections** (Modland, HVSC, Aminet, scene.org — the Modland catalogue needs about 1 GB more memory) and set up the **scene information** (HVSC song lengths, the Modland checksum list, the UADE song database, Demozoo — about 250 MB) — press Enter for yes; without a terminal a new install gets both and an update nothing. What is already there is mentioned, not asked about and left as is, here and with `collections add` / `scene-info add`: a collection that is on, or that your library already holds as a root folder — a network share of its site or a mirror, or a folder named after it (Aminet, Modland, HVSC or C64Music, scene.org) — and scene information already downloaded (or, for HVSC, already coming from your HVSC folder or the HVSC collection). To add such a collection anyway, switch it on under gear → **Collections** (for a share of Modland's own `/pub/modules`, remove that share first).
3. **`bash run.sh`** — starts the server in the background and prints the address to open. (If port 8080 is already in use, run `bash run.sh --port 9090` to pick another.) On a Mac it also puts a 🔊 icon in the menu bar to open, start, restart or stop SoniqBoom and show its settings and status; quitting the icon leaves the server running.

> *Prefer git?* `git clone https://github.com/SFCyris/SoniqBoom.git && cd SoniqBoom`, then run steps 2 and 3.

If anything looks missing afterwards, just **re-run `bash install.sh`** — it's safe to run as many times as you like: it adds what's missing and updates the players whose pinned version changed.

**Updating:** when a new release is out, admins see it under gear → **System → About** (and in a notice, once per release). On a ZIP or `git clone` install, **Upgrade to x.y.z** there downloads the release, checks its SHA-256 checksum, keeps your `.venv`, SoundFonts, plugins and the files you added to the folder, updates the packages and restarts; the previous version stays as `<folder>.previous` (a clone: the previous commit and `.venv.previous`) and comes back by itself if the new one doesn't start. If the new one had converted the library database before it failed, the database from before comes back too (from the backup the conversion made under `backups/` in the data folder; the converted files are kept beside it in a `db-v…-failed-<date-time>` folder, never deleted). A server run as a systemd or launchd service (its steps stop and reload the service), or a clone with local changes or off `main` and the release tags, is updated by hand. A release that needs new system packages or players says to run `bash install.sh` afterwards. **Update by hand** in the same place shows the commands. The daily check asks GitHub only for the latest release; *Check for updates daily* there turns it off.

---

## Run it with Docker

Prefer a container — a Raspberry Pi, a home server, or Windows via Docker Desktop? A prebuilt multi-arch image (Intel/AMD **and** ARM) is published on GHCR, so there's nothing to build.

```bash
# 1 — Start it.  The named volume keeps your library index, user accounts,
#     settings, SoundFonts, saved share passwords and last.fm / ListenBrainz
#     logins, and logs when the container is re-created; swap
#     /path/to/your/music for your library (or drop that -v line to start
#     empty and add folders later from the UI).  Drop the :ro if you want
#     to edit tags or save fetched lyrics into your files from the browser.
docker run -d --name soniqboom \
  -p 8080:8080 \
  -v /path/to/your/music:/music:ro \
  -v soniqboom-data:/data \
  --restart unless-stopped \
  --stop-timeout 90 \
  ghcr.io/sfcyris/soniqboom:latest

# 2 — Create your admin login (any username + a password) right away: until
#     the first account exists, the web page only shows how to create it,
#     and the server doesn't check sign-ins.
#     New users are admins by default; the change goes live with no restart.
docker exec soniqboom soniqboom-setadm -user me -passwd 'change-this-password'

# 3 — Log in.
#     Open  http://localhost:8080  and sign in with:  me  /  change-this-password
```

Once you're in, click the **gear icon** (top-right) and add a library folder — `/music` if you mounted it above, or any local / FTP / SMB / WebDAV path or web folder. Internet **Radio** plays right away with no library at all.

A new container (an empty `soniqboom-data` volume) also switches on the online collections (Modland, HVSC, Aminet, scene.org — the Modland catalogue needs about 1 GB more memory) and downloads the scene information (HVSC song lengths, the Modland checksum list, the UADE song database, Demozoo — about 250 MB), the SoundFonts for MIDI the server can fetch (GeneralUser GS, MuseScore General, TimGM6mb; FluidR3 GM is in the image) and the TOSEC and Redump game-title lists on its first start — the things SoniqBoom can't include. `-e SONIQBOOM_SOUNDFONTS=no` / `-e SONIQBOOM_GAME_TITLES=no` leave those out. Add `-e SONIQBOOM_COLLECTIONS=no` and/or `-e SONIQBOOM_SCENE_INFO=no` to the `docker run` command to leave them out, or name some (`-e SONIQBOOM_COLLECTIONS=hvsc,aminet`). A value other than yes, no or a list of those names adds nothing. Later, `docker exec soniqboom soniqboom collections add`, `… scene-info add`, `… soundfonts add` and `… game-titles add` add them (all, or the ones named; `… list` shows the names), and `… collections remove <name>` (likewise `scene-info`, `soundfonts`, `game-titles`) takes them out again.

**Updating:** (or one click under gear → System → About, with [Watchtower](DEPLOY.md#updating-to-a-newer-version) added to your compose file)

```bash
docker pull ghcr.io/sfcyris/soniqboom:latest
docker stop soniqboom
docker rm soniqboom
```

then the same `docker run` command as before. Everything on `/data` is kept — the library index (so there is no full rescan), user accounts, settings and SoundFonts. A container from an image before 1.14.0 kept its settings, and the SoundFonts added in it, inside the container, so after the first update to 1.14.0 or later, settings (shares, services, sign-up and password rules, renderer settings, the *Re-apply automatically* switches) need to be set once more; from then on they're kept. SoundFonts added in such a container go with it: to keep them, copy them out before `docker rm soniqboom` (`docker cp soniqboom:/app/soundfonts ./old-soundfonts`), then add them again under gear → Renderers → Soundfonts (**↑ Upload .sf2/.sf3**). The last.fm / ListenBrainz logins saved in such a container can't be read by the new one either: enter them again under gear → System → My Account (admin accounts only — other accounts can't set them in the web app). Each release is also published under its version number (`:<major>.<minor>.<patch>`), and `:<major>.<minor>` follows the newest release of that series.

**Restoring a backup** made with **Export .sbz** (from the folder holding the `.sbz` file — **Export .sbz** names it `soniqboom-YYYY-MM-DD.sbz`):

```bash
docker stop soniqboom
docker run --rm -v soniqboom-data:/data -v "$PWD":/backup:ro ghcr.io/sfcyris/soniqboom:latest soniqboom import /backup/soniqboom-2026-10-01.sbz
docker start soniqboom
```

Use your file's name in the second command. The import replaces the library index; changes made since the export are lost. `soniqboom import` refuses to run while the server is using `/data` — stop it first. You can also restore from the browser: **↑ Import .sbz** under gear → Backup replaces the library index of the running server the same way.

Using **Docker Compose** instead, or want automatic HTTPS? See the full guide → **[DEPLOY.md](DEPLOY.md)**.

---

## First-time setup

1. **Sign in.** Open <http://localhost:8080> and log in with the admin username and password you created during install.
2. **Add your music.** Click the **gear icon** (top-right) to open the admin panel, enter a folder path, and click **+ Add**. Local folders work, and so do **FTP, SMB, and WebDAV** shares and **web folders** (a folder a web server lists) — switch to **Network Share** and click **+ Connect**; no mounting required.
3. **Wait for the scan** (about 2 minutes per 50,000 tracks), then close the panel. Your library is ready.

The full user guide is built in: click **📖** in the header (or open <http://localhost:8080/manual/>), and press the **?** key for the keyboard shortcuts (the **?** button in the header opens the welcome guide).

---

## Handy commands

Run these from inside the SoniqBoom folder:

| You want to… | Command |
|--------------|---------|
| **Start the server** | `bash startup.sh` (same as `bash run.sh`) |
| **Change the port** (default is 8080) | `"server": {"port": 9090}` in `SoniqBoom.conf` (the scripts follow it), or `bash run.sh --port 9090` for one start |
| **Stop the server** | `bash shutdown.sh` |
| **Restart the server** | `bash restart.sh` (add `--port 9090` if you started it with one) — browsers and Subsonic apps stay signed in |
| **Rebuild the retro-format players** | `bash install.sh --rebuild` |
| **Delete the built-from-source players** | `bash install.sh --clean` |
| **Skip installing zxtune** (built from source on macOS, downloaded on Linux; the PSF family, S98 and V2M files, the ZX Spectrum tracker modules, MED 2–4 modules and VGM files using chips libgme lacks won't play) | `bash install.sh --slim` |
| **Install without** the online collections / the scene information (not asked) | `bash install.sh --no-collections --no-scene-info` |
| **Add the online collections** (all, or name some: `modland hvsc aminet sceneorg`) | `.venv/bin/soniqboom collections add` |
| **Add the scene information** (all, or name some: `hvsc modland songdb demozoo`) | `.venv/bin/soniqboom scene-info add` |
| **Switch an online collection off** (name one or more, or `all`) | `.venv/bin/soniqboom collections remove aminet` |
| **Remove scene information** — withdraw what it filled in, stop applying it, delete its download (name one or more, or `all`; details in DEPLOY.md → Handy commands) | `.venv/bin/soniqboom scene-info remove demozoo` |
| **Create your first admin login** | `bash setup-admin.sh` (once an admin exists, it names that account and shows how to reset it) |
| Create a login or reset its password non-interactively | `bash setup-admin.sh -user alice -passwd 'your-password'` |
| Disable (or re-enable) an account | `bash setup-admin.sh -user bob -disable` (or `-enable`) |
| Switch Subsonic, multi-room, casting *(Beta)*, the DLNA Media Server *(Beta)*, public share links or channels on or off | `.venv/bin/soniqboom services list`, then e.g. `.venv/bin/soniqboom services enable dlna_server` (or `disable`) and `bash restart.sh` — `sharing` and `channels` apply without a restart |
| Re-download the bundled ffmpeg | `.venv/bin/soniqboom fetch-ffmpeg --force`, then `bash restart.sh` |
| Back up the library index, ratings, and every account's playlists, play history and radio Favorites | gear → **Backup** → **Export .sbz**, or `.venv/bin/soniqboom export backup.sbz` (it only reads, so the server can keep running) — the settings file, user accounts, share links, and Subsonic apps' stars, bookmarks and play queues aren't included |
| Restore that backup | `bash shutdown.sh`, then `.venv/bin/soniqboom import backup.sbz`, then `bash run.sh` — the import replaces the library index (changes made since the export are lost); or use **↑ Import .sbz** under gear → **Backup** while the server runs |
| Read the server log | gear → **Log**, or `log/soniqboom.log` in the data folder (the folder shown under [Configuration](#configuration); `/data` in Docker) — how much is logged is set under gear → System → Settings → Logging |

More details — user names, passwords, roles and sign-ins, the players `install.sh` sets up and its options — are in the [user guide](docs/manual/index.html) (**📖** in the header): see *Install & first run* and *Manage your library & users*.

---

## Retro formats, first-class

SoniqBoom treats **demoscene, chiptune, and tracker formats as first-class citizens** — rendered on the fly, tagged with *real* scene metadata, visualized channel by channel, and streamed to any browser — with casting to Chromecast, AirPlay, and DLNA receivers in Beta.

Then, once you're hooked, you'll notice it's *also* a ruthlessly fast, fully-featured modern music server.

<p align="center">
  <img src="images/ui-main.png" alt="SoniqBoom main library view in the Retro hi-fi style" width="800">
</p>

---

## Every format the others gave up on

**🎮 Chiptune & console** — SID, GoatTracker and C64 Sidplayer (C64), NSF / NSFe and FamiTracker (NES), DefleMask (Genesis, Game Boy and other consoles), SPC (SNES), GBS (Game Boy), VGM / VGZ (Sega & arcade), AY (ZX Spectrum / Amstrad), KSS and MGSDRV (MSX), SAP (Atari), GYM, HES, S98 (PC-98 / X68000 FM), MDX (X68000), Farbrausch V2 (V2M), SunVox, Sawteeth.

**🎹 Tracker / module** — ProTracker (MOD), FastTracker 2 (XM), Impulse Tracker (IT), ScreamTracker 2 & 3 (STM / S3M), OctaMED, MultiTracker, DigiBooster Pro, Composer 669, UltraTracker, Oktalyzer, Imago Orpheus, Farandole, General DigiMusic, SoundFX, Grave Composer, DSIK, Face The Music, Archimedes Tracker, Funktracker… over fifty module formats in all, with the packed Amiga modules.

**🕹️ Amiga heritage** — AHX *and* HivelyTracker (`.hvl`), the latter via a **bundled HivelyTracker engine** (prebuilt in the Docker image, compiled on first play on a native install). AHX tunes stop where the song ends instead of looping on, whenever the same bundled HivelyTracker engine finds that end. We render the unrenderable.

**🟥 AdLib / OPL2 FM** — the sound of DOS gaming: id Software / Apogee **IMF** (Wolfenstein 3D, Commander Keen, Duke Nukem), plus ROL, CMF, D00, RAD, LucasArts LAA, Sierra SCI, DOSBox DRO, HSC, RIX… rendered through **AdPlug**. (`.imf` files are detected automatically: Imago Orpheus modules play via the tracker engine, id Software IMF via the OPL synth.)

**🎼 MIDI** — synthesized with swappable SoundFonts, plus a one-click SoundFont marketplace. The Docker image includes a General-MIDI SoundFont; on a native install, add one under gear → **Renderers → Soundfonts** (download from the list or upload your own `.sf2` / `.sf3`) before MIDI plays. DOS game music — XMIDI, Doom's MUS, HMI — plays on an emulated OPL3 with the instrument bank of the game's sound library, and under gear → **Renderers → MIDI synths** any MIDI song can play on OPL3 or OPN2 FM, or on a Roland MT-32: enter the folder holding your own MT-32 ROMs there (SoniqBoom includes none).

**…and the everyday stuff, of course** — FLAC, ALAC, MP3, AAC, Ogg Vorbis, Opus, WavPack, Musepack, WAV, AIFF, 1-bit **DSD** (DSF / DFF / WSD), and Dolby Digital / Digital Plus, DTS and Dolby TrueHD surround streams. ZIP and Amiga LHA/LZH archives are scanned *inside the archive* (a ZIP inside a ZIP too), as are C64 `.d64`/`.d71`/`.d81` and Amiga `.adf` disk images, so your `modarchive_2007.zip` hoard simply works — no unpacking.

> Forty-plus retro formats. One unified render pipeline. Zero "unsupported file" dead ends.

---

## We don't just play them. We understand them.

SoniqBoom speaks the culture:

- **🎚️ Per-channel VU meters for modules and chip tunes.** Watch every channel of a module — up to 32 — dance in real time, right in the browser, and follow the notes in Track Info's live pattern view. Your `.it` files have never looked like this. C64 SID tunes get a three-voice meter, Amiga player formats (AHX included) a per-voice one, and console chiptunes (NSF, SPC, GBS, VGM and the rest libgme plays) and AdLib / OPL tunes a meter per chip voice or FM channel, named (for tunes up to 10, 7 and 15 minutes long respectively); other chip formats show a spectrum. For SID, console chiptunes, AdLib / OPL and tracker modules (MOD, XM, S3M, IT, MPTM and the rest libopenmpt plays, 64-channel modules included, up to 30 minutes long), Track Info's **Voices** tab shows each voice's oscilloscope and mutes or solos voices while the tune plays — the tune is rendered again without them, picking up where it plays, and the saved render never changes.
- **💾 Save audio and stems.** Save any tune the server renders — SID, modules, Amiga, console chiptunes, AdLib, MIDI and the other retro formats — as the server renders it for you: **Save audio** in Track Info or a track's right-click menu makes a lossless FLAC of the server's render (same engine, chip model, length, loops and fade, render gain and your stereo width, the tune you picked of several), named *Artist - Title*. On the **Voices** tab, save one voice on its own, or a ZIP of the full mix and a FLAC per voice — for a tracker module per channel, or per instrument heard — named after it (a voice or channel silent all through the tune is left out, and *About these files* names it), each rendered by the same engine and exactly as long as the mix, so they line up sample for sample in an audio editor, with the tune's source file and a short *About these files* text (engine, settings, what each file is) beside them — and for a tracker module (MOD, S3M, XM, IT, MPTM) a *Samples* folder with each of its samples decoded from the module, a WAV per sample with its rate and loop points, and a list of their names; a tracker module's instruments can also be saved one at a time. **Audio and source (ZIP)** (Track Info's ▾ beside Save audio, or the right-click menu; every account that can play the tune) adds the tune's own files — with the companion files it needs to play, such as the other half of a two-file Amiga module or a PSF rip's library files — and *About these files*. Select up to 50 tunes and **Save audio (ZIP)** saves their FLACs in one ZIP. The server makes them in the background, with progress, Cancel and Download again, and keeps the stems it made in the conversion cache, so saving the same stem again is quick. **Logic Pro project (ZIP)** (the Voices tab, Track Info's ▾ or the right-click menu) saves the tune as Logic Pro projects for Logic Pro 12 and later: tracker modules, SID and GoatTracker tunes, AdLib and KLM tunes, ZX Spectrum AY and TurboSound modules, SAM Coupé E-Tracker modules and Atari ST YM and SC68 files, S98 logs, X68000 MDX and MSX MGSDRV songs, FamiTracker and DefleMask modules, the Amiga formats uade plays, Dreamcast DSF and Saturn SSF rips, Nintendo DS rips with the DS sound library, PlayStation rips with Sony's sequence formats, Game Boy Advance rips of Nintendo's standard sound engine, SunVox projects, HivelyTracker and the modules libxmp plays get two — *Notes*, a track per voice or channel cut at the notes, a region for every note from the voice's own render, with the notes as MIDI tracks; and *Instruments*, the MIDI tracks alone with a Logic Sampler and the tune's own instrument loaded on each, so it plays the tune from its notes (a tune with more than 64 MIDI tracks gets several). Game MIDI songs (XMIDI, HMI, HMP, GMF, DMX MUS), Standard MIDI files and V2M songs get the same two: *Notes* with an audio track per part, played alone by the same synth and cut at its notes, and the notes as MIDI tracks, plus *Instruments*; Mega Drive / Master System VGM files, and VGM files of the X68000 and the other chips zxtune123 plays, the same two with their notes read from the file's register writes; other console chiptunes, Pro Tracker 3 and SNDH tunes the same two projects with their notes read from each voice's own sound; any other rendered tune one track of the full mix. For a tune with a Voices tab, each voice or channel as one whole file is that tab's stems ZIP. A quiet tune is raised to near full scale, its tracks and full mix by the same amount. The export notice shows a progress bar. **MIDI file** saves a tracker module's notes alone, with its tempo and order markers. A game MIDI song is saved as a MIDI file too — a **General MIDI file** for DMX MUS, HMI and HMP songs, whose instrument numbers are General MIDI's. The project's ZIP also holds the tune's source file, and its *About these files* names the public collection the tune comes from (HVSC, Modland, Aminet, scene.org) and what the scene databases on the server know of it. Two example exports to open in Logic Pro are attached to the 2.4.0 release: [Jason Page – Uridium 2 loader](https://github.com/SFCyris/SoniqBoom/releases/download/v2.4.0/Logic-Pro-example-Jason-Page-Uridium-2-loader.zip) (an Amiga tune uade plays) and [Wayfinder – fr-014 garbage collection](https://github.com/SFCyris/SoniqBoom/releases/download/v2.4.0/Logic-Pro-example-Wayfinder-fr-014-garbage-collection.zip) (a V2M song).
- **🔬 Watch a SID play.** Track Info's **Piano** tab shows the note each voice of a C64 SID tune plays, on a keyboard per chip (2SID and 3SID tunes too), and the chip's registers — frequency and note, pulse width, waveform bits, ADSR, filter and volume — in step with the music, from the browser's copy of the server's SID engine on the same chip models. **Slow play** plays the tune at ½ or ¼ speed so the notes can be followed: tempo and pitch go down together, the tune's own sound slowed — or, with *Keep pitch*, time-stretched by the browser to keep the notes' pitch (not the original sound).
- **🧬 Real SID metadata from HVSC.** Per-tune song lengths straight from `Songlengths.md5` — so your SID tunes show *correct* durations instead of a flat three-minute guess — plus **STIL** credits for the tunes in your HVSC copy. Under gear → **Renderers → HVSC SID database**, choose **Download from the internet** (checked weekly), or point SoniqBoom at your HVSC `DOCUMENTS` folder — or let a scan of your SIDs find it further up the folder tree.
- **🔁 Amiga-accurate modules, headphone-friendly stereo and endless loops.** ProTracker and the other Amiga modules render through libopenmpt's Amiga (Paula) resampler with the A500 or A1200 filter; a stereo width setting (with a 60 % headphone preset, per browser or for Subsonic, DLNA and casting) takes the edge off hard-panned tunes while they play; 2SID and 3SID tunes play in stereo; loop counts and fade-outs for modules, console tunes and SIDs; and Repeat One plays a looping tune on through its own loop without a gap — under gear → **Renderers → Amiga, stereo & endings**.
- **🎛️ SID fidelity, your call.** Choose the chip (follow the tune, MOS 6581 or MOS 8580, optionally forced over the tune's own choice), filter emulation and filter curve, and 8580 digiboost under gear → **Renderers → SID fidelity** — the next play of each tune uses the new sound, no restart. Track Info shows the chip each tune was written for (from its header).
- **🎼 Module credits from the audacious-uade-tools song database.** Download it once under **gear → Metadata** and your Amiga and tracker modules get their artist, game or demo, publisher, release year and, for many, their song length — matched by checksum against about 380,000 modules compiled from some 400 scene sources ([audacious-uade-tools](https://github.com/mvtiaine/audacious-uade-tools) by Matti Tiainen, licensed [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)).
- **🎮 Game names from archive names.** An Amiga TFMX tune inside `Turrican.lha` or an SPC rip inside `Super_Mario_World.zip` gets its game from the archive's name when that name is a known game of the tune's platform, checked against the included title lists of Wikidata, No-Intro, the MAME software lists and ZXDB and, on request, TOSEC and Redump (their downloads are kept: a removed list is added again without downloading, TOSEC is downloaded again only for a newer release, and an Update rebuilds a Redump list only when its contents changed). How a retro track's game is chosen — a game you type (or an album you set on a retro track) always wins; otherwise the first of these that names one:
  1. **The file itself** — the game in an SPC, NSF/NSFe, GBS, VGM/VGZ or PSF-family header, or a GAME tag
  2. **Modland** — the game folder of the tune's exact Modland match
  3. **Demozoo** — the game the tune is the soundtrack of, when composer, title and game name match
  4. **The song database** (audacious-uade-tools) — the game of an exact checksum match
  5. **A Modland file name** such as `gold of the aztecs-intro` (spelled as the title lists spell the game), while *Guess game from Modland file names* is on
  6. **The archive's name**, when it is a known game of the track's platform, while *Game from archive names* is on
  7. **The folder or archive name**, while *Album from folder name for retro formats* is on

  The names the other sources give become the game's other names (Track Info's *also* line; `game:` search finds any of them).
- **🏷️ Retro genres.** Chip tunes and modules with no genre tag are listed under what SoniqBoom knows about them: **Game**, **Demo**, **Cracktro**, **Music Disk**, **Diskmag** or **Scene** — from the track's game, console-rip formats, Demozoo (the production released the same year that uses the tune, and the party competition the tune entered), the composer's Demozoo group, HVSC's `GAMES` / `DEMOS` folders and folders named `games`, `demos`, `cracktros`, `musicdisks` … — plus its platform: **SID**, **Amiga**, **Atari ST**, **NES**, **Game Boy**, **AdLib**, **MIDI** and more. With *Game and group names as genres* (on by default) the game, scene group and party are genres too, so Subsonic apps can browse a game's or a group's tunes. A genre in the file's own tags (other than the format words SoniqBoom adds, such as *Chiptune* or *C64*), or one you type, replaces them.
- **🛰️ The Library Galaxy.** Your entire collection rendered as a drifting star field, every format its own glowing constellation, sized by how much of it you own — or flip to a sortable, searchable list and browse by format family (trackers, chiptune, lossless, lossy, other). Click a format to list its tracks.
- **🔌 Live signal-chain visualization.** See the decode path of the playing track — `HVL → hvl2wav → PCM → ReplayGain → WebAudio` — laid out and lit up in Track Info, with the engine that plays it named for every track the server renders — SID, MIDI, tracker modules, AHX and HivelyTracker, Amiga, console and the other retro formats — and for DSD. Nerdy and weirdly mesmerizing.
- **🗂️ Multi-subtune aware.** SID, SNDH, SC68, Amiga player-format (UADE, other than `.ahx` files), tracker modules with several subsongs, GoatTracker songs with several subtunes, FamiTracker modules with several tracks and NSF / NSFe / GBS / AY / SAP / HES / KSS files with multiple tunes are addressed individually, not flattened into one — pick any tune in Track Info or in the phone's Now Playing, and Subsonic apps list each tune as its own song (up to 60 per file). HES and KSS files, which don't say how many tunes they hold, get their tune list the first time one is played or its Track Info is opened. Desktop track lists and search results show a multi-tune file's count as a badge (`5 tunes`). Playing the file itself starts at its default tune: the start song it names, or for Amiga player formats (played by UADE), console rips and SC68 disks the first tune that isn't empty.
- **📼 Bundled HivelyTracker and ST-Sound engines.** `.hvl` modules and Atari ST `.ym` files need no extra package — the engines ship with SoniqBoom, prebuilt in the Docker image and compiled on first play on a native install (with the machine's C / C++ compiler).
- **🧑‍🎤 Scene credits in Track Info.** For SID, tracker, Amiga, Atari ST and PSF tracks, and the other one-tune formats SoniqBoom renders (MDX, SunVox, GoatTracker, FamiTracker …) — not console chiptunes, AdLib or MIDI — a **Scene** tab shows the composer's [Demozoo](https://demozoo.org) profile — real name, groups, aliases — the release the tune belongs to with its party placings, and more by the same composer.
- **🩺 Report broken tunes, skip the short ones.** Users with edit rights can mark a track *Glitched* or *Broken* from Track Info (with an optional note), the right-click menu or the phone. The report records who, when and which renderer version played it, covers identical copies, and a broken track is passed by when a list plays through (a click still plays it). **Skip short tunes** (gear → System → Settings) passes by retro tunes known to be shorter than 5, 10, 20 or 30 seconds — sound effects and jingles — while a tune you pick still plays. An Atari ST `.ym` file no engine can decode is flagged *corrupt* at scan and passed by too, a track whose player refuses it the same way twice (an Amiga module on which uade stops with "score crashed") is marked *can't play* with the reason and passed by — the mark is lifted when the player or SoniqBoom is updated — and a render that comes out silent is never played. Tracks marked *can't play*, *corrupt* or *Broken* are listed with their badge — or hidden from searches, track lists and their counts while playlists, the queue, the Duplicates view and folders still list them, marked (gear → **System → Settings → Tracks that can't be played**).
- **⏱️ Plays while it renders.** In the browser, the first play of a retro tune — SID, MIDI, tracker module, AdLib, SNDH, PSF, console, Amiga and the other rendered formats — starts while the rest is still rendering (Safari waits for the render when the tune's length isn't known yet); the finished render is kept in the render cache (gear → Renderers → Transcode & render cache), and the next track in the queue is prepared in advance.

<p align="center">
  <img src="images/demo-tracker.gif" alt="Track Info in the Retro hi-fi style: live per-channel LED level columns on a tracker module, with module metadata, the pattern grid and the decode signal path" width="49%">
  <img src="images/demo-subsong.gif" alt="Track Info in the Retro hi-fi style: a SID tune's individually-addressable subsongs as numbered keys, and STIL commentary from HVSC" width="49%">
</p>
<p align="center"><sub>Left: a ScreamTracker 3 module with <b>per-channel VU meters dancing in real time</b>, real module metadata and the live decode path. Right: a Rob Hubbard &amp; Ben Daglish SID with <b>individually-addressable subsongs</b> and full <b>STIL</b> commentary, straight from HVSC. Both shown in the Retro hi-fi style.</sub></p>

<p align="center">
  <img src="docs/manual/img/42-piano-retro.png" alt="Track Info's Piano tab in the Retro hi-fi style for Rob Hubbard's Monty on the Run playing at half speed: the ½× key lit amber, a keyboard from C0 to B7 with a coloured marker on the key each voice plays, and the SID registers of the three voices — note, frequency, pulse width, waveform bits, ADSR — and the filter in a display window" width="49%">
  <img src="docs/manual/img/40-voices-mod-retro.png" alt="Track Info's Voices tab in the Retro hi-fi style for a 4-channel ProTracker module: a row per channel with its oscilloscope and M and S keys, channel 2 muted with its M lamp lit amber, and All voices above" width="49%">
</p>
<p align="center"><sub>Left: the <b>Piano</b> tab — a SID tune's notes on a keyboard and its registers, in step with the music, here slowed to <b>½×</b>. Right: <b>Mute and Solo</b> for a tracker module's channels on the <b>Voices</b> tab. Both shown in the Retro hi-fi style.</sub></p>

<p align="center">
  <img src="images/ui-galaxy.jpg" alt="The Library Galaxy — every format its own constellation" width="800">
</p>
<p align="center"><sub>The Library Galaxy — your whole collection as a drifting star field, every format its own glowing constellation, sized by how much of it you own.</sub></p>

---

## Oh — and it happens to be a complete modern music server

Every retro format is rendered to standard audio on the fly — a 1987 SID tune streams to your phone *exactly* like a FLAC does (casting it to a HomePod, Chromecast or DLNA speaker is in Beta). The same server that sees your `.mod` hoard handles your everyday listening.

- **⚡ Entire library held in RAM.** Browse and search a six-figure collection as fast as a ten-song playlist.
- **🎧 Plays what your browser plays, converts the rest.** MP3, FLAC, WAV, Ogg and Opus stream untouched, seekable from the first second (older Safari gets Ogg and Opus converted); AAC goes straight to every browser that decodes it, and ALAC straight to Safari. Everything else — ALAC in other browsers, AIFF, WavPack, Musepack, Dolby / DTS / TrueHD surround (with all its channels) and 1-bit DSD (as PCM up to 96 kHz) — is converted on the fly and starts playing at once. Subsonic apps can ask for MP3, Ogg, FLAC or WAV, and for a bitrate cap.
- **📚 Browse your way.** All Tracks, Artists, Album Artists, Albums (as a list or a cover grid), Genres, Years, folders and — once Demozoo data is applied — **Scene** (retro tracks by composer, game, platform, demo party, scene group or sound chip — every spelling of a musician's name is one composer, with a **composer page** of his tunes by platform, his Demozoo profile, party results and links — and **Discover**: compo winners across every party, the tunes of the parties held on this day, past editions of the parties coming up, and one-click searches like *new on Modland*), with an A–Z jump rail, sortable columns you can show, hide and resize, and **Play all** / **Shuffle** on track lists (a shuffle covers every match, not just the rows on screen). Smart views list your listening **History**, your **Most Played** and **Unplayed** tracks, and the library's **Recently Added** and **Top Rated** ones, and a **Duplicates** view groups every copy of a song and exports the list as CSV.
- **📻 Internet radio — with the scene built in.** A curated demoscene & chiptune station pack — **SceneSat**, **Nectarine**, **SLAY Radio**, **Kohina**, **Radio PARALAX**, **CVGM**, **Rainwave**, **OverClocked ReMix Radio**, **Keygen-FM** and **CGM UK DemoScene** — alongside the worldwide [Radio Browser](https://www.radio-browser.info/) directory (browse by continent and country), with live now-playing titles and your own **Favorites** list (any account adds stations with ★). While a Stations list is open, the main search finds stations too, with a **Show all** view for the full list.
- **🎲 Instant Mix radio.** Press the radio button on any track and SoniqBoom builds an endless, self-refilling queue around it — picked by genre, artist, era, tempo and format — in a focused radio view with a live oscilloscope over the cover. A SID radio stays chiptune; a FLAC radio follows the genre.
- **🔎 More like this & smart playlists.** Surface the closest matches to any song, ranked by what the tracks have in common — artist, genre, era, tempo and format, or for chip tunes and modules the composer, sound chip, replayer, samples and scene group — and, when both have been played, by how their loudness rises and falls. Save any search — say `format:SID year:>1988` — as a playlist that keeps itself up to date.
- **🎚️ 10-band graphic equalizer.** Ten bands from 32 Hz to 16 kHz, seven presets (Rock, Jazz, Vocal…) and clip-safe pre-gain — right in the browser. Press **E** or hit the **EQ** button.
- **🔊 Volume levelling across formats.** Even out loudness across the library — choose off, per-track, per-album or auto under *Volume leveling* in the EQ panel (on the phone: Settings → Playback), applied live at playback from the file's ReplayGain tags, or for SID, module and chip tunes and untagged files from the loudness SoniqBoom measures (EBU R128, with ffmpeg), so a shuffle from SID to MOD to SPC to FLAC stays at one level. Subsonic apps get the measured value as the track's ReplayGain.
- **⏯️ Smooth hand-offs, on every device.** Set *Crossfade* (up to 12 seconds; gear → System → Settings, or **Preferences**) and the current track fades out while the next one fades in, starting that many seconds early, or leave it at 0 and the next track is loaded during the last 20 seconds of the current one, so it starts without a pause. Media keys and the lock screen's controls work, and the screen stays awake while music plays. Your play queue is kept on the server for your other devices and Subsonic apps, and a browser offers to resume a newer queue saved on another device (*Sync the play queue across devices*, on by default, per browser).
- **📡 Cast / AirPlay / DLNA (Beta).** Send your everyday files and SID, MIDI, tracker, AHX / HivelyTracker and console-chiptune tunes, and MDX, SunVox, MGSDRV, GoatTracker, FamiTracker, DefleMask, C64 Sidplayer, Sawteeth and libxmp tunes — rendered and transcoded on the fly when the receiver needs it — to Chromecast, Apple TV, HomePod, or UPnP receivers. Each needs its Python package: `pychromecast` (Chromecast), `pyatv` (AirPlay) or `async-upnp-client` (DLNA) — the Docker image includes all three; with `install.sh`, add them with `.venv/bin/pip install -e '.[cast]'` in the SoniqBoom folder. On a Linux Docker host, run the container with `--network host` (instead of `-p 8080:8080`) so casting and the DLNA Media Server (Beta) can reach your devices.
- **🖧 DLNA Media Server (Beta).** Optionally announce your library on the LAN as a UPnP/DLNA MediaServer so any DLNA player — a TV, a console, a network amp — can browse it by album, artist, genre, folder or shared playlist, with covers, and play it; retro formats arrive as FLAC or MP3. Off by default; switch it on in gear → **System → Services**.
- **🔁 Multi-room sync.** Open `/multiroom` on each device: the same track, in lockstep, across every browser on your LAN — or send a favourite internet-radio station to a whole room, its live station, artist and cover art updating in place.
- **📲 Phone & iPad interface.** Phones and iPads start on a dedicated touch page at `/m`, always in Retro hi-fi — browse and play your library (also folder by folder, with the system Back button going up a folder), search by title, artist, album, genre or game with filters for year, format, rating and more, pick a multi-tune file's tunes, tune in internet radio (through your server while the Now Playing meters are on, so they follow the station; straight to the device with them off, or through your server when the device can't play the station directly — a station played through your server shows the song on air in Now Playing and, when one is found, its cover on the cassette's label), manage playlists, swipe to queue, long-press for more, and watch per-voice LED meters, needle meters, a spectrum analyser or an oscilloscope in Now Playing. On an iPad or a large phone, **Desktop site** switches to the desktop interface and the 📱 button in its header switches back; `?ui=mobile` or `?ui=desktop` on the server's address (e.g. `http://your-server:8080/?ui=desktop`) does the same in any browser, and the choice is remembered.
- **📱 OpenSubsonic API.** Works with Amperfy, Symfonium, DSub, and the rest of the Subsonic app ecosystem (Subsonic API 1.16.1 plus OpenSubsonic extensions such as synced lyrics, API keys, transcoding and similar tracks; with share links on, its share endpoints too). Each tune of a multi-tune file is its own song, and the radio **Favorites** play in the apps too. Apps sign in with your SoniqBoom username and password; each account can also generate a separate Subsonic app password and create or revoke OpenSubsonic API keys (gear → System → My Account for admins, gear → Preferences for everyone else). Creating either asks for the account's password, and a password change revokes both.
- **🔗 Share links and an embeddable player.** Send someone a SID, a module or any track — or a few, or a playlist — as a link they play in any browser with nothing to install and no account: a small Retro hi-fi player with the tune's medium (cassette, floppy, 3-inch disk, cartridge or CD) and its cover, tune list included for multi-tune files, and link previews in chat apps. **Copy embed code** puts the same player in an `<iframe>` on any web page. Links expire after 1 day to 1 year (or never), may offer a Download button for the original file, show only the shared tracks' title, artist, album, composer, year, length, format and cover, and are listed with their visits under My Account (or Preferences) for copying or revoking at once — also while sharing is off. Download off only hides the Download button: for MP3, FLAC, Ogg, Opus, WAV and AAC (and ALAC in Safari) the listener's browser receives the original file to play it, tags and embedded cover included; SID, modules and the other rendered formats send rendered audio, not the file. Links follow the account: a password change ends them (your own change in the web player keeps the links made in that session), revoking the API key or the Subsonic app password an app made a link with ends that link, making the account read-only ends them for good, disabling it pauses them; signing out doesn't end them. Off by default: an admin turns on gear → **System → Services → Public share links**; admin and edit accounts make links, and Subsonic apps can too (`createShare`; their links expire within 30 days).
- **📻 Channels.** Turn a playlist or a smart playlist into a round-the-clock internet-radio stream with its own URL — MP3 (128–320 kbit/s) or AAC, with ICY track titles — for VLC and the network players and receivers that play internet-radio URLs, with the M3U and PLS files that name it. The tracks play shuffled without repeats until all have played (a smart playlist follows its search as the library changes); retro formats are rendered as for the web player, and players that ask for ICY titles show `Artist - Title` from the track change. One encoder serves every listener of a channel, and it runs only while someone listens: a listener tunes in at the track playing now, and after a pause the channel goes on with the next track (a server restart starts a new shuffle). Channels are listed under My Account (or Preferences) with what is playing and how many listen, for copying the URL, getting a new one or revoking it — the old URL stops at once — and the Subsonic apps list your channels as internet radio stations. Off by default: an admin turns on gear → **System → Services → Channels**; admin and edit accounts make channels from a playlist's ⋯ menu. A channel follows the account as share links do: it plays only what the account may play, a password change ends its URL (your own change in the web player keeps the URLs made in that session), disabling the account pauses it, making the account read-only ends its URL, and deleting the account deletes its channels.
- **🗄️ Network shares without mounting.** Attach FTP, SMB, and WebDAV libraries — or a web folder, the file listing an Apache, nginx, lighttpd or Caddy server shows for a folder — straight from the admin UI, no OS mount required. MP3, WAV, Ogg, Opus and seekable FLAC files on a share start playing while they download, and a track inside a large ZIP on a share is read on its own, without fetching the whole archive. When a drive or share isn't connected, its tracks stay in the library and are marked **offline** in lists and search results — or hidden, or listed as usual (gear → **System → Settings → Tracks on unavailable drives**). Marked or hidden tracks are skipped by shuffle, Instant Mix and the next track. A track on a share whose file is already in the cache still plays. Local folders are watched, so new and changed files are picked up on their own (a changed file is rendered and transcoded again, never played from its old copy); a folder inside a library folder that is missing or reads empty — a drive mounted there and not connected — keeps its tracks the same way, marked offline, until it is back or has been missing for two weeks; and a file that is moved or renamed — on a share too, or with the share added again under a new address — keeps its ratings, play counts, playlist entries and Subsonic stars. Shares are re-checked every 5 minutes to 4 hours, depending on how often they change (or on demand with **Check now**). For FTP servers, gear → **Library → FTP Connection Pools** sets how many connections scans and playback may use per server, and SoniqBoom keeps within a server's own connection limit.
- **🌐 The Modland catalogue.** One switch (gear → **Collections**) lists [Modland](https://ftp.modland.com/)'s module archive in your library — about 330,000 tunes of Amiga, C64, Atari ST, console and tracker music, or about 415,000 with the big PC tracker folders — under a **Modland** folder, browsable and searchable right away. Nothing is copied: a tune is downloaded from Modland (with the sample or library files its format needs) when you play it or open its Track Info — and, if you choose *For tunes shown in lists*, SC68, SNDH and console chiptune files (NSF, NSFe, GBS, HES, KSS, AY, SAP) are also read when a list shows them — and then plays from SoniqBoom's remote cache (a tune that is also a file in your own folders plays from your copy, and with duplicates hidden only your copy is listed); that first download fills in its length, its tunes and its own tags, as for a file of your own. With Modland's checksum list installed (gear → Metadata → Scene origin), tunes not played yet are matched by checksum without being downloaded: with the song database installed they show its label, album, year, an artist where Modland names none and, for many modules, their length, and Amiga modules how many tunes they hold; HVSC SIDs show their tunes and length when HVSC's song lengths are set up. The index is refreshed daily, weekly, every 2 weeks or monthly (your choice) or on demand, and a refresh usually downloads only Modland's changelogs since the last one — a few kilobytes; when it finds new or replaced files, an installed checksum list is checked too and downloaded again (about 21 MB) when Modland has a newer one. A moved or renamed tune keeps its ratings, play counts and playlist entries. Subsonic apps and the DLNA Media Server (Beta) don't see the catalogue unless you switch that on.
- **🎹 HVSC, online.** Another switch under gear → **Collections** lists the [High Voltage SID Collection](https://6581.nl/) — every C64 SID tune, over 60,000 — under an **HVSC** folder, from HVSC's own song-length list: each tune shows its number of tunes, their lengths and its STIL comment before it is played, and is downloaded from 6581.nl when you play it. With no HVSC folder of your own set, its song lengths and STIL comments serve your own SID files too, matched by checksum. Modland's copy of HVSC is left out while it is on (a switch).
- **📦 Aminet and scene.org, online.** Two more switches list [Aminet](https://aminet.net/)'s music section (about 20,000 uploads of Amiga modules, module sets and MP3s) and [scene.org](https://files.scene.org/browse/music/)'s music archive (artists, groups, compos, music disks, compilations). Their archives are listed as one entry each — titled, with Aminet's description or the folder's composer, group or album — and are opened when you play them or open their Track Info: the archive is downloaded (a large ZIP only in part) and the tunes inside it take its place: the first one keeps the entry's place in your queue and playlists, the others follow it in the queue.
- **🌊 Waveform seek bar, visualizers and shortcuts.** The player bar draws each track's waveform (each tune's, for multi-tune files) to seek on; **V** cycles a visualizer behind the track list — oscilloscope, CRT scope, spectrogram, spectrum analyser, hyperspace, synthwave, globe, cosmic, lava lamp and raccoon (in Retro hi-fi: oscilloscope, spectrum analyser and an amber CRT scope) — and the **?** key lists the keyboard shortcuts. Under gear → System → Settings → **Visualizations** (or **Preferences**), each browser can switch the animations off (all of them, or just the now-playing ones) and pick the VU meter's style, **Bars** or **Circuit board**.
- **👥 Multi-user with roles** (admin, edit, read-only — for accounts without admin rights the gear opens **Preferences**, with this browser's crossfade, preload buffer, theme, visualizations and more) and **per-account library access** (an admin picks the music folders, network shares and online collections an account sees — in the web app and the phone page, in Subsonic apps and in the share links it makes; by default every account sees the whole library) — each account keeps its own listening history, play counts, radio Favorites and playlists, and can **share** a playlist for everyone else to **import**, **last.fm + ListenBrainz scrobbling** (a ListenBrainz user token or a last.fm session key saved under gear → System → My Account, which admin accounts have), **time-synced lyrics**, **chapter lists for MP3 / M4A podcasts and audiobooks**, **star ratings** (one set for the whole library, given by edit and admin accounts), **in-browser tag editing**, **field-operator search** (`artist:Ghost year:>2020 format:FLAC`), **dark and light themes**, **offline downloads** (⤓, saved in that browser when it reaches SoniqBoom over HTTPS or on localhost), **installable PWA**, and **absolutely zero telemetry** (the outside services SoniqBoom contacts are listed under [Attributions](#attributions)).

<p align="center">
  <img src="docs/manual/img/46-share-page.png" alt="A share link's page in a browser: a small Retro hi-fi player with Rob Hubbard's Commando on a 5¼-inch floppy, its cover on the label, the title, artist and year on a display, a seek bar, previous, pause and next keys, and the list of the file's tunes with their lengths" width="49%">
  <img src="docs/manual/img/47-share-embed.png" alt="The same share embedded in another web page: a blog post with the compact player — the floppy, the display, the seek bar and keys — and the tune list in an iframe" width="49%">
</p>
<p align="center"><sub><b>Share links</b> — left: the page a link opens, no account needed; right: the same player embedded in another site with <b>Copy embed code</b>.</sub></p>

<p align="center">
  <img src="images/ui-folders.png" alt="Folder browser" width="49%">
  <img src="images/ui-search.png" alt="Instant search" width="49%">
</p>
<p align="center">
  <img src="images/ui-artists.png" alt="Artists view" width="49%">
  <img src="images/ui-admin.png" alt="Admin panel" width="49%">
</p>
<p align="center">
  <img src="images/ui-lyrics.jpg" alt="Time-synced lyrics scroll with the track" width="800">
</p>
<p align="center"><sub>Time-synced lyrics scroll line-by-line with playback — fetched from LRCLib or lyrics.ovh when the file has none embedded.</sub></p>

<p align="center">
  <img src="docs/manual/img/24-stations.png" alt="Internet radio Stations — the curated scene pack playing, with favourite stations marked" width="800">
</p>
<p align="center"><sub>Internet-radio <b>Stations</b> — a curated demoscene/chiptune pack plus the worldwide Radio Browser directory (continent → country), with the live now-playing track and your Favorites list.</sub></p>

<p align="center">
  <img src="docs/manual/img/25-stationinfo.png" alt="A scene radio station up close — tags, website, the live now-playing track, and its streams" width="49%">
  <img src="docs/manual/img/16-multiroom-master.png" alt="Multi-room — the same track in lockstep across every browser on the LAN" width="49%">
</p>
<p align="center"><sub>Left: a <b>scene radio</b> station up close — tags, website, the live now-playing track, and every available stream quality. Right: <b>multi-room sync</b> — the same track, in lockstep, across every browser on your LAN.</sub></p>

---

## Modern and Retro hi-fi

Two looks, one setting. **Style** — the switch in the equalizer, or gear → System → Settings (accounts without admin rights: gear → Preferences) — changes the top bar, the sidebar, the equalizer, Stations, playlists, the queue, the player bar, Track Info, the lyrics panel, the full-width visualizer and the large now-playing cover together, in the dark and the light theme. In Retro hi-fi the player bar's corner shows the cover printed on the music's medium, as the phone's Now Playing does — a cassette for everyday music and radio; a floppy, a 3-inch disk, a game cartridge or a CD for retro music, by its platform. Retro hi-fi is the look until you choose one; each browser keeps its own choice, and other open SoniqBoom tabs switch along. The phone page (`/m`) is always Retro hi-fi.

<p align="center">
  <img src="images/ui-modern.png" alt="The library in the Modern style, with the player bar playing a 22-channel tracker module and a level bar for each channel" width="49%">
  <img src="images/ui-retro.png" alt="The same view in the Retro hi-fi style, with the module on a 3½-inch floppy in the player bar's corner, metal keys, an amber waveform and an LED column for each channel in the title display" width="49%">
</p>
<p align="center"><sub>The library and player bar — left: <b>Modern</b>; right: <b>Retro hi-fi</b>, with the music's medium in the corner — here a 3½-inch floppy — and an LED column per tracker channel in the title display (ordinary audio files get L / R needle meters beside the transport keys instead).</sub></p>

<p align="center">
  <img src="images/eq-modern.png" alt="The 10-band equalizer in the Modern style: the Rock preset's curve with a knob per band over the live spectrum" width="49%">
  <img src="images/eq-retro.png" alt="The 10-band equalizer in the Retro hi-fi style: a slider and an LED level column per band, a display strip with the curve over the spectrum, and preset keys with lamps" width="49%">
</p>
<p align="center"><sub>The <b>equalizer</b> — drag the knobs on the curve, or move the sliders; the spectrum is the track that is playing.</sub></p>

<p align="center">
  <img src="images/playlist-modern.png" alt="A playlist of SID, MOD, AHX and TFMX tunes in the Modern style, with format labels, small waveforms and lengths" width="380">
  <img src="images/playlist-retro.png" alt="The same playlist in the Retro hi-fi style: a cassette insert with a tape counter, and rows on a brushed-metal plate" width="380">
</p>
<p align="center"><sub>A <b>playlist</b> — each row with its format and waveform, the playing one filling as it goes; in Retro hi-fi, a cassette insert with a tape counter.</sub></p>

<p align="center">
  <img src="images/trackinfo-modern.png" alt="Track Info for a C64 SID tune in the Modern style: a level bar per SID voice over the cover, the tune's details, SID chip and signal path" width="380">
  <img src="images/trackinfo-retro.png" alt="The same Track Info in the Retro hi-fi style: an LED column per SID voice under the cover, a display strip with format, length, SID chip and renderer, the signal path, and the details on a spec plate" width="380">
</p>
<p align="center"><sub><b>Track Info</b> — the playing tune's details and signal path, with a meter per voice over the cover; in Retro hi-fi, a display strip names the format, length, SID chip and renderer.</sub></p>

### On your phone and iPad

The phone and iPad interface is a portable cassette player in Retro hi-fi, made for touch — retro music comes on its machine's own medium instead of the cassette (a 5¼-inch floppy for the C64 and DOS, a 3-inch disk for the ZX Spectrum and Amstrad CPC, a 3½-inch floppy for the Amiga and Atari ST, a cartridge for cartridge consoles, a CD for PlayStation, Saturn and Dreamcast music), the cover on its label: keys with lamps, displays, and a meter display in Now Playing that shows an LED column per voice for tracker, SID, chip and Amiga tunes, needle meters for other audio, a spectrum analyser or an oscilloscope — tap it to switch.

<p align="center">
  <img src="docs/manual/img/37-ipad-nowplaying-meters.png" alt="Now Playing on an iPad held sideways: the 3½-inch floppy in the drive's window, the title display, the waveform position slider and the keys on the left, and a tall LED column per voice of a 10-channel Impulse Tracker module on the right" width="58%">
  <img src="docs/manual/img/38-ipad-nowplaying-spectrum.png" alt="Now Playing on an iPad held upright: the 3½-inch floppy in the drive's window, the spectrum analyser with a bar per octave band and peak marks, the title display, the waveform position slider and the keys" width="28%">
</p>
<p align="center"><sub>Now Playing on an iPad — left: held sideways, an LED column per voice of a tracker module; right: held upright, the spectrum analyser.</sub></p>

---

## Supported formats

| Family | Formats | Rendered by |
|--------|---------|-------------|
| **Lossless / PCM** | FLAC, ALAC (M4A), WAV, AIFF, WavPack, WMA Lossless, Amiga IFF samples (16SV, unpacked 8SVX) | native / ffmpeg |
| **Lossy** | MP3, MP2, MP1, AAC, Ogg Vorbis (also `.oga`), Opus, Musepack, WMA (1, 2, Pro), Fibonacci-packed 8SVX | native / ffmpeg |
| **DSD (1-bit)** | DSF, DFF, WSD | ffmpeg *(to PCM, up to 96 kHz)* |
| **Surround** | Dolby Digital / Digital Plus (`.ac3`, `.eac3`, `.ec3`, or in M4A), DTS / DTS-HD (`.dts`, `.dtshd`), Dolby TrueHD (`.thd`, `.truehd`), MLP (`.mlp`) | ffmpeg *(to PCM with all their channels)* |
| **SID** (C64) | `.sid`, `.psid`, `.rsid` | sidplayfp + HVSC Songlengths & STIL |
| **GoatTracker** (C64) | `.sng` *(GoatTracker 1.x and 2.x songs; an Amiga `.sng` plays through uade123)* | `gt2reloc` (GoatTracker's packer) → sidplayfp |
| **C64 Sidplayer** | `.mus` *(with the `.str` of a stereo song — inside an archive or on an FTP / WebDAV share only its first SID plays; an Amiga UFO `.mus` plays through uade123)* | sidplayfp |
| **MIDI** | `.mid`, `.midi`, `.kar`, `.rmi` | FluidSynth + SoundFonts; or `midirender` on OPL3 FM, OPN2 FM or a Roland MT-32 *(with your own ROMs)* |
| **Game MIDI** (DOS) | XMIDI (`.xmi`), DMX MUS (`.mus`, *Doom*), HMI / HMP, GMF (`.gmf`, or `.mus` as *Simon the Sorcerer* names them), KLM | `midirender` — OPL3 FM with the sound library's instrument bank (libADLMIDI, Nuked OPL3), OPN2 FM (libOPNMIDI) or MT-32 (libmt32emu) |
| **Tracker / module** | MOD, S3M, XM, IT, MTM, MED, OCT, 669, DBM, ULT, STM, FAR, AMF, GDM, IMF *(Imago Orpheus)*, OKT, SFX, WOW, DSM, FTM *(Face The Music; libopenmpt 0.8 or newer)*, PTM *(PolyTracker, ProTracker IFF)*, DSYM, DTM, DMF, MDL, PSM, J2B, MO3, OXM, MPTM, RTM, STX, XMF, UMX; OctaMED and ChipTracker under their other names (`.md0`–`.md3`, `.mmd3`, `.omed`, `.ocss`, `.chp`, `.chip`) | libopenmpt *(MED 2–4 modules: zxtune123; early DSIK `.dsm` modules, the `DSM\x10` variant: milkyrender (MilkyPlay))* |
| **libxmp modules** | Archimedes Tracker (MUSX), Coconizer (COCO), FlexTrax (FLX), Funktracker (FNK), Liquid Tracker (LIQ), Megatracker (MGT); the packers Titanics Player, STIM, The Dark Demon and Eureka; 15 more packers converted to ProTracker by SoniqBoom (Ben Replay, Binary Packer, Devils Replay, GnoiPacker, Gnu Protected Module, GnuPlayer, HCD Protector, Newtron Packer 1.0 / 2.0, Perfect Song 1 / 2, Module-Patterncompressor, NoiseTracker Compressed, The Player 2.2A / 3.0A) | `xmprender` (libxmp) |
| **Amiga** | AHX, HivelyTracker (HVL) | uade123 / bundled HivelyTracker engine |
| **Amiga exotics** | ~175 custom players: TFMX *(Turrican)*, Future Composer, SidMon 1/2, David Whittaker, Rob Hubbard, Jochen Hippel (+COSO/ST), Delta Music, SoundMon, JamCracker, Sonic Arranger, SoundFactory *(also when saved as `.psf`)*, ProWizard-packed MODs… — both Amiga prefix naming (`mdat.song`) and suffix naming, companion sample files resolved automatically | uade123 (runs the original Amiga player code) *(SoundMon 1.0 modules, which uade refuses: `soundmonrender`, NostalgicPlayer's SoundMon player ported to C)* |
| **Atari ST** | SNDH *(with per-tune FRMS/TIME lengths and subsongs)*, YM register dumps, SC68 | psgplay / bundled ST-Sound engine / sc68 |
| **Console rips (PSF family)** | PSF, PSF2 *(PlayStation)*, USF *(N64)*, GSF *(GBA)*, 2SF + NCSF *(NDS)*, SSF *(Saturn)*, DSF *(Dreamcast, Naomi)* — mini + shared-lib pairs kept together | zxtune123 (Highly Experimental / lazyusf2 / mGBA / vio2sf reference cores); DSF: `dsfrender` (Highly Theoretical) when installed |
| **Console chiptune** | NSF, NSFe, SPC, GBS, VGM, VGZ, AY, KSS, SAP, GYM (incl. packed GYMX), HES | libgme *(VGM/VGZ using a chip other than the Sega PSG and YM2612 — YM2413, YM2151, NES APU, AY-3-8910 …: zxtune123; KSS: kssrender (libkss), with the MSX-MUSIC, MSX-AUDIO and SCC chips)* |
| **NES tracker** | FamiTracker (`.ftm` — a Face The Music `.ftm` plays through libopenmpt) | Furnace's headless player |
| **Multi-system tracker** | Furnace (`.fur`), DefleMask (`.dmf` — an X-Tracker, DSMI Compact or Software Visions `.dmf` plays through libopenmpt) | Furnace's headless player |
| **ZX Spectrum trackers** | Pro Tracker 1–3 (`.pt1`–`.pt3`, TurboSound too), Sound Tracker (`.stc`, `.st1`, `.st3`, `.stp`), ASC Sound Master (`.asc`, `.as0`), SQ-Tracker (`.sqt`), Pro Sound Creator / Maker (`.psc`, `.psm`), Global Tracker (`.gtr`), Fast Tracker (`.ftc`), VTX / PSG / AYC dumps, the sample trackers (`.chi`, `.str`, `.dst`, `.sqd`, `.dmm`, `.et1`, `.pdt`), TFM Music Maker / TurboFM (`.tf0`, `.tfe`, `.tfc`, `.tfd`), SAM Coupé E-Tracker (`.cop`) | zxtune123 |
| **MSX driver** | MGSDRV (`.mgs`) | `kssrender` with the MGSDRV driver (MGSDRV © Ain./Gigamix) |
| **FM dumps & synth songs** | S98 *(PC-98, X68000 and other FM-chip logs)*, Farbrausch V2 (V2M) | zxtune123 |
| **Modular synth** | SunVox (`.sunvox`) | `sunvoxrender` (the SunVox Library) |
| **Synth tracker** | Sawteeth (`.st`) | `sawteethrender` (NostalgicPlayer's Sawteeth player, ported to C) |
| **Sharp X68000** | MDX, with the PDX sample file it names | `mdxrender` (the MXDRV driver with the X68Sound chip emulation, portable_mdx) |
| **AdLib / OPL2 FM** | id IMF *(Wolfenstein 3D, Keen…)*, ROL, CMF, D00, RAD, LAA, SCI, DRO, HSC, RIX, A2M, ADL, BAM, KSM, AMD, and the rest of AdPlug's formats — A2T, WLF, AdLib MUS / MDY / IMS, MDI, XMS, DFM, HSP, MAD, MKJ, CFF, DMO, MTK, MTR, RAW, SAT / SA2, XAD / BMF, LDS, PLX, Ultima 6 `.m`, XSM, PIS, MSC, MKF, JBM, GOT, SOP, HERAD, SNG, DTM | AdPlug (`adplay`, Nuked OPL3 core) |

Archives and disk images are scanned and played **inline** — tracks inside `.zip` files (a ZIP inside a ZIP too), Amiga `.lha`/`.lzh` archives, C64 `.d64`/`.d71`/`.d81` and Amiga `.adf` disk images appear in your library without unpacking (on network shares: ZIP and LHA/LZH). Both switches for it — **Scan ZIPs** and **Scan ZIPs on remote shares** under gear → System → Settings — are on by default.

> **Every format, its file names and the player that plays it:** [docs/SUPPORTED-FORMATS.md](docs/SUPPORTED-FORMATS.md).
>
> **Curious where these formats came from?** [docs/FORMATS.md](docs/FORMATS.md) has the lore — every family's origin, claim to fame, and the stories behind them (why TFMX travels as two files, which chip designer went on to build the PlayStation, what `M.K.` stands for…).

---

## Comparison

How SoniqBoom stacks up against the five self-hosted music servers it's most often weighed against — Navidrome, Jellyfin, Plexamp, Music Assistant, and Lyrion Music Server. Snapshot as of September 2026, taken from each project's own documentation; projects evolve, so check their docs for the latest.

| | **SoniqBoom** | Navidrome | Jellyfin | Plexamp | Music Assistant | Lyrion |
|---|:---:|:---:|:---:|:---:|:---:|:---:|
| **Retro / tracker / chiptune formats** (SID, MOD, XM, IT, AHX, NSF, SPC, VGM, PSF, AdLib…) | ✅ **40+ formats** | ❌ | ❌ | ❌ | ❌ | ⚠ via third-party plugin (beta) |
| **Everyday formats** (FLAC, ALAC, MP3, AAC, Opus, DSD) | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| **Free — no paid tier** | ✅ AGPL | ✅ | ✅ | 💰 Plex Pass gates offline, EQ &amp; remote streaming | ✅ | ✅ |
| **Zero cloud · no account · no telemetry** | ✅ | ✅ | ✅ | ❌ account required | ✅ | ✅ |
| **Multi-room sync** (native) | ✅ any browsers on the LAN | ❌ | ⚠ SyncPlay (video-oriented) | ❌ | ✅ via Home Assistant hub | ✅ via Squeezebox players |
| **Cast — AirPlay · Chromecast · DLNA** | ✅ all three *(Beta)* | ❌ | ⚠ Chromecast; DLNA via plugin | ✅ AirPlay · Chromecast | ✅ all three | ⚠ via bridge plugins |
| **Subsonic / OpenSubsonic API** (Amperfy, Symfonium, DSub…) | ✅ | ✅ | ❌ | ❌ | ❌ | ⚠ via third-party plugin |
| **Internet radio** (Radio Browser directory) | ✅ + curated scene station pack | ⚠ manual station list | ❌ | ❌ | ✅ | ✅ (plugin) |
| **Demoscene metadata** (HVSC song lengths &amp; STIL · Demozoo composer, crew, release year &amp; game soundtracks · audacious-uade-tools module credits, games &amp; lengths) | ✅ | ❌ | ❌ | ❌ | ❌ | ⚠ HVSC song lengths via the retro plugin |
| **Plays tracks inside ZIP archives** (no unpacking) | ✅ | ❌ | ❌ | ❌ | ❌ | ❌ |
| **Network shares without mounting** (FTP · SMB · WebDAV) | ✅ | ❌ | ❌ | ❌ | ✅ (SMB · NFS · WebDAV) | ❌ |
| **In-browser tag editing** (writes real tags into local files) | ✅ | ❌ read-only | ⚠ database only | ⚠ database only | ❌ | ❌ |
| **Graphic equalizer in the web player** | ✅ 10-band | ❌ | ❌ | 💰 Plex Pass | ❌ | ❌ |
| **Tracker visualization** (per-channel VU · live pattern view) | ✅ | ❌ | ❌ | ❌ | ❌ | ❌ |
| **Smart playlists &amp; similar-track suggestions** | ✅ + Instant Mix radio | ⚠ similarity via plugin | ⚠ via plugins | 💰 Plex Pass | ✅ | ⚠ via plugin |

### Where SoniqBoom reigns supreme

- **It plays the formats the others don't.** Forty-plus retro formats — SID, 50+ tracker and module formats, AHX and HivelyTracker, ~175 Amiga player formats, Atari ST, the whole PSF family, console chiptunes, AdLib/OPL2, and MIDI. Of the servers above, only Lyrion plays some of them, through a third-party plugin in beta.
- **Scene metadata.** Correct per-tune SID lengths and STIL credits from HVSC, composer, crew, release year and the game a tune was made for from Demozoo, plus module artists, games, publishers, years and many song lengths from the audacious-uade-tools song database — a set of metadata no other server carries.
- **Your ZIP hoards just work.** Tracks inside `.zip` archives appear and play in place; every other server needs them unpacked first.
- **Multi-room that needs nothing extra.** Lockstep playback across any browsers on your LAN — no Squeezebox hardware, no Home Assistant hub.
- **Your files where they already are.** Attach FTP, SMB, and WebDAV shares and web folders straight from the admin UI with no OS mount — only Music Assistant comes close.
- **Real tag editing, in the browser.** It writes actual tags into local MP3, FLAC, M4A, Ogg, Opus, WavPack and Musepack files, and other tracks (chip tunes, modules, archive members, files on shares) get their corrections saved in the library; Navidrome is read-only by design, and Jellyfin and Plexamp only edit their own database.
- **A full listening toolkit, free.** A 10-band EQ, ReplayGain, Instant Mix radio, "more like this" ranked by what tracks have in common and how their loudness moves, and self-updating smart playlists — with no paid tier, no account, and no telemetry.
- **Channel-by-channel visualization.** Per-channel VU meters, a live pattern view for tracker modules, and the Library Galaxy — a view of your collection no other server offers.

---

## Configuration

Most settings live in the admin UI. The config file is created for you on first run:

| Platform | Path |
|----------|------|
| macOS | `~/Library/Application Support/SoniqBoom/SoniqBoom.conf` |
| Linux | `${XDG_DATA_HOME:-~/.local/share}/soniqboom/SoniqBoom.conf` |
| Docker | `/data/soniqboom/SoniqBoom.conf` on the data volume |

Where things are kept, and how to change it:

- `SONIQBOOM_CONF` uses a config file somewhere else, and `SONIQBOOM_DATA_DIR` moves the library index, user accounts, logs and downloaded metadata. The config file and the art and render caches stay in the platform folder above unless `SONIQBOOM_CONF`, `art_cache_dir` and `conversion_cache_dir` say otherwise; `prefs.json` (the song database's and Demozoo's *Re-apply automatically after each library scan* switches) always stays in the platform folder.
- **In Docker**, only what's under `/data` outlives a re-created container. `/data` holds the library index (`library.json`, `.bak`, `.prev`, `library.aof`), user accounts (`users.json`, its copy `users.json.bak` and `secret.key`), browser sign-ins (`sessions.json`), Subsonic stars, bookmarks and play queues (`subsonic_state.json`), logs, the network-share file cache and downloaded metadata. `/data/soniqboom` holds the settings file (`SoniqBoom.conf`), `prefs.json`, the cover-art and render caches and, in `/data/soniqboom/soundfonts`, the SoundFonts you add under gear → Renderers → Soundfonts (the General-MIDI SoundFont is added there while it holds none). `/data/credential.key` holds the key saved network-share passwords and last.fm / ListenBrainz logins are encrypted with — back it up together with the rest of `/data`. No extra `docker run` options are needed for any of this.
- **Environment variables:** most settings at the top level or under `renderers` in `SoniqBoom.conf` can also be given as `SONIQBOOM_<NAME>` — e.g. `SONIQBOOM_CONVERSION_CACHE_DIR` or `SONIQBOOM_SIDPLAYFP_PATH`, as well as `SONIQBOOM_FFMPEG_PATH` and `SONIQBOOM_TRANSCODE_FORMAT` — in the environment or in `~/.soniqboom.env`. Both win over `SoniqBoom.conf`, so a setting given that way also overrides what you save for it in the admin UI once the server restarts. The sign-up switches, services, network shares, plugin settings and `remote_cache_max_mb` are read from `SoniqBoom.conf` only. The last.fm keys below, `SONIQBOOM_CONF`, `SONIQBOOM_SCAN_WORKERS`, `SONIQBOOM_RENDER_SLOTS`, `SONIQBOOM_PLAYBACK_IO_THREADS`, `SONIQBOOM_CORS_ORIGINS`, `SONIQBOOM_FRAME_ANCESTORS` and `SONIQBOOM_SUBSONIC_CORS` must be real environment variables — they aren't read from `~/.soniqboom.env`.
- `SONIQBOOM_CORS_ORIGINS` takes a comma-separated list of origins (e.g. `https://dashboard.example.com`) whose web pages may call SoniqBoom's web API (`/api`) from the browser, with the browser's SoniqBoom sign-in; otherwise only SoniqBoom's own pages can. A page of any other origin — another port of the same host included — can't change anything through `/api` or open its live connections (the server answers 403). `SONIQBOOM_FRAME_ANCESTORS` takes a space- or comma-separated list of origins whose pages may show SoniqBoom's web UI in a frame; by default only SoniqBoom's own pages can. The Subsonic API (`/rest`) accepts calls from web pages on any origin (`SONIQBOOM_SUBSONIC_CORS=0` turns that off).
- `SONIQBOOM_OFFLINE=1` (or `"offline": true` in `SoniqBoom.conf`) makes the server send no request to hosts on the internet; hosts on your own network, such as a NAS holding your shares, are still reached — see [DEPLOY.md → Configuration](DEPLOY.md#configuration).

Environment variables like `SONIQBOOM_HOST` / `SONIQBOOM_PORT` apply to the `soniqboom` binary (`soniqboom --host 0.0.0.0 --port 9090` works too). `SONIQBOOM_PORT` also applies to the helper scripts: `run.sh`, `shutdown.sh` and `restart.sh` use `--port` when you give one, otherwise `SONIQBOOM_PORT`, then `"server": {"port": …}` in `SoniqBoom.conf` (8080 by default). They also honour `SONIQBOOM_DATA_DIR`. `SONIQBOOM_SCAN_WORKERS` and `SONIQBOOM_RENDER_SLOTS` set how many scan processes and retro-format renders (and cached ffmpeg conversions) run at once (default: about half the usable CPUs), and `SONIQBOOM_PLAYBACK_IO_THREADS` how many threads read the files being played — see [DEPLOY.md → Configuration](DEPLOY.md#configuration).

A few options have no switch in the admin UI:

- **last.fm scrobbling** needs the server's last.fm API key and secret in `SONIQBOOM_LASTFM_API_KEY` and `SONIQBOOM_LASTFM_API_SECRET`, on top of the session key saved under gear → System → My Account (a section of the System tab, which only admin accounts have). ListenBrainz needs only the user token saved there.
- **Radio now-playing covers**: a Discogs personal access token — saved (encrypted) and tested under gear → **Metadata → Discogs**, or set as `discogs_token` in `SoniqBoom.conf` (read at start) or `SONIQBOOM_DISCOGS_TOKEN` (which then can't be changed in the web page) — adds Discogs to the lookup, and `"radio_art_lookup": false` stops looking up covers for what a station plays. The same token adds Discogs to the cover lookup for library tracks without a picture (*Look up missing covers online*, gear → System → Settings).

---

## Requirements & footprint

Runs on **x86-64 and ARM64** — Raspberry Pi 4/5, ARM cloud servers, Apple Silicon, and ordinary Intel/AMD boxes. The Docker image is multi-arch, so `docker pull` fetches the right one automatically. A native install needs **Python 3.11 or newer**: `install.sh` installs Python 3.12 through Homebrew on macOS and uses your distribution's `python3` on Linux (check that `python3 --version` shows 3.11 or newer first).

Honest, approximate numbers (idle, on the ARM64 image):

| | |
|---|---|
| **Idle memory** | ~125 MB with an empty library. The track index lives in RAM, so memory grows with library size — budget more for very large collections and test on your target hardware. |
| **Docker image** | ~1.3 GB on disk, **~400 MB compressed** to pull. Most of it is ffmpeg, the retro-format players and a General-MIDI SoundFont. |
| **CPU** | Idle is near-zero. Retro formats are rendered to audio server-side on play; a SID or tracker module decodes comfortably on a Pi-class core. Large first-time library scans are the main CPU spike. |
| **Disk** | Your music (left untouched unless you edit tags in the browser or turn on *Save fetched lyrics to files*) + the data folder (`/data` in Docker: library index, accounts, logs, remote and ZIP caches, downloaded metadata) + the render & transcode cache, in `cache/conversion` under the platform folder listed in [Configuration](#configuration) unless `conversion_cache_dir` is set. That cache grows as you play transcoded/retro formats, up to the size set under gear → Renderers → Transcode & render cache, and can be cleared any time. |
| **Modland catalogue** (optional) | About 1 GB more memory with the default *Tunes* choice, *Everything except the large PC tracker folders* (about 330,000 tunes), about 1.2 GB with *Everything*; about 200–250 MB more disk for the library index (measured natively on an Apple-silicon Mac). |

**Building the Docker image** and don't need AHX, the Amiga "exotica" family or native `.sc68` disks? Pass `--build-arg SLIM=1` to skip `uade` and `sc68`, two of the players the *image* compiles from source. Everything else — SID, MIDI, trackers, HivelyTracker, YM/SNDH, console chiptune, PSF, AdLib, all modern codecs — still ships. The **default** image ships everything.

The **native installer** compiles a different set. On macOS it builds `zxtune123`, `sidplayfp`, and `psgplay` from source (`uade` and `sc68` come from Homebrew there), and the zxtune build is the slow one at roughly 10–15 minutes. On Linux it builds `psgplay` and — unless one with libsidplayfp 3.1 or newer is already installed — `sidplayfp` (with libsidplayfp 3.1 and libresidfp, into `/usr/local`) from source, builds `uade123` and `sc68` from source when the distribution has no package for them, and downloads a prebuilt `zxtune123`. On both, it also builds `kssrender`, `dsfrender`, `milkyrender`, `mlrender`, `mdxrender`, `gt2reloc`, `sunvoxrender`, `furnace-headless`, `xmprender`, `sawteethrender`, `soundmonrender` and `midirender` from source. Its shortcut is `bash install.sh --slim`, which skips only zxtune: the **PSF family** — PSF, PSF2, USF, GSF, 2SF, NCSF, SSF (PlayStation, N64, GBA, DS and Saturn rips; Dreamcast DSF rips play through `dsfrender`) — S98 and V2M files, the ZX Spectrum tracker modules, MED 2–4 modules and VGM files that use a chip other than the Sega PSG / YM2612 won't play until you re-run the installer without `--slim`. (On Linux the same flag skips the prebuilt zxtune download, with the identical effect.)

---

## Who this is for

- **Demosceners & chiptune collectors** whose libraries are invisible to every other server.
- **HVSC / Modland / Modarchive hoarders** who want correct song lengths, STIL credits, and channel-level VU meters — not a generic file list.
- **Hi-fi self-hosters** who *also* keep FLAC and DSD and refuse to run a cloud account to hear them.
- **Anyone** who believes a 40-year-old `.mod` deserves a real player, not a "format not supported" toast.

If your music collection has a weird corner, SoniqBoom is the server that finally lights it up.

**Got a format we don't render?** That's the most interesting kind of bug report. Open an [issue](https://github.com/SFCyris/SoniqBoom/issues) with a sample file, and [star the repo](https://github.com/SFCyris/SoniqBoom) if it earned it. Format and feature ideas are welcome in [Discussions](https://github.com/SFCyris/SoniqBoom/discussions).

---

## License

SoniqBoom is licensed under the **GNU Affero General Public License v3.0 or later (AGPL-3.0-or-later)**. See [LICENSE](LICENSE) for the full text.

In short: run, study, modify, and redistribute freely. If you distribute a modified version — including running it as a network service others interact with — you must make the complete corresponding source of that version available under the same license.

Commercial licensing (for use cases that cannot comply with AGPL-3.0's network-use copyleft) is available from the copyright holder on request — contact <scyris@outlook.com>.

SoniqBoom is intended for streaming music you already own or have the right to use. Users are solely responsible for ensuring their use complies with applicable copyright law.

---

## Attributions

SoniqBoom stands on the shoulders of these excellent open-source projects.

- [FastAPI](https://github.com/tiangolo/fastapi) by [Sebastián Ramírez](https://github.com/tiangolo) is licensed under [MIT License](https://github.com/tiangolo/fastapi/blob/master/LICENSE)
- [Starlette](https://github.com/encode/starlette) by [Encode](https://github.com/encode) is licensed under BSD-3-Clause
- [AnyIO](https://github.com/agronholm/anyio) by [Alex Grönholm](https://github.com/agronholm) is licensed under MIT License
- [Uvicorn](https://github.com/encode/uvicorn) by [Encode](https://github.com/encode) is licensed under [BSD-3-Clause](https://github.com/encode/uvicorn/blob/master/LICENSE.md)
- [httpx](https://github.com/encode/httpx) by [Encode](https://github.com/encode) is licensed under [BSD-3-Clause](https://github.com/encode/httpx/blob/master/LICENSE.md)
- [Pydantic](https://github.com/pydantic/pydantic) by [Pydantic](https://github.com/pydantic) is licensed under [MIT License](https://github.com/pydantic/pydantic/blob/main/LICENSE)
- [pydantic-settings](https://github.com/pydantic/pydantic-settings) by [Pydantic](https://github.com/pydantic) is licensed under [MIT License](https://github.com/pydantic/pydantic-settings/blob/main/LICENSE)
- [aiofiles](https://github.com/Tinche/aiofiles) by [Tin Tvrtković](https://github.com/Tinche) is licensed under [Apache License 2.0](https://github.com/Tinche/aiofiles/blob/master/LICENSE)
- [python-multipart](https://github.com/Kludex/python-multipart) by [Marcelo Trylesinski](https://github.com/Kludex) is licensed under [Apache License 2.0](https://github.com/Kludex/python-multipart/blob/master/LICENSE.txt)
- [websockets](https://github.com/python-websockets/websockets) by [Aymeric Augustin](https://github.com/aaugustin) is licensed under [BSD-3-Clause](https://github.com/python-websockets/websockets/blob/main/LICENSE)
- [watchdog](https://github.com/gorakhargosh/watchdog) by [Yesudeep Mangalapilly](https://github.com/gorakhargosh) is licensed under [Apache License 2.0](https://github.com/gorakhargosh/watchdog/blob/master/LICENSE)
- [Mutagen](https://github.com/quodlibet/mutagen) by [Quod Libet](https://github.com/quodlibet) is licensed under [GPL-2.0-or-later](https://github.com/quodlibet/mutagen/blob/main/COPYING)
- [lhafile](https://github.com/FrodeSolheim/python-lhafile) by Hidekazu Ohnishi is licensed under BSD-3-Clause
- [orjson](https://github.com/ijl/orjson) by [ijl](https://github.com/ijl) is licensed under MPL-2.0 AND (Apache-2.0 OR MIT)
- [mido](https://github.com/mido/mido) by [mido](https://github.com/mido) is licensed under [MIT License](https://github.com/mido/mido/blob/main/LICENSE)
- [Pillow](https://github.com/python-pillow/Pillow) by [Python Pillow](https://github.com/python-pillow) is licensed under [MIT-CMU (HPND)](https://github.com/python-pillow/Pillow/blob/main/LICENSE)
- [cryptography](https://github.com/pyca/cryptography) by [PyCA](https://github.com/pyca) is licensed under [Apache-2.0 / BSD-3-Clause](https://github.com/pyca/cryptography/blob/main/LICENSE)
- [PyYAML](https://github.com/yaml/pyyaml) by [YAML](https://github.com/yaml) is licensed under [MIT License](https://github.com/yaml/pyyaml/blob/main/LICENSE)
- [python-dotenv](https://github.com/theskumar/python-dotenv) by [Saurabh Kumar](https://github.com/theskumar) is licensed under [BSD-3-Clause](https://github.com/theskumar/python-dotenv/blob/main/LICENSE)
- [defusedxml](https://github.com/tiran/defusedxml) by [Christian Heimes](https://github.com/tiran) is licensed under [PSF-2.0](https://github.com/tiran/defusedxml/blob/main/LICENSE)
- [smbprotocol](https://github.com/jborean93/smbprotocol) by [Jordan Borean](https://github.com/jborean93) is licensed under [MIT License](https://github.com/jborean93/smbprotocol/blob/master/LICENSE)
- [pyatv](https://github.com/postlund/pyatv) by [Pierre Ståhl](https://github.com/postlund) is licensed under [MIT License](https://github.com/postlund/pyatv/blob/master/LICENSE.md) — in the Docker image (optional with `install.sh`), for AirPlay casting (Beta)
- [PyChromecast](https://github.com/home-assistant-libs/pychromecast) by [Home Assistant](https://github.com/home-assistant-libs) is licensed under [MIT License](https://github.com/home-assistant-libs/pychromecast/blob/master/LICENSE) — in the Docker image (optional with `install.sh`), for Chromecast casting (Beta)
- [async-upnp-client](https://github.com/StevenLooman/async_upnp_client) by [Steven Looman](https://github.com/StevenLooman) is licensed under Apache-2.0 — in the Docker image (optional with `install.sh`), for DLNA casting (Beta)
- [python-zeroconf](https://github.com/python-zeroconf/python-zeroconf) by Paul Scott-Murphy, William McBrine and [contributors](https://github.com/python-zeroconf/python-zeroconf/graphs/contributors) is licensed under [LGPL-2.1-or-later](https://github.com/python-zeroconf/python-zeroconf/blob/master/COPYING) — in the Docker image (with PyChromecast and pyatv), for finding cast devices (Beta)
- [rumps](https://github.com/jaredks/rumps) by [Jared Suttles](https://github.com/jaredks) is licensed under [BSD-3-Clause](https://github.com/jaredks/rumps/blob/master/LICENSE) — macOS only, for the menu-bar icon
- [pyobjc](https://github.com/ronaldoussoren/pyobjc) by [Ronald Oussoren](https://github.com/ronaldoussoren) is licensed under MIT License — macOS only, for the menu-bar icon

External tools (invoked via subprocess) and libraries:

- [FFmpeg](https://ffmpeg.org/) is licensed under [LGPL-2.1-or-later / GPL](https://ffmpeg.org/legal.html) (depending on build configuration) — `install.sh`, `soniqboom fetch-ffmpeg` and the Renderers tab's ffmpeg download fetch a static build from [ffmpeg.martin-riedl.de](https://ffmpeg.martin-riedl.de) (macOS) or [BtbN/FFmpeg-Builds](https://github.com/BtbN/FFmpeg-Builds) (Linux)
- [sidplayfp / libsidplayfp / libresidfp](https://github.com/libsidplayfp/libsidplayfp) are licensed under [GPL-2.0-or-later](https://github.com/libsidplayfp/libsidplayfp/blob/master/COPYING) — renders SID; libsidplayfp 3.1.2 with libresidfp 1.3.0 (reSIDfp) is also included compiled to WebAssembly, which renders SID tunes in the browser for the per-voice VU meter and the optional *Play SID in browser* setting; that build contains libsidplayfp's hashlib MD5 code (MIT, © 2025 Cra3z) and the [Emscripten](https://emscripten.org) runtime (MIT / University of Illinois-NCSA) with [musl](https://musl.libc.org) libc (MIT) and LLVM libc++ / libc++abi / compiler-rt (Apache-2.0 WITH LLVM-exception)
- [FluidSynth](https://github.com/FluidSynth/fluidsynth) is licensed under [LGPL-2.1](https://github.com/FluidSynth/fluidsynth/blob/master/LICENSE)
- [libopenmpt](https://lib.openmpt.org/libopenmpt/) by [OpenMPT](https://openmpt.org/) is licensed under [BSD-3-Clause](https://lib.openmpt.org/libopenmpt/license/) — renders tracker modules (`openmpt123`) and drives the per-channel VU meters and pattern view
- [UADE](https://zakalwe.fi/uade/) (Unix Amiga Delitracker Emulator) is licensed under GPL-2.0 (its Amiga player files carry their own licences) — renders AHX and the other Amiga formats; the source-built uade (Linux and the Docker image) links [bencodetools](https://gitlab.com/heikkiorsila/bencodetools) and [libzakalwe](https://gitlab.com/hors/libzakalwe) (BSD-2-Clause) and [libao](https://xiph.org/ao/) (GPL-2.0-or-later)
- [HivelyTracker replayer](https://github.com/pete-gordon/hivelytracker) by Pete Gordon et al. is licensed under [BSD-3-Clause](https://github.com/pete-gordon/hivelytracker) — vendored to decode `.hvl` modules and to find where AHX tunes end
- [Game_Music_Emu (libgme)](https://github.com/libgme/game-music-emu) is licensed under [LGPL-2.1](https://github.com/libgme/game-music-emu/blob/master/license.txt)
- [AdPlay](https://github.com/adplug/adplay-unix) (GPL-2.0) with the [AdPlug](https://adplug.github.io/) library ([LGPL-2.1](https://github.com/adplug/adplug/blob/master/COPYING)) — renders AdLib / OPL2 FM formats
- [psgplay](https://github.com/frno7/psgplay) by Fredrik Noring is licensed under [GPL-2.0](https://github.com/frno7/psgplay/tree/main/licence) (some files LGPL-2.1 / MIT) — renders Atari ST SNDH
- [sc68](https://sc68.atari.org/) by Benjamin Gerard is licensed under GPL-2.0-or-later — renders native .sc68 disks
- [zxtune](https://github.com/vitamin-caig/zxtune) by Vitamin/CAIG is licensed under [LGPL-3.0](https://github.com/vitamin-caig/zxtune/blob/master/LICENSE.md) (the `zxtune123` binary also contains GPL code — see [THIRD-PARTY-LICENSES.md](THIRD-PARTY-LICENSES.md)) — renders the PSF console-music family, the ZX Spectrum tracker modules, MED 2–4 modules and VGM files that use a chip libgme lacks
- [libkss](https://github.com/digital-sound-antiques/libkss) is licensed under ISC (its sound-chip cores MIT, its Z80 core public domain) — built into `kssrender` to render MSX / Sega Master System KSS rips
- [MGSDRV](https://www.gigamix.jp/mgsdrv/) — MGSDRV (C) Ain./Gigamix, free software — built into `kssrender`, unmodified, to render MSX MGSDRV songs
- [GoatTracker 2](https://sourceforge.net/projects/goattracker2/) by Lasse Öörni (Cadaver) is licensed under GPL-2.0-or-later — its packer `gt2reloc` converts GoatTracker songs to SID tunes
- [SunVox Library](https://warmplace.ru/soft/sunvox/sunvox_lib.php) by Alexander Zolotov is licensed under MIT — built into `sunvoxrender` to render SunVox projects. Powered by SunVox (modular synth & tracker) Copyright (c) 2008 - 2026, Alexander Zolotov <nightradio@gmail.com>, WarmPlace.ru
- [Furnace](https://github.com/tildearrow/furnace) by tildearrow is licensed under GPL-2.0-or-later — its headless player renders Furnace, FamiTracker and DefleMask modules
- [libxmp](https://github.com/libxmp/libxmp) by Claudio Matsuoka, Hipolito Carraro Jr and contributors is licensed under MIT — built into `xmprender` to render the modules only libxmp plays
- [libADLMIDI](https://github.com/Wohlstand/libADLMIDI) and [libOPNMIDI](https://github.com/Wohlstand/libOPNMIDI) by Vitaliy Novichkov (Wohlstand) — LGPL / GPL-3.0-or-later parts, with their emulators' and FM banks' own licences (see [THIRD-PARTY-LICENSES.md](THIRD-PARTY-LICENSES.md)) — and [munt](https://github.com/munt/munt)'s libmt32emu (LGPL-2.1-or-later) are built into `midirender` to play MIDI and DOS game music on OPL3 / OPN2 FM and the MT-32 (no MT-32 ROMs included)
- [NostalgicPlayer](https://github.com/neumatho/NostalgicPlayer) by Thomas Neumann is licensed under MIT — fifteen of its ProWizard converters, ported to Python, turn packed Amiga modules into ProTracker modules; its Delta Music 2 length logic and its Delta Packer converter (which finds a packed Delta Music 2 song's length) are ported too, and its Sawteeth and SoundMon players, ported to C, are `sawteethrender` and `soundmonrender`
- [Highly Theoretical](https://github.com/kode54/Highly_Theoretical) (GPL-3.0) and [psflib](https://github.com/kode54/psflib) by Christopher Snowhill (MIT) — built into `dsfrender` to render Dreamcast and Naomi DSF rips
- [MilkyPlay](https://github.com/milkytracker/MilkyTracker/tree/master/src/milkyplay), MilkyTracker's playback library, is licensed under BSD-3-Clause — built into `milkyrender` to render early DSIK `.dsm` modules
- [musicline_playback](https://github.com/spotUP/DEViLBOX/tree/57b3e19d2f312c70501f9675436062b947f94acb/third-party/musicline_playback-main), a C++ port of the Musicline Editor replayer published with DEViLBOX — built into `mlrender` to render Musicline Editor modules (see [THIRD-PARTY-LICENSES.md](THIRD-PARTY-LICENSES.md) for its licence)
- [portable_mdx](https://github.com/yosshin4004/portable_mdx) by Yosshin — the MXDRV driver (milk., K.MAEKAWA, Missy.M, Yatsube; MXDRVg by GORRY) with m_puusan's X68Sound — built into `mdxrender` to render X68000 MDX songs (see [THIRD-PARTY-LICENSES.md](THIRD-PARTY-LICENSES.md))
- [ST-Sound](https://github.com/arnaud-carre/StSound) by Arnaud Carré is licensed under BSD/MIT — vendored to decode Atari ST `.ym` files
- [LogicProFormatWriter](https://github.com/jonkubis/LogicProFormatWriter) by Jon Kubis is licensed under MIT — vendored to write the Logic Pro project of *Logic Pro project (ZIP)*; not affiliated with or endorsed by Apple
- [libxmp](https://github.com/libxmp/libxmp)'s XPK-SQSH depacker by Claudio Matsuoka is licensed under MIT — ported to unpack XPK-SQSH packed Amiga modules
- [lhasa](https://github.com/fragglet/lhasa) by Simon Howard is licensed under ISC — the `lha` tool reads an LHA archive the built-in readers can't (the Docker image, and native installs whose package manager has it)
- [tini](https://github.com/krallin/tini) is licensed under MIT — the Docker image's init process

Data / assets:

- [FluidR3_GM SoundFont](https://packages.debian.org/trixie/fluid-soundfont-gm) (MIT) — the General-MIDI SoundFont in the Docker image; more SoundFonts (GeneralUser GS by S. Christian Collins, MuseScore_General and others, each under its own licence) can be downloaded under gear → Renderers → Soundfonts
- [HVSC (High Voltage SID Collection)](https://www.hvsc.c64.org/) (Free archive of SID music) — Songlengths.md5 and STIL metadata, downloaded from the 6581.nl HVSC mirror or read from your own HVSC `DOCUMENTS` folder, used for SID playback
- [audacious-uade-tools](https://github.com/mvtiaine/audacious-uade-tools) song database by Matti Tiainen, licensed [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/) — module artists, publishers, albums, years and song lengths; downloaded by the user under gear → Metadata, not included with SoniqBoom
- [Wikidata](https://www.wikidata.org) video-game titles, [CC0 1.0](https://www.wikidata.org/wiki/Wikidata:Licensing) — game titles per retro platform, matched against archive names
- [No-Intro](https://no-intro.org) DAT game titles, [DAT-o-MATIC Data Usage License](https://datomatic.no-intro.org/terms.html) — game titles per retro platform
- [MAME software lists](https://github.com/mamedev/mame/tree/master/hash) titles, CC0 1.0 — game titles per retro platform
- [ZXDB](https://github.com/zxdb/ZXDB) ZX Spectrum game titles, [ODbL 1.0](https://opendatacommons.org/licenses/odbl/1-0/) — contains information from ZXDB, made available under the ODbL
- [TOSEC](https://www.tosecdev.org) and [Redump](http://redump.org) DAT game titles — downloaded by the user under gear → Metadata (and by a new Docker deployment at its first start), not included with SoniqBoom
- [Modland](https://ftp.modland.com/) — Scene origin matches your modules against Modland's checksum list (`allmods_md5.zip`), and the Modland catalogue lists Modland's archive from its index (`allmods.zip`) and downloads a tune from Modland when it is played or its Track Info is opened; downloaded by the user under gear → Metadata → Scene origin (Modland) and gear → Collections, not included with SoniqBoom
- [The High Voltage SID Collection](https://www.hvsc.c64.org/), served by [6581.nl](https://6581.nl/) — the online HVSC collection lists HVSC from its song-length list and STIL comments, and downloads the tunes that are played
- [Aminet](https://aminet.net/) — the online Aminet collection lists Aminet's music section from its index and category names, and downloads the uploads (with their readme) that are played
- [scene.org](https://www.scene.org/) — the online scene.org collection lists its music archive from its folder listings, and downloads the files that are played
- [Demozoo](https://demozoo.org) — composers' scene groups, release years, game soundtracks and the productions and party competitions behind retro genres, and the composer profiles (notes, location, links), productions and releases of Track Info's Scene tab, from Demozoo's database export; downloaded by the user under gear → Metadata, not included with SoniqBoom

Online services contacted while you use SoniqBoom: [GitHub](https://github.com/SFCyris/SoniqBoom/releases) (once a day, the latest release's version — switch it off under gear → System → About → *Check for updates daily*; an upgrade an admin starts downloads the release from there too), [MusicBrainz](https://musicbrainz.org), [Wikidata](https://www.wikidata.org) and [Wikipedia](https://en.wikipedia.org) (artist bios; for Subsonic apps also the artist photo from Wikimedia), MusicBrainz and the [Cover Art Archive](https://coverartarchive.org) (covers for the song playing on a radio station, after your own library is checked; when a Discogs personal access token is set (gear → Metadata → Discogs), [Discogs](https://www.discogs.com) is asked first, and `"radio_art_lookup": false` stops these lookups; and covers for library tracks that have no picture of their own — the tagged artist and album, or artist and title, are sent when such a track is shown or played, Discogs is asked after MusicBrainz when a token is set, and *Look up missing covers online* under gear → System → Settings switches it off), [LRCLib](https://lrclib.net) and [lyrics.ovh](https://lyrics.ovh) (lyrics for a track whose tags hold none — never for retro formats other than MIDI; at the first lookup, and then at most every 30 minutes while lookups are made, both are also checked for how fast they answer), [Radio Browser](https://www.radio-browser.info/) and the stations you play (radio — for Subsonic apps also a favourite station's logo; Radio Browser's country list is fetched when the world directory is opened and there is no stored copy or it is more than a week old, and a country's stations when that country is opened (kept a day); a search typed while a Stations list is open also looks for matching stations there once it has two or more characters, and Enter looks up whatever was typed, even one character; and playing a directory station also counts a click there), and [last.fm](https://www.last.fm) / [ListenBrainz](https://listenbrainz.org) (scrobbling, once you save a token for it). The online collections you switch on under gear → Collections reach their archives — ftp.modland.com, 6581.nl, aminet.net, archive.scene.org — for their index (when switched on, on the schedule you pick, with **Refresh now**, and after a start that finds the index missing or out of date) and for the tunes that are played, about to play or opened in Track Info (with Modland's *For tunes shown in lists*, also those a list shows). Downloads you start yourself also reach GitHub (the song database, and its check for newer data), Demozoo's data export (downloaded again once by itself after an update that needs a newer Demozoo index), TOSEC and Redump (game-title lists), Modland's checksum list, 6581.nl (HVSC's song lengths and STIL, with *Download from the internet* under gear → Renderers → HVSC SID database, then checked weekly by itself), the hosts of the SoundFonts offered under gear → Renderers → Soundfonts (dropbox.com and dropboxusercontent.com, sourceforge.net and its download mirrors, ftp.osuosl.org, raw.githubusercontent.com — also at a new Docker deployment's first start, unless `SONIQBOOM_SOUNDFONTS` leaves them out; the TOSEC and Redump lists likewise, unless `SONIQBOOM_GAME_TITLES` does), and the ffmpeg build hosts named above. With `SONIQBOOM_OFFLINE=1` the server contacts none of these (see [Configuration](#configuration)). The browser itself loads station logos from the stations' sites and artist photos from Wikimedia, and with the meters off the phone page plays a station straight from its own address; offline mode doesn't change that.

For retro music two more services are asked, each only on intent: [CSDb](https://csdb.dk), the C64 Scene Database, when Track Info opens for a SID tune whose CSDb entry is known from the Demozoo index — the tune's CSDb id is sent, once per tune, and the answer is kept for two weeks (*Show CSDb data for SID tunes* under gear → System → Settings switches it off); and [IGDB](https://www.igdb.com) with your own Twitch application (gear → Metadata → IGDB game covers, off until you save one) — the track's game name is sent when the track is played or its Track Info opened, never for a list row. Retro tracks with no cover of their own get one drawn on your server in their platform's style (*Draw covers for retro music*, same Settings page); nothing is looked up for that.

The components, their licences and how SoniqBoom uses them are listed in [THIRD-PARTY-LICENSES.md](THIRD-PARTY-LICENSES.md).

**SoniqBoom license:** [AGPL-3.0-or-later](LICENSE)

---

<p align="center">
  <strong>Point it at the weird corner of your collection. Watch it light up.</strong><br>
  <a href="https://github.com/SFCyris/SoniqBoom">github.com/SFCyris/SoniqBoom</a> &middot; <a href="https://github.com/SFCyris/SoniqBoom/issues">Issues</a>
</p>

<p align="center"><sub>Copyright &copy; 2026 S.F. Cyris &middot; Built by S.F. Cyris</sub></p>
 
