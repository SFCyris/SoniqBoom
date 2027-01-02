// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * radio_session.js — the one radio session of a page, for both shells (no DOM).
 *
 * A session is a radio that keeps the queue going: a station (Library Radio,
 * Deep cuts, a platform, Compo winners — GET /api/smart/station) or a mix
 * seeded from a track ("like <title>": the same route, kind=seed).  Its tracks
 * go in as the app's own picks (Player ``auto`` rows, after what is lined up
 * next), and when fewer than REFILL_AT of them are left ahead it fetches more,
 * leaving out what is queued (``exclude``: the EXCLUDE_MAX ids nearest the
 * current track — a proxy in front of the server may refuse a longer address).
 * A seeded mix that has nothing new left (a small library: everything like the
 * seed is queued) goes on with Library Radio in the same scope; its label stays.
 *
 * The session is not its panel: closing the radio view leaves it running.  It
 * ends on ``stop()`` (the chip's ×, the panel's Stop), when a station starts,
 * when the queue ends with nothing more to play, and when the listener plays
 * another list (D10) — seen as a queue that no longer holds any of the
 * session's own rows (the player has no "source changed" event; a click on a
 * row of the same queue keeps it).  A seeded start that replaces the queue
 * ends the session before it, whether or not the new one comes about.
 * ``start()`` → true (running), false (failed: nothing or no answer) or null
 * (a newer start or a stop came first — no error to show).
 *
 * Autoplay (D9, the ``autoplay`` account pref, on by default):
 * ``autoplayProvider`` is the player's queue-end provider
 * (Player.setQueueEndProvider).  When a finite queue runs out and no session
 * runs, it reads the pref again (the phone may have changed it; a change the
 * server refused stays in force on this page), starts a
 * seeded session from the last track with ``origin: 'autoplay'`` and hands its
 * first tracks back to the player.  A session that ran dry gets more of itself.
 *
 * ``notThis()``: POST /api/smart/not-this for the playing track (the account
 * hears it less for 90 days) and on to the next track at once — in a session
 * with none of its rows left ahead, once the refill under way (or a new one)
 * has landed, so it never jumps back to the top of the old queue.
 *
 * Use: ``initRadioSession({player})`` once (app.js / the phone's app.js), then
 * ``radioSession()`` anywhere.  ``createRadioSession`` is the factory (tests).
 * The session's description ``desc``: {kind, key, seed, scope, q, label, origin}
 * or null; ``onChange(fn)`` → fn(desc) on every start / stop (an unsubscribe
 * function back).
 */

export const REFILL_AT = 8;          // refill when this few session tracks remain ahead
export const REFILL_BATCH = 30;
export const START_LIMIT = 40;
export const EXCLUDE_MAX = 150;      // ~5.9 KB of address at most (36-char ids, %2C between)
const KINDS = new Set(['library', 'deep', 'platform', 'winners', 'seed']);

/** "like “Title”" — a seeded session's label (the chip, the toast, the panel). */
export function seedLabel(track) {
  const t = track && (track.title || track.artist);
  return `like \u201c${t || 'this track'}\u201d`;
}

/** The ids a refill leaves out: the queue around the current track (it and
 *  everything after it first, then back from it — what was just heard), at
 *  most ``max``, no repeats. */
export function excludeIds(queue, queueIdx, max = EXCLUDE_MAX) {
  const q = Array.isArray(queue) ? queue : [];
  const at = Math.max(0, Math.min(q.length - 1, queueIdx | 0));
  const out = [], seen = new Set();
  const take = (t) => {
    const id = t && t.id;
    if (!id || seen.has(id) || out.length >= max) return;
    seen.add(id); out.push(id);
  };
  // after it (what is lined up), then back from it (what was just heard)
  for (let i = at; i < q.length && out.length < max; i++) take(q[i]);
  for (let i = at - 1; i >= 0 && out.length < max; i--) take(q[i]);
  return out;
}

/** GET /api/smart/station's address for a session description. */
/** A row's song (its duplicate group — the server's Duplicates grouping), or ''. */
export function songOf(t) {
  return (t && t.duplicate_group_id) || '';
}

/** The rows of ``res`` (a station deal) not queued yet: neither the same id
 *  nor another copy of a queued song (rows carrying ``duplicate_group_id``),
 *  and one row per id and per song. */
export function freshRows(res, queue) {
  const ids = new Set(), songs = new Set();
  for (const t of (queue || [])) {
    if (!t) continue;
    ids.add(t.id);
    const g = songOf(t);
    if (g) songs.add(g);
  }
  const out = [];
  for (const t of (res && Array.isArray(res.tracks) ? res.tracks : [])) {
    if (!t || ids.has(t.id)) continue;
    const g = songOf(t);
    if (g && songs.has(g)) continue;
    ids.add(t.id);
    if (g) songs.add(g);
    out.push(t);
  }
  return out;
}

export function stationUrl(desc, { exclude = [], limit = REFILL_BATCH, seed } = {}) {
  const p = new URLSearchParams();
  p.set('kind', desc.kind);
  if (desc.key) p.set('key', desc.key);
  const s = seed || desc.seed;
  if (desc.kind === 'seed' && s) p.set('seed', s);
  if (desc.scope) p.set('scope', desc.scope);
  if (desc.q) p.set('q', desc.q);
  p.set('limit', String(Math.max(1, Math.min(100, limit | 0))));
  const ex = (exclude || []).filter(Boolean).slice(0, EXCLUDE_MAX);
  if (ex.length) p.set('exclude', ex.join(','));
  return `/api/smart/station?${p.toString()}`;
}

export function createRadioSession({ player, fetchImpl } = {}) {
  const doFetch = fetchImpl || ((...a) => fetch(...a));
  let _desc = null;
  let _mine = new WeakSet();       // the queue entries this session put there (and its seed)
  let _gen = 0;                    // bumped on every start / stop: a late answer drops
  let _busyFor = null;             // the session whose refill is under way
  let _refillP = null;             // …and that refill (→ rows added)
  let _self = 0;                   // >0 while the session changes the queue itself
  let _autoplay = true;            // the ``autoplay`` pref (PREFS_DEFAULTS: true)
  let _prefSeq = 0;                // bumped by setAutoplay: an older read drops
  let _pinned = null;              // a change the server refused: in force on this page
  const _subs = new Set();

  const _emit = () => { for (const fn of [..._subs]) { try { fn(_desc); } catch (e) { console.error('[radio] listener', e); } } };
  const _own = (t) => { if (t && typeof t === 'object') _mine.add(t); };
  const _queueHasMine = () => (player.queue || []).some((t) => t && _mine.has(t));
  const _withSelf = (fn) => { _self++; try { return fn(); } finally { _self--; } };

  async function _fetchTracks(url, signal) {
    const r = await doFetch(url, { cache: 'no-store', signal });
    if (!r || !r.ok) return null;
    const body = await r.json();
    const rows = Array.isArray(body) ? body : (body && Array.isArray(body.tracks) ? body.tracks : null);
    return rows ? { tracks: rows.filter((t) => t && t.id), label: (body && body.label) || '' } : null;
  }

  function _norm(o) {
    if (!o || !KINDS.has(o.kind)) return null;
    const seedTrack = o.kind === 'seed' ? (o.seedTrack || (typeof o.seed === 'object' ? o.seed : null)) : null;
    const seed = o.kind === 'seed' ? ((seedTrack && seedTrack.id) || (typeof o.seed === 'string' ? o.seed : '')) : '';
    if (o.kind === 'seed' && !seed) return null;
    if (o.kind === 'platform' && !o.key) return null;
    return {
      kind: o.kind, key: o.key || '', seed, scope: o.scope || '', q: o.q || '',
      label: o.label || (seedTrack ? seedLabel(seedTrack) : ''),
      origin: o.origin === 'autoplay' ? 'autoplay' : 'user',
      _seedTrack: seedTrack,
    };
  }

  function _commit(desc, entry, rest) {
    _desc = desc;
    _mine = new WeakSet();
    _own(entry);
    rest.forEach(_own);
    player.setRadioActive(true);
  }

  /** Start a session (ends any other).  → true once its tracks are queued. */
  async function start(opts) {
    const desc = _norm(opts);
    if (!desc) return false;
    const seedTrack = desc._seedTrack;
    // A seed plays at once (it is in hand); the mix lands behind it.  The
    // session before it ends here: its queue is gone.
    if (desc.kind === 'seed' && seedTrack && player.currentTrackId !== seedTrack.id) {
      stop();
      _withSelf(() => player.setQueue([seedTrack], 0));
    }
    const gen = ++_gen;
    let res = null;
    try {
      // (what was just heard stays out; a station replaces the queue anyway)
      const ex = excludeIds(player.queue, player.queueIdx).filter((id) => id !== desc.seed);
      res = await _fetchTracks(stationUrl(desc, { exclude: ex, limit: START_LIMIT }));
    } catch (_) { res = null; }
    if (gen !== _gen) return null;                   // a newer start / a stop meanwhile
    if (!res || !res.tracks.length) return false;
    if (!desc.label) desc.label = res.label || 'Radio';
    _withSelf(() => {
      let entry, rest;
      if (desc.kind === 'seed') {
        entry = player.queue[player.queueIdx];
        const have = new Set((player.queue || []).map((t) => t && t.id));
        rest = res.tracks.filter((t) => t.id !== desc.seed && !have.has(t.id));
      } else {
        entry = res.tracks[0];
        rest = res.tracks.slice(1);
        player.setQueue([entry], 0);
        entry = player.queue[player.queueIdx] || entry;
      }
      player.clearAutoUpcoming();                    // leftovers of an earlier session
      _commit(desc, entry, rest);
      player.addAllToQueue(rest, { auto: true });
    });
    _emit();
    return true;
  }

  function stop() {
    if (!_desc) return false;
    _desc = null;
    _gen++;
    _busyFor = null;
    _refillP = null;
    _mine = new WeakSet();
    try { player.setRadioActive(false); } catch (_) {}
    _emit();
    return true;
  }

  // More of the running session: fresh rows (not queued), marked as its own,
  // not added.  The seeded kind follows what plays now, as Radio Mode always did.
  async function _more(signal) {
    const d = _desc, gen = _gen;
    if (!d) return [];
    const cur = player.currentTrack;
    const seed = d.kind === 'seed' ? ((cur && cur.id && !player.stationMode) ? cur.id : d.seed) : '';
    const exclude = excludeIds(player.queue, player.queueIdx);
    const take = (res) => freshRows(res, player.queue);
    let fresh = take(await _fetchTracks(stationUrl(d, { exclude, seed }), signal));
    if (gen !== _gen || _desc !== d) return [];
    // A seeded mix draws on the tracks most like its seed; a small library
    // runs out of them.  Then the radio goes on with Library Radio (the same
    // scope), so it never just stops — the label stays.
    if (!fresh.length && d.kind === 'seed') {
      fresh = take(await _fetchTracks(stationUrl({ ...d, kind: 'library', seed: '' }, { exclude }), signal));
      if (gen !== _gen || _desc !== d) return [];
    }
    fresh.forEach(_own);
    return fresh;
  }

  /** Refill when fewer than REFILL_AT session tracks are ahead (or ``force``). */
  function maybeRefill(force = false) {
    if (!_desc) return Promise.resolve(0);
    if (_busyFor === _desc) return force && _refillP ? _refillP : Promise.resolve(0);
    if (!force && player.autoAhead >= REFILL_AT) return Promise.resolve(0);
    const d = _desc;
    _busyFor = d;
    const p = (async () => {
      try {
        const fresh = await _more();
        if (_desc !== d || !fresh.length) return 0;
        _withSelf(() => player.addAllToQueue(fresh, { auto: true }));
        return fresh.length;
      } catch (_) {
        return 0;
      } finally {
        if (_busyFor === d) { _busyFor = null; _refillP = null; }
      }
    })();
    _refillP = p;
    return p;
  }

  /** "Not this": the account hears the playing track less; on to the next. */
  function notThis() {
    const t = player.currentTrack;
    if (!t || !t.id || player.stationMode) return false;
    try {
      Promise.resolve(doFetch('/api/smart/not-this', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ track_id: t.id }),
      })).catch(() => {});
    } catch (_) { /* the skip still happens */ }
    // (a session with nothing of its own ahead: its next rows first — never
    // back to the top of the queue before it)
    if (_desc && player.autoAhead === 0) {
      const d = _desc, entry = player.queue[player.queueIdx];
      maybeRefill(true).catch(() => 0).then(() => {
        if (_desc === d && player.queue[player.queueIdx] === entry) player.next();
      });
    } else {
      player.next();
    }
    return true;
  }

  /** The ``autoplay`` pref: read it from the server (GET /api/me/prefs). */
  async function loadPrefs(signal) {
    const seq = _prefSeq;
    try {
      const r = await doFetch('/api/me/prefs', { cache: 'no-store', credentials: 'same-origin', signal });
      if (r && r.ok) {
        const j = await r.json();
        // (a change made meanwhile, or one the server refused, wins)
        if (seq === _prefSeq && _pinned === null) _autoplay = !(j && j.autoplay === false);
      }
    } catch (_) { /* keep what is known */ }
    return _autoplay;
  }
  /** Change it (PUT /api/me/prefs) → true when the server kept it (else it
   *  holds on this page until a change is kept or the account changes). */
  async function setAutoplay(on) {
    const seq = ++_prefSeq;
    _autoplay = !!on;
    let ok = false;
    try {
      const r = await doFetch('/api/me/prefs', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' }, credentials: 'same-origin',
        body: JSON.stringify({ autoplay: !!on }),
      });
      ok = !!(r && r.ok);
    } catch (_) { ok = false; }
    if (seq === _prefSeq) _pinned = ok ? null : !!on;
    return ok;
  }
  /** Another account signed in: its own pref, read afresh. */
  function resetPrefs() { _prefSeq++; _pinned = null; _autoplay = true; return loadPrefs(); }

  /** Player.setQueueEndProvider's provider: see the module comment. */
  async function autoplayProvider(lastTrack, { signal } = {}) {
    if (player.stationMode) return null;
    const entry = player.queue[player.queueIdx];
    const stillEnded = () => !(signal && signal.aborted) && !player.stationMode
      && player.queue[player.queueIdx] === entry && !player.playing;
    if (_desc) {                                     // a session ran dry: more of it
      const d = _desc;
      // (a refill under way lands first: the player plays what it added)
      if (_busyFor === d && _refillP) {
        await _refillP.catch(() => 0);
        if (!stillEnded() || _desc !== d) return null;
        if (player.autoAhead > 0) return { tracks: [], label: d.label };
      }
      let fresh = [];
      try { fresh = await _more(signal); } catch (_) { fresh = []; }
      if (!stillEnded() || _desc !== d || !fresh.length) return null;
      return { tracks: fresh, label: d.label };
    }
    const on = await loadPrefs(signal);
    if (!on || !lastTrack || !lastTrack.id || !stillEnded()) return null;
    const desc = _norm({ kind: 'seed', seedTrack: lastTrack, origin: 'autoplay' });
    if (!desc) return null;
    const gen = ++_gen;
    const exclude = excludeIds(player.queue, player.queueIdx);
    const fresh = (res) => freshRows(res, player.queue);
    let tracks = [];
    try {
      tracks = fresh(await _fetchTracks(stationUrl(desc, { exclude, limit: START_LIMIT, seed: desc.seed }), signal));
      // (everything like the last track is queued already: Library Radio goes on, as _more)
      if (!tracks.length && gen === _gen && stillEnded()) {
        tracks = fresh(await _fetchTracks(stationUrl({ ...desc, kind: 'library', seed: '' }, { exclude, limit: START_LIMIT }), signal));
      }
    } catch (_) { tracks = []; }
    if (gen !== _gen || _desc || !stillEnded()) return null;
    if (!tracks.length) return null;
    _commit(desc, entry, tracks);
    _emit();
    return { tracks, label: desc.label };
  }

  // The listener played another list, a station started, a track changed.
  player.on('queuechange', () => {
    if (!_desc || _self) return;
    if (!_queueHasMine()) stop();
  });
  player.on('trackchange', () => {
    if (!_desc) return;
    if (player.stationMode) { stop(); return; }
    maybeRefill();
  });
  // The queue ended with nothing more to play (no refill came in time, none
  // of it playable): the session is over too.
  player.on('queueend', (d) => { if (_desc && d && !d.continued) stop(); });

  const api = {
    get active() { return !!_desc; },
    get desc() { return _desc ? { kind: _desc.kind, key: _desc.key, seed: _desc.seed, scope: _desc.scope,
                                  q: _desc.q, label: _desc.label, origin: _desc.origin } : null; },
    get label() { return _desc ? _desc.label : ''; },
    get autoplay() { return _autoplay; },
    start, stop, notThis, maybeRefill, loadPrefs, setAutoplay, resetPrefs, autoplayProvider,
    onChange(fn) { _subs.add(fn); return () => _subs.delete(fn); },
    isOwn: (t) => !!(t && _mine.has(t)),
  };
  return api;
}

let _shared = null;
/** The page's session, made once with the page's Player. */
export function initRadioSession(deps) {
  if (!_shared) _shared = createRadioSession(deps);
  return _shared;
}
/** The page's session (null before initRadioSession). */
export function radioSession() { return _shared; }
