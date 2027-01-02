# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A MIDI song's instruments as Sampler instruments one can play.

A game MIDI song (XMIDI, HMI, DMX MUS …) names its instruments by program
number; what they sound like is the synth's — the FM bank of the game's
sound driver, as the server plays it.  For a DAW session the song is split
into *parts*, one per MIDI channel and program (a drum channel: one per
kit), each with

* its **notes** as they are in the song (key, velocity, length), and
* a **sampling plan**: the keys the part plays, each at up to
  ``MAX_LAYERS`` of the velocities it plays them at, held as long as the
  song holds them (``HOLD_MAX`` at most) and left to ring out (``TAIL``) —
  one after the other in a MIDI file of that one program, at the channel's
  usual volume, expression and pan (``sampling_file``).  The server's synth
  renders that file; ``zones`` cuts the render into the instrument's zones:
  a zone answers the keys around its own (tuned by the Sampler) and the
  velocities around its own, and sounds while the key is held.

So a part's MIDI track with its instrument plays the song's own sound, and
any other note the user writes plays a neighbour's recording.  What is not
in it: the song's volume and expression moves, pitch bends and modulation
(they stay in the MIDI file).

Stdlib only.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from soniqboom.core.daw import smf

MAX_LAYERS = 3                  # velocities a key is recorded at
HOLD_MIN, HOLD_MAX = 0.15, 4.0  # seconds a key is held for its recording
TAIL = 0.8                      # … and left to ring out after
LEAD = 0.25                     # seconds before the first note of a sampling file
PART_MAX_S = 480.0              # a part's sampling file is at most this long
DRUMS = 9                       # the percussion channel (0-based)
STRETCH = 6                     # keys beyond a part's own range its instrument answers

GM = (
    "Acoustic Grand Piano", "Bright Acoustic Piano", "Electric Grand Piano", "Honky-tonk Piano",
    "Electric Piano 1", "Electric Piano 2", "Harpsichord", "Clavi", "Celesta", "Glockenspiel",
    "Music Box", "Vibraphone", "Marimba", "Xylophone", "Tubular Bells", "Dulcimer",
    "Drawbar Organ", "Percussive Organ", "Rock Organ", "Church Organ", "Reed Organ", "Accordion",
    "Harmonica", "Tango Accordion", "Acoustic Guitar (nylon)", "Acoustic Guitar (steel)",
    "Electric Guitar (jazz)", "Electric Guitar (clean)", "Electric Guitar (muted)",
    "Overdriven Guitar", "Distortion Guitar", "Guitar Harmonics", "Acoustic Bass",
    "Electric Bass (finger)", "Electric Bass (pick)", "Fretless Bass", "Slap Bass 1",
    "Slap Bass 2", "Synth Bass 1", "Synth Bass 2", "Violin", "Viola", "Cello", "Contrabass",
    "Tremolo Strings", "Pizzicato Strings", "Orchestral Harp", "Timpani", "String Ensemble 1",
    "String Ensemble 2", "Synth Strings 1", "Synth Strings 2", "Choir Aahs", "Voice Oohs",
    "Synth Voice", "Orchestra Hit", "Trumpet", "Trombone", "Tuba", "Muted Trumpet", "French Horn",
    "Brass Section", "Synth Brass 1", "Synth Brass 2", "Soprano Sax", "Alto Sax", "Tenor Sax",
    "Baritone Sax", "Oboe", "English Horn", "Bassoon", "Clarinet", "Piccolo", "Flute", "Recorder",
    "Pan Flute", "Blown Bottle", "Shakuhachi", "Whistle", "Ocarina", "Lead 1 (square)",
    "Lead 2 (sawtooth)", "Lead 3 (calliope)", "Lead 4 (chiff)", "Lead 5 (charang)",
    "Lead 6 (voice)", "Lead 7 (fifths)", "Lead 8 (bass + lead)", "Pad 1 (new age)",
    "Pad 2 (warm)", "Pad 3 (polysynth)", "Pad 4 (choir)", "Pad 5 (bowed)", "Pad 6 (metallic)",
    "Pad 7 (halo)", "Pad 8 (sweep)", "FX 1 (rain)", "FX 2 (soundtrack)", "FX 3 (crystal)",
    "FX 4 (atmosphere)", "FX 5 (brightness)", "FX 6 (goblins)", "FX 7 (echoes)", "FX 8 (sci-fi)",
    "Sitar", "Banjo", "Shamisen", "Koto", "Kalimba", "Bag pipe", "Fiddle", "Shanai",
    "Tinkle Bell", "Agogo", "Steel Drums", "Woodblock", "Taiko Drum", "Melodic Tom", "Synth Drum",
    "Reverse Cymbal", "Guitar Fret Noise", "Breath Noise", "Seashore", "Bird Tweet",
    "Telephone Ring", "Helicopter", "Applause", "Gunshot")


