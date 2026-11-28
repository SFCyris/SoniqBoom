// SPDX-FileCopyrightText: 2026 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Service Worker — offline-instant shell.
 *
 * Caches the static UI (index.html / app.js / CSS / mobile shell) so a
 * second visit to a running SoniqBoom paints in ~50 ms instead of the
 * ~600 ms first-visit cost.  Track data + audio streams + admin APIs
 * always pass through to the network — only the immutable shell is
 * served from cache.
 *
 * Cache strategy:
 *   - `/assets/css/...`, `/assets/js/...`, `/assets/icons/...` →
 *       cache-first with stale-while-revalidate background update
 *   - `/`, `/m`, `/multiroom` and their assets → network-first with
 *       cached fallback (so a fresh HTML edit is picked up immediately
 *       online, and the cached copy keeps us usable offline)
 *   - Everything else (`/api/*`, `/rest/*`) → network-only, untouched
 *
 * Cache name is keyed by version so a SW update wipes the old shell
 * cleanly.  Bump SHELL_VERSION when you change which files are in the
 * shell precache list, OR when the cache key derivation changes; you
 * don't need to bump for normal file edits because the cache-busting
 * `?v=N` query strings in app.js's imports already invalidate per-file.
 */

// NOTE: bump SHELL_VERSION whenever the precache list changes, the cache
// strategy below changes, or app.js's `?v=N` cache-buster rolls over.  A
// future improvement is to inject this version string at server-build
// time so it auto-tracks the app.js version — until then, edit by hand.
// v10 (2026-05-23): app.css — service-toggle .slider needs
// pointer-events:none so clicks fall through to the input.  Without
// it, the toggles in the Services panel looked correct but couldn't
// be activated.  Regression from the earlier <label> → <span> wrapper
// change for a11y; the wrapping label's click-anywhere semantics had
// been masking the layering issue.
// v11 (2026-05-23): library.js — All-tracks nav badge now displays
// "5,000+" when the /tracks page cap is hit (and chases the true
// total via /tracks/count for the actual library size).  Without
// this bump the SW serves the old cache-first library.js and the
// "+" suffix never appears in the sidebar.
// v12 (2026-05-23): library.js — fix phantom-autoscroll regression.
// Root-cause candidates addressed in one bump:
//   1) Star-rating .focus() in _setRowRating now passes
//      ``preventScroll: true`` so the browser stops chasing the
//      focused star into view when the row has been re-keyed by a
//      pending virtual-scroll render.
//   2) _fetchVisibleRatings used to call _vsRender(true) on success
//      — a forced full-window rebuild that could shift spacers and
//      retrigger the scroll listener.  Replaced with in-place patches
//      of the col-rating <td> on the rendered row pool.
//   3) groupFilterInput.focus() now ``preventScroll: true`` for the
//      same reason (group views that open below the fold no longer
//      jump the scroll container).
// v13 (2026-05-23): library.js — the v12 changes didn't fully kill the
// "scroll accelerates until it bottoms out" behaviour the user
// described.  Symptom signature (decelerates if you scroll against
// it, reverses, re-accelerates) is the unmistakable shape of a
// scroll feedback loop driven from the scroll listener itself.
// Replaced the inline scroll handler with an rAF-throttled version
// that also short-circuits when scrollTop hasn't actually changed,
// so any layout-shift-induced scroll event in the same task can no
// longer chain into another _vsRender + spacer-resize round.
// v14 (2026-05-23): root-caused the autoscroll.  The user pinned the
// trigger to row 35 — exactly when _vsStart first goes from 0 to 1
// and the top spacer grows by one ROW_H.  Chrome's default scroll
// anchoring (``overflow-anchor: auto``) reads that spacer growth
// as "content above the viewport got taller" and bumps scrollTop by
// the same amount to keep visible content stable.  That scrollTop
// bump fires another scroll event, advances _vsStart again, grows
// the spacer again — a feedback loop drifting scrollTop downward at
// ~ROW_H per frame until the list ends.  Fix: ``overflow-anchor:
// none`` on #track-list-wrap (app.css).  Our virtual-scroll math is
// already self-consistent (pool rows slide with the spacer), so we
// don't need anchoring.  app.css bumped to v60; SW v14 ensures the
// new app.css is fetched.
// v15 (2026-05-23): admin UI gained a "Folder art filenames" text
// input under "Use Folder Art" — drives the server-side priority list
// for the local/remote folder-art fallback (api/art.py).  Default
// (cover.jpg, folder.jpg, ...) preserved when the input is blank.
// Bumps SHELL_VERSION so cache-first admin.js + index.html are
// re-fetched on next visit; without it the new input wouldn't appear
// in the System panel for users who already loaded the previous SW.
// v16 (2026-05-23): player.js — decoupled _hideConvertBadge from
// _stopTranscodePolling.  PERC-9 lets audio.play() resolve in <100 ms
// so the badge-hide path was tearing down the transcode poll before
// the backend ever reported ready=True.  Result: transcode-ready
// never emitted, waveform stayed on the silent-padded initial reading
// until the user navigated away and came back.  Now the badge is
// purely UI (hide on 'playing' or play()-success), while the poll
// runs until backend ready=True, track change, error, or explicit
// cancel — so the in-place waveform refresh actually fires.
// v17 (2026-05-24): app.js — the *transcode-ready → fetchWaveform →
// drawWaveform* chain from v16 was actually firing, but a per-frame
// no-op-skip in _drawWaveform (``if (splitBar === _lastSplitBar)
// return;``) was swallowing the redraw because splitBar at pct=0
// matched the prior frame's cached value.  Result on SACD/DSF:
// fresh _waveformData loaded, paint silently skipped, old silent-
// padded pixels stayed on the canvas until the user switched tracks
// (which reset everything).  Now _fetchWaveform invalidates both
// _cachedBarGeom + _lastSplitBar before painting and uses the live
// seek-bar pct so mid-track refresh draws the correct split.
// v18 (2026-05-24): waveform refresh was still hit-or-miss because
// the browser HTTP cache was reusing the FIRST /waveform response
// (silent-padded reading) for the post-transcode-ready re-fetch
// — eviction is LRU+size-bound so it varied per session, hence the
// "sometimes works" pattern.  Two-sided fix: frontend fetch now
// passes ``cache: 'no-cache'`` AND backend waveform endpoint sets
// ``Cache-Control: no-store`` so neither the disk cache nor the
// memory cache can serve stale bytes.
// v19 (2026-05-24): app.js — _fetchWaveform now clears the canvas +
// the prior track's _waveformData immediately, before awaiting the
// fetch.  Otherwise the previous song's bars stayed painted (via the
// 4Hz timeupdate redraw loop) for the entire fetch+compute round-trip,
// so the user saw the new track inheriting the old waveform briefly.
// Also added an isStillCurrent() guard so a late response from the
// PRIOR track can't overwrite the now-current track's data when the
// user advances mid-fetch.
// v20 (2026-05-24): library.js — All Tracks no longer caps at 5,000.
// For libraries over the cap, the view now uses a Proxy-backed
// WindowedTrackStore: scrollbar reflects the FULL library size
// (e.g. 267 000 rows), CHUNK_SIZE=2000 rows fetch on demand as the
// user scrolls, MAX_CHUNKS=10 caps in-memory to ~20K rows.  Skeleton
// rows render in the meantime; chunk-arrival fires a re-render that
// swaps them for real data.  playFrom builds the queue from a
// loaded-window slice (500 lookahead).  Sort is disabled in this mode
// pending a backend ?sort= param — a Toast explains why.  app.css/js
// versions bumped so the SW serves the new library.js.
// v21 (2026-05-24): sort is now ENABLED in windowed All Tracks.  Backend
// store.py maintains per-column pre-computed sorted indexes (title,
// artist, album_artist, album, format — joining the existing year /
// duration / bpm / added_at).  /tracks?sort=<col>&order=<asc|desc>
// drives the chunked fetcher; a sort click invalidates the windowed
// store, rebuilds it with the new sort params, scrolls to top, and
// re-renders.  library.js bumped to swap in the new sort handler +
// _rebuildWindowedStore helper; the previous "Sort is unavailable"
// Toast is gone for the columns the backend can drive.  Sort keys
// without a backend index (track_number, path) still toast-explain.
// v22 (2026-05-24): trackinfo.js — right-click on a row in the
// windowed All Tracks view used to wrap the WindowedTrackStore Proxy
// in ``[proxy]`` because ``Array.isArray(proxy)`` is false on Proxies
// not backed by an Array; then ``_render(proxy)`` read .title/.artist
// off the proxy target (which has none of those fields) and the info
// panel showed "Track 1 of 1 · —" with every field empty.  Now
// ``open()`` accepts a windowed store directly (``_isWindowedStore``
// flag), preserving prev/next navigation across the full library.
// Also calls ensureRange() + 3s poll for chunk arrival so an LRU-
// evicted chunk re-fetches and the panel re-renders when it lands.
// v23 (2026-05-24): player.js — the play() failure toast used to just
// say ``Couldn't play "X" (NotSupportedError)`` which was useless: the
// browser surfaces "NotSupportedError" for codec mismatches, 502
// responses, 404s, missing files — all of which need different fixes.
// Now on failure the toast still appears immediately but a parallel
// HEAD probe to /api/stream/<id> reports the actual HTTP status with
// a human-readable explanation (e.g. "Source unavailable" for 502,
// "Track or file missing on disk" for 404).  Pairs with the stream.py
// fix that maps FTP 550 / file-not-found errors to 404 instead of 502.
// v24 (2026-05-24): player.js — two follow-ups to the v23 toast work:
//   (a) Stale-track guard.  When the user clicked a new track while the
//       old track's audio.play() was still pending, the old play()
//       would reject later and toast "Couldn't play <old>" even though
//       the new track was buffering happily.  Both the play() catch and
//       the audio.error handler now check whether ``track.id`` matches
//       the current ``trackId`` and silently bail when they don't.
//   (b) Coalesce the diagnostic toasts.  v23 fired two toasts per
//       failure: an immediate generic one + the HEAD-probe-specific
//       one.  Now exactly one toast appears — whichever resolves first
//       wins (HEAD probe vs 400ms fallback timeout).
// v25 (2026-05-24): AirPlay pairing.  /api/cast/play now returns 412
// with ``requires_pairing=true`` when the receiver hasn't been paired
// (Apple TV 4+, HomePod, macOS AirPlay Receiver — all show a PIN by
// default).  cast_picker.js intercepts the 412, opens a styled PIN
// modal, calls the new /api/cast/airplay/pair/{begin,finish} endpoints,
// and retries the cast on success.  Credentials are persisted to
// ``data_dir/airplay_credentials.json`` so the user only pairs once
// per device.  Cancelling the modal is a clean no-op (no error toast).
// v26 (2026-05-25): two follow-ups to the v23 diagnostic-toast work:
//   (a) Filename truncation at ``#``.  ``parse_remote_path`` in
//       core/filesource.py used ``urlsplit`` which treats ``#`` as the
//       fragment delimiter — so a file like
//       ``13. ymniam-orch (sm2_Final#2).flac`` had its tail dropped
//       into ``parts.fragment`` and the FTP fetch got truncated to
//       ``13. ymniam-orch (sm2_Final``.  Now we re-attach
//       ``#fragment`` (and ``?query``) to the path component so files
//       with literal ``#`` / ``?`` in their names round-trip
//       correctly.  Backend-only fix — no SW-cached file changed for
//       it, but bumping anyway because (b) edits player.js.
//   (b) Diagnostic probe HEAD → Range GET.  The stream endpoint is
//       @router.get only, so the HEAD probe returned 405 Method Not
//       Allowed and the toast wrongly reported "Server returned HTTP
//       405".  Switched to a ``Range: bytes=0-0`` GET with an
//       AbortController to cancel as soon as we've read the status
//       code — exercises the same code path the real play does, so
//       the reported HTTP status is what the audio element actually
//       saw (404 / 502 / etc.).
// v27 (2026-05-25): FTP connection pool — lane priority + auto-detect.
//   Backend: _FTPConnectionPool now takes ``borrow(lane='scan'|'stream')``
//   with stream borrows holding queue-jump priority on saturation.
//   FTPFileSource methods route accordingly: read_file→stream, walk/
//   list_dir/stat/is_dir→scan.  Cap detection: 421/530 "too many
//   clients" responses lower the persisted detected_cap (per host:port)
//   to ``observed-1`` and resize the live pool.  Per-share UI in
//   admin.js: scan + stream sliders with live "effective total" preview,
//   plus Test/Reset buttons.  New endpoints: GET /admin/ftp-pool/status,
//   PUT /admin/shares/{id}/ftp-pool, POST /admin/ftp-pool/{probe-cap,
//   reset-cap}.  Admin panel widened 580 → 720px so the slider rows +
//   share-add form fit comfortably.
// v28 (2026-05-25): scan-badge stuck-at-99% fix.  Three backend gaps
// in scanner.py allowed ``_progress.processed`` to advance past the
// last broadcast value: (a) local-scan worker-error path didn't fire
// the % PROGRESS_EVERY / == total broadcast check; (b) remote-scan
// download-error path did the same; (c) remote scan never emitted a
// closing ``running:false`` broadcast (the local path did).  Fixed:
// per-error broadcasts wherever ``processed`` is incremented, plus a
// final on_progress() with running:false at the remote scan's tail.
// app.js gets a defensive watchdog: when a scan_progress message
// arrives with processed >= total but running=true, poll
// /api/admin/scan/status every 3s and finalise the badge as soon as
// the backend reports the scan is done — so even a WS disconnect can't
// strand the badge on screen forever.
// v29 (2026-05-25): FTP pool UI — one card per server, not per share.
// The pool registry is keyed by (host, port, user, pass, encoding), so
// multiple shares on the same NAS share ONE pool.  The v27 UI rendered
// N cards per server (one per share), letting three "Save" buttons
// fight over the same pool's settings.  Canonical storage moved from
// per-share ``network_shares.<id>.ftp_pool`` to top-level
// ``conf.ftp_pools["host:port"]``.  New PUT /admin/ftp-pool endpoint
// takes {host, port, scan, stream}; legacy per-share PUT delegates to
// it.  GET /admin/ftp-pool/status returns ``{servers: [...]}`` deduped
// by host:port, with each entry listing the shares using it.  Legacy
// share-keyed config is auto-migrated on save (cleared from
// network_shares.<id>.ftp_pool when the canonical key is written).
// v30 (2026-05-25): two scan-related fixes:
//   (a) Per-task snap-to-total in scanner._run_remote_scan was firing
//       for EVERY scan that finished, not just the last one.  In a
//       parallel reindex of 4 remote dirs, the first task to finish
//       snapped processed → aggregate total, then tasks B/C/D's
//       continued increments pushed processed past total — the
//       "100% — 137,034 / 76,952" overshoot the user reported.  Now
//       the snap only runs when ``_scan_count == 0`` (this is the
//       last scan finishing).
//   (b) ``_scan_dirs_split`` silently skipped FTP shares whose source
//       wasn't registered + reconnect failed; the API returned
//       ``{started: true}`` even when NOTHING was started, so a
//       per-row Re-Index appeared to "jump to Done" because the
//       previous scan's "Done" badge stayed.  Now returns
//       ``{started, scanned, skipped: [{path, reason}]}`` and the
//       UI surfaces the skip reason as an error toast.
// v31 (2026-05-25): scanner pause / resume.  New
// pause_scan()/resume_scan() in core/scanner.py gate the per-file
// loops via an asyncio.Event; in-flight downloads complete normally
// but no new ones are submitted while paused.  New endpoints:
// POST /admin/scan/pause, POST /admin/scan/resume.  scan_progress
// payload now includes ``paused: bool``.  Admin UI adds a Pause /
// Resume toggle button next to the Scan Progress header that flips
// to accent colour when paused.
//
// v32: metadata repair endpoint — admin.js gains "Repair Garbled
// Metadata" controls, app.js dispatches the new repair_progress WS
// event, index.html grows the new section.  Bump forces clients to
// pick up all three plus the new /admin/metadata/* routes.
//
// v33: repair task now handles zip-virtual paths (``a.zip::b.it``)
// via the scanner's _extract_from_zip — fixes the 869-of-871 error
// count from the first repair run on the user's library.  Backend
// also categorises failures (``zip-missing``, ``local-missing``,
// ``remote-no-source``, …) and admin.js renders the breakdown.
//
// v34: scan completion toast now surfaces the scan plan ("16027
// unchanged, 1928 cleaned up") instead of bare "Scan complete" —
// fixes the user perception that an instant-complete scan was a
// no-op, when it actually skipped 16K files and cleaned ghosts.
// pollScanDone callbacks now receive the final status object.
//
// v35: Rebuild Index now shows LIVE progress on its button label
// ("Rebuilding 23%…") and message line ("Scanning 23% — 60992 /
// 86915 files (5 shares in parallel)") instead of a static
// "Rebuilding schema and scanning all folders…" that froze for
// the duration.  Also scrolls the Scan Progress section into view
// on click so the user sees the detailed per-file feedback.
//
// v36: FLAC partial budget 384 KB → 1.5 MB (88% of Hi-Res FLACs
// were falling back to full fetch — 130× more bytes per file —
// because embedded cover art overflowed the budget).  MP3/Ogg/Opus
// budgets also bumped to 512 KB.  Backend change; no JS changes
// for v36 but bumping the SW so clients pull together with the
// next round of admin.js polish.
//
// v37: two perf knobs.  (a) Scanner now uses a GROWING budget
// (1×, 4×, full) instead of a single shot — saves a full-fetch
// retry when 1× under-shoots but 4× covers the cover art.
// (b) FTP pool can auto-grow connections when a per-server
// "Auto-grow scan workers" toggle is enabled (default OFF).
// v87: perf pass — lazy admin/visualizer/trackinfo modules, album-grid art
// via aggregation track_id, queue spot-updates, group-filter debounce.
// v88: Stations (internet radio, Beta) — sidebar section, stations.js,
// relay-based playback with ICY now-playing.
// v89: Stations QA fixes — SSRF guard on relay/favorites, moveInQueue
// persistence, empty-streams retire.
// v90: utils.js — Toast.ok() success variant (green); fixes silent tag-save
// confirmation + a hard TypeError on the password-update toast.
// v91: Stations — station search (header + global preview), station-info
// modal on the (i) button, and /m no longer precached/pinned (fixes desktop
// being bounced to the mobile shell).
// v92: stations.js — scheme-whitelist favicon/homepage URLs (block
// javascript:/data: from a stranger-editable directory).
// v93: Stations out of Beta; unavailable stations are no longer blacklisted
// (temporary-outage handling).
// v94: folder browsing — local children served store-first (no per-click
// os.scandir on SMB mounts); sidebar tree no longer collapses to root on
// background scan completions (preserves expansion).
// v95: QA follow-ups — astral-plane folder-name infinite-loop fix in the
// children bisect; tree-refresh re-entrancy guard.
// v96: non-recursive folder listing served store-first + windowed (a leaf
// folder with thousands of direct tracks, e.g. modarchive/E, no longer pays
// a live SMB walk + unwindowed payload).
// v97: radio underrun — downgrade quality or pause-and-rebuffer instead of
// the browser skipping to the live edge; never advance the queue under a
// station; reconnect on relay EOF.
// v98: station-switch crash fix — free the previous live-stream decoder before
// attaching the next (renderer OOM / Edge "Error code 5"); ignore
// MEDIA_ERR_ABORTED so a src swap can't self-trigger a downgrade storm;
// backoff + single-flight + sustained-play budget on reconnect.
// v99: Instant-Mix radio advances in its curated order regardless of the
// shuffle toggle (next no longer random-jumps to an unrelated artist/station).
// v100: stations no longer downgrade during startup buffering — a 'waiting'
// before the first 'playing' is startup connect, not an underrun (9s grace).
// Fixes eager quality-drop at start AND the switch-storm renderer crash (the
// cascade was opening 4 connections per station start).
// v101: app.css v63 — #stations-view sits above the visualizer canvas
// (position:relative; z-index:1) so screen-filling visualizers no longer
// wash out the station text (it was painting under the z-index:0 canvas).
// v102: player.js — documented why the AudioContext sample rate is left to
// the browser (no DSD teardown/rebuild); admin.js — FTP probe-cap button now
// posts {host,port} instead of {share_id}.  Bump so the cache-first shell
// serves the edited player.js / admin.js to returning users.
// v103 (2026-06-23): art pipeline — library.js _fillTrackRow cache-busts a
// just-filled cover on row re-entry; app.js art_ready/reconnect re-bust so the
// list recovers backfilled art without a reload.
// v105 (2026-06-24): radio mode — player bar shows now-playing Song/Artist for
// stations (player.js setStationNowPlaying, stations.js), and a live stream now
// swaps the seek row for a LIVE badge + ticker with ◄◄/►► surfing the station
// list (app.js radio-mode toggle + transport branch, app.css .radio-mode).
// Bump forces fresh player.js (precached) + stations.js (lazy) for returning users.
// v106 (2026-06-24): radio mode follow-ups — centre the LIVE/ticker group under
// the transport (app.css), and route stations through the Web Audio graph so the
// EQ/ReplayGain/VU apply to radio (player.js playStation now calls
// _initAudioContext, which it previously skipped — a radio-only session bypassed EQ).
// v107 (2026-06-24): radio surf-target labels are now a fixed equal width
// (app.css .radio-target flex:0 0 120px) so unequal station names keep the
// play button + ticker centred (verified: play/ticker centres coincide).
// v108 (2026-06-24): playlist panel covers — on art 404 the row <img> is now
// KEPT (opacity:0) instead of removed, so the remote-art backfill's art_ready
// → _bustArtImg can recover it (playlist.js).  Previously remote covers only
// appeared after the track was played; now they fill in like the library list.
// v109 (2026-06-24): FIX covers never loading in track lists / playlist / queue.
// Root cause: the row <img> had loading="lazy" but its src was set by JS AFTER
// the row was built inside a scroll subtree, so the browser deferred the load
// past the visible window and never re-fired it — the cover URL was never
// requested (server access log showed 0 hits for those rows).  The album grid
// avoided this with a detached Image().  Removed loading="lazy" from the
// row-cover-img (library.js) and qr-art-img (playlist.js, queue.js) so the
// eagerly-set src fetches immediately; virtual scroll still bounds the table.
// v110 (2026-06-24): SW updates no longer auto-skipWaiting — app.js shows a
// "new version — refresh" prompt and posts SKIP_WAITING on accept, so a code
// change applies on ONE reload (the prompt) instead of needing a second one.
// v111 (2026-06-24): cross-browser radio fixes — (a) player-right now mirrors
// player-art-info's width so the centre column (and the radio transport pill)
// is symmetric/centred in Gecko/WebKit, not just Chromium (app.css); (b) the
// player-bar cover uses a render-generation token instead of the station's
// empty id and no longer blocks the paint on img.decode(), so a slow/rejecting
// cross-origin station logo can't strand the cover on the placeholder (app.js).
// v114 (2026-06-25): perceived-perf polish + onboarding — search debounce
// 150→100 ms and an auto-highlighted top preview row (search.js); art-
// placeholder emoji memoized per track (utils.js); skeleton shimmer cells get
// will-change (app.css); an early "Rendering…" badge for blocking SID/MIDI/
// tracker/AdLib/GME renders + redundant buffering-badge suppression (player.js);
// first-run welcome overlay + header "?" re-open + empty-state CTA + sidebar
// discoverability tooltips (index.html, app.css, app.js).  Bump re-fetches the
// precached shell (app.css/player.js/utils.js) and the versioned app.js.
// v115 (2026-06-25): adversarial-review fixes on v114 — removed the
// will-change anti-pattern from skeleton cells (app.css); buffering badge no
// longer stacks on "Rendering…" (player.js 'waiting' gate); consolidated web
// prewarm + AdLib-probe into one shared background-render gate (stream.py);
// search anchor uses a distinct passive class + preserves keyboard selection
// across Stations re-render (search.js/app.css); welcome dialog focuses the
// panel (not the destructive CTA), marks #app inert, adds aria-describedby +
// aria-expanded + a shortcuts link (app.js/index.html); empty-state "add a
// folder" CTA gated to a genuinely-empty library (library.js/index.html);
// Rendering/buffering badges added to the mobile shell (mobile.html/mobile.css).
// v116 (2026-06-25): fix-review follow-ups — empty-state CTA uses event
// delegation so it survives innerHTML rebuilds (app.js); search selection
// restore matches the track row's data-idx (not raw index) so a Stations
// injection can't shift it onto a station row, and ArrowUp past the top
// re-anchors (search.js); renderer buffering-badge suppression now ends once
// audio is audible (player.js); #btn-welcome ships aria-expanded="false"
// (index.html).
// v117 (2026-06-26): review fixes — defined the missing ``.sr-only`` clip so
// the skeleton's "Loading tracks…" label stops painting on screen (app.css);
// the Cast picker now marks the real ``#content`` / ``#m-content`` inert (it
// targeted a non-existent ``#main-content``, so its aria-modal isolation never
// applied — cast_picker.js).  Backend (not SW-cached): /smart/duplicates now
// gates the 270k-track rebuild behind the mutation-seq cache and runs the cold
// build off the event loop (smart.py).
// v118 (2026-06-26): app.css — the Library Galaxy view (#galaxy-view) was missing
// from the z-index lift list, so a playing music visualizer (z-index:0, opacity
// 0.9) painted over the constellation and washed it out.  Lifted #galaxy-view to
// z-index:1 like the other content views; its opaque scene now fully covers the
// ambient visualizer.  Bump re-fetches the precached app.css.
// v119 (2026-06-27): utils.js — the background duration probe (probeAdlibDurations)
// now covers GME chiptunes (NSF/SPC/GBS/…), not just AdLib, so their real lengths
// replace the sid_default_duration placeholder ("5:00") in the list/modal without
// playing.  Backend persists the rendered length on play + via /probe-durations.
// v120 (2026-06-27): library.js — patchTrackDuration was scoped to AdLib only and
// gated on the 180s placeholder, so it silently DROPPED the backend's GME (NSF/…)
// duration corrections (their placeholder is sid_default_duration, e.g. 300, not
// 180) — the list/now-playing row stayed at "5:00" even though the store had the
// real length.  Widened to render-only formats (CHIP_FORMAT_NAMES), removed the
// 180-only gate.
// v121 (2026-06-27): player.js — the play-failure probe aborted the response body
// and only ever showed "Server returned HTTP <code>".  It now reads the error
// body's human-readable ``detail`` (backend returns specific reasons, e.g. "This
// file is empty or corrupt", "needs a companion instrument bank", "couldn't be
// decoded") and surfaces THAT in the toast.  Bump re-fetches the precached player.js.
// v122 (2026-06-27): app.js — two visualizer fixes for radio.  (1) The global
// keydown guard returned for ANY key when a role=button/tab/radio was focused,
// so "v" (cycle visualizer) did nothing right after clicking a station to play
// it (the focused row swallowed the key) — now it only defers Space/Enter/arrow
// keys to the widget, letter shortcuts pass through.  (2) The visualizer's
// auto-start hooks live in the lazy module; a radio-only session never loaded it
// (no library track play, deferred warm may not have run), so radio didn't
// render the canvas until a song was played first.  Added a statechange listener
// that load+starts the visualizer on the first play of any kind.
// v123 (2026-06-27): utils.js + library.js — AHX/HVL (UADE) duration display.
// .ahx/.hvl are render-only (uade123/hvl2wav) so the scan stores duration 0 and
// the list/modal showed "—" even though playback knew the length.  The duration
// probe + live row-patch were gated on CHIP_FORMAT_NAMES (AdLib+GME only); added
// RENDER_DURATION_FORMAT_NAMES = CHIP ∪ {AHX, HivelyTracker} and switched both
// gates to it.  (Backend also now backfills the UADE/HVL branches and parses
// WAVE_FORMAT_EXTENSIBLE, which stdlib wave.open rejected — server restart.)
// v124 (2026-07-01): index.html — archives panel honesty pass.  Removed the
// SNDH archive card (claimed libgme renders .sndh/.ym — neither is routed
// anywhere; an Atari user would get silence), dropped the then unsupported
// .pt3 from the ZXArt card (.ay stays — libgme really does play it; .pt3 and
// the other ZX Spectrum tracker formats play since — zxtune123 — and the
// card lists them again), and fixed the
// AMP/AHX card's renderer attribution (openmpt cannot decode AHX; it renders
// via uade123, .hvl via the bundled HivelyTracker engine).
// v125 (2026-07-02): retro-format expansion — utils.js gains ATARI/PSF format
// sets + genre-keyed isUadeAmigaTrack/isRenderOnlyDuration (the ~175 exotic
// Amiga uade formats carry DYNAMIC names, so gates key on the
// ["Amiga","Module"] genre pair); library.js probe/patch gates switch to the
// helper; player.js "Rendering…" badge covers SNDH/YM/SC68/PSF-family +
// uade-Amiga; new placeholder emoji for Atari (🕹) and console rips (🎮);
// index.html re-adds the SNDH archive card (psgplay now renders it — the old
// card was removed for claiming unsupported formats).
// v126 (2026-07-02): track-info modal — new "Scene origin" row (Modland
// provenance from the MD5 join), Module Details section now opens for the
// exotic-Amiga/Atari/PSF families (genre-keyed), subsongs falls back to the
// track metadata for formats the extended endpoint doesn't parse.
// v127 (2026-07-02): admin Renderers tab — status chips for all 12 engines
// (uade123/hvl2wav/gme/adplay/psgplay/ym2wav/sc68/zxtune123 join the original
// four), cache breakdown covers all 13 conversion types, new SID-fidelity
// section (chip model/filter/curve/digiboost), renderer binary-path inputs,
// and a Scene metadata (Modland) card with index refresh + apply.
// v128 (2026-07-02): QA pass on v127 — SSE cache stream now closed on ALL
// admin-dismissal paths (Escape/Cancel leaked an auto-reconnecting
// EventSource), SSE error frames no longer blank the fill bar, SID
// filter-curve input validates 0..1 client-side, bundled-engine chips
// surface their build diagnostics, save handlers report backend detail.
// v129 (2026-07-02): VU eligibility widened — exotic uade Amiga (dynamic
// format names, genre-detected), SNDH/YM/SC68 and PSF tracks now reach
// the per-voice-sidecar-then-FFT-spectrum pipeline instead of showing no
// visualization; tag editor hidden for formats whose files can't carry
// mutagen-writable tags (modules/SID/chips/WAV/AIFF/DSD/archive members).
// v130 (2026-07-02): track-info "About <artist>" no longer looks up
// placeholder/unknown artist names ("<?>", "Unknown", "Various") — a fuzzy
// match was inventing a wrong bio (e.g. "Kenji Kawai" for a SID's "<?>"
// author); plus a request-token guard so a slow bio can't race into another
// track's modal.
// v131 (2026-07-02): admin Settings visual alignment — even 30px row rhythm
// across checkbox/select/number rows (checkbox rows no longer collapse to
// ~15px), 16px checkboxes (were ~13px), the bare OS <select> now shares the
// input styling, and SID-fidelity select+number pinned to one width so their
// edges line up.
// v132 (2026-07-02): admin checkboxes are now CSS-drawn (appearance:none,
// bordered box + drawn checkmark) instead of native accent-color boxes — the
// native control measured 16px in Chromium but rendered inset from the
// select/number right edge in Edge, so the SID-fidelity right rail looked
// misaligned at the Filter-curve row. The drawn box aligns identically in
// every engine.
// v133 (2026-07-02): header "📖" docs button — opens the bundled HTML user
// manual (served at /manual) in a new tab.
// v134 (2026-07-02): Internet radio / Stations out of Beta — removed the Beta
// labels from the Stations sidebar tooltips and the welcome card.
// v135 (2026-07-03): format-aware Track Info — empty tag rows hidden, module
// sections lead for tracker files, pattern grid + follow playhead + per-column
// VU wash, song message, BPM-from-tempo, module voice-count label fix.
// v136 (2026-07-03): pattern grid — preserve the volume-column command letter
// (v20/p3A), th scope="col"; (backend: old-libopenmpt guard, mtime cache key).
// v137 (2026-07-03): Track Info — clear stale "Made with" on non-pattern tracks
// (SID no longer inherits a tracker's value); song-message demoscene scroller,
// order-position label, grid caption. (Backend: AMUSIC .amd → AdPlug routing.)
// v138 (2026-07-03): AMUSIC AdLib added to the frontend AdLib name set so its
// tracks get the VU/spectrum visualizer + duration backfill (QA F1).
// v139 (2026-07-03): right-click track context menu (play / play next / queue /
// add to playlist / rate / info) + album-card play-all hover; rating now toasts
// and reverts on failure with bigger hit targets; hover-intent prefetch (art +
// exotic-render prewarm); station relay warm-on-hover.
// v140 (2026-07-04): subsong picker in Track Info (play/queue/shuffle any tune
// or all N; jump-to-#; event-delegated for 256-tune files); subsong threaded
// through the play path (?subsong=, 0-based) with "Tune N / total" in the
// player bar; play-record gate now floors at >=30s so short chiptune SFX
// subsongs don't inflate play-counts/scrobbles.
// v141 (2026-07-04): subsongs in playlists — playlist entries are now bare id OR
// {id, subsong}; the Track Info picker can pin one tune or all N into a playlist,
// playlist rows show a "Tune N" tag and play the right subsong.
// v142 (2026-07-04): subsong review fixes — gapless preload/seam now key on
// (id, subsong) so "Play all" doesn't replay tune 1; playlist reorder/remove
// round-trip subsong entries (no flatten); play-record floor relaxed to a 20s
// listen threshold; current-row highlight matches on (id, subsong).
// v147 (2026-07-04): QA-review hardening of the v146 features.  SECURITY: validate
// Radio Browser uuids before interpolating into RB URLs (radiodir.py) — a crafted
// community-directory "rb:../../url/<uuid>" sid made a station HOVER fire
// report_click via path traversal; closed at the source (also hardens /relay).
// Also: escape " and ' in trackinfo _escHtml (STIL-title attribute XSS); bound
// /vu ?subsong (ge=0, le=1024); station warm targets the stream the click picks
// (cands[0].v) not streams[0]; hard-cap _warm_fresh; delete dead unsafe app.js
// _escHtml/_escAttr.  (app.js v112, trackinfo/app/stations.js, radiodir/stations/
// tracks.py.)
// v146 (2026-07-04): (1) HVSC STIL surfaced — Track-Info subsong picker rows
// show per-tune STIL titles ((#N)→"Tune N · Title"), a raw STIL commentary
// panel, and a SID chip badge (6581/8580) in module details; /extended now
// returns stil + sid_model.  (2) Per-subsong VU sidecar — /vu?subsong=N returns
// the playing tune's meters (exact sub{N} match), threaded from player.  (3)
// Waveform prewarm for the immediate-next native track.  (4) Safe station warm
// — hover-intent GET /stations/warm/{sid} pre-resolves DNS (no report_click, no
// relay spawn).  (index.html, app.css v82, app.js v111, trackinfo/app/player/
// stations.js.)
// v145 (2026-07-04): bug 4.5 (stale ◆ target), bug 4.3 (standalone-confirm Escape
// + confirm focus-trap), optimistic playlist remove (2.6), Track-Info bio +
// stations loading skeletons (2.4/2.8), VU off-screen gate (1.8).
// v144 (2026-07-04): stations now-playing card is always in the layout (muted
// placeholder when idle) so starting a station no longer shifts the list under
// the cursor.  v143: ?v-pinned assets served cache-first with NO revalidation
// (immutable per URL) — drops a redundant background fetch per pinned asset.
// v160 (2026-07-13): fix "enabled the in-browser SID toggle + reloaded, still
// plays server-side".  The in-browser-SID feature (still uncommitted, served
// live from the working tree) added a `sidwasmvu` listener + `_handleVU` gate
// to the VERSIONED app.js but left its import at `app.js?v=132` — and versioned
// `?v=` assets are served CACHE-FIRST with no revalidation (see fetch handler
// below).  So a browser that had cached `app.js?v=132` kept serving the OLD
// app.js while the new SW sat in `waiting`, and a plain reload picked up neither
// the new app.js NOR the unversioned `player.js` in-browser branch.  Fix, three
// parts: (a) index.html now loads `app.js?v=133` (was 132) so the new app.js
// lands on ONE plain reload regardless of SW-activation state — app.js has a
// single importer, so no module-graph fork; (b) SHELL_VERSION v159→v160 so
// activation wipes the old cache and the unversioned module graph (player.js et
// al.) is re-fetched fresh; (c) app.js auto-applies a SW that is ALREADY WAITING
// AT PAGE LOAD when nothing is buffering/playing (skip-waiting + one reload),
// instead of relying on the easy-to-miss banner.  NB the `player.js` SID branch
// is unversioned, so it only turns fresh AFTER that auto-applied second reload
// (the reload the new app.js triggers) — not on the first paint.  Mid-session
// updates still use the banner (never a silent reload — would lose unsaved UI).
// v161 (2026-07-13): Firefox follow-ups to v160.  (1) Auto-skip hardening —
// app.js now forces reg.update() on load, handles reg.installing (not just
// reg.waiting + a future updatefound), and gates auto-apply on a time window
// since page open (not the reg.waiting/updatefound split) so Gecko's different
// navigation-soft-update timing can't leave the tab wedged on the old SW
// (which was serving stale unversioned player.js → in-browser SID branch never
// ran → SID stayed server-side on Firefox).  (2) In-browser SID no longer fails
// SILENTLY: a WebAssembly-SIMD capability probe + console.warn at every
// fallback path + a one-time toast, so an unsupported/failing browser explains
// itself instead of masquerading as a normal server render.  (3) isC64SidTrack
// now accepts PSID/RSID, matching player.js.  app.js?v=133→134.
// v162 (2026-07-13): QA-fix to v161's auto-skip — the 12s auto-apply window
// could reload the page a few seconds AFTER load, out from under a user who had
// just clicked (e.g. double-click-to-play: the reload swallowed the first click
// → "nothing happens, click again to play") because _audioBusy() can't see the
// pre-play render/buffer window.  Auto-apply now additionally requires that the
// user has NOT interacted since load (_userInteracted, set on first pointerdown/
// keydown) — any interaction → the banner instead, never a silent reload.  Also:
// in-browser-SID worker load failures no longer latch permanently on the FIRST
// error (tolerate one transient blip; latch after 2).  app.js?v=134→135.
// v163 (2026-07-13): 3-browser SID triage fixes.  (1) FIREFOX "blue ribbon"
// was a FALSE ALARM — the console reason was "superseded", i.e. a 2nd SID render
// cancelled the 1st (the user re-clicking during the ~14s render); v161 wrongly
// reported that cancellation as a failure (toast + server fallback).  A
// superseded render is now a silent cancellation (sentinel, no toast) — Firefox
// in-browser SID should actually work.  (2) CHROME "some SIDs still FFT": those
// tunes render audio but a NULL per-voice VU (digi/voiceless) — no longer emit a
// dead sidwasmvu; FFT is the honest fallback.  (3) EDGE "plays but no History":
// the record path is shared+works, but mark_played has no server push so an OPEN
// Listening-History/Most-Played view stayed stale — now a 'playrecorded' event
// live-refreshes it (fixes server-stream too).  app.js?v=135→136.
// v164 (2026-07-13): in-browser SID OFFLOAD half (slices 4+5 of the streaming
// plan).  playTrack now probes GET /stream/{id}/render-status first: a WARM cache
// → instant plain server stream (0 render); COLD + capable → render in-browser to
// the server's exact target_dur AND warm the server cache (POST /sid-audio then
// /vu, off the playback path) so the NEXT play — any client, cast, offline — is
// instant with zero render; else → server progressive.  The weak box stops
// re-rendering a SID once a capable browser plays it once.  Warm-hit VU comes
// from the warmed .vu sidecar via _handleVU's existing _fetchVUMR.  app.js?v→137.
// v165 (2026-07-13): INSTANT first-play for SID.  The cold+capable branch no
// longer blocks playback on the ~13x-realtime in-browser render — it plays the
// server's progressive render immediately (instant, universal, robust) and runs
// the in-browser render IN THE BACKGROUND purely to drive the per-voice VU and
// warm the cache (WAV+VU).  So the FIRST play is instant on every browser and
// every later play is a zero-render cache hit.  (Chosen over the MSE fast-start
// for robustness + universal support + no vendored encoder; MSE remains a future
// option to also spare the server the first-play render under heavy multi-user.)
// v166 (2026-07-13): QA-fixes to the SID cache-warm/instant-play code.
// D1: restored the server-/vu poll safety net on the flag-ON path so a
// WASM-incapable browser / failed render still gets the per-voice meter (was
// stuck on FFT).  C1: debounced the background render 400ms so skipping through
// cold SIDs doesn't pile full renders on the serial worker.  F1: audio no longer
// waits on the render-status probe (server stream starts immediately; the probe
// + background render/warm are fully off the audio path).  F2: re-probe before
// the ~50MB warm upload and skip if the server self-cached during the listen.
// (Backend A1/A2 — admin-gate + disk-spool + upload semaphore — also landed;
// server restarted.)  app.js?v→138.
// v195 (2026-09-11): visualization toggles now actually turn things OFF —
// the player-bar/track-info VU meter is gated on the master + now-playing viz
// switches (it previously only picked bars-vs-circuit and always rendered), and
// a user-disabled group HIDES its overlay embeds instead of freezing a static
// frame (the library galaxy, a navigable view, still freezes).  Bump re-fetches
// the cache-first app.js + viz/engine.js + viz/galaxy.js for returning users.
// v196 (2026-09-11): Galaxy view gains a Galaxy | List toggle — a sortable,
// searchable Format · Tracks · Share table (the accessible equivalent of the
// star-cluster chart), forced to List under master-viz-off / reduce-motion.
// The per-group "Library" viz setting is retired (galaxy owns its mode in-view).
// v197: Galaxy QA fixes — tbody-only re-render (keyboard focus survives sort),
// row-header <th scope=row>, persisted sort, aria-disabled Galaxy toggle,
// share-bar non-text contrast, error-state Retry in both modes, flex layout.
// v198: Galaxy "browse by family" filter row (trackers/chiptune/lossless/lossy/
// other, backend-classified) filtering both galaxy + list, subtotals, persisted.
// v199: settings-toggle QA fixes — removed the inert "hide empty folders" toggle;
// use-folder-art now busts art (art_refresh WS event) on change so it's live.
// Bump re-fetches app.js + admin.js + index.html.
// v200: shuffle covers the WHOLE result set (server-side seeded order paged by a
// small self-extending play queue) instead of random-picking inside the loaded
// window; sequential play continues past the window; shuffle button follows the
// player's state.  Bump re-fetches player.js + library.js + app.js + search.js +
// the mobile shell.
// v201: mobile Buffering…/Converting… pill no longer sits on Now Playing's
// transport row swallowing the taps meant for shuffle/repeat — on that view it
// docks under the top bar and its body passes taps through; Cancel × stays
// tappable (mobile.css).  mobile.html's mobile.css?v=14 is what fetches the new
// sheet (versioned assets are cache-first per URL); the bump reaps the old cache.
// v202: first play of cold Amiga / rendered tracks (waits for the render
// instead of failing, earlier next-track prewarm, waveform re-ask), game:
// search operator, album-source note in track info, new Settings toggles.
// index.html app.js?v=169 and mobile.html mobile/app.js?v=16 fetch the new
// entry points; the bump reaps the old cache.
// v203: rendered-track UX round — the badge × really cancels the start ("Cancel
// rendering"), render recovery resumes where playback was and names the server's
// reason on failure, prewarm / render-status carry the subsong, an unknown-length
// render moves onto the finished file for an exact length; waveform re-asks stop
// on a failed track, the Amiga VU poll stops when none is coming; Settings: ⓘ no
// longer flips its checkbox, tips read by screen readers, server toggles save on
// change in their own sections (Playback preparation, Subsonic), Subsonic app
// password + API keys in My Account / Preferences, "Read game names" on the
// Metadata tab, viz options in Preferences, unmounted drives marked; search box
// readonly only in Edge.  index.html app.js?v=170 + app.css?v=99, mobile.html
// mobile/app.js?v=17.
// v204: rendered-track round 2 — an unknown-length render's provisional header
// never shows as the length or lands on the library row (subsongs and long
// tunes included), a tune's waveform is that tune's, prewarms carry a per-page
// tag; Amiga VU pass asked for only after 3 s of play, "meters loading…" label
// while one may come; clickable search operator chips (game:), library view
// refreshes after an album toggle / "Read game names", guessed-album note,
// Enter activates a keyboard-focused button (the global "play focused track"
// shortcut no longer swallows it; J/K releases a clicked button's focus),
// Settings copy (Subsonic token sign-in, folder albums on, Metadata guesses).
// index.html app.js?v=171 + app.css?v=100, mobile.html mobile/app.js?v=18.
// v205: round 3 — Track Info's tune list labels, plays and orders tunes by
// number when a file's default tune is not tune 1 (the in-browser SID worker
// renders the same tune, vu-sid-worker.js?v=5); a failed render names the
// server's reason without a probe; a stale stored length is corrected once
// the render completes; "–:––" for an unknown length; queue sync across
// devices (offer to resume, per-browser toggle); Player.on() reaches every
// event (waveform refresh after a transcode, history refresh, in-browser SID
// meters were never delivered); search: Escape keeps the query, Enter no
// longer reopens the preview, combobox/listbox semantics; Settings: control
// names without "Info", tips flip below near the top, neutral "Saving…",
// focus kept after the badge × and "Generate new password", listeners no
// longer sent to the sign-in screen by the repair-status sync; Modland /
// Demozoo apply refresh the open view; mobile mini-player shows on the first
// play; Amiga VU re-asks within the server's 20 s window.  index.html
// app.js?v=172 + app.css?v=101, mobile.html mobile/app.js?v=19.
// v206: the "Resume the queue from …?" offer's buttons are tappable on the
// phone (mobile.css let no toast take a tap); the queue-sync setting hides in
// an already-open Settings / Preferences / mobile Settings once the server
// turns out to keep no queue.  index.html app.js?v=173, mobile.html
// mobile/app.js?v=20 + mobile.css?v=15.
// v207: round 4 — the "Resume the queue from …?" offer waits while hovered or
// focused, closes on Escape and gives focus back, goes once anything plays,
// stays reachable as a Resume row in the Queue panel (desktop + phone), and
// names the browser ("SoniqBoom Web · Firefox on Mac", "another browser");
// a restored / resumed queue shows its track and position in the player bar,
// the phone's mini player and Now Playing before Play; failure toasts keep the
// server's format name; in-browser SID uploads name the tune they hold
// (vu-sid-worker.js?v=6); the spectrum label says why meters are missing (off
// / not on this server / not for this tune); an empty API-key list is no list;
// group views, drills and searches refresh in place after an admin tag change;
// the phone's mini player gives the cast button its own column (it wrapped and
// pushed the progress bar out of sight) and a tap on it no longer also opens
// Now Playing.  index.html app.js?v=174 + app.css?v=102, mobile.html
// mobile/app.js?v=21 + mobile.css?v=16.
// v208: Metadata → Game names hint says network shares are read after their
// next completed scan (index.html only).
// v209: Track Info Game row (source note, Game in both editors, clearing it
// removes the GAME tag); Metadata → Game names: network-share option, Cancel,
// follows a run already going; the Garbled repair waits for a game-name run.
// v210: Track Info shows a game's other names ("also …"); Garbled-repair error
// examples are escaped; the game-names 409 shows the server's reason.
// v211: the Folders view's empty-branch message escapes the folder name.
// v213: a Track Info save (tags / info / year) updates the track's row in
// the open view in place (library.js patchTrack via a soniqboom:track-edited
// event).  index.html app.js?v=175.
// v214: Metadata → Game names from archive names (toggle, TOSEC / Redump
// downloads); Track Info names the archive as a game's source.
// v215: the game-names status line follows the toggle and a running pass.
// v216: the status line says when a pass waits for a scan (aria-busy while it
// polls) and when Redump systems could not be fetched.
// v217: TOSEC / Redump downloaded files are kept — "Add … from the downloaded
// pack/lists", "Continue the … download", "Delete the downloaded …", a Stop
// button; a stopped download shows as stopped; polling survives a restart.
// v218: tune lists — the phone's Now Playing lists a multi-tune file's tunes
// (tap to play one; its number follows the title), and Track Info lists the
// tunes of console rips (NSF, GBS, AY, SAP, …) too (utils.js
// subsongVirtualTrack).  index.html app.js?v=176, mobile.html
// mobile/app.js?v=22 + mobile.css?v=17.
// v219: long lists render only the rows on screen (new js/vlist.js, precached):
// the track table repaints only the rows a scroll brings in, the group lists,
// album grid, playlist panel and the phone's Library lists are virtual; a
// windowed chunk that fails retries, then shows a Retry row; 500,000-row lists
// reach their last row in Firefox; the album grid's cards keep their size.
// index.html app.css?v=103 + a vlist.js modulepreload.  Also admin.js (WebDAV share form) and app.js
// (http(s) share roots in the freshness triggers).  New js/tunes.js (precached):
// the tune-list helpers moved out of utils.js so a page still on an older
// service worker's cached utils.js can't fail to link Track Info / Now Playing.
// v220: Track Info lists derived genres; Settings → Metadata "Game and group names as genres" toggle.
// v220 (cont.): Settings → Song database gains a "Validated set ↗" link (the
// pinned upstream commit); index.html app.css?v=104 (a.btn-secondary styling).
// v221: Admin → Library → External sources (Modland catalogue switch, scope,
// Subsonic visibility, status + Refresh now); the folder tree marks catalogue
// roots; a "catalogue_changed" WebSocket event refreshes the tree and view.
// index.html app.css?v=105, app.js?v=177.
// v222: the folder tree keeps a catalogue root browsable while its archive is
// unreachable ("offline" badge); the External sources scope menu reverts a
// refused change.
// v223: Settings → "Tracks on unavailable drives" (Mark / Hide / Show): rows of
// tracks that can't play right now are dimmed + badged "offline" (library,
// search preview, queue, playlists, phone rows), the queue skips them when it
// moves on by itself.  New js/offline.js (precached); index.html app.css?v=106,
// app.js?v=178; mobile.html mobile.css?v=18, mobile/app.js?v=23.  Admin →
// External sources: how often the Modland index is updated (a menu right of
// "Refresh now"; admin.js).
// v224: desktop toasts dock above the player bar instead of over its centre (an
// error toast hid ◄◄ / ▶ / ►► for 5 s) — above the "new version" banner while
// it is up, and low as before while Settings or a dialog covers the bar — and a
// plain toast lets clicks through to what it covers; offer toasts (Toast.action)
// stay clickable (utils.js).  index.html app.js?v=179 (the banner gets an id
// and re-docks the toasts as it comes and goes).
// v225: offline tracks — Play all over a window with nothing playable reads on
// from the server, Prev passes offline rows by, an open folder (and the
// phone's list, in Mark / Show) re-flags its rows in place, a long title keeps
// its badge, a Hide-mode queue re-anchors when its list changes length, a
// folder shuffle reads on past pages with nothing playable (library.js,
// player.js, offline.js, mobile views); the Modland card says that updates
// download only the changes (an info icon beside the interval menu; admin.js
// shows what the last update downloaded, why a full index was taken and up to
// which day the changes reach).  index.html app.css?v=107; mobile.html
// mobile.css?v=19.
// v226: "[No Artist]" / "[No Album Artist]" list the server's blank-tag set
// (GET /api/tracks?untagged=…) — the rows their counts count — instead of the
// blank-tag rows among the first 5,000 tracks (library.js), or, on the phone,
// the whole library (mobile/views/library.js sent ``artist=`` = no filter).
// v228 (v227 was an earlier cut of the same change, served under the same
// ?v= numbers — bumped again so no browser keeps it):
// sidebar Folders / Playlists keep their header + ~15 px of body
// (min-height 55 px, 83 px at ≤1024 px with the 44 px header buttons) — in a
// short sidebar the 40 px floor left the folder tree a 0–5.5 px body, roots
// clipped and unclickable (Firefox at 900 px tall, every engine at 800); the
// splitters clamp to those floors and the stale-height reset fires when
// Playlists is pushed past the sidebar's bottom instead of when it is under
// 60 px (which wiped a deliberate resize on reload in short windows) (app.js).
// index.html app.css?v=109, app.js?v=181.
// v229: the Track Info tune list's ▶ on the loaded tune pauses / resumes it
// (⏸ while playing; Space on that row too) — the panel covers the player bar
// (trackinfo.js); the sidebar's Artists … Years counts are filled at page
// load and after a scan, not only once each view was opened, without the
// "[No Artist]" bucket rows (library.js).
// v230: a multi-tune file's list row (track table, search preview) shows a
// "N tunes" badge after the title (library.js, search.js, tunes.js) — index.html
// app.css?v=110; plain search matches every word of 2+ letters as a word start.
// v231: a track the server re-read (a catalogue tune's first play) is refreshed
// in the player, queue, list, meter and an open Track Info (app.js
// track_updated, player.js patchTrackFields, trackinfo.js) — index.html
// app.js?v=182.
// v232: a retro composer's Wikipedia article (linked from Demozoo) shows on
// the Info tab like any artist's bio; an empty "Module Details" heading is
// hidden (trackinfo.js).
// v233: the refresh after a catalogue tune's first play patches only what
// changed, repaints the player bar, keeps a live per-voice meter and an open
// edit form (app.js, player.js, trackinfo.js) — index.html app.js?v=183.
// v234: Modland "Read details of tunes not played yet" setting (admin.js,
// index.html); with "For tunes shown in lists" the list asks the server to read
// its unread SC68 / SNDH / console-rip catalogue rows (library.js).
// v235: the Metadata tab's HVSC hint links to the HVSC folder field (Renderers)
// and inline tab links can scroll to a target (admin.js, index.html).
// v236: the "now playing" equaliser icons stand still while paused (app.js
// .sb-paused, app.css).
// v237: the Modland card says when a tune is fetched (index.html).
// v238: Modland card / setting wording (index.html).
// v239: the in-browser SID engine is rebuilt from soniqboom/native/sidwasm
// (vendor/sidwasm.js + sidwasm.wasm, vu-sid-worker.js WASM_V 4).
// v240: the About pages link the source code of the running version (admin.js,
// mobile settings.js, index.html app.css?v=112).
// v241: Users tab redesign (account cards, add-user form) and the "Allow
// self-registration" / "Require strong passwords" settings (admin.js,
// auth.js, password-rule.js, index.html app.css?v=113).
// v242: an open Track Info takes a measured length and the scene genres that
// follow a catalogue tune's first read (trackinfo.js, utils.js).
// v294: the phone page asks a cover again when the server says it has one
// now or a cover setting changed (art_ready / art_refresh; mobile app.js,
// views/_common.js, library.js, search.js, nowplaying.js), and the setting
// "Look up missing covers online" (index.html, admin.js).
const SHELL_VERSION = 'v316';   // v316: the in-browser SID engine is libsidplayfp 3.1.2 with libresidfp 1.3.0 (vendor/sidwasm.js + sidwasm.wasm, vu-sid-worker.js WASM_V 5, the worker ?v=7); a 2SID / 3SID tune's per-voice meter shows its 6 / 9 voices from the browser's own render (vu-sid-worker.js chips, app.js _generateSidVUClient); Settings' SoundFont list links to the pages of the three only a browser can download (admin.js); v315: every SID, console chiptune and AdLib tune that starts playing has its voices read ahead (its Mute / Solo run starts at once) — from the page, voices/warm.js (app.js imports it), not from the lazily loaded Voices tab, which never saw a tune start before Track Info had opened once; the SID note no longer names older versions' renders; v314: Mute / Solo — a key pressed while the next mix is on its way keeps the mix heard playing, and the swap is a real crossfade (voices/mixer.js); a SID tune played again is read ahead again (voices/voices_tab.js); v313: the Voices tab's read ahead of a SID tune asks again while the server doesn't know the play yet (voices/voices_tab.js warm), the mixer's crossover test-checked (voices/mixer.js); v312: a SID tune's Mute / Solo is heard at once — the server's mix starts from the checkpoint before the playhead (api/voices.py sidmix), so the mixer asks for a short first chunk just ahead of the playhead (voices/mixer.js FIRST_S, LEAD_S) and the Voices tab reads a playing SID tune's voices ahead of a click (voices/voices_tab.js warm); another set of voices crosses over from the mix playing, no silence between (voices/mixer.js holdMix); v311: a 2SID / 3SID tune of an online collection, its row read late on its first play: the desktop meter takes its chips from the SID bytes it fetched (vu/vumr.js psidChipCount) or the re-read row, and leaves the browser's one-chip render for the server's 6 / 9 voices (app.js _sidChipsLearned, player.js); v310: the Track Info panel hangs from a fixed top and never shrinks while open (a quick second click on a tab no longer lands on the backdrop and closes it; only a press AND release on the backdrop closes it — trackinfo.js, app.css?v=149, trackinfo-styles.css?v=9); the Voices tab reads the voices again on a panel redraw (a catalogue SID's chip count stored late: 3 voices → 9) and, with reduced motion, its still frame fills in as the voices' data comes, new on each showing of the tab (voices/voices_tab.js, voices/mixer.js scopeReady; the chunk before the playhead fetched while a view reaches into it); v309: the Voices tab's scopes draw again when a read of the voices lands with a panel redraw or a track change (a catalogue tune's re-read, the next tune) — the mixer re-attached, read again, without end, its scopes blank (voices/voices_tab.js latest read wins, voices/mixer.js one change per attach); a redraw of the panel keeps the rows; v308: 2.3.1 — a 2SID / 3SID tune's per-voice meter shows its 6 / 9 voices (the server's pass, started at once; the browser's one-chip WASM meter and an older 3-voice sidecar are no longer used for it — vu/vumr.js voices check, app.js, player.js, phone np_visuals.js), its Voices tab scopes draw every voice as its render starts (a chunk a voice hadn't reached is asked again — voices/mixer.js), the meter's ask goes on while a multi-SID tune plays (vu/vumr.js vuRetryDelay), the phone's VFD names a SID's voice count (app.js?v=199); v307: 2.3.1 — the Settings Render options section closes again before MIDI synths (index.html): with it open, the other Settings tabs, Track Info, the shortcuts sheet, the queue, the EQ and the other panels after it sat inside the hidden Settings overlay, so the I / ? / Q / E keys, the player bar's info key and the other tabs showed nothing; v306: the 2.3.0 batch (composer pages and scene discovery, the Folders view, generated retro covers, CSDb, loudness levelling, every tune playable, stereo width and the Amiga resampler, loop and fade controls, per-voice meters and mute, new ZX / AdPlug / Furnace / game-MIDI formats, the Retro/Modern switch, the confirm and queue fixes) reaches browsers that hold v305; v305: v305: the narrow-window sidebar drawer (≤900 px) closes when you pick a view, folder, playlist or station in it (it stayed open over what you picked; with the keyboard the focus moves to the list), the Folders ▼ folds the folder tree without closing it and tells screen readers whether the tree is shown (aria-expanded), and a library view picked with the keyboard (Enter/Space on an entry or a folder row, the 1–6 / Alt+1–6 / H / D keys) no longer opens under the Stations view (app.js, foldertree.js, stations.js) — this bump also carries the front-end changes landed in main after v304 (app.js, index.html); v304: the front-end changes made since v303 reach browsers that hold v303 — among them the Albums and Genres lists' "[No Album]" / "[No Genre]" rows (an artist's albums too), which open the tracks without that tag (library.js, mobile views/library.js, multiroom/master.js); index.html app.css?v=147, frame-styles.css?v=5, player-styles.css?v=7, trackinfo-styles.css?v=7, app.js?v=196; mobile.html mobile.css?v=35, mobile/app.js?v=32; v303: the v297–v300 changes below reach browsers that already hold v301 or v302, which were committed before them (sw.js); v302: History, the other smart views and Duplicates name the server's error when one comes back — "The server ran into a problem (error 500)." or "The server is busy or restarting (error 503)…" — instead of "The server didn’t answer.", which now means no answer at all (library.js showSmart, showDuplicates); v301: a view's own empty or error message no longer stays for the next view — All Tracks of an empty library opened after an empty smart view or Duplicates says "Your library is empty" with its "Open Library settings" button again, and an empty Albums, Artists or other group list no longer shows the last smart view's message (library.js _clearViewMessage, renderTracks); v300: the phone's Folders home has a Continue row (the last folder opened), the folder you come back to keeps a ring a moment, a folder or music-folder row opens with Enter (its sheet with the menu key), and the system Back closes an open action sheet on every phone view instead of leaving the page (mobile app.js, views/library.js, mobile.css); v299: the phone Library has a Folders key — the music folders, one folder per screen with Back / path / filter in one bar, Play / Shuffle (all) at the top, a filter over many subfolders, the system Back going up a level (also out of a group or playlist) and the open folder kept on the device (mobile views/library.js, mobile/folders.js, app.js, mobile.css); v298: the unused branch-folder empty state and its "Show all tracks recursively" button are gone — a branch folder already opens flattened, so nothing on screen changes (library.js _renderBranchEmpty); v297: the folder-duplicates setting's tip and the "isn’t listed in its folder" toast say a copy is left out only next to a better copy in the same folder (index.html, library.js); v296: a list row whose track has no embedded cover but showed one (its folder's image, an online cover) is remembered in this browser and asks its image at once on the next view — no status round trip first (cover_status.js, library.js, mobile views/library.js); v295: list rows of tracks without an embedded cover ask which of them have any cover in one batched request, and a track known to have none asks no image (cover_status.js, precached; library.js, app.js, mobile app.js + views/library.js); v293: the phone page shows what a station plays — the song and artist, and the song's cover on the cassette label over the station's logo (mobile radio-player.js, views/nowplaying.js, app.js; GET /api/stations/now) — and an open phone list takes what a catalogue change wrote without moving, shows no row twice when a further page repeats one, and plays the tapped track when the list's order moved (mobile app.js, views/library.js); the desktop asks what a station plays once it is tuned in and when the socket connects, and keeps the cover when the station says the same title again (stations.js, app.js); v292: a SAP tune's stored length counts its 8 s fade for the skip-short-tunes rule, as SPC / VGM / NSFe / AY (player.js _GME_FADED_EXTS) — none for a SAP tune that ends at its TIME (per-tune tune_fades, player.js _fadeOf); v291: every libopenmpt format and the packed Amiga modules get their per-channel meter on the first play (server-side VU backfill by the stream's routing; utils.js comment); v290: gear → Metadata → Discogs saves / tests / removes the Discogs token (index.html, admin.js; the token field's monospace, app.css); DefleMask modules (Furnace) and Sawteeth songs (sawteethrender) are one-tune files the server renders (utils.js PSF_FORMAT_NAMES, player.js), and Settings lists sawteethrender (index.html, admin.js); v289: Track Info's signal path names the engine that plays the track (/extended renderer: xmprender, uade123, sidplayfp …) and the file's suffix, not a guess from the format name (viz/signalchain.js, trackinfo.js); DSMI Compact modules count as tracker modules (utils.js, trackinfo.js); the stream bitrate cap covers WMA Pro / Lossless, MP1, MP2 (player.js); earlier v288: the libopenmpt formats under new names (Astroidea XMF, Digital Symphony, Digitrakker, MO3, OggMod, MPTM, Real Tracker, STMIK, Unreal, MASI, J2B, PolyTracker …) count as tracker modules with pattern grids, the modules xmprender plays and C64 Sidplayer songs as server-rendered retro tunes (utils.js TRACKER_FORMAT_NAMES / XMP_FORMAT_NAMES / PSF_FORMAT_NAMES / MODULE_FORMAT_NAMES, trackinfo.js _PATTERN_FORMATS, player.js SERVER_RENDERED_FORMATS), Settings → Renderers lists xmprender with its path field (index.html, admin.js); earlier v287: GoatTracker 2, FamiTracker, SunVox and MGSDRV tunes count as server-rendered retro tunes, SunVox's placeholder icon 🎛️ (utils.js PSF_FORMAT_NAMES, player.js SERVER_RENDERED_FORMATS), Settings → Renderers lists gt2reloc, sunvoxrender and furnace with their path fields (index.html, admin.js); earlier v286: X68000 MDX songs count as server-rendered retro tunes (utils.js PSF_FORMAT_NAMES, player.js SERVER_RENDERED_FORMATS) and Settings → Renderers lists mdxrender with its path field (index.html, admin.js); earlier v285: S98 and Farbrausch V2 (V2M) tunes count as server-rendered retro tunes — render badge, spectrum meter, scene extras, the V2M placeholder icon 🎹 (utils.js PSF_FORMAT_NAMES, player.js SERVER_RENDERED_FORMATS), Settings → Renderers names them beside zxtune123 (index.html); earlier v284: a long press on a track row opens its menu on a touch screen (iOS sends no contextmenu) — Play next, Add to playlist, the rating, Get info — with finger-sized items and stars; the menu closes on a touch outside it and when the list scrolls; a row under a finger is not draggable (library.js _openRowMenu, app.css?v=146); earlier v283: the track list at phone width gives the title the row — # and Time shrink to their text, Album Artist and the rating stars leave the row (≤600 px), a badge that doesn't fit goes under the title, and the spacer rows span only the columns on screen (app.css?v=145, library.js _syncSpacerSpan); earlier v282: Save search leaves with the text when the search box is cleared, and follows an operator chip (search.js); earlier v281: a playlist's format mix counts TrueHD, MLP and DTS-HD MA as lossless and the Dolby / DTS labels as lossy (playlist/hero.js); earlier v280: Dolby Digital (Plus), DTS and Dolby TrueHD / MLP streams count as ordinary audio, and their bitrate can be capped (player.js), DTS as lossy (playlist/hero.js); earlier v279: a playlist's format mix counts AC-3 and E-AC-3 as lossy (playlist/hero.js); earlier v278: the per-voice meters' turned-off note names gear → Renderers → Playback preparation (vu/vumr.js), the ffmpeg warning's tooltip points to the notice's button (admin.js); earlier v277: Settings → Renderers shows dsfrender (Dreamcast / Naomi DSF), milkyrender (early DSIK modules) and mlrender (Musicline Editor) with their path fields (index.html, admin.js); earlier v276: the About card keeps the paragraphs of a composer's Demozoo profile notes and shows the photo of the Wikipedia article the profile links with a Photo: Wikipedia credit line (image_page), only from an http(s) address (trackinfo.js .ti-about-bio, trackinfo-styles.css?v=6); earlier v275: a scene composer's About card shows their Demozoo profile notes and location (trackinfo.js local_bio, trackinfo-styles.css?v=5 .ti-about-loc), the Scene tab their location; Settings → Metadata follows a Demozoo build under way; Track Info's Scene tab labels a composer's / release's links by their site (Bandcamp, Discogs …) and shows up to 20 / 12 of them — from the server's Demozoo index (trackinfo.js); Settings → Metadata says when the Demozoo index needs a refresh for the Scene tab and counts its music productions, ~200 MB (admin.js, index.html); earlier v274: removing a music folder / network share takes effect at once — its row turns into a removing row (Undo for a few seconds, then a progress bar of its tracks being removed; no confirm dialog), restored with the error if the request fails (admin.js renderRemovals / _removeNow, GET /api/admin/dirs removing, POST /api/admin/dirs/undo, app.css?v=144); open lists, playlists and the phone's lists re-read when a folder is removed or put back (offline.js removed — /api/library/availability removing, library.js refreshAvailability, playlist.js, mobile/views/library.js); earlier v273: the Collections tab's intro no longer says every collection starts off (a new install can switch them on at setup — index.html); earlier v272: the Compo column's competition name is a link — that compo's tracks in placing order, Back to the party (library.js _showCompoTracks, /search/filter + /tracks/shuffled party= compo=, app.css?v=143); earlier v271: party competitions — a party's tracks in the Scene view grouped by compo in placing order (library.js showFacetTracks _compoGroupFirst, app.css?v=142 tr.compo-group-first — an inset line, the row height kept; column widths kept by column, sb_col_widths), a Compo column ("Revision 2019 · Oldskool Music · 2nd of 9"; automatic in a list loaded whole that has a party's track, on / off from the column menu — sb_compo_col), Track Info's Party row (trackinfo.js, index.html #ti-party), the phone's party list shows compo and place (mobile/views/library.js), utils.js ordinal / compoPlaceLabel / compoLabel, Settings → Metadata says when the Demozoo index needs a refresh for them (admin.js); earlier v270: a Scene view (one sidebar entry, shown when the library has scene data) with keys for its lists — Composers, Games, Platforms, Parties, Scene groups (the old Scene groups entry) — each opening its tracks (library.js showScene / showFacet / _paintSceneTabs, index.html #scene-tabs, app.css?v=140, frame-styles.css?v=4; GET /api/library/composers|games|platforms|parties, /search/filter + /tracks/shuffled composer= game= platform= party=); the phone's Library gets Composers / Games / Platforms / Parties chips (mobile/views/library.js); playlists export as M3U / XSPF (⋯ menu; the phone's long-press sheet) and import from an M3U / M3U8 / XSPF file (the Import dialog; the phone's Import a playlist file row) with a report of the tracks not found (playlist.js, GET /api/playlists/{id}/export, POST /api/playlists/import); Streaming quality per device — Original or a bitrate cap (maxBitRate) of 320 / 192 / 128 / 96 kbps for ordinary music files, its next-track prewarm and gapless preload too, a far seek before the conversion is cached waits for it (player.js _qualityParams / _seekWhenConverted, admin.js Settings + Preferences, mobile/views/settings.js; off in a multi-room room: multiroom/app.js?v=7); earlier v269: a track row's Artist is a link that searches artist:"name" — the box shows the query (library.js _searchArtist, search.js sb:search-for, app.js Save as smart playlist follows it, app.css?v=139); earlier v268: a track's menu has Find folder — the folder tree opens down to its folder, shows it and marks the track (library.js _findInFolder, foldertree.js reveal); earlier v267: many tracks join the queue in one go — Add all to queue, selections, drops, subtunes, Radio Mode (player.js addAllToQueue; playlist.js, library.js, queue.js, trackinfo.js, app.js, radio.js); the update banner's Refresh applies the newest waiting version and reloads if it hasn't taken over after 4 s (app.js); earlier v266: the seek bar's waveform is drawn while the audio renders — the part rendered so far, asked again each second (app.js _fetchWaveform partial=1, mobile/views/np_visuals.js); earlier v265: Settings → Renderers says when the chosen SoundFont can't be found (admin.js loadSoundfonts, app.css 138), and offers web folder shares; a station in WebKit plays through the relay as a file (stations.js file=1) so the live view and the equalizer follow it — the Safari note is gone (stations/live.js, stations-styles.css?v=5); earlier v264: Most Played keeps its order while a track it lists plays (library.js refreshSmartOnPlay); earlier v263: the radio view's covers sit over the track's format icon and come back when a network-share cover arrives (radio.js, index.html #radio-art-ph, app.css?v=136); earlier v262: the Retro seek row spans the needle meters — the waveform from one meter's outer edge to the other's, the time windows outside it, where there is room (vu_needles.js _spanSeek, player-styles.css?v=6); the waveform canvas follows the seek bar's own resizes (app.js); earlier v261: the Retro folder tree's lamp shows whole beside the chosen folder (frame-styles.css?v=3); earlier v260: Retro hi-fi polish — the player bar's meter inside the title's VFD, lamps only on keys that are on, one key width, a ⋯ key for radio / download / now-playing / Cast at ≤1100 px, a smaller cover at 901–1200 px, keys and volume share a row at ≤600 px, needle meters 0 VU = -8 dBFS (app.js, player-styles.css?v=5, app.css?v=135, vu/needles.js); one lamp legend (amber engaged, green signal / now playing, red alert) and light-theme lamps (app.css EQ, stations-styles.css?v=4, queue-styles.css?v=2, playlist-styles.css?v=2, trackinfo-styles.css?v=4, mobile.css?v=32); the Retro visualizer keeps to oscilloscope / analyser / amber CRT, the analyser dimmed under the list (visualizer.js, visualizer-styles.css?v=4); the frame in Retro — header plate, engraved headings, a lamp for the chosen sidebar entry, Play all / Shuffle keys (new frame-styles.css?v=2); the Style switch only in the equalizer + Settings / Preferences (queue, playlist and Stations headers drop theirs); ★ favourites, unclipped station names, compact Stations at narrow widths, an unlit lyrics empty state, a waveform placeholder strip (stations.js, waves.js, lyrics-styles.css?v=2); Track Info: no placeholder rows, SID voices, a readable signal path, flat STIL, a fading pattern edge (trackinfo.js); the track list hides a column empty in a whole list, short headings ≤1100 px, the A–Z rail's # at its foot (library.js); earlier v259: the desktop starts in Retro hi-fi until a Style is chosen (ui_style.js DEFAULT, index.html head script); earlier v258: the desktop shell in a narrow window — header keys fold into a ⋯ menu (≤900 px), the player bar's cover + title get their own row (≤900 px); earlier v257: phones and iPads start on /m (index.html head script; the phone's Desktop site key only on large displays; the desktop's 📱 key back; a redirected / is never cached as /), a toast stays under an open phone sheet, the 📱 key finger-sized on touch devices (app.css?v=132, mobile.css?v=31); earlier v257: the phone's Search gets scope keys (All / Title / Artist / Album / Genre / Game) and a Filters sheet (year, format, added, rating, length, SID chip, channels, tunes) with a removable key per filter, an intro before typing, its own × and the scope + filters kept per device (new js/mobile/search_query.js, mobile/views/search.js, mobile.css?v=28); the phone's counts say "1 track" (mobile/views/_common.js countNoun, library.js); earlier v257: on a phone (the shorter side under 428 px) the mini player steps aside while Now Playing is open and the deck gets a Cast key; one sizing for the deck by the view's height; the meter legends are keys; the Modern-only Now Playing rules are gone (mobile.css?v=28, mobile-visuals.css?v=2); earlier v257: the phone's Now Playing gets a meter display between the cassette and the VFD — per-voice LED columns for tracker / SID / chip / Amiga / Atari / PSF tunes, L/R needle meters for ordinary audio, a spectrum analyser and a phosphor scope (tap to step, hold for the list and Turn meters off), a PEAK lamp, a tape counter, the waveform in the seek slot, a source annunciator, reels at cassette speed, an iPad layout (new js/mobile/views/np_visuals.js, new shared js/vu/vumr.js + js/vu/needles.js + js/viz/bands.js + js/viz/phosphor.js — app.js, player/vu_needles.js and visualizer.js read them; new css/mobile-visuals.css?v=1 linked from mobile.html); earlier v257: the phone page (/m) is always Retro hi-fi in every view — plate, keys with lamps, VFD displays, J-card lists, a tape counter in the queue, a tuner with preset keys in Radio — and uses the space of an iPad (album column, two-column settings / stations, a key rail in landscape); the desktop Style no longer switches it (mobile.html data-ui-style-fixed, ui_style.js; mobile.css?v=27, mobile/app.js?v=30); earlier v257: Track Info's Playback buttons stay on one line (nowrap; Retro 10 px / 0.03em; app.css?v=130, trackinfo-styles.css?v=3); earlier v257: the player bar repaints its cover on art_ready / a reconnect after a remote track's first request came back empty (app.js _barArtTrack); earlier v257: the Retro L/R needle meters show for ordinary audio (MP3, FLAC, …) instead of beside a tracker / chip tune's LED columns (app.js _vuEligible + show(), player/vu_needles.js); earlier v257: the Retro oscilloscope behind the list is as dim as Modern's (--vz-trace-level 0.1 dark / 0.16 light, the graticule halved; visualizer.js, visualizer-styles.css?v=3); the Retro VU over Track Info's cover at half its opacity (player-styles.css?v=3); earlier v257: the VU meter's channel numbers thin out to every 2nd / 4th / 8th / 16th channel with dots between when they don't fit their column (Track Info with many channels; app.js labelStep, app.css?v=129); earlier v257: the tag / info editor in Track Info is styled in Modern and Retro hi-fi, light and dark (it showed the browser's white fields and buttons), the artist note's Read on link takes the panel's accent, a long instrument list keeps full-height rows and scrolls (its rows were squashed), the Library Galaxy's cluster labels no longer overlap (biggest cluster first, a label that would touch one is left to its chip), the multi-room Listeners badge says Follower, and the Find music panel says what it does today (trackinfo.js, css/trackinfo-styles.css?v=2, app.css?v=128, viz/galaxy.js, multiroom/master.js, index.html); earlier v257: the Stations view's Retro scope trace is auto-scaled to the stream's recent peak (it was drawn 1:1 and stayed a near-flat line; js/stations/live.js); earlier v257: the player bar's record button / N show the large now-playing cover (the Retro turntable; Esc, a view change or a stopped station close it, the cover at lg size, the visualizer pauses under it, the icon row scrolls with a plain wheel and fades its hidden side; player-styles.css?v=2, visualizer-styles.css?v=2), and at 601–1024 px the bar's icons scroll inside their column instead of lying over the transport (index.html, app.js, player-styles.css); earlier v257: the full-width visualizer follows the shared Style — a new spectrum analyser mode (1/3-octave bars, octaves on a narrow pane, peak hold, band labels; its own fan-out analyser on Player.analyser, connected only while it draws) in both looks, Retro hi-fi draws it as a VFD bar display and the oscilloscope as an amber phosphor trace with persistence over a graticule; reduced motion shows one still frame instead of hiding it; the large now-playing art overlay (#now-playing-art) gets a Retro look, a turntable over a VFD strip (visualizer.js, index.html #now-playing-art markup, app.js data-state / data-motion, new css/visualizer-styles.css?v=1 linked from index.html); earlier v257: the phone's Now Playing follows the shared Style — Retro hi-fi as a portable cassette player (the cover as the cassette's label, reels turning while it plays, the tape winding with the position, a VFD with PLAY / PAUSE / STOP + SHUF / RPT, time windows round a ribbed seek slot, keys with lamps), Modern with a filled, finger-tall scrubber, a smaller cover on a short phone and a side-by-side landscape layout; Settings → Style switches it (mobile.html head script sets data-ui-style, mobile/app.js imports js/ui_style.js, mobile/views/nowplaying.js + settings.js, mobile.css?v=26, mobile/app.js?v=29); earlier v257: the lyrics panel follows the shared Style — Retro hi-fi shows synced lyrics as a VFD teleprompter (the current line lit mid-window, its neighbours dimmer, SYNC / PAUSE lamps, a line counter) and plain lyrics as a printed lyric sheet; Modern refined (source chip, close ×, edge fades, light-theme current line); a seek re-syncs at once, a reopen follows the music again, ↑/↓ + Enter play from a line, Esc closes, the edge resizes with ←/→, internet radio says it has no lyrics, LRC ID tags are not shown, the panel takes the row at phone width (library.js, index.html #lyrics-panel, new css/lyrics-styles.css?v=1 linked from index.html); earlier v257: Track Info follows the shared Style — Retro hi-fi as a spec plate: the cover in a bezel over a VFD strip (format, length, SID chip, renderer from /extended renderer, audio facts), the header's track line in a display window, the tags on a cassette J-card insert, the tunes of a multi-tune file as lamp keys (number, lamp lit for the loaded tune — amber while paused — and its length); Modern's stats card, tune list and accent text refined; the panel stacks at phone width (new css/trackinfo-styles.css?v=1 linked from index.html, trackinfo.js); earlier v257: the HVSC card's badge says "downloading…" during the first download (admin.js, app.css?v=127); earlier v257: Renderers → HVSC SID database shows the check under way — steps (Download / Install / Apply to your SID tracks), a progress bar with percentage and MB (a moving band when the size is unknown), the SID tracks matched, then how it ended (done with counts and time, already up to date, offline, a failure in plain words with Retry, Apply to SID tracks after a failed apply); it follows the server's state across reloads (GET /api/admin/hvsc/status download.progress, POST /hvsc/download-now starts in the background), Check now / Re-extract wait while one runs (index.html #hvsc-job / #hvsc-outcome, admin.js, app.css?v=126); earlier v257: the queue panel redrawn — an Up next header (tracks after the current one, time left, the list it came from, Shuffle / Repeat), rows with a format chip and a mini waveform (the playing row's progress in it) in a virtual list (js/queue.js on vlist.js, playlist/waves.js, playlist/hero.js fmtTotal / counterDigits), a drop line and gliding rows when moving one, opens at the playing track, the Style switch; new js/playlist/listkit.js (waveform painter, glide, drop line, touch long-press, shared with playlist.js; both redraw their waveforms at the 520 px breakpoint); Retro hi-fi as a programme with numbered lamp keys and a VFD with a tape counter (new css/queue-styles.css?v=1 linked from index.html); the drawer scrolls at phone width; earlier v257: the player bar follows the shared Style — Retro hi-fi as a cassette deck (VFD title / time windows, amber LCD waveform, transport and toolbar keys with lamps, ribbed volume fader) and the VU meter as LED columns with twin L/R needle meters and a PEAK lamp beside the transport (new css/player-styles.css?v=1 linked from index.html, new js/player/vu_needles.js, player.js vuTaps/releaseVuTaps, app.js waveform colours from --pb-wave-on/off); the desktop bar's icon row gets its own row at phone width; earlier v257: the playlist view redrawn — a header with a cover mosaic, who shares it, tracks · length · format mix bar, Play/Pause, Shuffle, Share / Unsubscribe, a ⋯ menu (add all to queue, rename, delete) and the Style switch shared with the equalizer and Stations (new js/ui_style.js, js/playlist/hero.js); rows with a format chip and a mini waveform from the stored waveforms (new js/playlist/waves.js, POST /api/tracks/meta/waveforms), the playing row's progress in it; drag-reorder with a drop line and gliding rows, no reorder / remove in a smart playlist; Retro hi-fi as a cassette J-card with a tape counter and a turning reel (new css/playlist-styles.css?v=1 linked from index.html); earlier v257: one Style switch for the equalizer, Stations and Playlists (new js/ui_style.js: sb_ui_style, <html data-ui-style>, seeded from sb_eq.style; equalizer.js follows it) and the Stations view redrawn in Modern / Retro hi-fi — now-playing card with LIVE badge, signal meter and live scope, tuner dial, station cards, Retro preset keys (stations.js, new js/stations/dial.js + js/stations/live.js, new css/stations-styles.css?v=1 linked from index.html); earlier v257: the equalizer's Retro hi-fi style — slider caps in slots, LED level columns with peak hold, a VFD strip (curve over a segmented spectrum, Display switch saved as sb_eq vfd), preset keys with lamps, power-on flicker, the Style switch in the header (new js/eq/retro.js loaded on first use, engine.js renderer layout()/animation hooks + cssAlpha, equalizer.js #eq-style radiogroup / #eq-preset-row / #eq-vfd, double-click reset on the stage, index.html app.css?v=125); earlier v257: the equalizer panel redrawn — a response curve over the live pre/post-EQ spectrum, a knob per band on the graph (drag, wheel, double-click, keys), Bypass (B, level-matched), headroom from the curve's peak, preset menu with curve icons and morphing presets, CLIP lamp + Auto pre-gain, now-playing line, look switch hook data-eq-style (equalizer.js, new js/eq/engine.js + js/eq/modern.js loaded on first open, js/eq/response.js, player.js eqTaps/releaseEqTaps/eqBandDefs + 'eqready', sb_eq stored as {gains, style, trim}, index.html app.css?v=124); earlier v257: the search box knows title: composer: folder: path: group: party: status: source: lossless: bitdepth: samplerate: bitrate: bpm: tunes: chip: channels: dup: has:, several values and quoted phrases (search.js, index.html search title), the search header says "Album artist first" for an artist: search (library.js, mobile/views/search.js); earlier v257: the search box knows length: added: rating: plays: played:, -term exclusions and format: by extension / family — Unknown field skips a leading - and quoted values, new hint chips (search.js, index.html search title); earlier v257: Settings → Library shows the one-time track-length correction of network shares while it runs and its last result (GET /api/admin/length-backfill/status; index.html, admin.js); earlier v256: UX pass — the track table fits its pane (fixed layout, ellipsised cells; grabbable column-resize grips), group lists line up with their header, one search ×, no duplicate sidebar filter, styled EQ leveling select + Log Refresh, one height for player icons / header buttons / close ×, a full first Folders/Playlists row, one-line playlist title, no broken radio art, accent settings checkboxes (index.html app.css?v=123, library.js, playlist.js); earlier v256: per-account listening data — history, play counts and radio Favorites follow the signed-in account, playlists can be shared and imported (playlist.js Share / Import… / Unsubscribe, mobile/views/library.js Import shared playlists…), a Subsonic play refreshes that account's open History / Most Played (app.js plays_changed), About shows the database version (index.html, admin.js); v255: Renderers → HVSC SID database chooses Download from the internet (6581.nl, weekly, Check now, the release in use and last check shown) or a local DOCUMENTS folder (index.html, admin.js); earlier v255: Repair Garbled Metadata also names modules stored with a placeholder title ("<unnamed>"), its Scan says what it found by kind and its Done line counts the tracks read again unchanged (index.html, admin.js); earlier v255: a search lists Best match first (core/search_rank.py: GET /api/search/page's default order, ranked), the search header's "Best match" button puts that order back after a column sort (library.js _paintBestMatchBtn, app.css?v=120), the phone's search says "Best match" (mobile/views/search.js); a list sorted in the browser — a small All Tracks, folder or format list, a search's Track / Location sort — orders exactly like the server's sorted indexes (library.js [list-sort] _sortRows: case-insensitive, blanks last, ties by id); earlier v255: a search lists its WHOLE result set — the server keeps it (GET /api/search/page: exact total + handle rs, renewed when the library changed), the list pages it like the windowed All Tracks, a column sort orders every match on the server, Play all / Shuffle cover the set, the preview shows the same rows and the exact total (library.js showSearch, search.js), the phone's search reads it page by page in a virtual list (mobile/views/search.js, mobile.css?v=25); earlier v255: Settings → “Tracks that can’t be played” (Mark / Hide — reported broken, corrupt, can’t play; core/availability.py unplayable_tracks): Hide leaves them out of searches, lists and counts while playlists, the queue, the duplicates view and folders list them, marked (index.html, admin.js), offline.js follows the setting and its token (event detail unplayable / prevUnplayable, the queue re-anchors; seeded from ui-config unplayable_tracks), library.js rebuilds the open list, a Broken mark re-reads the lists at once and its toast says the track left them (health.js), the phone's Settings has the setting and its library view and socket follow it (mobile/views/settings.js, mobile/views/library.js, mobile/app.js availability_changed); earlier v255: a track its renderer refused the same way twice is marked "can’t play" (defect 'unplayable', core/unplayable.py): its play says why in one toast (render-status defect / 422 X-SB-Defect, no Mark broken, player.js markUnplayable), the queue passes it by (skipReason 'unplayable'), the "can’t play" badge (health.js), Track Info shows no Playback marks or signal path (trackinfo.js), offline.js re-checks its fields, app.css?v=119, mobile.css?v=24; earlier v255: a package of an online collection with no tune in it leaves the lists at once (library socket catalogue_tracks_left: lists and counts re-read in place, the phone's list drops it), a play of one says why in one toast (410, no Mark broken) and no row or bar shows it as playing (player.js nowPlayingId / startFailed, library.js, playlist.js, mobile library), Track Info of a track that doesn't play shows no Playback marks, signal path or audio facts (trackinfo.js), the "no tunes" badge (health.js), app.css?v=118, mobile.css?v=23; earlier v255: the served shells name every JS module by a content-hashed URL (import map + rewritten src/href, core/shell_html.py) and install precaches those URLs (an updated module reaches an open WebKit tab on reload); in-place list refreshes keep the selection, keyboard row and rows on screen by track id (library.js), a real two-element crossfade (player.js), restart resume says "playing", a decode error (Firefox) gets the transcode and no early "Couldn't play" toast, the sign-in card's focus trap / live region / auto-reconnect (auth.js), folder-tree focus kept (foldertree.js), app.css?v=117, mobile.css?v=22; earlier v255: the sign-in form drops the password once signed in and a sign-out made while the server restarts is sent again until it lands (auth.js), a row-hover prewarm says so (hover=1, library.js: it lapses after a few seconds), every web-player stream request names its page (pg=, player.js: two tabs are two listeners; the offline match ignores it), a share check's new-tracks toast doesn't re-read the counts its end frame already did (app.js?v=194), re-check reads the status while no account is loaded (auth.js); the sign-in overlay explains a locked server whose users.json can't be read (auth.js); sidebar counts from /api/library/counts (lists read when their view opens), WS connect snapshot re-reads only a changed library (All Tracks refreshed in place), smart views say a failed load (Retry), station matches only in the Stations view (debounced, cached), Settings → Library folders says a local folder that is not (fully) watched — Not watched / Partly watched, rescanned on a cadence (admin.js), a background rescan (folder watcher, share freshness poll) shows no Scanning badge and its end re-reads open pages in place, the first loads' X-SB-Lib-Gen checked against the first snapshot (lib_sync.js), "Done" without a count after a restart mid-scan, Sign in stays off while no account can be loaded and a page loaded while the server restarts says so with a Retry (auth.js), app.js?v=193, lib_sync.js precached, mobile radio search debounced/cached with a Retry on failure (mobile.css?v=21, mobile/app.js?v=27); v254: a collection's Remove keeps the choice while a status poll runs (admin.js); v253: downloaded tracks' streams marked (dl=1) and only those (or offline) served by the worker, never a subsong from the download; Track Info reads online-collection tunes; hours in Track Info lengths; app.js?v=191; v252: stream requests intercepted only for offline-downloaded tracks (or while offline), cancelled requests answered quietly; Aminet MPEG audio; v251: Aminet + scene.org online collections (packages: Track Info opens one, its tunes follow it in the queue, mobile row refresh, no tree rebuild on opening), per-collection card text, app.js?v=189, mobile/app.js?v=26; v250: Settings → Online collections tab (Modland moved there, HVSC online); v249: H / D labels; v248: shortcut sheet (Track Info ←/→, one /, Escape text); v247: stored cover URLs via staticArtUrl, station without logo asks for no art/waveform; v246: art at /api/art/{id}/{size}.jpg, no-art/VU/waveform answer 204 (GitHub #40); v245: shortcut sheet (G, no dead ⌘→/⌘←), SID fidelity + multi-room hints, import saved; v244: skip short tunes + reported playback problems (health.js); v243: renderer versions in Settings → Renderers; older history — v194: Demozoo "Reset enrichment" admin button + name-first ambig/paren resolution
                                // (run-probe) so a present-but-broken renderer
                                // (dyld/loader failure) shows red instead of a
                                // false ✓; needs the backend admin.py restart too.
                                // v190: surround badge polish — Type column left-
                                // aligned + widened so FLAC/5.1 line up across rows;
                                // dropped the ⊙ glyph (text-only pill).
                                // v189: surround badge (5.1 / 7.1 / …) next to the
                                // format in the list + info panel; shared
                                // surroundLabel/isModuleFamily in utils.js so a
                                // module's synth "voices" never read as speakers.
                                // v188: search box ships `readonly`, dropped on first
                                // keystroke / right-click — stops Edge's password
                                // manager offering the saved login on the search
                                // field (Edge ignores type=search + autocomplete=off).
                                // v187: cross-scope QA round 7 — refreshSmartOnPlay
                                // gates on the nav-token view identity, not crumb
                                // text, so a play-record can't clobber a folder /
                                // album that merely shares the "Most Played" crumb.
                                // v186: cross-scope QA round 6 — the drill / "Go to
                                // artist/album" pivots now clear _viewIsAllTracks at
                                // entry (via restoreFullHeader), so a pivot FROM All
                                // Tracks isn't yanked back by a scan; + showFolder
                                // flag-consistency + playlist commit-after-recheck.
                                // v185: cross-scope QA round 5 — stale-view-flag
                                // family: showAlbums/setGroupHeader now clears the
                                // folder path, showSmart/showDuplicates/search clear
                                // _viewIsAllTracks at entry (so a mid-fetch scan
                                // refresh can't clobber them); + stations country
                                // bucket-race + playlist open-race guards.
                                // v184: cross-scope QA round 4 — CLOSE the render
                                // race across ALL async view paths: guard showSmart
                                // /showDuplicates, make showGalaxy bump the token,
                                // fix the folder QUIET refresh to capture-not-optout
                                // (so it bails on nav-away), and guard search.js
                                // query() via exported beginView/viewStillCurrent.
                                // v183: cross-scope QA round 3 — extend the render-
                                // race guard to the track DRILLS + folders (a slow
                                // drill no longer paints under a newer facet's
                                // header) and clear _viewIsAllTracks in
                                // setGroupHeader so a background refresh can't
                                // cancel an in-flight facet nav.
                                // v182: cross-scope QA round 2 — group-view render
                                // race guard (_browseNavGen: a slow first fetch no
                                // longer paints under a faster second view's header)
                                // + untagged-drill ([No Artist]/[No Album Artist])
                                // now discloses its 5k-fetch cap like other drills.
                                // v181: cross-scope QA — Artists/Album-Artists
                                // count is a TRACK count (was mislabeled "Albums"
                                // → "Tracks"); group-row counts pluralise ("1
                                // Album"); an artist/album-artist with no album
                                // tag falls back to a flat track list instead of
                                // an empty album view.
                                // v177: adversarial-review fixes — the persisted
                                // sort arrow is no longer painted on views that
                                // render in their own order (search/drills/smart/
                                // duplicates/format): restoreFullHeader restores
                                // sort STATE only, and ONLY showAll paints the
                                // arrow (via _paintSortIndicator) since it alone
                                // re-applies the sort.  Folder views rebuild a
                                // clean sortable header (_rebuildTrackHeader) so
                                // they don't inherit a stale arrow/colspan.  Boot
                                // view-restore falls back to All Tracks if the
                                // restored view's fetch rejects (app.js?v=152 +
                                // library.js). v176: final-QA-round fixes — (a) sorting the
                                // All-Tracks view now KEEPS isInAllTracksView()
                                // true (was demoted → lost post-scan refresh);
                                // (b) sorting a large FOLDER view bails with a
                                // toast instead of refetching the whole library;
                                // (c) restoreFullHeader() clears the folder path
                                // so smart/duplicates/pivot/search views can't be
                                // yanked back into a stale folder by a scan; plus
                                // showGalaxy clears the All-Tracks flag
                                // (app.js?v=151 + library.js + search.js).
                                // v175: QA-round fixes — post-scan main-panel
                                // refresh now goes through ONE shared helper
                                // (_refreshMainAfterScan) gated on a precise
                                // Library.isInAllTracksView() flag, used by the
                                // WS complete + embedding handlers AND the HTTP
                                // stuck-badge watchdog — so a scan/embedding event
                                // (or the watchdog fallback) never yanks a group /
                                // SEARCH / format-filter view back to All Tracks.
                                // Search renders via showSearchResults() (full
                                // sortable header, no stale group filter). Frontend
                                // search operators trimmed to the 6 the backend
                                // implements (title:/composer:/albumartist: now show
                                // 'Unknown field'). Small-library All-Tracks applies
                                // the persisted sort; a persisted non-windowed sort
                                // key no longer paints a false arrow on the windowed
                                // view (app.js?v=150 + library.js + search.js).
                                // v174: visual-QA fixes — Scene-groups reload no
                                // longer shows a track list.  Root cause: a WS
                                // scan-complete/embedding event fires seconds after
                                // a server restart and its handler called showAll(),
                                // overwriting the restored view — now gated on the
                                // user actually being on All Tracks (also stops any
                                // scan-complete yanking you out of a group/search
                                // view mid-session).  Plus: boot restore skips the
                                // default showAll(); windowed-store repaint guarded
                                // on still-active view; non-windowed sort columns
                                // (track#/path) no longer paint a phantom sort arrow;
                                // group-view switch hides the stale filter bar
                                // synchronously (app.js?v=149 + library.js).
                                // v171: QA-round-2 fixes — carry hand-edited artist
                                // BEFORE the scene_group/year identity check (edit no
                                // longer drops enrichment on rescan); ALL drill-downs
                                // (genre/year/scene-group/album/artist) 500→2000 with an
                                // honest "showing first N of M" crumb cue when capped
                                // (count-vs-list parity); store editor now covers
                                // remote/archive non-module files; post-scan facet reveal
                                // polls a backoff ladder, not fixed timers
                                // (app.js?v=142 + library.js/trackinfo.js under its graph).
                                // v170: enhancements — post-scan Demozoo auto-apply,
                                // Scene-groups browse facet, store-only info editor,
                                // 'featured in demo', detach-and-finish blocking renders
                                // (app.js?v=141 + library.js/trackinfo.js under its graph).
                                // v169: P1/P2 fixes — year provenance (persist across
                                // rescan + store-only year editor, app.js?v=140), SID render
                                // pool hardening (blocking cap, seek-supersede, stuck-slot).   // v168 (1.8.0): SCENE tab (trackinfo.js/index.html/app.css?v=91), SID VU
                                // overhaul (app.js?v=139 — source-decoupled sidecars, longer poll ladder,
                                // _sidClientDone fix), Demozoo-first artist identity.  Versioned pins bumped
                                // so cached shells pick the new modules up on one reload (see v160 history).
