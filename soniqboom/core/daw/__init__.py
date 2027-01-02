# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A rendered tune as a DAW session (``api/export_audio.py``: ``kind=logic``,
``kind=midi``).

* ``timeline`` — a tracker module's rows as libopenmpt plays them, at the
  sample they start, its notes per channel, and the tempo grid that puts
  every cut on a whole sample.
* ``midi``     — a Standard MIDI File writer (tempo map, markers, note tracks).
* ``exs``      — a Logic Sampler (EXS24) instrument writer.
* ``logic``    — a Logic Pro project (``.logicx``), written with the vendored
  ``soniqboom.vendor.logicx`` (LogicProFormatWriter, MIT).

All of it is blocking, stdlib-only code: call it from a worker thread.
"""