@dataclass
class Part:
    name: str
    channel: int
    program: int
    drums: bool
    volume: int = 100
    expression: int = 127
    pan: int = 64
    notes: "list[tuple[int, int, int, int]]" = field(default_factory=list)   # (tick, key, velocity, length)
    layers: "dict[int, list[int]]" = field(default_factory=dict)             # key → the velocities recorded
    takes: "list[tuple[int, int, float, float]]" = field(default_factory=list)  # (key, velocity, start s, held s)


def _name(channel: int, program: int, drums: bool, general: bool) -> str:
    if drums:
        return f"Ch{channel + 1:02d} - Drums" + (f" (kit {program + 1})" if program else "")
    return (f"Ch{channel + 1:02d} - {program + 1:03d} {GM[program]}" if general
            else f"Ch{channel + 1:02d} - Program {program + 1:03d}")


def _nearest(vels: "list[int]", v: int) -> int:
    return min(vels, key=lambda x: (abs(x - v), x))


def parts(division: int, tracks: "list[list[tuple]]", *, seconds_per_tick: float,
          general: bool = True) -> "list[Part]":
    """The song's parts, with their notes and what to record of them.
    ``general``: its programs are General MIDI's (named so)."""
    events = sorted(((ev[0], n, ev) for t in tracks for n, ev in enumerate(t)
                     if ev[1] < 0xF0), key=lambda e: (e[0], e[1]))
    program = [0] * 16
    ctx = [[100, 127, 64] for _ in range(16)]           # (volume, expression, pan)
    open_: "dict[tuple[int, int], list]" = {}
    found: "dict[tuple[int, int], Part]" = {}
    usual: "dict[tuple[int, int], Counter]" = {}
    held: "dict[tuple[int, int], dict[tuple[int, int], float]]" = {}
    last = events[-1][0] if events else 0

    def close(ch: int, key: int, tick: int) -> None:
        stack = open_.get((ch, key))
        if not stack:
            return
        on, vel, prog = stack.pop(0)
        k = (ch, prog)
        length = max(1, tick - on)
        found[k].notes.append((on, key, vel, length))
        d = held.setdefault(k, {})
        d[(key, vel)] = max(d.get((key, vel), 0.0), length * seconds_per_tick)

    for tick, _n, ev in events:
        kind, ch, data = ev[1] >> 4, ev[1] & 0x0F, ev[2]
        if kind == 0xC:
            program[ch] = data[0] & 0x7F
        elif kind == 0xB and len(data) > 1:
            if data[0] == 7:
                ctx[ch][0] = data[1]
            elif data[0] == 11:
                ctx[ch][1] = data[1]
            elif data[0] == 10:
                ctx[ch][2] = data[1]
        elif kind == 0x9 and len(data) > 1 and data[1] > 0:
            k = (ch, program[ch])
            if k not in found:
                found[k] = Part(_name(ch, program[ch], ch == DRUMS, general), ch, program[ch],
                                ch == DRUMS)
            usual.setdefault(k, Counter())[tuple(ctx[ch])] += 1
            open_.setdefault((ch, data[0]), []).append((tick, data[1], program[ch]))
        elif kind in (0x8, 0x9) and len(data) > 0:
            close(ch, data[0], tick)
    for (ch, key), stack in list(open_.items()):         # (notes the song never closes)
        while stack:
            close(ch, key, last + 1)

    out = []
    for k in sorted(found):
        p = found[k]
        if not p.notes:
            continue
        p.notes.sort()
        p.volume, p.expression, p.pan = usual[k].most_common(1)[0][0]
        _plan(p, held[k], MAX_LAYERS, HOLD_MAX)
        for layers, hold in ((1, HOLD_MAX), (1, 2.0), (1, 1.0), (1, 0.5)):
            if p.takes and p.takes[-1][2] + p.takes[-1][3] + TAIL <= PART_MAX_S:
                break
            _plan(p, held[k], layers, hold)              # (too long a file: fewer, shorter)
        out.append(p)
    return out


