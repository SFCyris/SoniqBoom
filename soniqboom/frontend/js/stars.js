// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * stars.js — the account's ♥ (its Subsonic song stars), for both shells (no DOM).
 *
 * GET /api/me/stars → {song: [ids, newest first], changed_ms}; PUT
 * /api/me/stars/{id} {on} → {id, on}.  A tune of a multi-tune file
 * (``<file id>~<n>``) stars its file, as Subsonic does, so ``has`` asks for
 * the file.  A ♥ weighs like a 5-star rating in the mixes (D13).
 *
 * ``Stars.load()`` (after sign-in, and on an account change), ``has(id)``,
 * ``toggle(id)`` → the new state (true / false) or null when the server did
 * not keep it (the old state stays), ``onChange(fn)`` → fn({id, on}) for one
 * track, fn({all: true}) after a load; returns an unsubscribe function.
 * A ♥ changed while a load is on its way stays (the list may predate it); an
 * answer that lands after ``clear()`` (another account) changes nothing.
 */

/** The file a track id stands for (a tune id ``<file>~<n>`` → ``<file>``). */
export const starKey = (id) => String(id || '').split('~')[0];

export function createStars({ fetchImpl } = {}) {
  const doFetch = fetchImpl || ((...a) => fetch(...a));
  let _ids = new Set();
  let _loaded = false;
  let _loadSeq = 0;
  let _epoch = 0;                    // bumped by clear(): the account's changes before it drop
  let _opSeq = 0;                    // numbers each change…
  const _recent = new Map();         // …key → {on, op}: re-applied over a list read before it
  const _subs = new Set();
  const _pending = new Map();        // key → the toggle under way (one at a time per track)
  const _emit = (d) => { for (const fn of [..._subs]) { try { fn(d); } catch (e) { console.error('[stars] listener', e); } } };

  async function load() {
    const seq = ++_loadSeq;
    const opAtStart = _opSeq;
    try {
      const r = await doFetch('/api/me/stars', { cache: 'no-store', credentials: 'same-origin' });
      if (!r || !r.ok) return false;
      const j = await r.json();
      if (seq !== _loadSeq) return false;            // a newer load (another account) won
      _ids = new Set((j && Array.isArray(j.song) ? j.song : []).map(starKey));
      for (const [k, c] of [..._recent]) {
        if (c.op <= opAtStart) { _recent.delete(k); continue; }   // (the list has it)
        if (c.on) _ids.add(k); else _ids.delete(k);
      }
      _loaded = true;
      _emit({ all: true });
      return true;
    } catch (_) { return false; }
  }

  function has(id) { return !!id && _ids.has(starKey(id)); }

  async function set(id, on) {
    const key = starKey(id);
    if (!key) return null;
    const was = _ids.has(key);
    const epoch = _epoch, op = ++_opSeq;
    // Shown at once; put back if the server says no.
    if (on) _ids.add(key); else _ids.delete(key);
    _recent.set(key, { on: !!on, op });
    if (was !== !!on) _emit({ id: key, on: !!on });
    try {
      const r = await doFetch(`/api/me/stars/${encodeURIComponent(id)}`, {
        method: 'PUT', headers: { 'Content-Type': 'application/json' }, credentials: 'same-origin',
        body: JSON.stringify({ on: !!on }),
      });
      if (!r || !r.ok) throw new Error(`HTTP ${r && r.status}`);
      const j = await r.json().catch(() => ({}));
      const stored = starKey((j && j.id) || key);
      if (stored !== key && epoch === _epoch) {      // (the server names the file it starred)
        _ids.delete(key);
        if (on) _ids.add(stored); else _ids.delete(stored);
      }
      return !!on;
    } catch (_) {
      if (epoch !== _epoch) return null;             // another account by now: not its ♥
      if (_recent.get(key)?.op === op) _recent.delete(key);
      if (was) _ids.add(key); else _ids.delete(key);
      if (was !== !!on) _emit({ id: key, on: was });
      return null;
    }
  }

  /** Flip the ♥ of ``id`` → the new state, or null (not kept). */
  function toggle(id) {
    const key = starKey(id);
    if (!key) return Promise.resolve(null);
    const prev = _pending.get(key) || Promise.resolve();
    const next = prev.then(() => set(id, !_ids.has(key)));
    _pending.set(key, next);
    next.finally(() => { if (_pending.get(key) === next) _pending.delete(key); });
    return next;
  }

  /** Forget everything (signed out / another account before its load). */
  function clear() { _loadSeq++; _epoch++; _recent.clear(); _ids = new Set(); _loaded = false; _emit({ all: true }); }

  return {
    load, has, toggle, set, clear,
    get loaded() { return _loaded; },
    get size() { return _ids.size; },
    onChange(fn) { _subs.add(fn); return () => _subs.delete(fn); },
  };
}

/** The page's stars (one per page; both shells import this). */
export const Stars = createStars();
