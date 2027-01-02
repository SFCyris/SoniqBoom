// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * settings_search.js — Settings' search, without the DOM: every setting as a
 * static entry, and the query over them.
 *
 * An entry is ``{ id, page, section, label, keywords, roles }`` (and for a
 * control another module draws once its page loads, ``dynamic: true`` with
 * ``within``: the element on the page that holds it).  ``id`` is the control's
 * element id; choosing a result opens its page, waits for the control (a
 * page's data loads as it shows) and focuses it — admin.js ``_goAnchor``.
 * The manifest is static so a search finds a setting on a page that has not
 * loaded yet; tests/js/settings_w4.test.mjs walks the Settings template and
 * fails for a control without an entry here.
 *
 * Imported by admin.js only.
 */

import { YOU_PAGES } from './settings_link.js';

/** The pages' names, as the rail shows them. */
export const PAGE_TITLES = {
  playback: 'Playback', appearance: 'Appearance', account: 'Account',
  'music-folders': 'Music folders', 'library-options': 'Library options',
  'online-collections': 'Online collections', metadata: 'Metadata',
  renderers: 'Renderers', services: 'Services', users: 'Users',
  storage: 'Storage & backup', log: 'Log', about: 'About',
};

const ALL = Object.freeze(['admin', 'edit', 'readonly']);
const ADMIN = Object.freeze(['admin']);
// (share links and channels: accounts that may make them — core/shares.py)
const MAKERS = Object.freeze(['admin', 'edit']);

// [id, section, label, keywords] per page; roles follow the page (the You
// pages are everyone's) unless an entry says otherwise.  An id is a control's
// or, for a list another module fills (folders, users, soundfonts …), the
// list's own element; ``dynamic`` ids are drawn with their page's data
// (services, online collections, Sign-in) inside ``within``.
const P = {
  playback: [
    ['setting-crossfade', 'Playing music', 'Crossfade (seconds)', 'fade overlap gapless transition'],
    ['setting-level-tags', 'Playing music', 'Use loudness tags', 'replaygain r128 sound check itunnorm volume leveling normalize loudness'],
    ['setting-stream-quality', 'Playing music', 'Streaming quality', 'bitrate kbps mobile data saver transcode mp3'],
    ['setting-preload-buffer', 'Playing music', 'Preload buffer (seconds)', 'buffering stutter network'],
    ['setting-convert-delay', 'Playing music', '“Converting…” notice delay (ms)', 'rendering notice dsd alac slow'],
    ['setting-stereo-width-own', 'Playing music', 'Stereo width of retro tunes', 'headphones mono panning amiga separation'],
    ['setting-endless', 'Playing music', 'Play looping tunes endlessly', 'loop forever repeat tracker chiptune'],
    ['setting-shuffle-replay', 'Playing music', 'Let shuffle repeat tracks you’ve heard', 'random repeat'],
    ['setting-autoplay', 'Playing music', 'Autoplay', 'keep playing radio similar end of queue continue autoplay'],
    ['setting-queue-sync', 'Playing music', 'Sync the play queue across devices', 'resume queue other device subsonic'],
    ['setting-logic-tracks', 'Playing music', 'Logic Pro export: audio tracks', 'daw stems channels instruments'],
  ],
  appearance: [
    ['setting-ui-style', 'Look', 'Style', 'retro hi-fi modern look skin'],
    ['setting-theme', 'Look', 'Theme', 'dark mode light mode colours colors'],
    ['setting-open-on', 'Look', 'Open on', 'home start page landing last view startup'],
    ['setting-viz-enabled', 'Visualizations', 'Enable visualizations', 'animation motion'],
    ['setting-viz-nowplaying', 'Visualizations', 'Now-playing', 'oscilloscope crt vu meter player screen'],
    ['setting-sid-wasm-playback', 'Visualizations', 'Play SID in browser', 'wasm c64 experimental voices'],
    ['setting-viz-admin', 'Visualizations', 'Live diagrams in Settings', 'scan flow cache cascade ftp lanes', { roles: ADMIN }],
  ],
  account: [
    ['btn-change-password', 'Password', 'Change password…', 'password sign in login'],
    ['setting-lb-token', 'Scrobbling', 'ListenBrainz user token', 'scrobble listens'],
    ['setting-lastfm-sk', 'Scrobbling', 'last.fm session key', 'scrobble lastfm'],
    ['btn-save-account', 'Scrobbling', 'Save scrobble tokens', 'scrobble'],
    ['btn-copy-subsonic-url', 'Subsonic apps', 'Subsonic server address (Copy)', 'url opensubsonic app client dsub symfonium amperfy tested'],
    ['subsonic-phone-qr', 'Subsonic apps', 'QR code for your phone', 'phone mobile scan camera qr code address'],
    ['my-subsonic-password', 'Subsonic apps', 'Subsonic app password', 'token salt hash generate'],
    ['my-api-keys', 'Subsonic apps', 'API keys for Subsonic apps', 'opensubsonic apikey key'],
    ['my-shares', 'Links and channels', 'Your share links', 'public link share', { roles: MAKERS }],
    ['my-channels', 'Links and channels', 'Your channels', 'stream 24/7 radio', { roles: MAKERS }],
  ],
  'music-folders': [
    ['admin-add-path', 'Folders', 'Folder path on the server', 'add folder music library directory local path'],
    ['btn-admin-browse-dir', 'Folders', 'Browse… (folders on the server)', 'folder picker'],
    ['admin-add-alias', 'Folders', 'Alias (optional)', 'folder name label'],
    ['admin-scan-zips', 'Folders', 'Scan ZIPs (new folder)', 'zip archives'],
    ['btn-admin-add-dir', 'Folders', 'Add folder', 'add music'],
    ['net-protocol', 'Network share', 'Protocol', 'nas smb ftp webdav sftp network share samba cifs'],
    ['net-host', 'Network share', 'Host', 'nas server address ip'],
    ['net-share', 'Network share', 'Share name', 'smb samba'],
    ['net-path', 'Network share', 'Path', 'folder on the share'],
    ['net-webdav-url', 'Network share', 'Address (WebDAV)', 'webdav url nextcloud'],
    ['net-anonymous', 'Network share', 'Guest access', 'anonymous'],
    ['net-user', 'Network share', 'Username', 'login account'],
    ['net-pass', 'Network share', 'Password', 'login credentials'],
    ['net-alias', 'Network share', 'Alias (optional)', 'share name label'],
    ['btn-net-test', 'Network share', 'Test connection', 'network share'],
    ['btn-net-connect', 'Network share', 'Connect share', 'network share nas add'],
    ['admin-dir-list', 'Folders', 'Your music folders and shares', 'rescan remove scan index'],
    ['admin-ftp-pool-section', 'FTP connection pools', 'FTP connection pools', 'ftp workers connections pool scan stream'],
    ['admin-freshness-section', 'Auto-refresh (remote shares)', 'Auto-refresh (remote shares)', 'checking shares for changes remote share poll interval check now'],
    ['setting-scan-zips', 'Scanning', 'Scan ZIPs', 'zip archives'],
    ['setting-scan-remote-zips', 'Scanning', 'Scan ZIPs on remote shares', 'zip network'],
    ['setting-startup-reconcile-scan', 'Scanning', 'Rescan local folders after startup', 'reconcile startup scan'],
    ['btn-scan-pause', 'Scan', 'Pause scan', 'scanning'],
    ['btn-scan-stop', 'Scan', 'Stop scan', 'scanning cancel'],
    ['btn-admin-reindex', 'Index', 'Rebuild search index', 'reindex rebuild index full rescan'],
    ['repair-tracker-only', 'Repair garbled metadata', 'Only tracker / chiptune files', 'repair titles'],
    ['btn-repair-scan', 'Repair garbled metadata', 'Scan for garbled titles', 'repair metadata mojibake'],
    ['btn-repair-start', 'Repair garbled metadata', 'Repair now', 'fix titles'],
    ['btn-repair-cancel', 'Repair garbled metadata', 'Cancel repair', ''],
    ['btn-flaccheck-start', 'Find damaged FLAC files', 'Check FLAC files', 'damaged corrupt broken incomplete flac missing audio gaps silence'],
    ['btn-flaccheck-cancel', 'Find damaged FLAC files', 'Stop', 'damaged flac check'],
  ],
  'library-options': [
    ['setting-filter-duplicates', 'Lists', 'Hide duplicates in search', 'dedup duplicate'],
    ['setting-dedup-folders', 'Lists', 'Hide duplicates when browsing folders', 'dedup duplicate'],
    ['setting-offline-tracks', 'Lists', 'Tracks on unavailable drives', 'offline missing drive share'],
    ['setting-unplayable-tracks', 'Lists', 'Tracks that can’t be played', 'unplayable broken'],
    ['setting-skip-short-tunes', 'Playing through a list', 'Skip short tunes', 'jingle short length skip'],
    ['setting-daw-exports', 'Features', 'Offer Logic Pro and MIDI exports', 'daw stems export'],
    ['setting-display-startup-logo', 'Features', 'Show the logo when the page opens', 'splash startup intro'],
  ],
  'online-collections': [
    ['setting-modland-catalog', 'Modland', 'Modland catalogue', 'online collection ftp modland tracker'],
    ['setting-modland-scope', 'Modland', 'Tunes (Modland)', 'formats scope'],
    ['setting-modland-subsonic', 'Modland', 'Show catalogue tunes to Subsonic apps', 'subsonic dlna'],
    ['setting-modland-tune-details', 'Modland', 'Read details of tunes not played yet', 'metadata'],
    ['btn-modland-refresh', 'Modland', 'Refresh now (Modland)', 'update index'],
    ['setting-modland-interval', 'Modland', 'How often to update the index (Modland)', 'schedule interval'],
    ['setting-online-hvsc', 'HVSC', 'Show HVSC in the library', 'online collection high voltage sid c64 6581.nl', { dynamic: true, within: 'online-collections-list' }],
    ['setting-online-hvsc-opt-replace_modland', 'HVSC', 'Leave Modland’s HVSC folder out', 'duplicate', { dynamic: true, within: 'online-collections-list' }],
    ['setting-online-hvsc-opt-local_docs', 'HVSC', 'Use its song lengths and STIL for my own SID files', 'songlengths stil', { dynamic: true, within: 'online-collections-list' }],
    ['setting-online-aminet', 'Aminet', 'Show Aminet in the library', 'online collection amiga mods', { dynamic: true, within: 'online-collections-list' }],
    ['setting-online-sceneorg', 'scene.org', 'Show scene.org in the library', 'online collection demoscene music', { dynamic: true, within: 'online-collections-list' }],
    ['setting-online-hvsc-subsonic', 'HVSC', 'Show its tunes to Subsonic apps (HVSC)', 'subsonic dlna', { dynamic: true, within: 'online-collections-list' }],
    ['btn-online-hvsc-refresh', 'HVSC', 'Refresh now (HVSC)', 'update index', { dynamic: true, within: 'online-collections-list' }],
    ['setting-online-hvsc-interval', 'HVSC', 'How often to update the index (HVSC)', 'schedule interval', { dynamic: true, within: 'online-collections-list' }],
    ['setting-online-aminet-subsonic', 'Aminet', 'Show its tunes to Subsonic apps (Aminet)', 'subsonic dlna', { dynamic: true, within: 'online-collections-list' }],
    ['btn-online-aminet-refresh', 'Aminet', 'Refresh now (Aminet)', 'update index', { dynamic: true, within: 'online-collections-list' }],
    ['setting-online-aminet-interval', 'Aminet', 'How often to update the index (Aminet)', 'schedule interval', { dynamic: true, within: 'online-collections-list' }],
    ['setting-online-sceneorg-subsonic', 'scene.org', 'Show its tunes to Subsonic apps (scene.org)', 'subsonic dlna', { dynamic: true, within: 'online-collections-list' }],
    ['btn-online-sceneorg-refresh', 'scene.org', 'Refresh now (scene.org)', 'update index', { dynamic: true, within: 'online-collections-list' }],
    ['setting-online-sceneorg-interval', 'scene.org', 'How often to update the index (scene.org)', 'schedule interval', { dynamic: true, within: 'online-collections-list' }],
  ],
  metadata: [
    ['setting-use-folder-art', 'Covers and lookups', 'Use folder art', 'cover.jpg folder.jpg artwork'],
    ['setting-folder-art-names', 'Covers and lookups', 'Folder art filenames', 'cover folder jpg png'],
    ['setting-online-cover-lookup', 'Covers and lookups', 'Look up missing covers online', 'musicbrainz cover art archive discogs artwork'],
    ['setting-generated-covers', 'Covers and lookups', 'Draw covers for retro music', 'generated artwork'],
    ['setting-csdb-lookup', 'Covers and lookups', 'Show CSDb data for SID tunes', 'c64 scene database'],
    ['setting-discogs-token', 'Discogs', 'Discogs personal access token', 'covers api key'],
    ['btn-discogs-save', 'Discogs', 'Save Discogs token', ''],
    ['btn-discogs-test', 'Discogs', 'Test Discogs token', ''],
    ['btn-discogs-remove', 'Discogs', 'Remove Discogs token', ''],
    ['setting-igdb-client-id', 'IGDB game covers', 'IGDB client id', 'twitch game covers api'],
    ['setting-igdb-client-secret', 'IGDB game covers', 'IGDB client secret', 'twitch api'],
    ['btn-igdb-save', 'IGDB game covers', 'Save IGDB credentials', ''],
    ['btn-igdb-test', 'IGDB game covers', 'Test IGDB credentials', ''],
    ['btn-igdb-remove', 'IGDB game covers', 'Remove IGDB credentials', ''],
    ['setting-lyrics-writeback', 'Lyrics', 'Save fetched lyrics to files', 'lrc lyrics tags'],
    ['md-hvsc-rescan', 'HVSC (SID)', 'Rescan SID lengths', 'songlengths hvsc sid'],
    ['btn-scene-refresh', 'Scene origin (Modland)', 'Download / refresh the Modland index', 'scene composer group'],
    ['btn-scene-apply', 'Scene origin (Modland)', 'Apply scene origin to library', ''],
    ['setting-modland-filename-game', 'Scene origin (Modland)', 'Guess game from Modland file names', 'game name'],
    ['md-songdb-refresh', 'Song database', 'Download / refresh the song database', 'audacious-uade-tools amiga'],
    ['md-songdb-apply', 'Song database', 'Apply the song database to library', ''],
    ['md-songdb-reset', 'Song database', 'Reset song database enrichment', ''],
    ['md-songdb-autoapply', 'Song database', 'Re-apply the song database after each scan', 'automatic'],
    ['md-demozoo-refresh', 'Scene groups (Demozoo)', 'Download / refresh the Demozoo index', 'demoscene groups'],
    ['md-demozoo-apply', 'Scene groups (Demozoo)', 'Apply Demozoo to library', ''],
    ['md-demozoo-reset', 'Scene groups (Demozoo)', 'Reset Demozoo enrichment', ''],
    ['md-demozoo-autoapply', 'Scene groups (Demozoo)', 'Re-apply Demozoo after each scan', 'automatic'],
    ['setting-game-from-archive', 'Game names', 'Game from archive names', 'tosec redump game title'],
    ['md-gt-dl-tosec', 'Game names', 'Download TOSEC', 'game titles'],
    ['md-gt-rm-tosec', 'Game names', 'Remove TOSEC', ''],
    ['md-gt-stop-tosec', 'Game names', 'Stop TOSEC download', ''],
    ['md-gt-del-tosec', 'Game names', 'Delete the downloaded TOSEC pack', ''],
    ['md-gt-dl-redump', 'Game names', 'Download Redump', 'game titles'],
    ['md-gt-rm-redump', 'Game names', 'Remove Redump', ''],
    ['md-gt-stop-redump', 'Game names', 'Stop Redump download', ''],
    ['md-gt-del-redump', 'Game names', 'Delete the downloaded Redump lists', ''],
    ['md-game-tags-remote', 'Game names', 'Read game names on network shares too', 'file tags'],
    ['btn-md-game-tags', 'Game names', 'Read game names from file tags', 'tags'],
    ['btn-md-game-tags-cancel', 'Game names', 'Cancel reading game names', ''],
    ['setting-genre-names', 'Genres and albums', 'Game and group names as genres', 'genre'],
    ['setting-retro-album-folder', 'Genres and albums', 'Album from folder name for retro formats', 'album folder'],
  ],
  renderers: [
    ['btn-renderer-refresh', 'Status', 'Check the engines again', 'renderer engine status installed missing ffmpeg sidplayfp needs attention'],
    ['setting-render-prewarm', 'Playback preparation', 'Prepare upcoming tracks in advance', 'prewarm render cache'],
    ['setting-uade-vu-meters', 'Playback preparation', 'Per-voice VU meters for Amiga modules', 'uade voices'],
    ['hvsc-source-online', 'HVSC SID database', 'HVSC: download from the internet', 'high voltage sid songlengths stil 6581.nl'],
    ['hvsc-source-local', 'HVSC SID database', 'HVSC: local DOCUMENTS folder', 'songlengths stil'],
    ['setting-hvsc-path', 'HVSC SID database', 'HVSC DOCUMENTS folder', 'hvsc path songlengths'],
    ['btn-save-hvsc', 'HVSC SID database', 'Save HVSC & reload', ''],
    ['btn-hvsc-download-now', 'HVSC SID database', 'Check HVSC now', 'update download'],
    ['btn-rescan-sids', 'HVSC SID database', 'Re-extract SID metadata', 'sid lengths'],
    ['btn-hvsc-cleanup', 'HVSC SID database', 'Clean up auto-imported HVSC folders', ''],
    ['setting-sid-duration', 'SID duration without HVSC', 'SID duration (seconds)', 'default length song length'],
    ['setting-sid-model', 'SID fidelity', 'SID chip model', '6581 8580 resid'],
    ['setting-sid-model-force', 'SID fidelity', 'Force model over tune’s own choice', '6581 8580'],
    ['setting-sid-filter', 'SID fidelity', 'Filter emulation', 'sid filter'],
    ['setting-sid-fcurve', 'SID fidelity', 'Filter curve', 'sid filter 6581'],
    ['setting-sid-digiboost', 'SID fidelity', '8580 digiboost (louder digi samples)', 'sid samples'],
    ['btn-save-sidfid', 'SID fidelity', 'Save SID options', ''],
    ['setting-amiga-resampler', 'Amiga, stereo & endings', 'Amiga resampler', 'paula a500 a1200 filter'],
    ['setting-stereo-width', 'Amiga, stereo & endings', 'Stereo width of retro tunes (server)', 'mono headphones separation panning'],
    ['setting-tracker-loops', 'Amiga, stereo & endings', 'Tracker modules: play the song', 'loops repeat'],
    ['setting-tracker-fade', 'Amiga, stereo & endings', 'Tracker modules: fade-out', 'ending'],
    ['setting-chip-loops', 'Amiga, stereo & endings', 'Console tunes: play the loop', 'chiptune loops'],
    ['setting-chip-fade', 'Amiga, stereo & endings', 'Console tunes: fade-out', 'ending'],
    ['setting-sid-fade', 'Amiga, stereo & endings', 'SID tunes: fade-out', 'ending'],
    ['btn-save-render-options', 'Amiga, stereo & endings', 'Save render options', ''],
    ['setting-midi-synth', 'MIDI synths', 'Standard MIDI files', 'midi synth fluidsynth soundfont opl opn2 mt-32'],
    ['setting-game-midi-synth', 'MIDI synths', 'Game MIDI (XMI, MUS, HMI, GMF)', 'adlib opl doom'],
    ['setting-mt32-rom-dir', 'MIDI synths', 'MT-32 ROM folder', 'roland mt32 munt'],
    ['btn-check-mt32', 'MIDI synths', 'Check MT-32 ROM folder', ''],
    ['btn-save-midi-synths', 'MIDI synths', 'Save MIDI synths', ''],
    ['btn-sf-upload', 'Soundfonts', 'Upload a soundfont (.sf2/.sf3)', 'soundfont midi'],
    ['admin-sf-list', 'Soundfonts', 'Installed soundfonts', 'soundfont default delete'],
    ['setting-path-uade123', 'Advanced: engine paths', 'uade123 (Amiga exotica)', 'engine path binary'],
    ['setting-path-gme', 'Advanced: engine paths', 'gme (chiptune)', 'engine path binary'],
    ['setting-path-adplay', 'Advanced: engine paths', 'adplay (AdLib)', 'engine path binary'],
    ['setting-path-psgplay', 'Advanced: engine paths', 'psgplay (Atari SNDH)', 'engine path binary'],
    ['setting-path-sc68', 'Advanced: engine paths', 'sc68 (Atari/Amiga SC68)', 'engine path binary'],
    ['setting-path-zxtune123', 'Advanced: engine paths', 'zxtune123 (PSF consoles, S98, V2)', 'engine path binary'],
    ['setting-path-kssrender', 'Advanced: engine paths', 'kssrender (MSX / Master System KSS, MGSDRV)', 'engine path binary'],
    ['setting-path-dsfrender', 'Advanced: engine paths', 'dsfrender (Dreamcast / Naomi DSF)', 'engine path binary'],
    ['setting-path-milkyrender', 'Advanced: engine paths', 'milkyrender (early DSIK modules)', 'engine path binary'],
    ['setting-path-mlrender', 'Advanced: engine paths', 'mlrender (Musicline Editor)', 'engine path binary'],
    ['setting-path-mdxrender', 'Advanced: engine paths', 'mdxrender (X68000 MDX)', 'engine path binary'],
    ['setting-path-gt2reloc', 'Advanced: engine paths', 'gt2reloc (GoatTracker 2)', 'engine path binary'],
    ['setting-path-sunvoxrender', 'Advanced: engine paths', 'sunvoxrender (SunVox)', 'engine path binary'],
    ['setting-path-furnace', 'Advanced: engine paths', 'furnace (FamiTracker, DefleMask)', 'engine path binary'],
    ['setting-path-xmprender', 'Advanced: engine paths', 'xmprender (libxmp modules)', 'engine path binary'],
    ['setting-path-sawteethrender', 'Advanced: engine paths', 'sawteethrender (Sawteeth)', 'engine path binary'],
    ['setting-path-soundmonrender', 'Advanced: engine paths', 'soundmonrender (SoundMon 1.0)', 'engine path binary'],
    ['setting-path-midirender', 'Advanced: engine paths', 'midirender (OPL3 / OPN2 / MT-32 MIDI)', 'engine path binary'],
    ['btn-save-renderer-paths', 'Advanced: engine paths', 'Save engine paths', ''],
  ],
  services: [
    ['svc-toggle-subsonic', 'Network services', 'OpenSubsonic REST API', 'subsonic service apps', { dynamic: true, within: 'services-list' }],
    ['svc-toggle-multiroom', 'Network services', 'Multiroom controller', 'multi-room rooms sync service', { dynamic: true, within: 'services-list' }],
    ['svc-toggle-cast', 'Network services', 'Cast / AirPlay / DLNA (outgoing) — Beta', 'chromecast airplay dlna renderer tv speaker service', { dynamic: true, within: 'services-list' }],
    ['svc-toggle-dlna_server', 'Network services', 'DLNA Media Server (incoming) — Beta', 'upnp dlna server service', { dynamic: true, within: 'services-list' }],
    ['svc-toggle-sharing', 'Network services', 'Public share links', 'share link public service', { dynamic: true, within: 'services-list' }],
    ['svc-toggle-channels', 'Network services', 'Channels (24/7 streams)', 'radio stream icecast service', { dynamic: true, within: 'services-list' }],
    ['ext-access-toggle', 'External access', 'Reached from outside your network', 'external access internet reverse proxy domain share_base_url phone qr code'],
    ['setting-external-address', 'External access', 'Public address (external base URL)', 'external base url share_base_url domain reverse proxy', { within: 'services-public-address' }],
    ['phone-card-toggle', 'External access', 'Show “SoniqBoom on your phone” on Home', 'phone card qr code apps advertise mobile hide'],
    ['setting-cast-link-max-hours', 'Cast (Beta)', 'Longest cast link (hours)', 'cast link expiry'],
    ['system-channels-section', 'Channels', 'Everyone’s channels (Stop, Revoke URL, Delete)', 'channels streams radio on air listeners'],
    ['setting-subsonic-folder-albums', 'Subsonic / OpenSubsonic API', 'Group album-less tracks into folder albums', 'subsonic albums'],
  ],
  users: [
    ['btn-users-add', 'Accounts', 'Add user', 'account new user create'],
    ['users-new-username', 'Add user', 'Username (new user)', 'account create'],
    ['users-new-password', 'Add user', 'Password (new user)', 'account create'],
    ['users-new-display', 'Add user', 'Display name (new user)', 'account create'],
    ['users-new-role', 'Add user', 'Role (new user)', 'admin edit read-only readonly'],
    ['users-new-submit', 'Add user', 'Add user (create)', ''],
    ['users-list-title', 'Accounts', 'Accounts: roles, enabled, libraries, passwords', 'user role delete disable library access alias'],
    ['all-shares-section', 'Share links', 'Everyone’s share links', 'public link share revoke', { roles: ADMIN }],
    ['setting-self-registration', 'Sign-up & passwords', 'Allow self-registration', 'sign up register'],
    ['setting-strong-passwords', 'Sign-up & passwords', 'Require strong passwords', 'password policy'],
    ['sso-base', 'Sign-in', 'Public address', 'base url share_base_url domain', { dynamic: true, within: 'sso-section' }],
    ['sso-p-enabled', 'Sign-in', 'Sign in with the proxy’s user header', 'sso reverse proxy authelia authentik remote-user forward auth', { dynamic: true, within: 'sso-section' }],
    ['sso-p-trusted', 'Sign-in', 'Trusted proxy addresses', 'sso reverse proxy', { dynamic: true, within: 'sso-section' }],
    ['sso-p-header', 'Sign-in', 'User header', 'sso remote-user', { dynamic: true, within: 'sso-section' }],
    ['sso-p-groups', 'Sign-in', 'Groups header', 'sso', { dynamic: true, within: 'sso-section' }],
    ['sso-p-admin', 'Sign-in', 'Admin group (proxy)', 'sso', { dynamic: true, within: 'sso-section' }],
    ['sso-p-auto', 'Sign-in', 'Create accounts for new users (proxy)', 'sso', { dynamic: true, within: 'sso-section' }],
    ['sso-p-role', 'Sign-in', 'Default role (proxy)', 'sso', { dynamic: true, within: 'sso-section' }],
    ['sso-p-logout', 'Sign-in', 'Proxy logout address', 'sso sign out', { dynamic: true, within: 'sso-section' }],
    ['sso-o-enabled', 'Sign-in', 'Sign in with an OpenID Connect provider', 'oidc openid sso oauth keycloak authentik', { dynamic: true, within: 'sso-section' }],
    ['sso-o-label', 'Sign-in', 'Button label (OpenID Connect)', 'oidc', { dynamic: true, within: 'sso-section' }],
    ['sso-o-issuer', 'Sign-in', 'OpenID Connect issuer', 'oidc provider url', { dynamic: true, within: 'sso-section' }],
    ['sso-o-client', 'Sign-in', 'Client ID (OpenID Connect)', 'oidc', { dynamic: true, within: 'sso-section' }],
    ['sso-o-secret', 'Sign-in', 'Client secret (OpenID Connect)', 'oidc', { dynamic: true, within: 'sso-section' }],
    ['sso-o-scopes', 'Sign-in', 'Scopes (OpenID Connect)', 'oidc', { dynamic: true, within: 'sso-section' }],
    ['sso-o-uclaim', 'Sign-in', 'User name claim', 'oidc', { dynamic: true, within: 'sso-section' }],
    ['sso-o-gclaim', 'Sign-in', 'Groups claim', 'oidc', { dynamic: true, within: 'sso-section' }],
    ['sso-o-admin', 'Sign-in', 'Admin group (OpenID Connect)', 'oidc', { dynamic: true, within: 'sso-section' }],
    ['sso-o-auto', 'Sign-in', 'Create accounts for new users (OpenID Connect)', 'oidc', { dynamic: true, within: 'sso-section' }],
    ['sso-o-role', 'Sign-in', 'Default role (OpenID Connect)', 'oidc', { dynamic: true, within: 'sso-section' }],
    ['sso-o-linkname', 'Sign-in', 'Link an existing account by user name', 'oidc', { dynamic: true, within: 'sso-section' }],
    ['sso-o-linkmail', 'Sign-in', 'Link an existing account by verified email', 'oidc', { dynamic: true, within: 'sso-section' }],
    ['sso-o-hide', 'Sign-in', 'Password sign-in for administrators only', 'oidc sso password hide', { dynamic: true, within: 'sso-section' }],
  ],
  storage: [
    ['btn-cache-refresh', 'Conversion cache', 'Refresh cache stats', 'disk usage'],
    ['setting-conv-cache-mb', 'Conversion cache', 'Conversion cache size (MB)', 'transcode render cache size disk'],
    ['btn-conv-cache-apply', 'Conversion cache', 'Apply conversion cache size', ''],
    ['btn-cache-clear-transcoded', 'Conversion cache', 'Clear transcoded only', 'delete cache'],
    ['btn-cache-clear-all', 'Conversion cache', 'Clear all conversion cache', 'delete cache'],
    ['setting-remote-cache-mb', 'Remote cache', 'Remote cache size (MB)', 'network share cache size disk'],
    ['btn-remote-cache-apply', 'Remote cache', 'Apply remote cache size', ''],
    ['btn-clear-art-cache', 'Other caches', 'Clear art cache', 'covers delete'],
    ['btn-clear-waveforms', 'Other caches', 'Clear waveforms', 'delete'],
    ['btn-clear-agg-cache', 'Other caches', 'Clear aggregation cache', 'delete'],
    ['btn-clear-remote-cache', 'Other caches', 'Clear remote cache', 'delete'],
    ['btn-clear-zip-extract', 'Other caches', 'Clear ZIP extract cache', 'delete'],
    ['btn-clear-lyrics-cache', 'Other caches', 'Clear lyrics cache', 'delete'],
    ['btn-admin-export', 'Backup', 'Export backup (.sbz)', 'backup export download save library'],
    ['btn-admin-import-trigger', 'Backup', 'Import backup (.sbz)', 'restore backup import'],
  ],
  log: [
    ['setting-log-level', 'Log levels', 'Application log', 'log level debug info warning verbosity'],
    ['setting-access-log', 'Log levels', 'HTTP access log', 'access log requests'],
    ['log-show', 'Recent lines', 'Show (all, warnings, errors)', 'log filter errors warnings'],
    ['log-filter', 'Recent lines', 'Filter the log', 'search text'],
    ['log-lines-select', 'Recent lines', 'Lines shown', 'log lines'],
    ['log-auto-refresh', 'Recent lines', 'Auto-refresh the log', 'live tail'],
    ['btn-refresh-logs', 'Recent lines', 'Refresh the log', ''],
    ['btn-copy-logs', 'Recent lines', 'Copy the lines shown', 'clipboard'],
  ],
  about: [
    ['btn-update-check', 'Updates', 'Check for updates now', 'update version upgrade new release'],
    ['btn-update-upgrade', 'Updates', 'Upgrade', 'update install'],
    ['btn-update-skip', 'Updates', 'Skip this version', 'update'],
    ['setting-update-check', 'Updates', 'Check for updates daily', 'update automatic'],
    ['btn-players-update', 'Players', 'Check players', 'players renderers sunvox update rebuild missing try again'],
    ['setting-players-auto', 'Players', 'Update players automatically', 'players renderers build automatic'],
    ['setting-watchtower-url', 'Update by hand', 'Watchtower URL', 'docker update container'],
    ['setting-watchtower-token', 'Update by hand', 'Watchtower API token', 'docker'],
    ['btn-watchtower-save', 'Update by hand', 'Save Watchtower settings', ''],
    ['btn-update-watchtower', 'Update by hand', 'Update with Watchtower', 'docker'],
    ['btn-restart-app', 'Restart', 'Restart SoniqBoom', 'restart server reboot'],
  ],
};

/** Every setting, in the rail's order. */
export const MANIFEST = Object.freeze(Object.entries(P).flatMap(([page, rows]) =>
  rows.map(([id, section, label, keywords, extra = {}]) => Object.freeze({
    id, page, section, label, keywords,
    roles: extra.roles || (YOU_PAGES.has(page) ? ALL : ADMIN),
    ...(extra.dynamic ? { dynamic: true, within: extra.within } : {}),
  }))));

/**
 * Controls on Settings' pages that are no setting of their own (the hidden
 * file pickers the Import / Upload buttons open, a retry key that shows only
 * after a failure, the token rows' Remove links that show only with a token).
 * The manifest test skips these ids.
 */
export const NOT_SEARCHED = new Set([
  'admin-import-file', 'sf-upload-file', 'btn-hvsc-retry',
  'btn-remove-lb-token', 'btn-remove-lastfm-sk',
]);

// Lower case, no accents, straight quotes and dashes: what a query and an
// entry are compared as.
export function fold(s) {
  return String(s || '')
    .normalize('NFD').replace(/[̀-ͯ]/g, '')
    .replace(/[‘’ʼ]/g, "'").replace(/[“”]/g, '"')
    .replace(/[‐-―]/g, '-')
    .toLowerCase();
}

const _wordStart = (hay, tok) => {
  let i = hay.indexOf(tok);
  while (i >= 0) {
    if (i === 0 || !/[a-z0-9]/.test(hay[i - 1])) return true;
    i = hay.indexOf(tok, i + 1);
  }
  return false;
};

/** May an account with ``role`` see ``entry``?  (not an admin: the You pages only) */
export function visibleTo(entry, role) {
  if (!entry.roles.includes(role)) return false;
  return role === 'admin' || YOU_PAGES.has(entry.page);
}

/**
 * The entries ``query`` finds for an account with ``role``, best first: every
 * word of the query must be in the entry's label, section, page name or
 * keywords; a label that starts a word with it ranks first.  Empty query: [].
 */
export function searchSettings(query, { role = 'admin', manifest = MANIFEST, limit = 50 } = {}) {
  const toks = fold(query).split(/\s+/).filter(Boolean);
  if (!toks.length) return [];
  const out = [];
  manifest.forEach((e, order) => {
    if (!visibleTo(e, role)) return;
    const label = fold(e.label);
    const rest = fold(`${e.section} ${PAGE_TITLES[e.page] || e.page} ${e.keywords}`);
    let score = 0;
    for (const t of toks) {
      if (_wordStart(label, t)) score += 4;
      else if (label.includes(t)) score += 3;
      else if (_wordStart(rest, t)) score += 2;
      else if (rest.includes(t)) score += 1;
      else return;
    }
    out.push({ e, score, order });
  });
  out.sort((a, b) => b.score - a.score || a.order - b.order);
  return out.slice(0, limit).map((r) => r.e);
}

/**
 * Where ``q``'s words are in ``text`` (for marking them): sorted,
 * non-overlapping [start, end) ranges in ``text``'s own characters.
 */
export function matchRanges(text, q) {
  const hay = fold(text);
  // (fold keeps one character per character for everything a label holds
  // except a letter with a combining accent: compare lengths, mark nothing
  // when they differ)
  if (hay.length !== String(text).length) return [];
  const ranges = [];
  for (const t of fold(q).split(/\s+/).filter(Boolean)) {
    const i = hay.indexOf(t);
    if (i >= 0) ranges.push([i, i + t.length]);
  }
  ranges.sort((a, b) => a[0] - b[0]);
  const merged = [];
  for (const r of ranges) {
    const last = merged[merged.length - 1];
    if (last && r[0] <= last[1]) last[1] = Math.max(last[1], r[1]);
    else merged.push([...r]);
  }
  return merged;
}

/** "3 settings found" / "No settings found". */
export function countText(n) {
  if (!n) return 'No settings found';
  return `${n} ${n === 1 ? 'setting' : 'settings'} found`;
}

/**
 * Does "/" go to the search?  Only with Settings open and the focus outside
 * anything that takes text or a choice (a path field takes "/" as typed).
 */
export function slashFocusesSearch(e, active) {
  if (!e || e.key !== '/' || e.ctrlKey || e.metaKey || e.altKey || e.isComposing) return false;
  return !isTypingTarget(active);
}

/** Is ``el`` an input, textarea, select or contenteditable (or inside one)? */
export function isTypingTarget(el) {
  if (!el || typeof el.closest !== 'function') return false;
  if (el.isContentEditable) return true;
  return !!el.closest('input, textarea, select, [contenteditable=""], [contenteditable="true"]');
}