def solo(tracks: "list[list[tuple]]", channel: int, program: int) -> "list[list[tuple]]":
    """The song with one part's notes alone — the notes on ``channel`` begun
    while its program was ``program``, as ``parts`` tells them apart; every
    other event (programs, controllers, pitch bends, System Exclusive, the
    tempo) is kept as it is, for every channel."""
    events = sorted(((ev[0], n, ti) for ti, t in enumerate(tracks) for n, ev in enumerate(t)
                     if ev[1] < 0xF0), key=lambda e: (e[0], e[1]))
    now = [0] * 16
    open_: "dict[tuple[int, int], list[bool]]" = {}
    drop: "set[tuple[int, int]]" = set()
    for _tick, n, ti in events:
        ev = tracks[ti][n]
        kind, ch, data = ev[1] >> 4, ev[1] & 0x0F, ev[2]
        if kind == 0xC:
            now[ch] = data[0] & 0x7F
        elif kind == 0x9 and len(data) > 1 and data[1] > 0:
            mine = ch == channel and now[ch] == program
            open_.setdefault((ch, data[0]), []).append(mine)
            if not mine:
                drop.add((ti, n))
        elif kind in (0x8, 0x9) and len(data) > 0:
            stack = open_.get((ch, data[0]))
            if not (stack.pop(0) if stack else ch == channel):
                drop.add((ti, n))
    return [[ev for n, ev in enumerate(t) if (ti, n) not in drop] for ti, t in enumerate(tracks)]


def _plan(p: Part, held: "dict[tuple[int, int], float]", max_layers: int, hold_max: float) -> None:
    by_key: "dict[int, list[int]]" = {}
    for key, vel in held:
        by_key.setdefault(key, []).append(vel)
    p.layers, p.takes, at = {}, [], LEAD
    for key in sorted(by_key):
        vels = sorted(set(by_key[key]))
        if len(vels) > max_layers:
            # (as many as are kept, spread over those it plays: the loudest among them)
            n = len(vels)
            vels = sorted({vels[min(n - 1, round((i + 1) * n / max_layers) - 1)]
                           for i in range(max_layers)})
        p.layers[key] = vels
        for rep in vels:
            hold = max((sec for (k2, v2), sec in held.items()
                        if k2 == key and _nearest(vels, v2) == rep), default=HOLD_MIN)
            hold = max(HOLD_MIN, min(hold_max, hold))
            p.takes.append((key, rep, at, hold))
            at += hold + TAIL


def sampling_file(p: Part, sysex: "list[bytes]" = ()) -> bytes:
    """The MIDI file that plays the part's takes one after the other (960
    ticks a quarter note at 120 BPM: 1920 a second).  ``sysex``: the song's
    System Exclusive messages (a synth's own sounds), sent first."""
    ch = p.channel
    tps = 1920
    evs: "list[tuple]" = [(0, 0xFF, 0x51, bytes([0x07, 0xA1, 0x20]))]
    evs += [(0, 0xF0, bytes(x)) for x in sysex]
    setup = int(0.1 * tps)
    evs += [(setup, 0xB0 | ch, bytes([0, 0])), (setup, 0xC0 | ch, bytes([p.program])),
            (setup, 0xB0 | ch, bytes([7, p.volume])), (setup, 0xB0 | ch, bytes([11, p.expression])),
            (setup, 0xB0 | ch, bytes([10, p.pan]))]
    for key, vel, start, hold in p.takes:
        evs.append((round(start * tps), 0x90 | ch, bytes([key, vel])))
        evs.append((round((start + hold) * tps), 0x80 | ch, bytes([key, 0])))
    return smf.write(960, [evs])


@dataclass(frozen=True)
class PatchZone:
    key: int
    lo: int
    hi: int
    vel_lo: int
    vel_hi: int
    start: int                  # first frame of the part's render
    frames: int


def zones(p: Part, fh, data_off: int, frame_bytes: int, frames: int, rate: int) -> "list[PatchZone]":
    """The part's zones, cut from the render of its sampling file (``fh``:
    the WAV, its audio ``frames`` long from ``data_off``).  A take that came
    out silent has none."""
    keys = sorted(p.layers)
    out: "list[PatchZone]" = []
    for key, vel, start, hold in p.takes:
        a = min(frames, round(start * rate))
        n = min(frames - a, round((hold + TAIL) * rate))
        if n <= 0:
            continue
        fh.seek(data_off + a * frame_bytes)
        pcm = fh.read(n * frame_bytes).rstrip(b"\0")
        if not pcm:
            continue
        n = -(-len(pcm) // frame_bytes)
        vels = p.layers[key]
        i = vels.index(vel)
        v_lo = 1 if i == 0 else (vels[i - 1] + vel) // 2 + 1
        v_hi = 127 if i == len(vels) - 1 else (vel + vels[i + 1]) // 2
        if p.drums:
            lo = hi = key
        else:
            j = keys.index(key)
            lo = max(0, key - STRETCH) if j == 0 else (keys[j - 1] + key) // 2 + 1
            hi = min(127, key + STRETCH) if j == len(keys) - 1 else (key + keys[j + 1]) // 2
        out.append(PatchZone(key, lo, hi, v_lo, v_hi, a, n))
    return out
