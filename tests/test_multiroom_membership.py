# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Multi-room membership (api/multiroom.py): a reconnect, a second tab or a
slow send must not leave a device out of its room.

- A hello with an id that is already in the room (a reconnect while the old
  socket is still open) takes the old connection's place: a master stays
  master, the old socket is closed (4409), and the old socket's late cleanup
  neither evicts the new connection nor vacates its master.
- Two tabs are two ids and two members; a hello with another account's id,
  or from an older build (which shares one id between its tabs), never takes
  that member's slot.
- A member whose send times out leaves the room as if it had disconnected:
  its socket is closed (4408, so the client reconnects), the master is
  vacated if it was the master, and the rest of the room gets the roster.  A
  master that comes back is announced (``master_changed``) and its welcome
  says the room had lost it (``master_was_vacant``: the client restarts the
  members it left paused).
- The reserved jukebox room keeps its phantom master throughout.

The handler runs against fake sockets so the tests decide exactly when an old
socket's cleanup lands and which send stalls.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import WebSocketDisconnect

from soniqboom.api import multiroom
from soniqboom.api import users as api_users

_GONE = object()


class FakeWS:
    """The parts of starlette's WebSocket the handler uses.  ``close`` only
    records the code: like a dead peer, the handler's pending receive ends
    when the test calls ``drop()`` (the late cleanup), not at the close."""

    def __init__(self, uid: str | None = None):
        self.cookies: dict = {}
        self.uid = uid
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []
        self.closed: int | None = None
        self.stall = False

    async def accept(self):
        return None

    async def receive_json(self):
        m = await self.inbox.get()
        if m is _GONE:
            raise WebSocketDisconnect(1006)
        return m

    async def send_json(self, data):
        if self.stall:
            await asyncio.sleep(3600)
        self.sent.append(data)

    async def close(self, code: int = 1000):
        self.closed = code

    def drop(self):
        self.inbox.put_nowait(_GONE)

    def types(self) -> list[str]:
        return [m.get("type") for m in self.sent]

    def last(self, mtype: str) -> dict | None:
        return next((m for m in reversed(self.sent) if m.get("type") == mtype), None)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(multiroom, "_rooms", {})
    monkeypatch.setattr(multiroom, "_ws_auth_ok", lambda ws: True)
    monkeypatch.setattr(multiroom, "_ws_session_still_valid", lambda ws: True)
    monkeypatch.setattr(multiroom, "_resolve_ws_user",
                        lambda ws: SimpleNamespace(id=ws.uid) if ws.uid else None)
    monkeypatch.setattr(api_users, "ws_standing", lambda user: None)
    monkeypatch.setattr(api_users, "register_open_ws", lambda *a, **k: None)
    monkeypatch.setattr(api_users, "ws_revoked_since_admitted", lambda *a, **k: None)
    monkeypatch.setattr(api_users, "unregister_open_ws", lambda *a, **k: None)
    # A stalled send gives up fast here (2 s in the server).  raising=False:
    # the original module has no such constant and still runs (at 2 s).
    monkeypatch.setattr(multiroom, "_SEND_TIMEOUT_S", 0.05, raising=False)
    yield


async def _settle(n: int = 20):
    for _ in range(n):
        await asyncio.sleep(0.005)


class Room:
    """Drives one handler task per fake socket."""

    def __init__(self, room_id: str = "r1"):
        self.room_id = room_id
        self.tasks: list[asyncio.Task] = []

    async def join(self, client_id: str, role: str = "slave", *, uid: str | None = "u1",
                   label: str | None = None, legacy: bool = False) -> FakeWS:
        ws = FakeWS(uid)
        self.tasks.append(asyncio.ensure_future(multiroom.multiroom_ws(ws)))
        hello = {"type": "hello", "client_id": client_id, "room_id": self.room_id,
                 "room_name": "Room", "role_wanted": role, "label": label or client_id}
        if not legacy:
            hello["id_per_tab"] = True          # this build's clients
        ws.inbox.put_nowait(hello)
        await _settle()
        assert ws.types()[:1] == ["welcome"], ws.sent
        return ws

    def state(self):
        return multiroom._rooms.get(self.room_id)

    async def close_all(self, *sockets: FakeWS):
        for ws in sockets:
            ws.drop()
        await _settle()
        for t in self.tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


def _roster_ids(ws: FakeWS) -> list[str]:
    msg = ws.last("roster")
    return sorted(c["client_id"] for c in (msg or {}).get("clients", []))


