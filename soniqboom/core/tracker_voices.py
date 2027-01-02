# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A tracker module rendered by libopenmpt exactly as the reference render
plays it, with some of its channels muted: the voice mixer's tracker family
(``api/voices.py``, ``core/trackmix``).

The reference render of a tracker module is ``openmpt123`` (``stream.
_render_tracker``): libopenmpt at 48 kHz, 32-bit float, its default render
parameters (gain 0, stereo separation 100 %, 8-tap interpolation, default
volume ramping), the Amiga resampler ctls, the subsong / repeat count asked
for, read in 50 ms blocks (2,400 frames: openmpt123's update interval).
libopenmpt's float output depends on where its reads start and end (the
volume ramps are worked out per block: measured, other block sizes differ
from openmpt123's file by up to 4.6e-6), so ``TrackerRender`` reads the same
blocks from the module's first frame — measured: the WAV openmpt123 writes,
bit for bit (ProTracker with the A500 resampler, FastTracker 2, Impulse
Tracker).

Muting is libopenmpt's own (``openmpt_module_ext`` "interactive"
``set_channel_mute_status``: the channel — and the notes it left playing in
background channels — is still played, its sample positions kept, but not
mixed).  A channel muted part-way equals the render with it muted from the
start from that frame on (measured: RMS 0 from the first frame).  Channels
the module itself mutes (an IT channel switched off) are left as they are.

