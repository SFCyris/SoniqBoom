// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * sleep_timer.js — the sleep timer: stop after this track, or in 15 / 30 /
 * 60 minutes.  Shared by the desktop's player bar (⋯ › Sleep timer, app.js)
 * and the phone's Now Playing ⋯ sheet (mobile/views/nowplaying.js).
 *
 *   createSleepTimer(deps)   the clock part, pure (no DOM): ``now``,
 *                            ``setTimeout`` / ``clearTimeout`` injected
 *   attachSleepTimer(opts)   the one timer of this page, wired to the Player
 *   sleepStatus(state, now)  the words the UIs show for a state
 *
 * Choices (``SLEEP_CHOICES``): Off, "End of this track" (Player.setStopAtEnd:
 * the track plays to its end, then playback stops and the next entry is cued),
 * 15 / 30 / 60 minutes.  A timed stop fades the volume out over
 * ``SLEEP_FADE_MS`` from the deadline — computed from the clock on every
 * step, so a background tab whose timers run late still ends on time (the
 * Player's 'timeupdate' steps it too) — then stops: a station stops (not
 * paused: its relay closes), a Cast (Beta) device is paused (it plays one
 * track: no fade, no end-of-track signal — "End of this track" is not offered
 * while casting), anything else pauses (Player.pauseNow).  The volume comes
 * back after the stop.  During the fade any volume change, another track or
 * a stop ends it: the timer is off and the volume is what the listener left
 * (a station's next song is no other track; a choice made during the fade
 * gives the volume back first; the track ending during the fade is the stop).
 * A tune looping endlessly keeps looping through the fade.
 * ``SLEEP_WARN_MS`` before a timed stop a toast offers "Keep playing".
 * The timer lives in this page: it survives moving around the app, not a
 * reload (which stops the music anyway).  iOS ignores ``audio.volume`` (it
 * reads 1 whatever is set): there a timed stop is a plain stop at the end of
 * the fade.
 * While the server restarts (the desktop's restart overlay, restart.js) the
 * timer runs on: its deadline still fades and stops playback, and the
 * overlay leaves it stopped.  Meanwhile no volume write is the listener's
 * (``restartBusy``), and while the overlay has faded playback out and
 * parked it (``volumeHeld``) the fade writes nothing — its starting volume
 * is read once the overlay lets the volume go.
 */

export const SLEEP_FADE_MS = 6000;
export const SLEEP_WARN_MS = 60000;
export const SLEEP_CHOICES = Object.freeze([
  { id: 'off', label: 'Off' },
  { id: 'end', label: 'End of this track' },
  { id: '15', label: '15 minutes', min: 15 },
  { id: '30', label: '30 minutes', min: 30 },
  { id: '60', label: '60 minutes', min: 60 },
]);
const FADE_STEP_MS = 50;

/**
 * The clock part.  ``state`` is { choice: 'off' | 'end' | '15' | '30' | '60',
 * deadline (ms, timed only), fading }.  Callbacks (all optional):
 * onChange(state, why) — armed / off ('fired', 'cancelled', 'kept', 'end');
 * onWarn(msLeft); onFadeStart(); onFade(level 1 → 0); onFire().
 */
export function createSleepTimer(deps = {}) {
  const now = deps.now || (() => Date.now());
  const st = deps.setTimeout || ((fn, ms) => setTimeout(fn, ms));
  const ct = deps.clearTimeout || ((t) => clearTimeout(t));
  const cb = (name, ...a) => { try { deps[name]?.(...a); } catch (err) { console.error(err); } };
  let choice = 'off', deadline = 0, fading = false, warned = false, timer = null;

  const state = () => ({ choice, deadline: choice === 'off' || choice === 'end' ? null : deadline, fading });
  function _clear() { if (timer !== null) { ct(timer); timer = null; } }
  function _schedule(ms) { _clear(); timer = st(() => { timer = null; tick(); }, Math.max(0, ms)); }
  function _reset() { _clear(); choice = 'off'; deadline = 0; fading = false; warned = false; }

  function arm(id) {
    const c = SLEEP_CHOICES.find((x) => x.id === String(id));
    if (!c || c.id === 'off') { cancel('cancelled'); return state(); }
    _reset();
    choice = c.id;
    if (c.min) {
      deadline = now() + c.min * 60000;
      // (a 1-minute warning only when there is more than a minute to warn of)
      warned = c.min * 60000 <= SLEEP_WARN_MS;
      tick();
    }
    cb('onChange', state(), 'armed');
    return state();
  }

  // Due work for the clock's time: the warning, the fade, the stop.  Safe to
  // call any time (the Player's timeupdate calls it as a second clock).
  function tick() {
    if (choice === 'off' || choice === 'end') return;
    const t = now();
    const left = deadline - t;
    if (left > 0) {
      if (!warned && left <= SLEEP_WARN_MS) { warned = true; cb('onWarn', left); }
      _schedule(warned ? left : left - SLEEP_WARN_MS);
      return;
    }
    if (!fading) {
      fading = true;
      cb('onFadeStart');
      if (choice === 'off') return;         // (ended by what the fade's start set off)
    }
    const p = Math.min(1, (t - deadline) / SLEEP_FADE_MS);
    cb('onFade', 1 - p);
    if (choice === 'off') return;           // (the fade was ended meanwhile: cancel())
    if (p >= 1) {
      _reset();
      cb('onFire');
      cb('onChange', state(), 'fired');
      return;
    }
    _schedule(FADE_STEP_MS);
  }

  function cancel(why = 'cancelled') {
    if (choice === 'off') return;
    _reset();
    cb('onChange', state(), why);
  }

  // "End of this track" happened (the Player's 'stopatend').
  function endReached() {
    if (choice !== 'end') return;
    _reset();
    cb('onChange', state(), 'end');
  }

  return {
    arm, tick, cancel, endReached,
    get state() { return state(); },
    get choice() { return choice; },
    get fading() { return fading; },
  };
}

/** Clock time "23:41" for ``ms`` (local). */
function _hhmm(ms) {
  const d = new Date(ms);
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
}

/**
 * The words for a state: { on, short ('23 min' | 'End of track' | 'Off'),
 * long ('Sleep in 23 min (at 23:41)' | 'Stops after this track' | 'Sleep timer off') }.
 */
export function sleepStatus(s, t = Date.now()) {
  if (!s || s.choice === 'off') return { on: false, short: 'Off', long: 'Sleep timer off' };
  if (s.choice === 'end') return { on: true, short: 'End of track', long: 'Stops after this track' };
  if (s.fading) return { on: true, short: 'Stopping', long: 'Sleep timer: stopping now' };
  const min = Math.max(1, Math.ceil((s.deadline - t) / 60000));
  return { on: true, short: `${min} min`, long: `Sleep in ${min} min (at ${_hhmm(s.deadline)})` };
}

let _attached = null;

/**
 * The page's sleep timer, wired to the Player (once per page; a second call
 * returns the first one).  ``opts``:
 *   Player                the player.js Player
 *   toast                 utils.js Toast (info / action / dismiss)
 *   isStation()           a station plays (desktop: Player.stationMode;
 *                         phone: MobileRadio.active)
 *   stopStation()         stop it (desktop: Stations.stop; phone: MobileRadio.stop)
 *   isCasting()           a Cast (Beta) session is on
 *   castPause()           pause the cast device
 *   fadeElement()         the element the fade turns down (default the
 *                         Player's; the phone's station plays on its own)
 *   restartBusy()         the restart overlay runs (desktop: restart.js)
 *   volumeHeld()          …and owns the volume now (it faded playback out)
 * Returns { arm(id), cancel(), tick(), stationStarted(), get state, status(),
 * on(fn) } — ``on(fn)`` is told every change (fn(state, why)); ``tick()`` is
 * a second clock for an element other than the Player's (the phone's
 * station); ``stationStarted()``: a station began without the Player's
 * 'trackchange' (the phone's) — "End of this track" can't apply to it.
 */
export function attachSleepTimer(opts) {
  if (_attached) return _attached;
  const { Player, toast } = opts;
  let audio = null;        // the element being faded (set at the fade's start)
  const isStation = opts.isStation || (() => !!Player.stationMode);
  const isCasting = opts.isCasting || (() => false);
  const restartBusy = () => { try { return !!opts.restartBusy?.(); } catch (_) { return false; } };
  const volumeHeld = () => { try { return !!opts.volumeHeld?.(); } catch (_) { return false; } };
  const listeners = [];
  let warnToast = null;
  let fadeFrom = null;     // the volume when the fade started (null: no fade under way)
  let lastSet = null;      // what the fade set last (a different volume = the listener's)
  let ownStopAtEnd = false;   // the timed stop armed Player.setStopAtEnd itself
  let fixedVolume = false;    // the element ignores volume writes (iOS): no fade
  let fromPending = false;    // the fade began while the restart overlay held the volume
  let busySeen = false;       // a fade step saw the restart overlay running

  const tell = (s, why) => { for (const fn of listeners) { try { fn(s, why); } catch (err) { console.error(err); } } };
  const dropWarn = () => { if (warnToast) { try { toast.dismiss?.(warnToast); } catch (_) {} warnToast = null; } };
  const restore = () => {
    if (fadeFrom !== null && audio && !fixedVolume) { try { audio.volume = fadeFrom; } catch (_) {} }
    if (audio) audio.removeEventListener('volumechange', _theirs);
    audio = null;
    fadeFrom = null;
    lastSet = null;
    fromPending = false;
    busySeen = false;
  };
  // The station: "End of this track" can't apply to it.
  const endNotForStation = () => {
    if (timer.choice !== 'end') return;
    if (Player.stopAtEnd) Player.setStopAtEnd(false);
    timer.cancel('cancelled');
    toast.info?.('Sleep timer off \u2014 a station has no track end.');
  };
  const releaseStopAtEnd = () => {
    if (ownStopAtEnd) { ownStopAtEnd = false; if (Player.stopAtEnd) Player.setStopAtEnd(false); }
  };

  const timer = createSleepTimer({
    onWarn() {
      dropWarn();
      warnToast = toast.action?.('Sleep timer: stopping in 1 min.', 'Keep playing',
        () => { warnToast = null; timer.cancel('kept'); }, 60000) || null;
    },
    onFadeStart() {
      dropWarn();
      restore();
      audio = (opts.fadeElement && opts.fadeElement()) || Player.audio || null;
      if (audio) audio.addEventListener('volumechange', _theirs);
      // (the restart overlay holds the volume — it faded to 0 — : the
      // listener's volume is the one it gives back, read at the next step)
      fromPending = !!audio && volumeHeld();
      fadeFrom = audio && !fromPending ? audio.volume : null;
      lastSet = null;
      fixedVolume = false;
      // The fade owns the volume: a crossfade under way stops, none starts
      // (and the track that ends during the fade is the last one; a looping
      // tune keeps looping — the fade's end stops it).
      if (!isStation() && !isCasting()) {
        try { Player.cancelCrossfade(); } catch (_) {}
        if (!Player.stopAtEnd) { ownStopAtEnd = true; Player.setStopAtEnd(true, { keepLooping: true }); }
      }
    },
    onFade(level) {
      // (the overlay is gone: playback stopped while it ran — a pause, the
      // queue cleared — is the stop; the fade ends there)
      if (restartBusy()) busySeen = true;
      else if (busySeen) {
        busySeen = false;
        if (!Player.playing && !Player.isStarting && !isStation() && !isCasting()) {
          restore();
          releaseStopAtEnd();
          timer.cancel('fired');
          return;
        }
      }
      if (!audio || isCasting() || fixedVolume) return;
      if (volumeHeld()) { lastSet = null; return; }       // (the restart overlay's volume)
      if (fromPending) { fromPending = false; fadeFrom = audio.volume; }
      if (fadeFrom === null) return;
      if (_theirs()) return;
      const want = Math.max(0, Math.min(1, fadeFrom * level));
      const before = audio.volume;
      try { audio.volume = want; } catch (_) {}
      // (iOS: the write is ignored — the element still reads what it read)
      if (Math.abs(audio.volume - want) >= 0.002 && Math.abs(audio.volume - before) < 0.002) {
        fixedVolume = true;
        lastSet = null;
        return;
      }
      lastSet = want;
    },
    onFire() {
      const was = Player.playing || Player.isStarting || isStation() || isCasting();
      if (isCasting()) { try { opts.castPause?.(); } catch (_) {} }
      else if (isStation()) { try { opts.stopStation?.(); } catch (_) { try { Player.stopStation(); } catch (__) {} } }
      else Player.pauseNow();
      restore();
      releaseStopAtEnd();
      if (was) toast.info?.('Sleep timer: playback stopped.');
    },
    onChange(s, why) {
      if (why !== 'armed' && why !== 'fired') {      // (off by a cancel, Keep playing or the track's end)
        dropWarn();
        if (s.choice === 'off') restore();
        releaseStopAtEnd();
      }
      tell(s, why);
    },
  });

  // The listener stepped in during the fade: a volume change, another track,
  // a stop.  (A stop at the track's end — the fade armed it — is the stop.)
  // A volume that isn't the one the fade set last is theirs: seen on its
  // 'volumechange' and, should a fade step come first, by that step.
  function _theirs() {
    // (the restart overlay's own fades are not the listener's)
    if (restartBusy()) { lastSet = null; return false; }
    if (lastSet === null || !audio || Math.abs(audio.volume - lastSet) < 0.002) return false;
    fadeFrom = null;                      // (theirs now: not restored)
    lastSet = null;
    timer.cancel('cancelled');
    return true;
  }
  Player.on('timeupdate', () => timer.tick());
  Player.on('trackchange', () => {
    // (a station's new song or cover is a 'trackchange' of the same station:
    // the fade goes on)
    if (timer.fading) { if (!isStation()) timer.cancel('cancelled'); return; }
    if (isStation()) endNotForStation();
  });
  Player.on('statechange', ({ playing } = {}) => {
    // (while the server restarts a "not playing" is mostly the player waiting
    // for it — the fade goes on to its own stop)
    if (!playing && timer.fading && !restartBusy()) {    // stopped during the fade: done
      restore();
      releaseStopAtEnd();
      timer.cancel('fired');
    }
  });
  Player.on('stopatend', () => {
    if (timer.choice === 'end') { timer.endReached(); return; }
    // The track ended during the timed fade (the fade armed the stop): that
    // is the timed stop.
    if (timer.fading && ownStopAtEnd) {
      ownStopAtEnd = false;
      restore();
      timer.cancel('fired');
      toast.info?.('Sleep timer: playback stopped.');
    }
  });
  Player.on('stopatendchange', ({ on } = {}) => {
    if (!on && timer.choice === 'end') timer.cancel('cancelled');
  });

  _attached = {
    arm(id) {
      id = String(id);
      // (a new choice during the fade: the volume comes back, the stop the
      // fade armed goes)
      if (timer.fading) { restore(); releaseStopAtEnd(); }
      if (id === 'end') {
        if (isStation() || isCasting()) return timer.state;     // (the menus don't offer it then)
        timer.arm('end');
        Player.setStopAtEnd(true);
        return timer.state;
      }
      if (timer.choice === 'end' && Player.stopAtEnd) Player.setStopAtEnd(false);
      if (id === 'off') { timer.cancel('cancelled'); return timer.state; }
      return timer.arm(id);
    },
    cancel() { if (timer.choice === 'end') Player.setStopAtEnd(false); timer.cancel('cancelled'); },
    tick() { timer.tick(); },
    stationStarted() { endNotForStation(); },
    get state() { return timer.state; },
    status(t) { return sleepStatus(timer.state, t); },
    on(fn) { if (typeof fn === 'function') listeners.push(fn); },
    // "End of this track" can be chosen now (no station, no cast)
    get endOffered() { return !isStation() && !isCasting(); },
    _timer: timer,
  };
  return _attached;
}
