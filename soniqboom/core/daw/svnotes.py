# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What a SunVox project plays, from ``sunvoxrender -g`` (1.3): its lines
(the frame each starts at, its BPM and ticks per line, from the library's
time map), its modules and their links, its patterns and their events —
and from that its voices and their notes.

A SunVox project's sound comes from generator modules (Generator, FM,
Sampler, a MetaModule …) that patterns send notes to, through effect
modules to the Output.  A voice — a track of the export — is a module that
makes sound of its own from notes: one of ``SOURCES`` that takes no sound
in (a generator used as an effect is not one) and whose sound reaches the
Output.  Its track is the project with every OTHER voice muted (SunVox's
own Mute): the effects stay, each hearing that voice alone.  Modules that
carry notes or control values and no sound (``NOTE_ONLY``: MultiSynth,
MultiCtl …) and every effect are never muted.

The notes are the patterns' events as the engine plays them
(``lib_sunvox/sunvox_engine_audio_callback.cpp``): a note (1…127) sent to a
module — none without one, none with the tone portamento effect 03 — at the
frame its line starts (the time map: the project's own tempo changes), later
by the delay effects 1D (ticks) and 40–5F (32nds of a line).  A note sent to
a MultiSynth or Glide is the note of every voice it leads to.  A note-off
(128) ends the track's last note.  SunVox's note 1 is C0 (A4, 440 Hz, is
58): ``Note.note`` is that + 12 (``kit.midi_key`` then gives the MIDI key),
moved by the relative note of the module it is sent to (and of the voice a
router leads it to) — the transposition the engine plays it with.
``Note.inst`` is the voice's own index: each voice is its own instrument.
Pure; no I/O.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from soniqboom.core.daw import timeline

MAGIC = "sunvoxrender-notes 1"
FLAG_EXISTS, FLAG_GENERATOR, FLAG_EFFECT, FLAG_MUTE = 1, 2, 4, 8     # (SV_MODULE_FLAG_*)
NOTE_OFF, PREV_TRACK = 128, 134      # (NOTECMD_NOTE_OFF, NOTECMD_PREV_TRACK)
#: modules that make sound of their own from notes
SOURCES = frozenset({"Analog generator", "DrumSynth", "FM", "FMX", "Generator", "Input", "Kicker",
                     "Sampler", "SpectraVoice", "Vorbis player", "MetaModule"})
#: modules that carry notes or control values, no sound
NOTE_ONLY = frozenset({"MultiSynth", "MultiCtl", "Ctl2Note", "Glide", "Pitch2Ctl",
                       "Velocity2Ctl", "Sound2Ctl", "Pitch Detector", "GPIO"})
#: … of which these pass the notes they get on to the modules they lead to
ROUTERS = frozenset({"MultiSynth", "Glide"})
MAX_MARKERS = 250


@dataclass
class Module:
    num: int
    flags: int
    ins: "list[int]"
    outs: "list[int]"
    relnote: int                # (its transposition, in semitones)
    finetune: int
    type: str
    name: str


@dataclass
class Pattern:
    num: int
    x: int
    y: int
    tracks: int
    lines: int
    muted: bool
    name: str
    events: "list[tuple[int, int, int, int, int, int, int]]" = field(default_factory=list)
    #: (track, line, note, velocity, module field, ccee, xxyy)


@dataclass
class Project:
    rate: int = 44100
    frames: int = 0
    lines: "list[tuple[int, int, int]]" = field(default_factory=list)   # (frame, bpm, tpl) a line
    modules: "dict[int, Module]" = field(default_factory=dict)
    patterns: "list[Pattern]" = field(default_factory=list)
    complete: bool = False


def _links(s: str) -> "list[int]":
    return [] if s == "-" else [int(x) for x in s.split(",") if x]


def read(text: str) -> Project:
    """The notes file ``text``.  ValueError where it isn't one."""
    lines = text.split("\n")
    if not lines or lines[0].strip() != MAGIC:
        raise ValueError("not a sunvoxrender notes file")
    p = Project()
    pats: "dict[int, Pattern]" = {}
    for ln in lines[1:]:
        f = ln.split("\t")
        key = f[0]
        if key == "ev" and len(f) == 9:
            pat = pats.get(int(f[1]))
            if pat is not None:
                pat.events.append(tuple(int(x) for x in f[2:]))
        elif key == "line" and len(f) == 5:
            p.lines.append((int(f[2]), int(f[3]), int(f[4])))
        elif key == "module" and len(f) == 9:
            m = Module(int(f[1]), int(f[2]), _links(f[3]), _links(f[4]), int(f[5]), int(f[6]),
                       f[7], "" if f[8] == "-" else f[8])
            p.modules[m.num] = m
        elif key == "pattern" and len(f) == 8:
            pat = Pattern(int(f[1]), int(f[2]), int(f[3]), int(f[4]), int(f[5]), f[6] == "1",
                          "" if f[7] == "-" else f[7])
            pats[pat.num] = pat
            p.patterns.append(pat)
        elif key == "rate":
            p.rate = int(f[1])
        elif key == "frames":
            p.frames = int(f[1])
        elif key == "end":
            p.complete = True
    return p


def _reaches_output(p: Project, start: int) -> bool:
    seen, todo = {start}, [start]
    while todo:
        m = p.modules.get(todo.pop())
        if m is None:
            continue
        for o in m.outs:
            if o == 0:
                return True
            nxt = p.modules.get(o)
            if o not in seen and nxt is not None and nxt.type not in NOTE_ONLY:
                seen.add(o)
                todo.append(o)
    return False


def voices(p: Project) -> "list[int]":
    """The project's voices (module numbers, in order): see the module
    docstring."""
    out = []
    for n, m in sorted(p.modules.items()):
        if n == 0 or m.type not in SOURCES:
            continue
        if any(i in p.modules and p.modules[i].type not in NOTE_ONLY for i in m.ins):
            continue                    # (it takes sound in: an effect here)
        if _reaches_output(p, n):
            out.append(n)
    return out


def names(p: Project, vs: "list[int]") -> "list[str]":
    """Each voice's name — the module's, else its type — told apart."""
    out: "list[str]" = []
    for n in vs:
        m = p.modules[n]
        base = " ".join((m.name or m.type).split()) or f"Module {n}"
        name, k = base, 2
        while name.lower() in (x.lower() for x in out):
            name, k = f"{base} {k}", k + 1
        out.append(name)
    return out


def _targets(p: Project, mod: int, index: "dict[int, int]") -> "list[int]":
    """The voices (indices into ``index``'s order) a note sent to module
    ``mod`` sounds on."""
    out: "list[int]" = []
    seen, todo = {mod}, [mod]
    while todo:
        n = todo.pop(0)
        if n in index:
            out.append(index[n])
            continue
        m = p.modules.get(n)
        if m is None or m.type not in ROUTERS:
            continue
        for o in m.outs:
            if o not in seen:
                seen.add(o)
                todo.append(o)
    return sorted(set(out))


def line_frame(p: Project, line: int, ticks: float = 0.0) -> float:
    """The frame a line starts at, ``ticks`` of its own into it."""
    if not p.lines:
        return 0.0
    if line >= len(p.lines):
        return float(p.frames)
    frame, _bpm, tpl = p.lines[line]
    if ticks <= 0:
        return float(frame)
    end = p.lines[line + 1][0] if line + 1 < len(p.lines) else p.frames
    return frame + (end - frame) * ticks / max(1, tpl)


def notes(p: Project, vs: "list[int]", rate: "int | None" = None) -> timeline.Notes:
    """The voices' notes and note-offs (frames at ``rate``, else the
    project's), each voice's in time order."""
    rate = rate or p.rate
    scale = rate / p.rate
    index = {n: i for i, n in enumerate(vs)}
    out = timeline.Notes(len(vs), [[] for _ in vs], [[] for _ in vs])
    route: "dict[int, list[int]]" = {}
    end = p.frames * scale
    for pat in p.patterns:
        if pat.muted:
            continue
        last: "dict[int, int]" = {}                 # (track → the module its last note went to)
        by_line: "dict[tuple[int, int], tuple]" = {(e[0], e[1]): e for e in pat.events}
        for ev in sorted(pat.events, key=lambda e: (e[1], e[0])):
            track, line, nn, vv, mm, ccee, xxyy = ev
            at = pat.x + line
            if not 0 <= at < len(p.lines):
                continue
            eff = ccee & 0xFF
            _f, _bpm, tpl = p.lines[at]
            ticks = 0.0
            if eff == 0x1D and xxyy & 31:
                ticks = xxyy & 31
            elif 0x40 < eff < 0x60:
                ticks = (eff - 0x40) * tpl // 32
            frame = round(line_frame(p, at, ticks) * scale)
            if frame >= end:
                continue
            if 1 <= nn <= 127 and mm:
                # (tone portamento — here or on a following "previous track" column — slides
                # the note sounding to this one: no new note)
                porta = eff == 0x03
                t = track + 1
                while not porta and (t, line) in by_line and by_line[(t, line)][2] == PREV_TRACK:
                    porta = (by_line[(t, line)][5] & 0xFF) == 0x03
                    t += 1
                if porta:
                    continue
                mod = mm - 1
                if mod not in route:
                    route[mod] = _targets(p, mod, index)
                vol = -1 if not vv else max(0, min(64, round((vv - 1) * 64 / 128)))
                rel = p.modules[mod].relnote if mod in p.modules else 0
                for v in route[mod]:
                    key = nn + 12 + rel + (p.modules[vs[v]].relnote if vs[v] != mod else 0)
                    out.ons[v].append(timeline.Note(frame, max(1, min(127, key)), v, vol))
                last[track] = mod
            elif nn == NOTE_OFF and track in last:
                mod = last[track]
                if mod not in route:
                    route[mod] = _targets(p, mod, index)
                for v in route[mod]:
                    out.offs[v].append(frame)
    for v in range(len(vs)):
        out.ons[v].sort(key=lambda n: n.frame)
        out.offs[v].sort()
    return out


def rows(p: Project, rate: "int | None" = None) -> "list[timeline.Row]":
    """Every line as a tracker row (for ``timeline.make_grid``: a line is a
    sixteenth note at the project's BPM and ticks per line, as a tracker's
    row is)."""
    rate = rate or p.rate
    scale = rate / p.rate
    out: "list[timeline.Row]" = []
    for i, (frame, bpm, tpl) in enumerate(p.lines):
        f = round(frame * scale)
        if f >= p.frames * scale:
            break
        if out and f <= out[-1].frame:
            continue
        out.append(timeline.Row(f, 0, i, 0, max(1, tpl), float(bpm), 4))
    return out


def markers(p: Project, grid: timeline.Grid, rate: "int | None" = None) -> "list[tuple[int, str]]":
    """``(tick, "Pattern 03 Name")`` where a pattern starts — the project's
    arrangement, its first ``MAX_MARKERS``."""
    rate = rate or p.rate
    scale = rate / p.rate
    seen: "set[tuple[int, str]]" = set()
    out: "list[tuple[int, str]]" = []
    for pat in sorted(p.patterns, key=lambda q: (q.x, q.y)):
        if pat.muted or not 0 <= pat.x < len(p.lines):
            continue
        label = f"Pattern {pat.num:02d}" + (f" {' '.join(pat.name.split())}" if pat.name else "")
        mark = (grid.nominal_tick(round(p.lines[pat.x][0] * scale)), label)
        if mark not in seen:
            seen.add(mark)
            out.append(mark)
    out.sort()
    return out[:MAX_MARKERS]