const SHELL_CACHE = `soniqboom-shell-${SHELL_VERSION}`;
// Downloaded-for-offline audio lives in a STABLE (un-versioned) cache so it
// survives shell upgrades — the activate cleanup only reaps `soniqboom-shell-*`.
const OFFLINE_AUDIO_CACHE = 'soniqboom-offline-audio';

// Precache: entry-point HTML + the critical-path JS modules and the main CSS.
// This way a cold first visit warms the cache for the next reload
// (offline-instant on visit #2).  The modules are listed by their bare paths;
// install precaches the content-hashed URL the served shell's import map names
// for each (_shellModuleUrls) — the URL a page actually loads.
const SHELL_PRECACHE = [
  '/',
  // NOTE: ``/m`` is deliberately NOT precached.  Fetching it during SW
  // install would pin desktop browsers to the mobile shell (the route used
  // to set a sticky sb_ui=mobile cookie; even without that, precaching the
  // mobile shell on a desktop install is wasted work).  The mobile shell is
  // cached on first real visit by the network-first navigation handler.
  '/assets/css/app.css',
  '/assets/js/player.js',
  '/assets/js/equalizer.js',
  '/assets/js/library.js',
  '/assets/js/cover_status.js',
  '/assets/js/lib_sync.js',
  '/assets/js/vlist.js',
  '/assets/js/tunes.js',
  '/assets/js/offline.js',
  '/assets/js/health.js',
  '/assets/js/utils.js',
  '/assets/js/queue.js',
];

