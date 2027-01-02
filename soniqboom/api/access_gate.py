# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Library access (``core/access.py``) at the route level.

``visible_track`` is a router dependency of every router whose routes take a
``{track_id}`` path parameter (tracks, voices, art, export, similar tracks):
for an account that doesn't see the whole library, a track id it can't see —
or one the library doesn't hold — is a 404 "Track not found" before the
handler runs, so the two can't be told apart.  An account that sees
everything pays one context-variable read."""
from __future__ import annotations

from fastapi import HTTPException, Request

from soniqboom.core import access

NOT_FOUND = "Track not found"


async def visible_track(request: Request) -> None:
    acc = access.current()
    if acc is None:
        return
    tid = request.path_params.get("track_id")
    if tid is None:
        return
    base = str(tid).split("~", 1)[0]            # (a tune of a file: the file)
    if not acc.allows_id(base):
        raise HTTPException(404, NOT_FOUND)