async def test_a_reconnecting_master_stays_master_and_the_old_sockets_late_cleanup_changes_nothing():
    r = Room()
    old = await r.join("M", "master")
    slave = await r.join("S")
    room = r.state()
    assert room.master_id == "M"

    # The master's link dropped and it reconnected before the server noticed:
    # the new socket's hello asks for whatever role it last had, or slave.
    new = await r.join("M", "slave")
    assert new.last("welcome")["your_role"] == "master"
    assert room.master_id == "M"
    assert room.clients["M"].ws is new
    assert old.closed == multiroom.CLOSE_REPLACED
    assert not r.tasks[0].done()                    # the old handler still waits on its socket

    # Its late cleanup (the dead link finally errors): the new connection
    # stays, the master stays master, nobody is told the master left.
    slave.sent.clear()
    new.sent.clear()
    old.drop()
    await _settle()
    assert r.tasks[0].done()
    assert room.clients["M"].ws is new and room.clients["M"].role == "master"
    assert room.master_id == "M"
    assert multiroom._rooms.get("r1") is room
    assert "master_changed" not in slave.types() and "pause" not in slave.types()

    # And the new connection drives the room.
    new.inbox.put_nowait({"type": "state_update", "trackId": "t1", "position": 3,
                          "playing": True})
    await _settle()
    assert slave.last("state")["trackId"] == "t1"
    await r.close_all(new, slave)


async def test_a_replaced_socket_that_still_sends_no_longer_speaks_for_the_room():
    r = Room()
    old = await r.join("M", "master")
    slave = await r.join("S")
    new = await r.join("M", "slave")
    slave.sent.clear()
    old.inbox.put_nowait({"type": "state_update", "trackId": "stale", "position": 1,
                          "playing": True})
    await _settle()
    assert "state" not in slave.types()
    assert r.tasks[0].done()                        # its handler ended at that message...
    room = r.state()
    assert room.clients["M"].ws is new and room.master_id == "M"   # ...taking nothing with it
    assert "master_changed" not in slave.types()
    await r.close_all(new, slave)


async def test_a_reconnecting_slave_keeps_one_slot_after_the_old_cleanup():
    r = Room()
    master = await r.join("M", "master")
    old = await r.join("S")
    new = await r.join("S")
    old.drop()
    await _settle()
    room = r.state()
    assert room.clients["S"].ws is new
    assert _roster_ids(master) == ["M", "S"]
    master.sent.clear()
    master.inbox.put_nowait({"type": "prepare", "trackId": "t2", "track": {"id": "t2"}})
    await _settle()
    assert new.last("prepare")["trackId"] == "t2"
    await r.close_all(master, new)


async def test_two_tabs_are_two_members_and_a_duplicated_tab_takes_over_its_twin():
    r = Room()
    master = await r.join("M", "master")
    tab1 = await r.join("T1")
    tab2 = await r.join("T2")                       # a second tab: its own id
    assert _roster_ids(master) == ["M", "T1", "T2"]
    tab1.drop()                                     # closing one tab leaves the other in
    await _settle()
    assert _roster_ids(master) == ["M", "T2"]

    # A duplicated tab copies the first one's id: the newer socket takes the
    # slot and the older one is told so (its client then takes a fresh id).
    dup = await r.join("T2")
    assert tab2.closed == multiroom.CLOSE_REPLACED
    assert r.state().clients["T2"].ws is dup
    again = await r.join("T2-fresh")
    tab2.drop()
    await _settle()
    assert _roster_ids(master) == ["M", "T2", "T2-fresh"]
    await r.close_all(master, dup, again)


async def test_an_older_builds_hello_with_a_live_id_joins_under_a_fresh_id():
    """Older builds share one id between their tabs and reconnect on any close:
    letting their hello take the slot would have two such tabs take each
    other's slot on every reconnect."""
    r = Room()
    tab1 = await r.join("L", "master", legacy=True)
    tab2 = await r.join("L", "master", legacy=True)
    welcome = tab2.last("welcome")
    assert welcome["client_id"] != "L" and welcome["your_role"] == "slave"
    room = r.state()
    assert room.master_id == "L" and room.clients["L"].ws is tab1 and tab1.closed is None
    assert sorted(room.clients) == sorted(["L", welcome["client_id"]])
    await r.close_all(tab1, tab2)


async def test_another_accounts_hello_never_takes_a_members_slot():
    r = Room()
    master = await r.join("M", "master", uid="alice")
    # bob read alice's id off the roster
    bob = await r.join("M", "master", uid="bob")
    welcome = bob.last("welcome")
    assert welcome["client_id"] != "M" and welcome["your_role"] == "slave"
    room = r.state()
    assert room.master_id == "M" and room.clients["M"].ws is master
    assert master.closed is None
    await r.close_all(master, bob)


