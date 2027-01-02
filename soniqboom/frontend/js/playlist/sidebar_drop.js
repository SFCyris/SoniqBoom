// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * playlist/sidebar_drop.js — tracks dropped on a playlist in the sidebar
 * (KNOWN-ISSUES "Sidebar playlist rows take no drop", UX8 P10).
 *
 * A `.sidebar-playlist-item` row takes a drag of library tracks
 * (``application/x-soniqboom-track``: a list's rows, a Home card) as the open
 * playlist's drop zone does: dropEffect 'copy', the row lit (.drop-over) while
 * the pointer is on it, and the drop adds the tracks (``addTracks(id, ids)`` —
 * playlist.js _addTracks, the drop zone's own path) with a word of what was
 * added.  A smart playlist (its saved search picks its tracks) and one
 * imported from another account (read-only) refuse: the row shows it
 * (.drop-refused, the no-drop cursor) and says why as the drag comes over it.
 *
 *   bindSidebarDrop(li, pl, { addTracks, toast })   wires one row
 *   dropVerdict(pl)  → 'add' | 'smart' | 'subscribed'
 *   dropIds(raw)     → the track ids in the drag's JSON ([] when unreadable)
 */

export const TRACK_MIME = 'application/x-soniqboom-track';

/** What a drop on playlist ``pl`` does. */
export function dropVerdict(pl) {
  if (!pl) return 'subscribed';
  if (pl.smart) return 'smart';
  if (pl.subscribed) return 'subscribed';
  return 'add';
}

/** The ids in a track drag's JSON (one track or a list of them). */
export function dropIds(raw) {
  let data;
  try { data = JSON.parse(raw); } catch (_) { return []; }
  const rows = Array.isArray(data) ? data : [data];
  return rows.map((t) => (t && typeof t === 'object' ? t.id : null)).filter((id) => typeof id === 'string' && id);
}

/** The notice for a refused drop / an added one. */
export function refusedText(pl, verdict) {
  const name = (pl && pl.name) || 'This playlist';
  return verdict === 'smart'
    ? `\u201c${name}\u201d is a smart playlist \u2014 its saved search picks its tracks.`
    : `\u201c${name}\u201d is someone else\u2019s playlist \u2014 it can\u2019t be changed here.`;
}
export function addedText(pl, n) {
  return `Added ${n} track${n === 1 ? '' : 's'} to \u201c${(pl && pl.name) || 'the playlist'}\u201d.`;
}

const _hasTracks = (e) => {
  const types = e && e.dataTransfer && e.dataTransfer.types;
  return !!types && Array.from(types).includes(TRACK_MIME);
};

/** Make sidebar row ``li`` of playlist ``pl`` a drop target. */
export function bindSidebarDrop(li, pl, { addTracks, toast } = {}) {
  if (!li || !pl) return;
  const verdict = dropVerdict(pl);
  const lit = () => li.classList.add(verdict === 'add' ? 'drop-over' : 'drop-refused');
  const unlit = () => { li.classList.remove('drop-over'); li.classList.remove('drop-refused'); };
  // A refusing row shows the no-drop cursor (dropEffect 'none': the browser
  // then fires no drop) and says why as the drag comes over it — at most once
  // every few seconds.
  let saidAt = -Infinity;
  const now = () => (typeof performance !== 'undefined' ? performance.now() : Date.now());
  li.addEventListener('dragover', (e) => {
    if (!_hasTracks(e)) return;
    e.preventDefault();
    try { e.dataTransfer.dropEffect = verdict === 'add' ? 'copy' : 'none'; } catch (_) { /* read-only in some engines */ }
    lit();
  });
  li.addEventListener('dragenter', (e) => {
    if (!_hasTracks(e) || verdict === 'add') return;
    if (now() - saidAt < 4000) return;
    saidAt = now();
    toast?.info?.(refusedText(pl, verdict));
  });
  li.addEventListener('dragleave', (e) => {
    if (e.relatedTarget && typeof li.contains === 'function' && li.contains(e.relatedTarget)) return;
    unlit();
  });
  li.addEventListener('drop', async (e) => {
    if (!_hasTracks(e)) return;
    e.preventDefault();
    e.stopPropagation();
    unlit();
    if (verdict !== 'add') return;      // (said on dragenter)
    const ids = dropIds(e.dataTransfer.getData(TRACK_MIME));
    if (!ids.length) return;
    const ok = await addTracks?.(pl.id, ids);
    if (ok !== false) toast?.ok?.(addedText(pl, ids.length));
  });
}