// The served shell names every JS module by a content-hashed URL (its import
// map: ``"/assets/js/player.js": "/assets/js/player.js?v=<hash>"``) — the URLs
// a page loads.  The precache takes those for the precached modules (the bare
// path when the shell has no map).
async function _shellModuleUrls(cache) {
  let imports = {};
  try {
    const res = await fetch(new Request('/', { cache: 'reload', credentials: 'same-origin' }));
    // (only the page itself: with sb_ui=mobile pinned the server redirects /
    // to /m, and a redirected answer can't stand in for / offline)
    if (res && res.status === 200 && !res.redirected) {
      await cache.put('/', res.clone());
      const m = /<script type="importmap">([\s\S]*?)<\/script>/.exec(await res.text());
      if (m) imports = (JSON.parse(m[1]) || {}).imports || {};
    } else if (res && res.redirected) {
      await cache.delete('/');             // (an earlier install's redirected copy)
    }
  } catch (_) { imports = {}; }
  return SHELL_PRECACHE.filter((u) => u !== '/').map((u) => imports[u] || u);
}

self.addEventListener('install', (e) => {
  e.waitUntil((async () => {
    const cache = await caches.open(SHELL_CACHE);
    // Best-effort precache — a missing entry shouldn't abort install.
    const urls = await _shellModuleUrls(cache);
    await Promise.allSettled(
      urls.map(url => cache.add(new Request(url, { cache: 'reload' }))),
    );
    await Promise.allSettled(urls.filter((u) => u.includes('?v='))
      .map((u) => _dropOtherVersions(cache, new URL(u, self.location.origin))));
    // NOTE: we deliberately do NOT self.skipWaiting() here.  An UPDATE (a new
    // SW found while an old one still controls open tabs) now goes to the
    // "waiting" state, and app.js surfaces a "new version — refresh" prompt;
    // the new SW activates only once the user accepts (via the SKIP_WAITING
    // message below).  The first-ever install still activates immediately
    // (nothing is controlling the clients yet), so cold visits are unaffected.
    // This makes an update apply on ONE reload (the prompt's Refresh) instead
    // of the old skipWaiting flow that needed a second manual reload.
  })());
});