Pure ctypes over the libopenmpt ``openmpt_vu`` loads; no SoniqBoom imports
beyond it (``core/trackmix`` runs it in a process of its own).
"""
from __future__ import annotations

import array
import ctypes
import sys

from soniqboom.core import openmpt_vu

RATE = 48000                    # (= stream._TRACKER_RATE: openmpt123's default)
BLOCK_S = 0.05                  # openmpt123's reads (its 50 ms update interval)
_V = ctypes.c_void_p


class _Interactive(ctypes.Structure):
    """``openmpt_module_ext_interface_interactive`` (libopenmpt_ext.h): 16
    function pointers; only the mute calls are used."""
    _fields_ = [(n, ctypes.c_void_p) for n in (
        "set_current_speed", "set_current_tempo", "set_tempo_factor", "get_tempo_factor",
        "set_pitch_factor", "get_pitch_factor", "set_global_volume", "get_global_volume",
        "set_channel_volume", "get_channel_volume", "set_channel_mute_status",
        "get_channel_mute_status", "set_instrument_mute_status",
        "get_instrument_mute_status", "play_note", "stop_note")]


_MUTE_FN = ctypes.CFUNCTYPE(ctypes.c_int, _V, ctypes.c_int32, ctypes.c_int)
_GET_MUTE_FN = ctypes.CFUNCTYPE(ctypes.c_int, _V, ctypes.c_int32)
_CMD_INSTRUMENT = 1             # OPENMPT_MODULE_COMMAND_INSTRUMENT


def _bind_instruments(lib) -> bool:
    """Prototypes of the instrument / sample and pattern-data calls (the
    instrument stems: ``TrackerRender.instrument_names`` / ``used_instruments``);
    False on a library without them."""
    if getattr(lib, "_sb_inst_bound", None) is not None:
        return lib._sb_inst_bound
    i32 = ctypes.c_int32
    try:
        for fn in ("openmpt_module_get_num_instruments", "openmpt_module_get_num_samples",
                   "openmpt_module_get_num_orders", "openmpt_module_get_num_patterns"):
            getattr(lib, fn).argtypes = [_V]
            getattr(lib, fn).restype = i32
        for fn in ("openmpt_module_get_instrument_name", "openmpt_module_get_sample_name"):
            getattr(lib, fn).argtypes = [_V, i32]
            getattr(lib, fn).restype = _V
        lib.openmpt_module_get_order_pattern.argtypes = [_V, i32]
        lib.openmpt_module_get_order_pattern.restype = i32
        lib.openmpt_module_get_pattern_num_rows.argtypes = [_V, i32]
        lib.openmpt_module_get_pattern_num_rows.restype = i32
        lib.openmpt_module_get_pattern_row_channel_command.argtypes = [_V, i32, i32, i32, ctypes.c_int]
        lib.openmpt_module_get_pattern_row_channel_command.restype = ctypes.c_uint8
        lib._sb_inst_bound = True
    except AttributeError:
        lib._sb_inst_bound = False
    return lib._sb_inst_bound


def _bind(lib) -> bool:
    if getattr(lib, "_sb_ext_bound", None) is not None:
        return lib._sb_ext_bound
    try:
        lib.openmpt_module_ext_create_from_memory.argtypes = [
            _V, ctypes.c_size_t, _V, _V, _V, _V,
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_char_p), _V]
        lib.openmpt_module_ext_create_from_memory.restype = _V
        lib.openmpt_module_ext_destroy.argtypes = [_V]
        lib.openmpt_module_ext_destroy.restype = None
        lib.openmpt_module_ext_get_module.argtypes = [_V]
        lib.openmpt_module_ext_get_module.restype = _V
        lib.openmpt_module_ext_get_interface.argtypes = [_V, ctypes.c_char_p, _V, ctypes.c_size_t]
        lib.openmpt_module_ext_get_interface.restype = ctypes.c_int
        lib.openmpt_module_read_interleaved_float_stereo.argtypes = [
            _V, ctypes.c_int32, ctypes.c_size_t, ctypes.POINTER(ctypes.c_float)]
        lib.openmpt_module_read_interleaved_float_stereo.restype = ctypes.c_size_t
        lib.openmpt_module_read_mono.argtypes = [
            _V, ctypes.c_int32, ctypes.c_size_t, ctypes.POINTER(ctypes.c_int16)]
        lib.openmpt_module_read_mono.restype = ctypes.c_size_t
        lib.openmpt_module_ctl_set_boolean.argtypes = [_V, ctypes.c_char_p, ctypes.c_int]
        lib.openmpt_module_ctl_set_boolean.restype = ctypes.c_int
        lib.openmpt_module_ctl_set_text.argtypes = [_V, ctypes.c_char_p, ctypes.c_char_p]
        lib.openmpt_module_ctl_set_text.restype = ctypes.c_int
        lib.openmpt_module_ctl_set_integer.argtypes = [_V, ctypes.c_char_p, ctypes.c_int64]
        lib.openmpt_module_ctl_set_integer.restype = ctypes.c_int
        lib.openmpt_module_get_channel_name.argtypes = [_V, ctypes.c_int32]
        lib.openmpt_module_get_channel_name.restype = _V
        lib.openmpt_module_set_position_seconds.argtypes = [_V, ctypes.c_double]
        lib.openmpt_module_set_position_seconds.restype = ctypes.c_double
        lib.openmpt_free_string.argtypes = [_V]
        lib.openmpt_free_string.restype = None
        lib._sb_ext_bound = True
    except AttributeError:
        lib._sb_ext_bound = False
    return lib._sb_ext_bound


def is_available() -> bool:
    """libopenmpt with its extension API ("interactive": channel mutes)."""
    if not openmpt_vu._bind():
        return False
    return _bind(openmpt_vu._load())


def library_version() -> str:
    """The loaded libopenmpt's version ("0.8.10+r25841.pkg"), "" when none
    is loaded or it states none."""
    if not is_available():
        return ""
    lib = openmpt_vu._load()
    try:
        get = lib.openmpt_get_string
    except AttributeError:
        return ""
    get.argtypes = [ctypes.c_char_p]
    get.restype = _V
    ptr = get(b"library_version")
    if not ptr:
        return ""
    try:
        return ctypes.string_at(ptr).decode("utf-8", "replace").strip()[:60]
    finally:
        lib.openmpt_free_string(ptr)


def ctls_from_args(args: "list[str]") -> "list[tuple[str, str]]":
    """The ``--ctl name=value`` pairs of an openmpt123 command line."""
    out = []
    for i, a in enumerate(args[:-1]):
        if a == "--ctl" and "=" in args[i + 1]:
            k, _, v = args[i + 1].partition("=")
            out.append((k, v))
    return out


def channel_names(n: int, names: "list[str]") -> "list[str]":
    """The mixer's names of ``n`` channels: the module's own, "Channel N"
    where it has none."""
    return [(names[i].strip() if i < len(names) and names[i].strip() else f"Channel {i + 1}")
            for i in range(n)]


class TrackerRender:
    """One libopenmpt render of a module, as openmpt123 renders it.

    ``subsong``: libopenmpt subsong to select (None: openmpt123 was given no
    ``--subsong`` — libopenmpt's default, every subsong in turn); ``repeat``:
    its ``--repeat`` (0: none); ``ctls``: its ``--ctl`` pairs; ``frames``:
    the reference render's length (silence past libopenmpt's end); ``fade``:
    ``(first frame, frames)`` of the linear fade-out the capture applies to
    a cut render (``stream._fade_pcm``), ``(0, 0)`` for none.  ``rate`` /
    ``mono`` (scopes): another output (int16 mono) — not the reference."""

    def __init__(self, data: bytes, *, subsong: "int | None" = None, repeat: int = 0,
                 ctls: "list[tuple[str, str]]" = (), frames: int = 0,
                 fade: "tuple[int, int]" = (0, 0), rate: int = RATE, mono: bool = False):
        if not is_available():
            raise ValueError("libopenmpt (with its extension API) is not available")
        lib = self._lib = openmpt_vu._load()
        self._data = ctypes.create_string_buffer(bytes(data), len(data))
        err = ctypes.c_int(0)
        msg = ctypes.c_char_p(None)
        silent = None
        try:
            silent = ctypes.cast(lib.openmpt_log_func_silent, _V)
        except AttributeError:
            pass
        self._ext = lib.openmpt_module_ext_create_from_memory(
            ctypes.cast(self._data, _V), len(data), silent, None, None, None,
            ctypes.byref(err), ctypes.byref(msg), None)
        if msg.value:
            lib.openmpt_free_string(ctypes.cast(msg, _V))
        if not self._ext:
            raise ValueError("libopenmpt cannot open the module")
        self._mod = lib.openmpt_module_ext_get_module(self._ext)
        self._it = _Interactive()
        if not lib.openmpt_module_ext_get_interface(self._ext, b"interactive",
                                                    ctypes.byref(self._it),
                                                    ctypes.sizeof(self._it)) \
                or not self._it.set_channel_mute_status:
            self.close()
            raise ValueError("libopenmpt has no channel mutes")
        self._set_mute = _MUTE_FN(self._it.set_channel_mute_status)
        self._get_mute = _GET_MUTE_FN(self._it.get_channel_mute_status)
        self._set_inst_mute = (_MUTE_FN(self._it.set_instrument_mute_status)
                               if self._it.set_instrument_mute_status else None)
        for k, v in ctls:
            kb, vb = k.encode(), v.encode()
            if v.lower() in ("0", "1", "true", "false"):
                ok = lib.openmpt_module_ctl_set_boolean(self._mod, kb, int(v.lower() in ("1", "true")))
            else:
                ok = lib.openmpt_module_ctl_set_text(self._mod, kb, vb)
            if not ok:
                self.close()
                raise ValueError(f"libopenmpt refused the ctl {k}={v}")
        if mono:
            # (int16 output: libopenmpt dithers it by default — a scope's
            # samples, the same on every read, without)
            lib.openmpt_module_ctl_set_integer(self._mod, b"dither", 0)
        # (openmpt123 selects its --subsong, -1 without one: every subsong in turn)
        lib.openmpt_module_select_subsong(self._mod, -1 if subsong is None else int(subsong))
        if repeat and not openmpt_vu._set_repeat(lib, self._mod, int(repeat)):
            self.close()
            raise ValueError("libopenmpt cannot set the repeat count")
        self.voices = int(lib.openmpt_module_get_num_channels(self._mod))
        self.rate, self.mono = int(rate), bool(mono)
        self.block = max(1, int(round(self.rate * BLOCK_S)))
        self.total = int(frames)
        self.fade = (int(fade[0]), int(fade[1]))
        self.frame = 0                 # frames handed out
        self._ended = False
        self._held = b""               # the rest of a block a read didn't take
        self._fb = 2 if self.mono else 8
        self._buf = ((ctypes.c_int16 * self.block)() if self.mono
                     else (ctypes.c_float * (2 * self.block))())
        # (the channels the module itself mutes: never heard, in no render)
        self._own_mutes = {c for c in range(self.voices) if self._get_mute(self._ext, c)}

    def names(self) -> "list[str]":
        """The module's channel names ("" where it has none)."""
        lib = self._lib
        out = []
        for i in range(self.voices):
            ptr = lib.openmpt_module_get_channel_name(self._mod, i)
            if not ptr:
                out.append("")
                continue
            try:
                out.append(ctypes.string_at(ptr).decode("utf-8", "replace"))
            finally:
                lib.openmpt_free_string(ptr)
        return out

    def instrument_names(self) -> "tuple[str, list[str]]":
        """``("instrument", names)`` for a module with instruments, else
        ``("sample", names)`` — what libopenmpt's instrument mutes index
        (``set_instrument_mute_status``: instruments when the module has
        any, else samples); a name is "" where the module has none."""
        lib = self._lib
        if not _bind_instruments(lib):
            raise ValueError("libopenmpt has no instrument calls")
        n = int(lib.openmpt_module_get_num_instruments(self._mod))
        kind, get = "instrument", lib.openmpt_module_get_instrument_name
        if n <= 0:
            n = int(lib.openmpt_module_get_num_samples(self._mod))
            kind, get = "sample", lib.openmpt_module_get_sample_name
        names = []
        for i in range(max(0, n)):
            ptr = get(self._mod, i)
            if not ptr:
                names.append("")
                continue
            try:
                names.append(ctypes.string_at(ptr).decode("utf-8", "replace").strip())
            finally:
                lib.openmpt_free_string(ptr)
        return kind, names

    def used_instruments(self) -> "set[int]":
        """The instruments (samples) the module's pattern data names in the
        patterns its order list plays — the whole list of the sequence the
        selected subsong is in, so every subsong's there (0-based, as
        ``instrument_names``).  A superset of those heard: one named but
        never sounding is found silent when rendered."""
        lib = self._lib
        if not _bind_instruments(lib):
            raise ValueError("libopenmpt has no pattern calls")
        n_pat = int(lib.openmpt_module_get_num_patterns(self._mod))
        pats = set()
        for o in range(int(lib.openmpt_module_get_num_orders(self._mod))):
            p = int(lib.openmpt_module_get_order_pattern(self._mod, o))
            if 0 <= p < n_pat:
                pats.add(p)
        cmd = lib.openmpt_module_get_pattern_row_channel_command
        used = set()
        for p in sorted(pats):
            for r in range(int(lib.openmpt_module_get_pattern_num_rows(self._mod, p))):
                for c in range(self.voices):
                    i = int(cmd(self._mod, p, r, c, _CMD_INSTRUMENT))
                    if i:
                        used.add(i - 1)
        return used

    def set_instruments_audible(self, keep: "set[int]", count: int) -> None:
        """Mute every instrument (sample) of the ``count`` but those in
        ``keep`` — libopenmpt's own instrument mutes: the notes are played,
        not mixed."""
        if self._set_inst_mute is None:
            raise ValueError("libopenmpt has no instrument mutes")
        for i in range(int(count)):
            if not self._set_inst_mute(self._ext, i, int(i not in keep)):
                raise ValueError(f"libopenmpt refused to mute instrument {i + 1}")

    def set_audible(self, mask: int) -> None:
        """Mute the channels not in ``mask`` (bit c = channel c heard); the
        ones heard stay as the module has them."""
        for c in range(self.voices):
            if not (int(mask) >> c) & 1:
                self._set_mute(self._ext, c, 1)

    def solo(self, channel: int) -> None:
        """Every channel but ``channel`` muted (a scope's render) — also after
        another channel's solo (the module's own mutes stay)."""
        for c in range(self.voices):
            self._set_mute(self._ext, c, int(c != int(channel) or c in self._own_mutes))

    def seek_frame(self, frame: int) -> None:
        """Go to frame ``frame`` (a scope's window — only seen: libopenmpt's
        seek rebuilds the channels' state, not sample for sample the play's):
        to the row at or before it, then the frames up to it read away."""
        lib, want = self._lib, max(0, int(frame)) / self.rate
        got = want
        for back in (0.0, 1.0, 8.0, want):
            got = lib.openmpt_module_set_position_seconds(self._mod, max(0.0, want - back))
            if got <= want + 1e-9:
                break
        self._held, self._ended = b"", False
        at = int(round(max(0.0, min(got, want)) * self.rate))
        self.frame = at
        if frame > at:
            self.read(int(frame) - at)

    def _block(self) -> bytes:
        """The next block libopenmpt makes (shorter at its end; b"" after)."""
        if self._ended:
            return b""
        lib = self._lib
        if self.mono:
            n = lib.openmpt_module_read_mono(self._mod, self.rate, self.block, self._buf)
        else:
            n = lib.openmpt_module_read_interleaved_float_stereo(self._mod, self.rate,
                                                                 self.block, self._buf)
        if n <= 0:
            self._ended = True
            return b""
        return ctypes.string_at(self._buf, int(n) * self._fb)

    def read(self, frames: int) -> bytes:
        """The next ``frames`` frames (float32 stereo, or int16 mono with
        ``mono``), little-endian; silence past the module's end.  libopenmpt
        is read in whole blocks from the first frame on, as openmpt123 reads
        it, whatever ``frames`` is."""
        want = max(0, int(frames)) * self._fb
        parts = [self._held] if self._held else []
        have = len(self._held)
        self._held = b""
        while have < want:
            b = self._block()
            if not b:
                parts.append(bytes(want - have))
                have = want
                break
            parts.append(b)
            have += len(b)
        data = b"".join(parts)
        if len(data) > want:
            self._held = data[want:]
            data = data[:want]
        first = self.frame
        self.frame += int(frames)
        if not self.mono and self.fade[1] > 0 and self.frame > self.fade[0]:
            data = self._faded(data, first)
        return data

    def advance(self, frames: int) -> None:
        """``read`` with nothing kept."""
        self.read(frames)

    def _faded(self, data: bytes, first: int) -> bytes:
        """The capture's fade (``stream._fade_pcm``, float): frame ``k`` of a
        ``n``-frame fade scaled by ``(n - k) / n``."""
        start, n = self.fade
        a = array.array("f")
        a.frombytes(data)
        if sys.byteorder == "big":
            a.byteswap()
        for i in range(max(0, start - first), len(a) // 2):
            g = max(0.0, (n - (first + i - start)) / n)
            a[2 * i] *= g
            a[2 * i + 1] *= g
        if sys.byteorder == "big":
            a.byteswap()
        return a.tobytes()

    def close(self) -> None:
        ext, self._ext = getattr(self, "_ext", None), None
        if ext:
            self._lib.openmpt_module_ext_destroy(ext)

    def __del__(self):                  # (one dropped by a cancel while it opened)
        try:
            self.close()
        except Exception:                               # noqa: BLE001
            pass
