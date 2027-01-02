# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Two threads that need libopenmpt first get one library object: a second
one would replace the first, without its prototypes — a module pointer passed
through it is cut to 32 bits and crashes the process."""
from __future__ import annotations

import ctypes
import threading
import time

import pytest

from soniqboom.core import openmpt_vu


def test_first_use_from_several_threads_loads_the_library_once(monkeypatch):
    if not openmpt_vu.is_available():
        pytest.skip("libopenmpt is missing")
    real, loads = ctypes.CDLL, []

    def slow(*a, **k):
        time.sleep(0.05 * (1 + len(loads)))
        loads.append(a)
        return real(*a, **k)
    monkeypatch.setattr(openmpt_vu, "_LIB", None)
    monkeypatch.setattr(openmpt_vu.ctypes, "CDLL", slow)
    gate, got = threading.Barrier(4), []

    def use():
        gate.wait()
        assert openmpt_vu._bind()
        lib = openmpt_vu._load()
        got.append((id(lib), lib.openmpt_module_get_num_subsongs.argtypes))
    ts = [threading.Thread(target=use) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(got) == 4 and len({i for i, _ in got}) == 1
    assert all(a == [ctypes.c_void_p] for _, a in got)
    assert openmpt_vu._load().openmpt_module_get_num_subsongs.argtypes == [ctypes.c_void_p]