// app.js posts this when the user clicks "Refresh" on the update prompt.
self.addEventListener('message', (e) => {
  if (e.data && e.data.type === 'SKIP_WAITING') self.skipWaiting();
  // A track was downloaded for offline or removed (app.js downloadTrack /
  // removeDownload): the set of offline track ids is read again.
  if (e.data && e.data.type === 'OFFLINE_AUDIO_CHANGED') e.waitUntil(_loadOfflineIds());
});

// The track ids downloaded for offline (``/api/stream/<id>`` in the offline
// audio cache), known synchronously in the fetch handler: a stream request
// for any OTHER track is not intercepted at all — the browser plays it from
// the network as if there were no service worker.  (Intercepting every
// stream request made the browser report each request a page cancels — the
// player re-requesting a growing render — as a service-worker failure.)
// ``null`` until read: then only a request the page marks (``dl=1``) is.
let _offlineIds = null;
async function _loadOfflineIds() {
  try {
    const cache = await caches.open(OFFLINE_AUDIO_CACHE);
    const keys = await cache.keys();
    _offlineIds = new Set(keys.map(r => {
      const m = /\/api\/stream\/([^/?#]+)/.exec(new URL(r.url).pathname);
      return m ? decodeURIComponent(m[1]) : null;
    }).filter(Boolean));
  } catch (_) {
    _offlineIds = null;
  }
}
_loadOfflineIds();

self.addEventListener('activate', (e) => {
  e.waitUntil((async () => {
    // Reap older shell caches — SHELL_VERSION bump wipes them clean.
    const names = await caches.keys();
    await Promise.all(
      names
        .filter(n => n.startsWith('soniqboom-shell-') && n !== SHELL_CACHE)
        .map(n => caches.delete(n)),
    );
    await self.clients.claim();
    await _loadOfflineIds();
  })());
});

// A module cached under a new content hash replaces its older versions (the
// shell cache would otherwise keep every hash until SHELL_VERSION changes).
async function _dropOtherVersions(cache, url) {
  const keys = await cache.keys();
  await Promise.all(keys.map((k) => {
    const u = new URL(k.url);
    return (u.pathname === url.pathname && u.search !== url.search) ? cache.delete(k) : null;
  }));
}

self.addEventListener('fetch', (e) => {
  const req = e.request;
  if (req.method !== 'GET') return;

  const url = new URL(req.url);
  // Only handle same-origin requests — third-party resources (CDN
  // fonts etc.) pass through untouched.
  if (url.origin !== self.location.origin) return;

  const path = url.pathname;

  // Offline audio: serve a downloaded track from the offline cache (works both
  // online and off). Only the exact /api/stream/<id> audio URL is considered —
  // status/cancel sub-endpoints fall through. A cache MISS goes straight to the
  // network, so tracks that aren't downloaded stream exactly as before.
  const streamId = /^\/api\/stream\/([^/]+)$/.exec(path);
  if (streamId) {
    const id = decodeURIComponent(streamId[1]);
    const online = self.navigator ? self.navigator.onLine !== false : true;
    // Online, only a downloaded track's default tune is served from here: one
    // the page marks (``dl=1``) or this worker knows.  Everything else — also
    // before the set is read — goes to the network untouched.  A tune of a
    // multi-tune file (``subsong``) is never the download (its default tune).
    const sub = url.searchParams.has('subsong');
    const downloaded = url.searchParams.get('dl') === '1'
      || (_offlineIds !== null && _offlineIds.has(id));
    if (online && (sub || !downloaded)) return;                          // network, untouched
    // (The match ignores the query: ``dl``, ``path`` and the page id ``pg`` —
    // one per page load, player.js — never split the download's cache key.)
    // A request the page cancelled (it re-requests a growing render) needs no
    // answer: a quiet one, never a failed respondWith.
    const quiet = () => new Response(null, { status: 499, statusText: 'Cancelled' });
    e.respondWith(
      caches.open(OFFLINE_AUDIO_CACHE)
        .then(c => (sub ? null : c.match(req, { ignoreSearch: true })))
        .then(hit => hit || fetch(req))
        .catch(() => (req.signal && req.signal.aborted ? quiet() : fetch(req)))
        .catch(() => (req.signal && req.signal.aborted ? quiet() : Response.error())),
    );
    return;
  }

  // Never cache data / streams / live admin endpoints.
  if (path.startsWith('/api/') ||
      path.startsWith('/rest/') ||
      path.startsWith('/admin/')) {
    return;
  }

  // Static asset path.
  if (path.startsWith('/assets/')) {
    // Content-versioned assets (``?v=N`` cache-busters — app.css, app.js,
    // cast_picker.js…) are IMMUTABLE per URL: a content change ships a NEW url,
    // so a cache hit is served straight from cache with NO background
    // revalidation — dropping a redundant network round-trip on every load.
    // (Every JS module is versioned: the served shells name each by its
    // content hash.)  Anything unversioned (icons, a bare URL) keeps
    // stale-while-revalidate as its between-SHELL_VERSION freshness net.
    const versioned = url.searchParams.has('v');
    e.respondWith((async () => {
      const cache = await caches.open(SHELL_CACHE);
      const hit = await cache.match(req);
      if (versioned && hit) return hit;   // immutable — cache-first, no revalidate
      // Background refresh — don't block the response on it.
      const fetchAndUpdate = fetch(req).then(res => {
        if (res && res.status === 200) {
          cache.put(req, res.clone())
            .then(() => (versioned && path.startsWith('/assets/js/') ? _dropOtherVersions(cache, url) : null))
            .catch(() => {});
        }
        return res;
      }).catch(() => null);
      return hit || fetchAndUpdate || fetch(req);
    })());
    return;
  }

  // Shell HTML routes: network-first with cached fallback (so a fresh
  // deploy is picked up online, and an offline reload still works).
  if (path === '/' || path === '/m' || path.startsWith('/m/') ||
      path === '/multiroom' || path.startsWith('/multiroom/')) {
    e.respondWith((async () => {
      try {
        const res = await fetch(req);
        if (res && res.status === 200) {
          const cache = await caches.open(SHELL_CACHE);
          cache.put(req, res.clone());
        }
        return res;
      } catch {
        const cache = await caches.open(SHELL_CACHE);
        const hit = await cache.match(req) || await cache.match('/');
        if (hit) return hit;
        return new Response('Offline — SoniqBoom is unreachable.', {
          status: 503, headers: { 'Content-Type': 'text/plain' },
        });
      }
    })());
    return;
  }

  // Everything else: pass through unchanged.
});