async def test_a_slave_whose_send_times_out_is_dropped_closed_and_the_roster_resent():
    r = Room()
    master = await r.join("M", "master")
    ok = await r.join("A")
    slow = await r.join("B")
    slow.stall = True
    master.sent.clear()
    ok.sent.clear()
    master.inbox.put_nowait({"type": "state_update", "trackId": "t1", "position": 1,
                             "playing": True})
    await _settle(40)
    room = r.state()
    assert "B" not in room.clients
    assert slow.closed == multiroom.CLOSE_TOO_SLOW      # so its client reconnects
    assert _roster_ids(master) == ["A", "M"] and _roster_ids(ok) == ["A", "M"]
    assert room.master_id == "M"
    # It reconnects (same id) and is back in the room; the stalled socket's
    # late cleanup does not take it out again.
    back = await r.join("B")
    slow.drop()
    await _settle()
    assert room.clients["B"].ws is back
    assert _roster_ids(master) == ["A", "B", "M"]
    await r.close_all(master, ok, back)


async def test_a_master_whose_send_times_out_is_vacated_and_the_room_told():
    r = Room()
    master = await r.join("M", "master")
    s1 = await r.join("S1")
    master.stall = True
    s1.sent.clear()
    s2 = await r.join("S2")                          # its roster broadcast stalls on M
    await _settle(40)
    room = r.state()
    assert "M" not in room.clients and room.master_id is None and room.last_state is None
    assert master.closed == multiroom.CLOSE_TOO_SLOW
    for s in (s1, s2):
        assert (s.last("master_changed") or {}).get("master_id", "none sent") is None
        assert "pause" in s.types()
        assert _roster_ids(s) == ["S1", "S2"]
    # The master's client reconnects and takes the room back; the members
    # (showing "master left") are told it is back.
    back = await r.join("M", "master")
    assert back.last("welcome")["your_role"] == "master" and room.master_id == "M"
    assert back.last("welcome")["master_was_vacant"] is True
    for s in (s1, s2):
        assert s.last("master_changed")["master_id"] == "M"
    master.drop()
    await _settle()
    assert room.master_id == "M" and room.clients["M"].ws is back
    await r.close_all(back, s1, s2)


async def test_two_members_stalling_in_one_broadcast_are_both_dropped_once():
    r = Room()
    master = await r.join("M", "master")
    ok = await r.join("A")
    b = await r.join("B")
    c = await r.join("C")
    b.stall = c.stall = True
    master.sent.clear()
    ok.sent.clear()
    master.inbox.put_nowait({"type": "state_update", "trackId": "t1", "position": 1,
                             "playing": True})
    await _settle(40)
    room = r.state()
    assert sorted(room.clients) == ["A", "M"] and room.master_id == "M"
    assert b.closed == c.closed == multiroom.CLOSE_TOO_SLOW
    assert _roster_ids(master) == ["A", "M"] and _roster_ids(ok) == ["A", "M"]
    assert master.types().count("roster") == 1      # one departure announcement
    await r.close_all(master, ok, b, c)


async def test_the_last_member_dropped_for_a_stalled_send_removes_the_room():
    r = Room()
    master = await r.join("M", "master")
    master.stall = True
    await multiroom._broadcast("r1", {"type": "x"})
    await _settle()                                 # the close runs in the background
    assert "r1" not in multiroom._rooms
    assert master.closed == multiroom.CLOSE_TOO_SLOW
    await r.close_all(master)


async def test_the_jukebox_room_keeps_its_phantom_master_through_reconnects_and_drops():
    jb = multiroom.JUKEBOX_ROOM_ID
    r = Room(jb)
    sink = await r.join("J", "master")
    room = r.state()
    assert room.master_id == multiroom.JUKEBOX_MASTER_ID
    assert sink.last("welcome")["your_role"] == "slave"
    room.last_state = {"trackId": "q1"}
    again = await r.join("J", "master")             # reconnect while the old socket is open
    assert again.last("welcome")["your_role"] == "slave"
    assert sink.closed == multiroom.CLOSE_REPLACED
    sink.drop()
    await _settle()
    assert room.clients["J"].ws is again
    again.stall = True                              # then its sends stall
    await multiroom._broadcast(jb, {"type": "x"})
    await _settle()
    assert room.clients == {} and again.closed == multiroom.CLOSE_TOO_SLOW
    assert room.master_id == multiroom.JUKEBOX_MASTER_ID
    assert room.last_state == {"trackId": "q1"}
    assert multiroom._rooms.get(jb) is room         # never GC'd
    await r.close_all(again)
