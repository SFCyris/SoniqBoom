<!-- SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris · SPDX-License-Identifier: AGPL-3.0-or-later -->
# Deploying SoniqBoom with Docker

This is the copy-paste guide. If you've never used Docker before, follow it top to
bottom — every step is a command you paste into a terminal. The **same commands work
on both Intel/AMD (x86_64) and 64-bit ARM (Apple Silicon, Raspberry Pi with a 64-bit OS,
ARM servers)** — Docker automatically pulls the version that matches your machine.

> **Which guide is this?** This is the **Docker** path — the easiest on a Raspberry Pi or
> home server, and the only supported way to run SoniqBoom on **Windows**. On **Mac or
> Linux** and prefer a non-Docker install? See the [README](README.md) instead.

One container plays every format SoniqBoom supports — chiptune, tracker, SID, MIDI,
lossless and DSD — with ffmpeg and the retro-format players baked in.

---

> **Never used a terminal?** A *terminal* is a text window where you type commands.
> **Mac:** open the **Terminal** app (press Cmd-Space, type "Terminal"). **Windows:** after
> installing Docker Desktop, open **PowerShell** (Start menu → type "PowerShell").
> **Linux:** you already know where it is. Paste each command and press Enter.
> The commands use Mac/Linux syntax. In PowerShell, put a command that is split over
> several lines (lines ending in `\`) on one line without the `\`, run commands joined
> with `&&` one after the other, and write `IMAGE=…` as `$IMAGE = "…"`.

## Step 0 — Install Docker (once)

| Your machine | What to install |
|---|---|
| **Mac** (Intel or Apple Silicon) | [Docker Desktop](https://www.docker.com/products/docker-desktop/) — download, open it, done. |
| **Windows** | [Docker Desktop](https://www.docker.com/products/docker-desktop/) (enable WSL 2 when it asks). |
| **Linux** | `curl -fsSL https://get.docker.com \| sh` then `sudo usermod -aG docker $USER` and log out/in. |

Check it works — this should print a version number:

```bash
docker --version
```

---

## Step 1 — Get SoniqBoom and start it (4 steps)

> **Prebuilt image.** `docker-compose.yml` pulls the multi-arch image (Intel/AMD + 64-bit
> ARM) `ghcr.io/sfcyris/soniqboom:latest`; each release is also tagged with its version
> (for example `:2.0.0`, and `:2.0` for the newest 2.0.x). To build from this source tree
> instead (only needed to modify SoniqBoom), comment out the `image:` line, uncomment
> `build: .` below it, and start with `docker compose up -d --build`: the first build takes
> a few minutes, as it compiles the retro-format players.

```bash
# 1. Download the code
git clone https://github.com/SFCyris/SoniqBoom.git
cd SoniqBoom

# 2. Put your music where the server can see it — either a folder you copy/move it into:
mkdir -p music
#    …or, on Mac/Linux, instead of that folder, a link to the folder your music is in:
#    ln -s /path/to/your/music music

# 3. Start it (Docker pulls the prebuilt image).  To leave out the online
#    collections, the scene information, the SoundFonts or the game-title lists,
#    first uncomment SONIQBOOM_COLLECTIONS / SONIQBOOM_SCENE_INFO /
#    SONIQBOOM_SOUNDFONTS / SONIQBOOM_GAME_TITLES in docker-compose.yml (see Step 2).
docker compose up -d

# 4. Create your administrator login: open the setup link from the log …
docker compose logs soniqboom 2>&1 | grep "First-run setup code" | tail -n 1
#    … or create it here (it asks for a username and a password):
#    docker compose exec soniqboom soniqboom-setadm --setup-admin
#      It prints: ✓ Admin '…' created  ·  Notified the running server (port 8080) — the change is live now
```

That's it — the server is running. Go to **Step 2** to open it.

> **Until an administrator exists, SoniqBoom is locked:** the web app, the API and the
> Subsonic apps refuse everything but the first-run page. Once the administrator exists,
> anyone who can reach SoniqBoom can create a Read-only account on the sign-in page; to
> turn that off, untick gear → **Users → Sign-up & passwords → Allow self-registration**.
>
> **The setup link.** Until an administrator exists, the first page is
> **Set up SoniqBoom**: it asks for a one-time **setup code** and the new administrator's
> name and password. The server writes the code to its log at every start while no
> administrator exists, on a line with a link that fills it in:
>
> ```
> First-run setup code: ABCD-EFGH-IJKL — to create the first administrator, open http://localhost:8080/#setup=ABCD-EFGH-IJKL (it fills the code in; where another host port maps to it, as with Docker, use that port) or enter the code in SoniqBoom in a browser. …
> ```
>
> Show it with `docker compose logs soniqboom 2>&1 | grep "First-run setup code" | tail -n 1`.
> On another machine, put the server's name or address in place of `localhost`. The link
> names the port inside the container (`8080`): where the host maps another port to it
> (`ports: "8090:8080"`), put that port in its place (`http://localhost:8090/#setup=…`). With
> **External access** on (gear → **Services**), the same line also has the Public address's link,
> "from another device". The page takes the code out of the address bar once it has read it;
> a link opened after the administrator exists shows the sign-in page.
> Don't share the code: whoever has it can create that administrator. It works for 24 hours
> (restart SoniqBoom for a new one) and only until an administrator exists. Each wrong code
> takes half a second, and after 50 wrong codes from one address that address waits up to
> 15 minutes. Behind a reverse proxy, set `FORWARDED_ALLOW_IPS` to the proxy's address
> (see [Configuration](#configuration)), or every visitor counts as that one
> address.
>
> **Or set it in `docker-compose.yml`.** `SONIQBOOM_ADMIN_USER` names the first
> administrator, and its password comes from a file (`SONIQBOOM_ADMIN_PASSWORD_FILE`, a
> Docker secret) or from `SONIQBOOM_ADMIN_PASSWORD`. The account is made at a start while
> no administrator exists; no setup code is written then. Once an administrator exists the
> variables change nothing (the log says so in one line), and they never reset a password.
> Uncomment the lines in `docker-compose.yml` before the first start:
>
> ```yaml
> services:
>   soniqboom:
>     environment:
>       - SONIQBOOM_ADMIN_USER=admin
>       - SONIQBOOM_ADMIN_PASSWORD_FILE=/run/secrets/soniqboom_admin_password
>     secrets:
>       - soniqboom_admin_password
>
> secrets:
>   soniqboom_admin_password:
>     file: ./admin_password.txt     # the password; a trailing line break is dropped
> ```
>
> The file wins when both are set. A plain `SONIQBOOM_ADMIN_PASSWORD` stays readable in
> `docker inspect`. A name or password the rules refuse is logged with the reason (never the
> password), and the setup code is written as without the variables.

> **Is it running?** `docker compose ps` should list `soniqboom` as **Up**, and as
> **healthy** once it has finished starting. To watch it start, run
> `docker compose logs -f` (Ctrl-C stops watching): it shows the startup banner with the
> version, the services and whether each is on, and the Config and Data paths.
> SoniqBoom's own messages, warnings and errors go to `/data/log/soniqboom.log` — follow
> them with `docker compose exec soniqboom tail -f /data/log/soniqboom.log`, or open
> gear → **Log**.

> **No `git`?** Download the ZIP instead: grab
> <https://github.com/SFCyris/SoniqBoom/archive/refs/heads/main.zip>, unzip it, and
> `cd` into the folder before running `docker compose up -d`.

---

## Step 2 — Open it and add your music

1. On **the same computer**, open a browser to **<http://localhost:8080>**.
2. Sign in with the username and password you made in Step 1 — or open the setup link
   from the log to create your administrator.
3. Home shows **First start** while the server has no music folder of its own: **Add /music**
   (your music is mounted there), then pick what you listen to, then press play on a first
   tune. Each step has **Skip**. Or, any time: the **gear icon** (top-right) → **Music
   folders** → **Folders** → **Add /music** (shown while no folder of your own is added; or
   type **`/music`** → **+ Add**).
4. Wait for the scan (about 2 minutes per 50,000 tracks). Done — press play.

The **📖** button in the header opens the user guide (also at
<http://localhost:8080/manual/>).

On its first start, a new deployment (an empty data volume) also switches on the
**online collections** (Modland, HVSC, Aminet, scene.org — their tunes are listed in
your library and fetched when you play them; the Modland catalogue needs about 1 GB more
memory) and downloads the **scene information**
(HVSC song lengths and STIL, the Modland checksum list, the UADE song database and
Demozoo, about 250 MB). It also downloads what SoniqBoom can't include: the
**SoundFonts** for MIDI that the server can fetch (GeneralUser GS, FluidR3 GM — already in
the image —, MuseScore General and TimGM6mb, about 250 MB) and the **TOSEC and Redump
game-title lists** (the TOSEC pack is a download of about 100 MB). To leave any of them out,
or pick some, set `SONIQBOOM_COLLECTIONS` / `SONIQBOOM_SCENE_INFO` /
`SONIQBOOM_SOUNDFONTS` / `SONIQBOOM_GAME_TITLES` (the `environment:` lines in
`docker-compose.yml`) before the first start (see [Configuration](#configuration)); after
it, add or remove them as described in [Handy commands](#handy-commands). The Roland
MT-32 / CM-32L ROMs for the MT-32 synth are never downloaded: they are Roland's, and only
your own copies can be used (gear → **Renderers → MIDI synths**).

---

## Step 3 — Connect from your phone or another computer

The server listens on port **8080** on the machine you started it on. From any other
device on the **same network**, open `http://<that-machine's-IP>:8080`.

Find the machine's IP address:

| On the server machine | Command |
|---|---|
| **Mac** | `ipconfig getifaddr en0`  (try `en1` on Wi-Fi if blank) |
| **Linux** | `hostname -I \| awk '{print $1}'` |
| **Windows** | `ipconfig`  → look for "IPv4 Address" |

Say it prints `192.168.1.50` — then on your phone's browser open
**`http://192.168.1.50:8080`** and sign in. (SoniqBoom starts on a touch layout on
phones and iPads. On an iPad or a large phone, tap **Desktop site** at the top for the
full layout, and the 📱 button in its header to come back. In any browser,
`http://192.168.1.50:8080/?ui=desktop` and `http://192.168.1.50:8080/?ui=mobile`
switch, and the choice is remembered.)

Subsonic apps (Amperfy, Symfonium, DSub, …) connect to the same address,
`http://192.168.1.50:8080`, with your SoniqBoom username and password. The multi-room
controller is at `http://192.168.1.50:8080/multiroom`.

Desktop Home (*SoniqBoom on your phone*, until **Hide**) and gear → **Account** →
**Subsonic apps** show a QR code to scan with the phone's camera: the server's **Public
address** (gear → **Services**), else the address the page is open at — none while that is
`localhost`. The same card names the Subsonic apps —
Amperfy tested with SoniqBoom, the others reported compatible — and creates an app password.

> **Can't connect from another device?** The server machine's firewall is probably
> blocking port 8080. Allow it, or temporarily turn the firewall off to test. For access
> over the **internet** (not just your home network), see *Automatic HTTPS* below — never
> expose port 8080 directly to the internet without TLS.

---

## Does my CPU (ARM vs AMD/Intel) matter?

**No — the commands above are identical on both.** `docker compose up -d` pulls the
image for whatever machine you run it on (and `--build` builds it for that machine). To confirm which you have:

```bash
uname -m
#  x86_64  → Intel/AMD (most cloud servers, most Windows/Linux desktops)
#  arm64 / aarch64 → Apple Silicon Mac, Raspberry Pi 4/5, ARM cloud servers
```

(`uname` is a Mac/Linux command. On **Windows**, run `docker version` and read the
**OS/Arch** line, or check Docker Desktop → Settings.)

The image is for **64-bit** Intel/AMD (`x86_64`) and ARM (`arm64`) systems. On a Raspberry
Pi, check the operating system as well: `dpkg --print-architecture` must print `arm64`. If
it prints `armhf`, the Pi runs a 32-bit OS (even when `uname -m` prints `aarch64`): install
the 64-bit Raspberry Pi OS. On any other CPU the build stops: `sunvoxrender` (the SunVox
Library) and `zxtune123` exist for these two only. `--build-arg ALLOW_MISSING_RENDERERS=1`
(below) builds without them; SunVox projects, the PSF family, S98, V2M, the ZX Spectrum
tracker modules, MED 2-4 modules and VGM files using chips other than the Sega PSG /
YM2612 then don't play.

**Building from source? Build on the machine you'll run it on** and you never have to think about architecture.
Several players are compiled from source during the build — libopenmpt
(`openmpt123`), the C64 SID chain (`sidplayfp` with reSIDfp), `libgme`, `psgplay`, `kssrender` (MSX KSS and MGSDRV, libkss), `dsfrender`
(Dreamcast DSF, Highly Theoretical), `milkyrender` (early DSIK `.dsm` modules, MilkyPlay),
`mlrender` (Musicline Editor, musicline_playback), `mdxrender` (X68000 MDX, portable_mdx),
`gt2reloc` (GoatTracker), `sunvoxrender` (SunVox, the SunVox Library), `furnace-headless`
(Furnace, FamiTracker and DefleMask, Furnace), `xmprender` (libxmp modules, libxmp), `sawteethrender`
(Sawteeth, NostalgicPlayer's player ported to C), `soundmonrender` (SoundMon 1.0 modules,
NostalgicPlayer's player ported to C), `midirender` (game MIDI and the OPL3 / OPN2 /
MT-32 MIDI synths, libADLMIDI, libOPNMIDI and munt's libmt32emu), the Amiga
`uade123`, the Atari-ST `sc68` and the bundled HivelyTracker and ST-Sound engines
(`hvl2wav`, `ym2wav`) — and
compiling them for a *different* CPU than your own (cross-building) can fail.
The build then stops and lists the missing players. Build on a machine of the target CPU;
or build with `docker compose build --build-arg SLIM=1` (then `docker compose up -d`) to
leave out `uade123` and `sc68` (AHX, the Amiga "exotica" formats and `.sc68` disks then
don't play), or with `--build-arg ALLOW_MISSING_RENDERERS=1` to finish the build without
whichever players are missing. A later `docker compose up -d --build` builds without the
argument again; to keep it, add it to `docker-compose.yml`
(`build: { context: ., args: { SLIM: "1" } }`).

### Plain `docker run` (without Compose)

```bash
# Use the prebuilt image (no local build; Docker fetches the right CPU automatically):
IMAGE=ghcr.io/sfcyris/soniqboom:latest
# …or build it yourself instead:  docker build -t soniqboom . && IMAGE=soniqboom

docker run -d --name soniqboom \
  -p 8080:8080 \
  -v /path/to/your/music:/music:ro \
  -v soniqboom-data:/data \
  --restart unless-stopped \
  --stop-timeout 90 \
  "$IMAGE"

docker exec -it soniqboom soniqboom-setadm --setup-admin
```

The last command asks for the administrator's username and password. (Or open the setup link
from `docker logs soniqboom 2>&1 | grep "First-run setup code"`, or add
`-e SONIQBOOM_ADMIN_USER=admin -e SONIQBOOM_ADMIN_PASSWORD_FILE=/run/secrets/…` with a
mounted password file before the first start.)

The `soniqboom-data` volume keeps everything — see [What goes where](#what-goes-where).

`--stop-timeout 90` gives a stop the time it needs to save the library: `docker stop`
waits only as long as the stop takes and kills the server after 90 s at most. Docker's
default of 10 s can cut a slow stop short. The Compose files set the same with
`stop_grace_period: 90s`.

### One image for both CPU types (advanced, for sharing/registries)

If you maintain a container registry and want a single tag that runs on both Intel and
ARM, build each CPU's image on a native machine of that CPU (or a CI runner), then join
them into one multi-arch tag:

```bash
# on an Intel/AMD machine:
docker buildx build --platform linux/amd64 -t <your-registry>/soniqboom:amd64 --push .
# on a 64-bit ARM machine:
docker buildx build --platform linux/arm64 -t <your-registry>/soniqboom:arm64 --push .
# then, on either:
docker buildx imagetools create -t <your-registry>/soniqboom:latest \
  <your-registry>/soniqboom:amd64 <your-registry>/soniqboom:arm64
```

A single `docker buildx build --platform linux/amd64,linux/arm64` on one machine
cross-builds the other CPU, which can stop at the missing-players check described above.

Anyone can then `docker pull <your-registry>/soniqboom:latest` and Docker fetches the
right CPU variant automatically.

The image contains GPL-licensed programs. If you publish it, also make their source code
available: `scripts/collect_third_party_sources.sh <dir>` downloads the upstream sources
of the programs the image builds or downloads (and of the in-browser SID engine), at the
pinned versions, and `scripts/collect_debian_sources.sh` downloads the source packages of
the Debian packages inside it. List those packages first, then run the script in a
`debian:trixie` container:

```bash
docker run --rm --entrypoint dpkg-query <image> \
  -W -f '${Package}\t${Version}\t${source:Package}\t${source:Version}\n' > packages.txt
docker run --rm -v "$PWD:/w" -w /w debian:trixie \
  bash scripts/collect_debian_sources.sh debian-sources packages.txt
```

See [THIRD-PARTY-LICENSES.md](THIRD-PARTY-LICENSES.md#source-code-for-distributed-binaries).

---

## What goes where

| Path | Purpose | How it's mounted |
|------|---------|------------------|
| `/music` | Your audio library | read-only (`-v /your/music:/music:ro`) — the server can't change your files |
| `/data`  | The library index, **user accounts**, settings, SoundFonts you add, saved share passwords and last.fm / ListenBrainz logins, logs, the cover-art and render caches, the cache of files played from network shares, and downloaded metadata indexes | a named volume (`soniqboom-data`) — **this is what you back up** |

Editing tags in the browser (Track Info → **Edit tags**) and **Save fetched lyrics to
files** write into your music files, so they need the music mounted without `:ro`.

Paths you type into SoniqBoom are paths inside the container — music folders under
`/music`, and the HVSC `DOCUMENTS` folder (gear → **Renderers → HVSC SID database**) too,
for example `/music/C64Music/DOCUMENTS`.

Inside `/data`:

- `/data/soniqboom` holds the settings file `SoniqBoom.conf` (network shares, folder
  aliases, services, sign-up and password rules, renderer, SID and HVSC settings, cache
  sizes), `prefs.json` and the cover-art and render caches (gear → **Storage & backup → Disk usage**
  counts these caches under **Library Data**; the render cache grows up to the size set
  under gear → **Storage & backup → Conversion cache**).
- `/data/soniqboom/soundfonts` holds the SoundFonts you add under gear → **Renderers →
  Soundfonts**. While it holds none, the General-MIDI SoundFont FluidR3_GM is added there
  when the server starts, so MIDI plays out of the box.
- `/data/credential.key` holds the key that saved network-share passwords and last.fm /
  ListenBrainz logins are encrypted with. It is created when it is first needed; keep it
  with the rest of `/data`.

All of it is kept when the container is re-created — after an update, or `docker compose
down` followed by `up`. The startup banner (`docker compose logs`) shows where the
settings file is (**Config:**).

A container from an image before 1.14.0 kept its settings, and the SoundFonts added in it,
inside the container, so after the first update to 1.14.0 or later, settings (shares,
services, sign-up and password rules, renderer settings, the *Re-apply automatically*
switches under gear → **Metadata**) need to be set once more; from then on they're kept.
Its SoundFonts go with the old container: to keep them, copy them out before you update
(`docker cp soniqboom:/app/soundfonts ./old-soundfonts`), then add them again under
gear → **Renderers → Soundfonts** (**↑ Upload .sf2/.sf3**). The new container can't read
that container's last.fm / ListenBrainz logins either: enter them again under gear →
**Account → Scrobbling**.

---

## Backups & recovery

Back up the `soniqboom-data` volume (`/data`): it holds the library index, the user
accounts (`users.json` with the `secret.key` it needs), the Subsonic apps' stars,
bookmarks and saved play queues (`subsonic_state.json`), the settings file and SoundFonts
(`/data/soniqboom`), the key for saved passwords and logins (`credential.key`), each
account's radio Favorites (`/data/radio`), the copies of the library database made before an
update converted it (`/data/backups`) and the logs. Caches you can leave out of the backup: `/data/cache/remote`, `/data/zip-extracts`
and `/data/soniqboom/cache`. Backups and restores
**never touch your music files** — all of this is just the index and settings.

If `users.json` is damaged, it is moved aside as `users.json.corrupt-<time>` and SoniqBoom
uses its copy `users.json.bak` (a damaged copy is moved aside as
`users.json.bak.corrupt-<time>`). If accounts load but none of them is an enabled
administrator (for example after `users.json` was edited by hand), the server writes a
setup code to its log at the next start, and **Create an administrator with the setup code**
on the sign-in page makes a new administrator; the other accounts keep working, and the log
records it as a recovery setup. If no account can be loaded although accounts existed
before — both files are damaged or gone, or `users.json` can't be read at all (for example a
permission error; the copy isn't used then) — sign-in stays locked for every account (the
DLNA Media Server, Beta, doesn't list or play anything either) until you put a good
`users.json` back (the running server picks it up within a few seconds; then click
**re-check** on the sign-in screen) or create an admin account — this starts a new account
list (the accounts in the unreadable file are not brought back):

```bash
docker compose exec soniqboom soniqboom-setadm --setup-admin
```

**Portable export.** For a self-contained copy of the library index — tracks, playlists,
ratings, play history and the music folder list — use gear → **Storage & backup → Backup → Export .sbz**.
`docker compose run --rm -v "${PWD}:/backup" soniqboom soniqboom export /backup/soniqboom.sbz`
writes one into the SoniqBoom folder instead (it only reads, so the server can keep running).
Each account's radio Favorites are in the `.sbz`; user accounts, the settings file and the
Subsonic apps' stars, bookmarks and play queues are not.

To restore one, copy the `.sbz` into the SoniqBoom folder (the one with
`docker-compose.yml`) and run these commands there (for the HTTPS setup, add
the same `-p` and `-f` you use for that setup — e.g. `-p soniqboom -f deploy/docker-compose.https.yml` — to each command). The import replaces
the library index; changes made since the export are lost. `soniqboom import` refuses to
run while the server is using `/data`, so stop it first:

```bash
docker compose stop
docker compose run --rm -v "${PWD}:/backup:ro" soniqboom soniqboom import /backup/soniqboom-2026-10-01.sbz
docker compose start
```

Use your file's name in the second command. With plain `docker run`, from the folder
holding the `.sbz` file (again with your file's name; with an image you built yourself, put
its name, e.g. `soniqboom`, in place of `ghcr.io/sfcyris/soniqboom:latest`):

```bash
docker stop soniqboom
docker run --rm -v soniqboom-data:/data -v "$PWD":/backup:ro ghcr.io/sfcyris/soniqboom:latest soniqboom import /backup/soniqboom-2026-10-01.sbz
docker start soniqboom
```

You can also restore from the browser: **↑ Import .sbz** under gear → **Storage & backup → Backup** replaces the
library index of the running server the same way and reports *Import complete* with the
number of tracks restored.

**On-disk snapshots.** The library index is stored as `library.json` under
`/data`, alongside automatic copies you can fall back to:

| File | What it is |
|------|-----------|
| `library.json` | the live index |
| `library.json.bak` | the previous write (rotated on each save) |
| `library.json.prev` | the last snapshot that **loaded cleanly on startup** — a stable "known good" copy |
| `library.aof` | recent changes not yet folded into `library.json` (replayed on the next start) |

**Restore by hand** — only if the index won't load (e.g. after a disk problem).
In the SoniqBoom folder, stop the server (`docker compose stop`), open a shell on the data
volume with `docker compose run --rm --entrypoint sh soniqboom` (for the HTTPS setup, add
the same `-p` and `-f` to each command), then in `/data` (`cd /data`):

```bash
cp library.json.prev library.json   # roll back to the last known-good snapshot
rm -f browse_cache.pickle            # the folder views' cache of the newer index (rebuilt as needed)
rm -f library.aof                    # optional: drop unmerged changes if the journal is suspect
```

Type `exit`, then start the server again (`docker compose start`) — it rebuilds its
in-memory indexes from `library.json` on boot. A fresh start also refreshes
`library.json.prev` once the restored snapshot loads cleanly.

---

## Updating to a newer version

Once a day SoniqBoom asks GitHub for the latest release (never in offline mode; switch it
off under gear → **About** → *Check for updates daily*). When a newer one is out,
admins see it there and in a notice, with the update commands for the image they run.
(Without Docker — a release ZIP or a `git clone`, see the README — the same place has a
one-click **Upgrade**, with a health check that puts the previous version back, and the library
database from before should the new version have converted it. After the restart it builds the
players that are missing or older than the new version uses, in the background; gear → **About** →
*Players* shows them, and names what needs `bash install.sh`. The Docker images contain
their players. A server that systemd or
launchd — a LaunchAgent or LaunchDaemon — runs as a service shows the update steps instead; for
launchd they unload the job (`launchctl bootout`), stop a server its `run.sh` left running
(`bash shutdown.sh` in the old folder), install the release, and load the job again
from its plist (`launchctl bootstrap`, after pointing the plist at the new folder; `sudo` for a
LaunchDaemon). launchd is recognised by the job label it gives the server's environment
(`XPC_SERVICE_NAME`), confirmed with `launchctl print`: the job runs this server or a script
that starts it, such as `run.sh`. A server started from Terminal, with `run.sh` too, has the
button.)

Use the block for the way you run SoniqBoom — run only that one. Updating from an image
before 1.14.0? First copy out the SoundFonts you added in it
(`docker cp soniqboom:/app/soundfonts ./old-soundfonts`; see [What goes where](#what-goes-where)).

**Prebuilt image** (the default `docker-compose.yml`, with its `image:` line):

```bash
docker compose pull
docker compose up -d              # restart on the new image; /data (and your library index) is kept
```

**Built from source** (`build: .` uncommented, `image:` commented out), in the SoniqBoom folder:

```bash
git pull
docker compose up -d --build      # rebuild + restart; /data (and your library index) is kept
```

Did your `docker-compose.yml` build from source without changes of yours (an older
SoniqBoom's file had `build: .` on)? The current file pulls the prebuilt image instead, so
after `git pull` `docker compose up -d --build` builds nothing and runs the image. To go on
building from source, uncomment `build: .` and comment out `image:` in it after `git pull`
(`build: ..` in `deploy/docker-compose.https.yml`), then run `docker compose up -d --build`.

Installed from the ZIP? Download the new ZIP, unzip it somewhere else, copy everything in
its `SoniqBoom-main` folder into your SoniqBoom folder (replacing the files there), make
your `docker-compose.yml` changes again, then run `docker compose pull` and `docker compose up -d`
in your SoniqBoom folder (`docker compose up -d --build` if you build from source).

**HTTPS setup** ([Automatic HTTPS](#automatic-https-access-over-the-internet)), with the
`-p` and `-f` you start it with. `deploy/docker-compose.https.yml` pulls the prebuilt image
too:

```bash
docker compose -p soniqboom -f deploy/docker-compose.https.yml pull
docker compose -p soniqboom -f deploy/docker-compose.https.yml up -d
```

**HTTPS setup, built from source** (`build: ..` uncommented, `image:` commented out in that
file):

```bash
git pull
docker compose -p soniqboom -f deploy/docker-compose.https.yml up -d --build
```

**Plain `docker run`:**

```bash
docker pull ghcr.io/sfcyris/soniqboom:latest
docker stop soniqboom
docker rm soniqboom
```

Then run the same `docker run` command as before. (With an image you built yourself, run
`git pull` and `docker build -t soniqboom .` in place of `docker pull`.)

**One click, with Watchtower (prebuilt image).** [Watchtower](https://watchtower.nickfedor.com/)
(the maintained `nickfedor/watchtower`) can pull the new image and recreate the container when
you click **Update with Watchtower** under gear → **About**. Add it to the
`docker-compose.yml` that runs the prebuilt image, label the SoniqBoom service, and pick a long
random token:

```yaml
services:
  soniqboom:
    image: ghcr.io/sfcyris/soniqboom:latest
    # … the rest of your soniqboom service as before …
    labels:
      - com.centurylinklabs.watchtower.enable=true

  watchtower:
    image: nickfedor/watchtower:latest
    container_name: watchtower
    restart: unless-stopped
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
    environment:
      - WATCHTOWER_LABEL_ENABLE=true          # only containers labelled as above
      - WATCHTOWER_HTTP_API_ENDPOINTS=update
      - WATCHTOWER_HTTP_API_TOKEN=change-this-to-a-long-random-token
    # no ports: SoniqBoom reaches it over the compose network
```

Run `docker compose up -d`, then enter `http://watchtower:8080` and the token under gear →
**About → Watchtower** and **Save**. The button asks Watchtower's HTTP API to update the
SoniqBoom image only (`ghcr.io/sfcyris/soniqboom`). The Docker socket goes to Watchtower's own
container, never to SoniqBoom's; don't publish Watchtower's port (8080, the same as
SoniqBoom's). With its HTTP API on, Watchtower updates only when asked. An image built from
source can't be updated this way: use the commands above.

Everything on `/data` is kept — the library index (so there is no full rescan), user
accounts, settings and SoundFonts. After the first update from an image before 1.14.0, set
the settings and last.fm / ListenBrainz logins once more (see [What goes where](#what-goes-where)).
Browser sign-ins are kept on `/data` too (`sessions.json`), so browsers stay signed in across
a restart; Subsonic apps sign in with every request. The version you're running is shown in
gear → **About**.

An update that changes the library database's format first copies its files to
`/data/backups/db-v<old>-<date-time>/`. An older SoniqBoom refuses to start on a database a
newer version wrote: to go back to an older image, restore that copy (or a backup of
`/data`) first.

---

## Automatic HTTPS (access over the internet)

The repo ships a Caddy setup that gets a real Let's Encrypt certificate automatically:

1. Point your domain's DNS at the host and open ports **80** and **443**.
2. Edit [`deploy/Caddyfile`](deploy/Caddyfile) — replace `music.example.com` with your domain.
3. If the Step 1 setup is running, stop it with `docker compose down` (your data volume,
   with your settings, is kept). `docker-compose.yml` settings you changed (the music
   folder, `:ro`, `TZ`, the `SONIQBOOM_*` lines) go into `deploy/docker-compose.https.yml`
   too: it has its own.

   `-p` must be the Step 1 setup's project name, so this setup uses the same data
   volume: the part before `_soniqboom-data` in `docker volume ls` (`soniqboom` for a git
   clone, `soniqboom-main` for a folder unzipped from the ZIP). Use the same `-p` and `-f`
   with every `docker compose` command for this setup. An HTTPS setup first started
   without `-p` uses its own volume, `deploy_soniqboom-data`: keep leaving `-p` out for
   that one.
4. On a new install, create your login before the first start — set `SONIQBOOM_ADMIN_USER`
   and its password file in `deploy/docker-compose.https.yml` (as in
   [Step 1](#step-1--get-soniqboom-and-start-it-4-steps)), or after the launch open
   `https://your-domain/#setup=<the code>` with the code from
   `docker compose -p soniqboom -f deploy/docker-compose.https.yml logs soniqboom 2>&1 | grep "First-run setup code"` —
   or run:

   ```bash
   docker compose -p soniqboom -f deploy/docker-compose.https.yml run --rm soniqboom \
     soniqboom-setadm --setup-admin
   ```

   It asks for the administrator's username and password.

5. Launch:

   ```bash
   docker compose -p soniqboom -f deploy/docker-compose.https.yml up -d
   ```

6. Open `https://your-domain`. The certificate is issued on the first request.

Here SoniqBoom is **not** published on the host — only Caddy is — so the single way in is
over TLS. (Prefer Traefik or nginx-proxy-manager? Point any reverse proxy at the
`soniqboom` container's port `8080`.) The compose file puts both on a network of their own,
`10.123.211.0/24` — outside Docker's default address pools (`172.17.0.0`–`172.31.255.255`,
`192.168.0.0/16`) — gives Caddy the fixed address `10.123.211.2`, lets every other container
take an address from `10.123.211.128/25` only (`ip_range`, so SoniqBoom, which starts first,
never takes Caddy's), and sets `FORWARDED_ALLOW_IPS` on the `soniqboom` service to exactly
Caddy's address: the visitor's address Caddy forwards counts — for the sign-in lockout and the
per-visitor limits of public share links — and not Caddy's own. If `10.123.211.0/24` is used on
your host or your LAN (`ip route` / `ipconfig` lists your networks; `docker network inspect`
lists Docker's), pick another private `/24` and change `subnet`, `ip_range`, Caddy's
`ipv4_address` and `FORWARDED_ALLOW_IPS` together. For another proxy, set
`FORWARDED_ALLOW_IPS` to that proxy's address — never `*`: with `*` the leftmost
`X-Forwarded-For` entry counts, which the client writes itself, so anyone could pick their
address (and slip past the lockout).

**Where Caddy can't see the visitors' addresses.** On Docker Desktop (macOS, Windows),
colima, rootless Docker, and for IPv6 visitors when the published ports go through Docker's
userland proxy (`docker-proxy`), connections reach the Caddy container from the gateway of
Docker's network or VM, not from the visitor — Caddy then forwards that one address for
everyone, and every visitor shares one budget for the sign-in lockout and for share links (a
busy share link can then answer "too many requests" to everyone, and a stranger's wrong
passwords lock the account for every address). To keep the visitors' own addresses, run the
reverse proxy on the host itself (Caddy or nginx installed there, in front of SoniqBoom's
published port — see *Behind nginx*), or, on Linux, run Caddy with `network_mode: host` and
point it at `127.0.0.1:8080` (publish SoniqBoom on `127.0.0.1:8080` and set
`FORWARDED_ALLOW_IPS` to the address the host's connections come from, the network's gateway).

#### Upgrading an HTTPS deployment

The HTTPS compose file changed with the share links (2.4.0): it now defines the network above
and the trusted address. If you run `deploy/docker-compose.https.yml` from an older checkout —
or copied it into your own compose file — take the new file (or copy its `networks:` sections,
`ipv4_address`, `ip_range` and the `FORWARDED_ALLOW_IPS` line), then recreate both containers:

```bash
docker compose -p soniqboom -f deploy/docker-compose.https.yml down
docker compose -p soniqboom -f deploy/docker-compose.https.yml up -d
```

(`down` keeps the data volume; it removes the containers and the old default network, which
the new network replaces.) A copy that trusted every address (`*`, an earlier draft) must not keep
that value.

### Behind nginx

Retro formats (Amiga modules, SID, MIDI, …) are rendered on first play, and audio is
streamed while it renders. With nginx in front, turn off response buffering for the
audio streams (web player, Subsonic apps and internet radio), allow long reads, keep
the port in the `Host` header, and pass WebSocket upgrades through:

```nginx
# in the http { } block
map $http_upgrade $connection_upgrade {
    default upgrade;
    ''      close;
}

# in the server { } block
client_max_body_size 4g;    # .sbz imports and SoundFont uploads

location / {
    proxy_pass http://127.0.0.1:8080;
    proxy_http_version 1.1;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Host $http_host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection $connection_upgrade;
    proxy_read_timeout 300s;
    proxy_send_timeout 300s;
}

location ~ ^/(api/stream/|api/stations/relay/|channels/|rest/(stream|download|radioStream|getTranscodeStream)) {
    proxy_pass http://127.0.0.1:8080;
    proxy_http_version 1.1;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Host $http_host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_buffering off;
    proxy_read_timeout 300s;
    proxy_send_timeout 300s;
}
```

Keep the `Host` (or `X-Forwarded-Host`) header as above, or changes made in the browser
are refused (403). Which proxy's `X-Forwarded-For` is trusted:

- **nginx and SoniqBoom installed on the same machine** (no Docker): nginx connects over
  loopback, which is trusted as it is.
- **nginx on the host, SoniqBoom in Docker** (`-p 8080:8080`): nginx connects from the Docker
  bridge's gateway, not from loopback — e.g. `172.17.0.1`; `docker network inspect bridge`
  (or the compose network's name) shows it as `Gateway`. Set
  `FORWARDED_ALLOW_IPS=172.17.0.1` (that address) on the container, and publish the port on
  loopback only (`-p 127.0.0.1:8080:8080`) so nothing else reaches it.
- **A proxy on another machine**: its address.

Without it every visitor counts as the proxy: one shared budget for the sign-in lockout and
for share links, and a channel takes 3 listeners in all (its limit per address). Never set `*`. Request bodies are
limited to 16 MB (sign-in and the other `/api/auth/` requests to 64 KB); **Import .sbz** and
SoundFont uploads may be up to 4 GB, and with *Play SID in browser* on, a browser sends the
SID audio it rendered (up to 64 MB) to the server's render cache — let them through the
proxy (nginx: `client_max_body_size`).

Audio that is still rendering or being converted to another format is also sent with
`X-Accel-Buffering: no`, so nginx streams it even where the second location is missing.

**Channels** (`/channels/<token>/stream.mp3` or `.aac`) are endless streams: a listener
stays connected for hours, receiving audio all the time, so the 300 s read timeout above is
never reached. They are sent with `X-Accel-Buffering: no` as well; with buffering on in some
other proxy, a player waits for the proxy's buffer to fill before it starts and the ICY
track titles arrive late. Channel URLs, like share links, start with `share_base_url` from
`SoniqBoom.conf` (gear → **Services → External access**) while that is on and an address is
set, else with the address the page was opened at — set it when the proxy changes the `Host`
header or answers at another name. Each channel that is playing
runs one ffmpeg encoder on the server however many people listen (at most 4 channels at
once, 2 of them from one account, 16 listeners per channel, 3 from one address — behind a
proxy, set `FORWARDED_ALLOW_IPS` as above, or every listener counts as the proxy's address). Some
receivers play only plain `http://` URLs: with the HTTPS setup below, such a device needs
the server's plain-HTTP address on your network.

HTTP status 499 lines for `/api/tracks/<id>/waveform` in the nginx log are normal: the
player cancels that request when you skip to another track.

### Single sign-on

Besides its own passwords, SoniqBoom signs people in through a reverse proxy's user
header or through an OpenID Connect provider. Both are off until an admin turns them
on under gear → **Users → Sign-in**, and both end in an ordinary SoniqBoom sign-in.
Password sign-in stays available. Subsonic apps don't use either: they sign in with
an API key or an app password from gear → **Account** (an account the single sign-on created
makes one without a password, right after signing in through the proxy, or within 10
minutes of signing in with the provider).

**Reverse-proxy header.** The proxy signs every request in and names the user in a
header (`Remote-User` by default; a groups header such as `Remote-Groups` is optional).
SoniqBoom honours the header only on a connection that comes from an address in
**Trusted proxy addresses** — the proxy's own address, or a network of at most /16
(IPv6 /64). The address is the one that opened the connection, never one read from
`X-Forwarded-For`; it is known exactly when the server runs with the `soniqboom` command
(the Docker image and `run.sh` do). From any other address the header is ignored and
logged. The proxy must set or remove the header on every request it passes on, so a
visitor can't send their own.

Trust only the proxy itself. With Docker, enter the proxy container's address and don't
publish SoniqBoom's port: connections to a published port can reach the server from the
Docker network's gateway address (Docker Desktop and the userland proxy do this), so a
trusted gateway or a trusted Docker network would let anyone send the header. The
**Sign-in** page shows the address the page itself reached the server from.

- The header names an existing, enabled account (the case of the letters doesn't matter).
  With **Create accounts for new users** on, an unknown name gets a new account with the
  chosen role (Read-only or Edit); otherwise it is refused, and so is a disabled account.
- With an **Admin group** and the groups header set, a member of that group is an admin.
  An account the header created goes back to the chosen role when it leaves the group;
  the last enabled admin stays one. A request without the groups header leaves the role
  as it is; an empty groups header means no groups. While no enabled admin exists, single
  sign-on creates no account and makes nobody an admin: create the first admin with the
  setup code or `soniqboom-setadm`.
- A request with the user header or the groups header twice is refused.
- The header always wins: a browser still signed in as someone else is signed in as the
  header's user (the other sign-in ends), and a name with no usable account signs the
  browser out.
- `/rest` (Subsonic), share links (`/s/…`), channel URLs (`/channels/…`) and cast / DLNA
  links (`/cast/…`, `/dlna/…`) never read the header.
- **Proxy logout address**: **Sign out** sends the browser there, so the proxy's own
  sign-in ends too.

Leave these paths out of the proxy's sign-in, so they reach SoniqBoom without it:

- `/rest/` — Subsonic apps, which sign in with SoniqBoom's own API keys and app passwords.
- `/s/` and `/assets/` — share links, and the scripts and styles their pages load, for
  visitors without an account.
- `/channels/` — channel streams and their M3U / PLS files, for internet-radio players and
  receivers.
- `/cast/` and `/dlna/` — when casting (Beta) or the DLNA Media Server (Beta) reaches
  SoniqBoom through the proxy: receivers and DLNA devices can't sign in.

Authelia / Authentik with Caddy:

```
music.example.com {
    @public path /rest/* /s/* /assets/* /channels/* /cast/* /dlna/*
    handle @public {
        reverse_proxy soniqboom:8080
    }
    handle {
        forward_auth authelia:9091 {
            uri /api/authz/forward-auth
            copy_headers Remote-User Remote-Groups
        }
        reverse_proxy soniqboom:8080
    }
}
```

With Authentik's outpost instead (`forward_auth http://authentik-outpost:9000 { uri
/outpost.goauthentik.io/auth/caddy copy_headers X-Authentik-Username X-Authentik-Groups }`), set the
header names under **Sign-in** to `X-Authentik-Username` and `X-Authentik-Groups`. Check that
the proxy replaces or removes these headers when a visitor sends them.

nginx `auth_request` (Authelia):

```nginx
location / {
    auth_request /authelia;
    auth_request_set $user   $upstream_http_remote_user;
    auth_request_set $groups $upstream_http_remote_groups;
    proxy_set_header Remote-User   $user;      # always set: a visitor's own header is replaced
    proxy_set_header Remote-Groups $groups;
    proxy_pass http://127.0.0.1:8080;
    # … the headers and timeouts from "Behind nginx" above
}
location ~ ^/(rest|s|assets|channels|cast|dlna)/ {
    proxy_set_header Remote-User   "";     # no sign-in here, and never a visitor's header
    proxy_set_header Remote-Groups "";
    proxy_pass http://127.0.0.1:8080;
    # … the headers and timeouts from "Behind nginx" above
}
location = /authelia {
    internal;
    proxy_pass http://authelia:9091/api/authz/auth-request;
    proxy_set_header X-Original-Method $request_method;
    proxy_set_header X-Original-URL $scheme://$http_host$request_uri;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header Content-Length "";
    proxy_pass_request_body off;
}
```

**OpenID Connect** (Authentik, Keycloak, Authelia, Pocket ID, Zitadel, Google, …):

1. Set **Public address** (gear → **Users → Sign-in**) to the address people open
   SoniqBoom at, e.g. `https://music.example.com`. The provider returns to
   `<public address>/api/auth/oidc/callback` — the page shows the exact address.
   (Share links start with the same address while **Services → External access** is on.)
2. At the provider, create an OAuth2 / OpenID Connect application: confidential client,
   Authorization Code flow, that return address as its redirect URI, scopes
   `openid profile email` (and the provider's groups scope for an admin group).
3. Under **OpenID Connect** enter the **Issuer** (the address whose
   `/.well-known/openid-configuration` the provider serves), the **Client ID** and the
   **Client secret**, a **Button label**, and turn it on. **Test provider** reads the
   provider's settings and keys. Use an `https://` issuer: with `http://` the client
   secret and the sign-in travel unencrypted.

The sign-in uses the Authorization Code flow with PKCE (S256), a one-time `state` tied
to the browser and a `nonce`; the ID token must be signed with RS256, PS256 or ES256 by
a key the provider publishes, for this client, by this issuer, and be current. The
client secret is stored encrypted in `SoniqBoom.conf` and never shown again.

- An account is linked to the provider by its subject id at the first sign-in: to the
  account with the same user name (**Link an existing account by user name**, off by
  default), or to the account whose email under **Accounts** is the provider's verified
  email (**Link an existing account by verified email**, off by default; an unverified
  email never links). From then on, renaming the user at the provider changes nothing.
  Turn on linking by user name when the provider controls the user names, as your own
  Authelia, Authentik or Keycloak does. Leave it off with a provider where people pick
  their own name: there, someone could take a name that matches an account here and
  take that account over.
  An admin's account is linked by user name only when the token puts the person in the
  **Admin group**; otherwise the admin signs in with the password, or links by verified
  email. A name outside SoniqBoom's user-name rules (2–64 letters, digits, `.`, `_`, `-`)
  never links.
- **Create accounts for new users**, **Role of new accounts**, **Groups claim** and
  **Admin group** work as for the header (a token without the groups claim leaves the
  role as it is). With a provider anyone can sign up at (Google, a public GitLab, an
  Authentik with open enrolment), **Create accounts for new users** lets anyone in, so
  leave it off there. Accounts the sign-on created don't receive per-user data from a
  restored backup: create the account first, and the sign-on links to it.
- **Password sign-in for administrators only** hides the password form for everyone else
  and closes sign-up (admins always keep their password, the way in when the provider is
  down). It applies while the OpenID Connect sign-in is available. The account password
  of everyone else then signs in nowhere: not on the page, not in Subsonic apps (`p=`,
  HTTP Basic, or a token made from the account password), not in stream links. Their
  Subsonic apps sign in with a Subsonic app password or an API key, and stream links
  with an app password (gear → **Account**); an app that still sends the account
  password gets "Wrong username or password" with that advice. An app password can't be
  the same as the account password.
- In offline mode a provider on the internet can't be reached, and the sign-in page says
  so; one on the local network keeps working.
- **Unlink** under **Accounts** forgets an account's link, so its next sign-in links again.

---

## Configuration

| Variable | Default | Notes |
|----------|---------|-------|
| `SONIQBOOM_DATA_DIR` | `/data` | Where the library index, user accounts, logs, the network-share and archive caches and downloaded metadata indexes are written (set in the image). |
| `XDG_DATA_HOME` | `/data` | SoniqBoom keeps `SoniqBoom.conf`, `prefs.json` and the cover-art and render caches in `$XDG_DATA_HOME/soniqboom` (set in the image). |
| `SONIQBOOM_CREDENTIAL_KEY_FILE` | `/data/credential.key` | The file holding the key saved network-share passwords and last.fm / ListenBrainz logins are encrypted with (set in the image). |
| `SONIQBOOM_CONF` | not set | Full path of the settings file, e.g. `/data/SoniqBoom.conf` — wins over `XDG_DATA_HOME` for that one file. |
| `TZ` | container default | Set e.g. `Europe/Berlin` for correct log/scan timestamps. |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1,::1` | The reverse proxy whose `X-Forwarded-For` / `-Proto` are trusted (uvicorn's setting): the visitor address the sign-in lockout, the setup code's limit and the share links' limits count. Exactly your proxy's address (the HTTPS compose file sets Caddy's); never `*` — the leftmost entry, which the client writes, would count. |
| `SONIQBOOM_ADMIN_USER` | not set | The first administrator's name, made at a start while no administrator exists (no setup code then). Once one exists: ignored, with one info line; never a password reset. |
| `SONIQBOOM_ADMIN_PASSWORD_FILE` | not set | A file holding that administrator's password (a Docker secret, e.g. `/run/secrets/soniqboom_admin_password`); a trailing line break is dropped. Wins over `SONIQBOOM_ADMIN_PASSWORD`. |
| `SONIQBOOM_ADMIN_PASSWORD` | not set | The password in plain text instead (readable in `docker inspect`). The server's own programs don't inherit it. |
| `SONIQBOOM_COLLECTIONS` | `yes` | Read at a new deployment's first start only: which online collections to switch on — `yes`, `no`, or a comma-separated list of `modland`, `hvsc`, `aminet`, `sceneorg`. Any other value adds none. |
| `SONIQBOOM_SCENE_INFO` | `yes` | Read at a new deployment's first start only: which scene information to download — `yes`, `no`, or a comma-separated list of `hvsc`, `modland`, `songdb`, `demozoo`. Any other value adds none. |
| `SONIQBOOM_SOUNDFONTS` | `yes` (the image) | Read at a new deployment's first start only: which SoundFonts to download — `yes`, `no`, or a comma-separated list of `generaluser`, `fluidr3`, `musescore`, `timgm6mb`. Any other value adds none. Outside the Docker image (not set): none. |
| `SONIQBOOM_GAME_TITLES` | `yes` (the image) | Read at a new deployment's first start only: which game-title lists to download — `yes`, `no`, or a comma-separated list of `tosec`, `redump`. Any other value adds none. Outside the Docker image (not set): none. |
| `SONIQBOOM_SUBSONIC_CORS` | `1` | Set to `0` to stop web-based Subsonic players hosted on other sites from calling `/rest`. Native apps are not affected. |
| `SONIQBOOM_CORS_ORIGINS` | not set | Comma-separated list of web origins (e.g. `https://dashboard.example.com`) allowed to call `/api` from a browser, with the browser's SoniqBoom sign-in. By default only SoniqBoom's own pages can; a page of any other origin — another port of the same host included — can't change anything through `/api` or open its live connections (403). |
| `SONIQBOOM_FRAME_ANCESTORS` | not set | Space- or comma-separated list of web origins whose pages may show SoniqBoom's web UI in a frame (by default only SoniqBoom's own pages can). |
| `SONIQBOOM_LASTFM_API_KEY`, `SONIQBOOM_LASTFM_API_SECRET` | not set | Your last.fm API account's key and shared secret. last.fm scrobbling only works when both are set; ListenBrainz needs neither. The last.fm session key entered under gear → **Account** must be one issued for this same API key (last.fm's `auth.getSession`). |
| `SONIQBOOM_SCAN_WORKERS` | half the usable CPUs (2–16) | Number of parallel scan processes (1–64). |
| `SONIQBOOM_RENDER_SLOTS` | half the usable CPUs (at least 2) | Number of retro-format renders and cached ffmpeg conversions that can run at once (2–64). |
| `SONIQBOOM_PLAYBACK_IO_THREADS` | 4 × the usable CPUs (32–128) | Number of threads that read the files being played (4–256). |
| `SONIQBOOM_INSTALL_TYPE` | set in the image | `docker-prebuilt` in the published image, `docker-source` in one you build: the update notice shows the matching update commands. |
| `SONIQBOOM_OFFLINE` | `0` | Set to `1` to make no requests to hosts on the internet — at start-up, in the background or when a feature is used: the update check, the radio directory, station streams and logos, lyrics, artist info and photos, radio covers, Demozoo, the song database, the Modland index and catalogue, online collections (HVSC, Aminet, scene.org), game-title lists, last.fm / ListenBrainz (scrobbles stay queued until it is off again), and SoundFont and ffmpeg downloads. Those features then answer as if the service were unreachable. Hosts on the local network (`localhost`, private and link-local addresses, `.local` names), such as a NAS holding your network shares, are still reached. Same as `"offline": true` in `SoniqBoom.conf`. |

"Usable CPUs" respects a container's CPU limit (`--cpuset-cpus`, `--cpus`, an LXC core limit, a systemd `CPUQuota=`).

Some `SoniqBoom.conf` settings can also be given as environment variables, which win over
the file: `SONIQBOOM_CONVERSION_CACHE_DIR`, `SONIQBOOM_ART_CACHE_DIR`,
`SONIQBOOM_SOUNDFONTS_DIR` (`/data/soniqboom/soundfonts` in the image; while the folder
holds no SoundFont, the server links in the one named by `SONIQBOOM_DEFAULT_SOUNDFONT`,
FluidR3_GM in the image, when it starts), `SONIQBOOM_DISCOGS_TOKEN` (a Discogs
personal access token, used to find covers for the song a radio station is playing; set
this way, gear → Metadata → Discogs shows it as set and can't change it) and
`SONIQBOOM_RADIO_ART_LOOKUP` (`false` turns that cover lookup off, so the station's
artist and title aren't sent to MusicBrainz or Discogs). Services (web UI, the
`soniqboom services` command or the file), network shares and the sign-up and password
rules (web UI or the file) can't be set by environment variables.

To change the **host** port, edit the mapping in `docker-compose.yml` (`"9000:8080"`
publishes on 9000) rather than the in-container port.

---

## Handy commands

```bash
docker compose logs -f          # watch the server's console output (startup banner)
docker compose exec soniqboom tail -f /data/log/soniqboom.log
                                # follow SoniqBoom's own log (also gear → Log)
docker compose exec soniqboom curl -s http://127.0.0.1:8080/api/health
                                # is it answering, which version, which services are on
docker compose restart          # restart it
docker compose stop             # stop it; docker compose start starts it again
docker compose down             # stop and remove the container (keeps your data volume)
docker compose exec soniqboom soniqboom-setadm -user bob -passwd 'pw-1234' -role readonly
                                # add another user (roles: admin, edit, readonly;
                                # new users default to admin)
docker compose exec soniqboom soniqboom-setadm -user bob -passwd 'new-password'
                                # reset a password
docker compose exec soniqboom soniqboom-setadm -user bob -disable
                                # block sign-in (-enable lets them in again)
docker compose exec soniqboom soniqboom services list
                                # optional services (subsonic, multiroom, cast (Beta),
                                # dlna_server (Beta)); enable / disable <name>, then restart
docker compose exec soniqboom soniqboom collections add
                                # switch on the online collections (all, or name some:
                                # modland hvsc aminet sceneorg); `collections list` lists them
docker compose exec soniqboom soniqboom scene-info add
                                # download the scene information (all, or name some:
                                # hvsc modland songdb demozoo); `scene-info list` lists them
docker compose exec soniqboom soniqboom soundfonts add
                                # download the SoundFonts (all, or name some: generaluser
                                # fluidr3 musescore timgm6mb); `soundfonts list` lists them
docker compose exec soniqboom soniqboom game-titles add
                                # download the TOSEC and Redump game-title lists (both, or
                                # name one); `game-titles remove tosec` deletes one
docker compose exec soniqboom soniqboom collections remove aminet
                                # switch a collection off (name one or more, or all)
docker compose exec soniqboom soniqboom scene-info remove demozoo
                                # withdraw a source's scene information and delete its
                                # download (name one or more, or all)
```

A running SoniqBoom takes `add` and `remove` within about 10 seconds (after a download it
is already doing), otherwise its next start does; no restart is needed. `collections remove`
switches a collection off: its tunes leave the library, while ratings, plays, stars and
playlist entries stay for when it is added again. `scene-info remove` withdraws what that
source filled in (your own edits stay), stops applying it after scans and deletes its
download. Song lengths the UADE song database filled in stay, and so do artist names the
Modland checksum list filled in, until the file is read again. For `hvsc`, the downloaded
song lengths and STIL are no longer used for your own SID files — the values already
stored on your SID tracks stay — and the download is deleted while the HVSC collection is
off (the collection keeps it for its own tunes). `remove` needs one or more names, or
`all`. Their progress shows under gear → **Online collections** (where each collection can be
switched off again), gear → **Metadata** and gear → **Renderers → HVSC SID database**.

`add` leaves what is already there as it is, and says so: a collection that is on, or
that your library already holds as a root folder — a network share of its site or a
mirror, or a folder named after it (Aminet, Modland, HVSC or C64Music, scene.org) — and
scene information already downloaded (for HVSC, also when it comes from your HVSC folder
or the HVSC collection). To add such a collection anyway, switch it on under gear →
**Online collections** (for a share of Modland's own `/pub/modules`, remove that share first).

`soniqboom-setadm` flags are spelled in full (`-user`, `-passwd`, `-role`,
`-display-name`, `-disable`, `-enable`). With **Require strong passwords** on (gear →
**Users**), passwords set here follow that rule too.

After 15 wrong passwords at the sign-in page within 15 minutes, that account can't sign
in for 15 minutes, even with the right password; `docker compose restart` ends that early.

---

## Notes

- **Base image.** Debian 13 ("trixie") with Python 3.12; the container runs `soniqboom`
  under `tini`, and Docker's health check asks `/api/health` every 30 seconds.
- **Renderers degrade gracefully.** If a format won't play, the player names the package
  it needs; everything else keeps working. The image includes every player: ffmpeg from
  Debian; FluidSynth 2.6.4 (with Debian's General-MIDI SoundFont), AdPlug 2.4 with adplay 1.9,
  libopenmpt / openmpt123 0.8.10, sidplayfp 3.2.3 (with the reSIDfp engine), libgme 0.6.6, psgplay, sc68, `kssrender` (MSX KSS and MGSDRV
  songs, built from libkss with the MGSDRV driver), `dsfrender` (Dreamcast and Naomi DSF, built from Highly Theoretical and
  psflib), `milkyrender` (early DSIK `.dsm` modules, built from MilkyPlay), `mlrender`
  (Musicline Editor tunes uade renders as silence, built from musicline_playback),
  `mdxrender` (Sharp X68000 MDX songs, built from portable_mdx), `gt2reloc` (GoatTracker
  songs, built from GoatTracker 2.77), `sunvoxrender` (SunVox projects, built from the
  SunVox Library 2.1.4d), `furnace-headless` (Furnace, FamiTracker and DefleMask modules, built from Furnace
  0.6.8.3), `xmprender` (the modules only libxmp plays and the packed Amiga modules
  SoniqBoom converts, built from libxmp 4.7.4), `sawteethrender` (Sawteeth songs, compiled
  from SoniqBoom's own source), `soundmonrender` (SoundMon 1.0 modules, compiled from
  SoniqBoom's own source), `midirender` (game MIDI — XMI, DMX MUS, HMI — and MIDI on
  OPL3 / OPN2 FM or an MT-32, built from libADLMIDI 1.6.2.1, libOPNMIDI 1.6.2 and munt 2.8.4;
  no MT-32 ROMs are included — an administrator enters the folder holding their own under
  gear → **Renderers → MIDI synths**) and
  `uade123` (Amiga AHX and the ~175 Amiga "exotica" players) compiled
  from source; the prebuilt zxtune123; and the bundled ST-Sound (`.ym`) and
  HivelyTracker (`.hvl`) engines.
  The image build stops if any of them is missing, if adplay, kssrender, dsfrender,
  milkyrender, mlrender, mdxrender, xmprender, sawteethrender, soundmonrender or midirender (on OPL3 and OPN2) renders its short test tune as silence, or if gt2reloc
  with sidplayfp, sunvoxrender or furnace-headless renders an example song of its own
  source as silence (unless built with
  `--build-arg ALLOW_MISSING_RENDERERS=1`). gear → **Renderers → Show all engines** shows
  each one and the version it reports.
- **LHA archives.** The image reads `.lha` / `.lzh` archives with its built-in readers —
  header levels 0–3 and the methods `-lh0-`, `-lh1-`, `-lh4-` … `-lh7-`, `-lz4-`, `-lz5-`
  and `-lzs-` — and an archive packed with another method (`-lh2-`, `-lh3-`, `-pm0-` …
  `-pm2-`, `-lk7-`) with the `lha` program of lhasa 0.6.0, built from source.
- **Face The Music.** `.ftm` modules (and `FTM.title` names in archives) play through the
  image's libopenmpt 0.8.10; a module saved without its samples doesn't play. A FamiTracker
  `.ftm` module is told apart by its content and plays through `furnace-headless`, as
  does a DefleMask `.dmf` module (X-Tracker, DSMI Compact and Software Visions `.dmf`
  modules play through libopenmpt).
- **Slim image.** `docker build --build-arg SLIM=1 -t soniqboom .` leaves out `uade123`
  and `sc68` (AHX, the Amiga "exotica" family and native `.sc68` disks); every other
  format still plays.
- **Memory** scales with library size (the whole index is held in RAM). Budget accordingly
  for six-figure collections.
- **Modland catalogue** (optional; a new deployment switches it on unless
  `SONIQBOOM_COLLECTIONS` leaves it out — gear → **Online collections**): the container
  reaches `ftp.modland.com` over HTTPS for the index and over FTP (port 21, passive mode)
  for index updates and for the tunes it downloads — when you play a tune or open its
  Track Info (for most formats), and, with *For tunes shown in lists*, the SC68, SNDH and
  console chiptune files (NSF, NSFe, GBS, HES, KSS, AY, SAP) shown in a list. A firewall in
  front of it must allow both. With the catalogue on, plan for about 1 GB more memory.
- **Online collections** (optional; a new deployment switches them on unless
  `SONIQBOOM_COLLECTIONS` leaves them out — gear → **Online collections**), over
  HTTPS: `6581.nl` (HVSC: its song-length list and STIL, then the `.sid` files), `aminet.net`
  (Aminet: its index and category names, then the uploads with their readme) and
  `archive.scene.org` (scene.org: its folder listings, then the files). Each reads its index
  when you switch it on, on the schedule you pick (daily, weekly, every 2 weeks or monthly),
  with **Refresh now**, again after a failed read, and shortly after a start that finds its
  index missing or out of date (as after an update); it downloads a tune when you play it,
  when it is about to play or when you open its Track Info.
- **Other downloads** you start under gear → **Metadata** (and a new deployment's first
  start, unless `SONIQBOOM_SCENE_INFO` / `SONIQBOOM_GAME_TITLES` leave them out) reach their
  own sites over HTTPS:
  `ftp.modland.com` (Scene origin), `raw.githubusercontent.com` and `api.github.com`
  (song database, and its check for newer data), `data.demozoo.org` (Demozoo; also once by
  itself after an update that needs a newer Demozoo index) and `www.tosecdev.org` (TOSEC);
  Redump lists come from `redump.org` over plain HTTP (port 80).
- **Other outbound connections**, each only when the feature is used:
  - each radio station's own server, for its stream (the address the station gives, HTTP or
    HTTPS), and, for Subsonic apps, each favourite station's logo address;
  - Radio Browser (`*.api.radio-browser.info`, HTTPS): its country list when the world
    directory is opened and the stored copy is missing or more than a week old; a
    country's stations when you open that country (refreshed daily); station matches for a
    search in the Stations view — typed (two or more characters), or with **Show all** or
    Enter (Enter: any length) — and in the phone page's Radio → Browse search (two or more
    characters); a directory station's details, when they aren't stored yet, as its row is
    hovered or focused in a list or when it is played (also by a multi-room room or a
    Subsonic app) or added to Favorites; and a click report when a directory station is
    played;
  - `lrclib.net` and `api.lyrics.ovh` for lyrics, for a track whose tags hold none (never for
    retro formats other than MIDI); at the first lookup, and then at most every 30 minutes
    while lookups are made, both are also asked how fast they answer;
  - `musicbrainz.org`, `www.wikidata.org` and `*.wikipedia.org` for artist info (Track
    Info, and Subsonic apps' artist info), and `upload.wikimedia.org` for the artist photos
    Subsonic apps show;
  - `musicbrainz.org` and `coverartarchive.org` (its images come from `archive.org`), and
    `api.discogs.com` (and the image address it names) with a Discogs token, for the cover
    of the song a station is playing, and when **Test token** (gear → Metadata → Discogs)
    checks a token;
  - `api.listenbrainz.org` / `ws.audioscrobbler.com` (last.fm) for scrobbling, once an
    account is connected (a scrobble that couldn't be sent is tried again every minute,
    from startup on);
  - downloads you start under gear → **Renderers** (the SoundFonts also at a new
    deployment's first start, unless `SONIQBOOM_SOUNDFONTS` leaves them out): the SoundFonts
    under **Download known soundfonts** come from Dropbox (`dropbox.com`,
    `dropboxusercontent.com`), SourceForge (`sourceforge.net` and its download mirrors),
    `ftp.osuosl.org` and `raw.githubusercontent.com` (three more there are links to their own pages, for your
    browser), and **Download bundled ffmpeg** (offered when ffmpeg is missing or incomplete)
    from `github.com`.

  With `SONIQBOOM_OFFLINE=1` (see [Configuration](#configuration)) the server contacts none
  of the hosts in these notes; network shares on your own network still work.
- **API reference.** `http://<host>:8080/api/docs` lists SoniqBoom's HTTP API (sign in first).
- **MIDI** plays with the General-MIDI SoundFont FluidR3_GM (Debian's `fluid-soundfont-gm`)
  out of the box; add richer SoundFonts later under gear → **Renderers → Soundfonts**
  (they're stored in `/data/soniqboom/soundfonts`, on the volume).
- **Casting (Beta) and the DLNA Media Server (Beta).** The image includes the Python
  packages casting uses (`pychromecast`, `pyatv`, `async-upnp-client`). Both casting and the DLNA
  Media Server find devices or announce themselves by multicast on your network (the
  DLNA Media Server on UDP port 1900) and give devices the server's own address, so on
  Docker's default network they see the container's internal address instead of your
  machine's. They need the container on the host's network (on a Linux host:
  `network_mode: host` in place of `ports:` in `docker-compose.yml`, or `--network host`
  in place of `-p` with `docker run`).
- **Licences and source code**: each [GitHub release](https://github.com/SFCyris/SoniqBoom/releases)
  includes the source code of the third-party programs in the prebuilt image, a list of its
  Debian packages and their source packages — see [THIRD-PARTY-LICENSES.md](THIRD-PARTY-LICENSES.md#source-code-for-distributed-binaries).
- **Backups & recovery**: see the [section above](#backups--recovery) — copy the
  `soniqboom-data` volume, export a portable `.sbz`, or restore from the on-disk
  `library.json.prev` known-good snapshot.
