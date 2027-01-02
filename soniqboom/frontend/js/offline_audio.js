// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * offline_audio.js — tracks kept for offline listening, for both shells (no DOM).
 *
 * Moved out of app.js (UX8) with the same keys and behaviour: the playable
 * stream is saved into a stable Cache Storage bucket (OFFLINE_AUDIO_CACHE);
 * the service worker then serves /api/stream/<id> from there — instant when
 * online, and the only source when the network is gone (sw.js
 * ``OFFLINE_AUDIO_CACHE`` / ``_offlineIds``).  A localStorage index
 * (OFFLINE_IDX_KEY: id → {id, title, artist, format, ts}) says what is kept;
 * player.js reads the same key (``_isDownloaded``).  Every change tells the
 * active service worker (``OFFLINE_AUDIO_CHANGED``).
 *
 * The browser's globals (fetch, caches, localStorage, navigator) are read at
 * each call, so a test can stand them in.
 */

export const OFFLINE_AUDIO_CACHE = 'soniqboom-offline-audio';
export const OFFLINE_IDX_KEY = 'sb_offline_index';

export function offlineIndex() {
  try { return JSON.parse(globalThis.localStorage.getItem(OFFLINE_IDX_KEY) || '{}'); } catch { return {}; }
}
function _saveOfflineIndex(ix) {
  try { globalThis.localStorage.setItem(OFFLINE_IDX_KEY, JSON.stringify(ix)); } catch {}
}
export function isDownloaded(id) { return !!(id && offlineIndex()[id]); }
/** Is Cache Storage there at all (a private window, an insecure origin)? */
export function offlineSupported() { return typeof globalThis.caches !== 'undefined' && !!globalThis.caches; }

// The service worker serves only the tracks it knows are downloaded (sw.js
// ``_offlineIds``): tell it the set changed.
function _offlineChanged() {
  // (The active worker — also when this page isn't controlled by it yet.)
  try {
    globalThis.navigator?.serviceWorker?.ready
      ?.then(r => r.active?.postMessage({ type: 'OFFLINE_AUDIO_CHANGED' }))
      .catch(() => {});
  } catch {}
}

/** Save ``track``'s stream for offline → true; throws on an HTTP error. */
export async function downloadTrack(track) {
  const id = track && track.id;
  if (!id) return false;
  const url = `/api/stream/${id}`;
  const resp = await globalThis.fetch(url, { cache: 'no-store' });
  if (!resp.ok) throw new Error('HTTP ' + resp.status);
  const cache = await globalThis.caches.open(OFFLINE_AUDIO_CACHE);
  await cache.put(url, resp.clone());
  const ix = offlineIndex();
  ix[id] = { id, title: track.title || '', artist: track.artist || '', format: track.format || '', ts: Date.now() };
  _saveOfflineIndex(ix);
  _offlineChanged();
  return true;
}

/** Drop a kept track (its cache entry and its index row). */
export async function removeDownload(id) {
  try {
    const cache = await globalThis.caches.open(OFFLINE_AUDIO_CACHE);
    await cache.delete(`/api/stream/${id}`, { ignoreSearch: true });
  } catch {}
  const ix = offlineIndex();
  delete ix[id];
  _saveOfflineIndex(ix);
  _offlineChanged();
}

export const OfflineAudio = { offlineIndex, isDownloaded, offlineSupported, downloadTrack, removeDownload,
                              OFFLINE_AUDIO_CACHE, OFFLINE_IDX_KEY };
