// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * multiroom/app.js — entry point, view router, landing page wiring.
 */
import { Sync } from './sync.js';
import { enterMaster, leaveMaster } from './master.js';
import { enterSlave, leaveSlave } from './slave.js';
import { Auth } from '../auth.js';
import { Offline } from '../offline.js';
import { Player } from '../player.js';
import { esc as _esc } from '../utils.js';

// A room plays the original files: its listeners join a track part-way in and
// keep in step by seeking, which a converted stream (the streaming-quality
// setting of this device) can't do at once.
Player.setQualityOff(true);

const $ = (id) => document.getElementById(id);
const LABEL_KEY = 'sb_mr_label';
const _sleep = (ms) => new Promise(r => setTimeout(r, ms));

let _roomsPollTimer = null;

// Sign-in gate — /multiroom is a full SPA and every /api/multiroom call needs a
// session.  Without this, opening it signed-out shows the UI but silently 401s
// on everything (nothing works until you log in via the main page).  Auth.boot()
// shows the login overlay; we POLL Auth.user rather than `await Auth.ready` so a
// stray boot-time 401 that trips auth's re-auth flow can't orphan us (same
// reasoning as the mobile shell).
async function _boot() {
  await Auth.boot();
  while (!Auth.user) { await _sleep(120); }
  // The skip rules a room's queue follows (offline tracks, "Skip short tunes")
  // — the same server state the main page follows.
  Offline.init().catch(() => {});

  _initLabel();
  _bindLanding();
  refreshLanding();
  _roomsPollTimer = setInterval(refreshLanding, 2000);

  Sync.addEventListener('master_changed', () => {
    // If we just got promoted from slave→master (via take_master)
    if (Sync.role === 'slave' && Sync.masterId === Sync.clientId) {
      Sync.role = 'master';
      leaveSlave();
      enterMaster();
    }
  });
  Sync.addEventListener('welcome', () => {
    if (Sync.role === 'master') {
      if (_roomsPollTimer) { clearInterval(_roomsPollTimer); _roomsPollTimer = null; }
      enterMaster();
    } else {
      if (_roomsPollTimer) { clearInterval(_roomsPollTimer); _roomsPollTimer = null; }
      enterSlave();
    }
  });
  Sync.addEventListener('disconnected', () => {
    _toast('Disconnected — retrying…');
  });
  Sync.addEventListener('sync_error', (ev) => {
    const e = ev.detail;
    if (e.code === 'MASTER_LOCKED') {
      _toast('Room already has a master.');
    } else if (e.code === 'TRACK_NOT_AVAILABLE') {
      _toast(e.message || 'The room plays a track your account can\'t play.');
    } else if (e.code === 'ROOM_GONE') {
      _toast('That room no longer exists.');
      document.body.setAttribute('data-view', 'landing');
      refreshLanding();
    }
  });
}

_boot();

function _initLabel() {
  const saved = localStorage.getItem(LABEL_KEY) || '';
  if (saved) $('mr-label').value = saved;
  $('mr-label').addEventListener('change', () => {
    localStorage.setItem(LABEL_KEY, $('mr-label').value.trim());
  });
}

function _bindLanding() {
  $('mr-btn-new').onclick = () => {
    document.body.setAttribute('data-view', 'newroom');
    $('mr-newroom-name').focus();
  };
  $('mr-btn-back-landing').onclick = () => {
    document.body.setAttribute('data-view', 'landing');
  };
  $('mr-btn-create').onclick = () => {
    const name = $('mr-newroom-name').value.trim() || 'Room';
    const label = $('mr-label').value.trim() || 'Device';
    localStorage.setItem(LABEL_KEY, label);
    const roomId = (crypto?.randomUUID?.() || `r-${Date.now()}`);
    Sync.connect({ roomId, roomName: name, role: 'master', label }).catch(() => {
      _toast('Could not reach server.');
    });
  };
}

export async function refreshLanding() {
  try {
    const r = await fetch('/api/multiroom/rooms', { cache: 'no-store' });
    if (!r.ok) return;
    const rooms = await r.json();
    const ul = $('mr-rooms-list');
    ul.innerHTML = '';
    if (!rooms.length) {
      ul.innerHTML = '<li class="mr-empty">No active rooms yet.</li>';
      return;
    }
    for (const room of rooms) {
      const li = document.createElement('li');
      const current = room.current_track
        ? `🎵 ${_esc(room.current_track.artist || '')} — ${_esc(room.current_track.title || '')}`
        : '';
      li.innerHTML = `
        <div>
          <div class="mr-room-name">${_esc(room.room_name)}</div>
          <div class="mr-room-meta">
            ${room.client_count} listener(s)${room.has_master ? '' : ' · no master'}
          </div>
        </div>
        <div class="mr-room-current">${current}</div>`;
      li.onclick = () => _joinRoom(room);
      ul.appendChild(li);
    }
  } catch (e) {
    // Silent — panel retains last known content.
  }
}

function _joinRoom(room) {
  const label = $('mr-label').value.trim() || 'Device';
  localStorage.setItem(LABEL_KEY, label);
  Sync.connect({
    roomId:   room.room_id,
    roomName: room.room_name,
    role:     room.has_master ? 'slave' : 'master',
    label,
  }).catch(() => _toast('Could not connect.'));
}

function _toast(msg) {
  const el = $('mr-toast');
  el.textContent = msg;
  el.classList.remove('hidden');
  clearTimeout(_toast._t);
  _toast._t = setTimeout(() => el.classList.add('hidden'), 2600);
}

