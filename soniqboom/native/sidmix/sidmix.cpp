/*
 * sidmix.cpp - the voice mixer's renders of a C64 SID tune for SoniqBoom:
 * the tune with some of its voices muted, from any point of it, at once.
 *
 * Copyright (C) 2026 S.F. Cyris
 *
 * This program is free software; you can redistribute it and/or modify
 * it under the terms of the GNU General Public License as published by
 * the Free Software Foundation; either version 2 of the License, or
 * (at your option) any later version.
 *
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 * GNU General Public License for more details.
 *
 * You should have received a copy of the GNU General Public License
 * along with this program; if not, write to the Free Software
 * Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA  02110-1301, USA.
 *
 * ---------------------------------------------------------------------------
 *
 * A SID emulation can't jump to a point of a tune: muting a voice at 2:00
 * with sidplayfp means rendering two minutes of the tune first.  sidmix
 * plays the tune once with every voice heard, the way the sidplayfp CLI
 * renders it (same library, settings, mixer and fade: the sidplayfp 3.2.3
 * CLI's), writing nothing, and
 * keeps a checkpoint every --every seconds: a forked copy of itself, waiting
 * on a pipe.  A branch -- the tune from a checkpoint with some voices muted --
 * is a fork of that checkpoint: it mutes the voices at once (libsidplayfp
 * patched: patches/0001-sidemu-mute-at-once.patch) and renders on to the
 * end, at most --every seconds of emulation away from where it was asked
 * for.
 *
 * Usage:
 *   sidmix [options] <file>
 *     The sidplayfp options SoniqBoom's renders pass (api/stream.py
 *     _sid_render_cmd): -o<tune> -mo -mn -mof -mnf -nf --fcurve=<0..1>
 *     --digiboost -f<Hz> -s -m -t<seconds> -fob<whole seconds> --delay=<cycles>;
 *     -w<file>, -u<voice>, -q, -v and --residfp are accepted and ignored.
 *     --every=<seconds>  a checkpoint every so many seconds (default 1)
 *     --nice=<n>         lower its scheduling priority by n (0..19): the run
 *                        and its branches yield to playback renders
 *     --notes=<file>     the tune's notes instead of a run: play the tune once
 *                        and write every change of a voice's control register
 *                        or frequency into <file>, each with the output frame
 *                        of the emulation step (2000 CPU cycles, ~2 ms) it
 *                        came in.  No checkpoints, no commands (see below)
 *     --version          print the version and exit
 *
 * stdin, one command per line:
 *   branch <id> <mask> <frame> <path>
 *       Render the tune from the last checkpoint at or before output frame
 *       <frame>, with only the voices in <mask> heard (bit v = voice v + 1,
 *       three per SID chip), to <path> (the rest of the line): raw 16-bit
 *       little-endian PCM, interleaved, starting at that checkpoint's frame.
 *       The branch stops early when <path> is removed.  <id> is any token
 *       without spaces.
 *   End of input: the checkpoints and the run end; running branches go on.
 *
 * --notes=<file>, one line each:
 *   notes <rate> <chips> <pal|ntsc>
 *   <frame> <voice> <control> <frequency>
 *       At output frame <frame> (the first of its emulation step) voice
 *       <voice> (0-based, three per SID chip) had control register <control>
 *       (bit 0 the gate, bits 4-7 the waveform) and frequency register
 *       <frequency>, one or both of them changed.  A voice's first line is
 *       its registers once it has any.
 *   end <frames>
 * and on stdout "end <frames>" (or an error line).
 *
 * stdout, one event per line:
 *   ready <rate> <channels> <chips> <every>
 *   snap <frame>                  a checkpoint at output frame <frame>
 *   end <frame>                   the run is through (<frame> frames in all)
 *   branch <id> <frame> <pid>     a branch started at checkpoint <frame>
 *   done <id> <frame>             a branch rendered to frame <frame> and ended
 *   error <id> <message>          <id> is "-" outside a command
 */

#include <cerrno>
#include <climits>
#include <csignal>
#include <cstdarg>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

#include <fcntl.h>
#include <poll.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

#include <sidplayfp/sidplayfp.h>
#include <sidplayfp/SidConfig.h>
#include <sidplayfp/SidInfo.h>
#include <sidplayfp/SidTune.h>
#include <sidplayfp/SidTuneInfo.h>
#include <sidplayfp/sidversion.h>
#ifdef SIDMIX_SIDLITE
// A build for --notes alone on a machine without libresidfp (a developer's:
// never the installed sidmix): the notes come from the C64, not from the
// SID emulation, so they are the same.  Its mixes are not reSIDfp's.
#include <sidplayfp/builders/sidlite.h>
#else
#include <sidplayfp/builders/residfp.h>
#endif

#include "mixer.h"

#define SIDMIX_VERSION "1.5"

namespace
{

// ── settings (sidplayfp's defaults: IniConfig::clear, ConsolePlayer) ───────
struct Options
{
    int track = 0;                    // -o: 1-based tune, 0 = the start song
    SidConfig::sid_model_t model = SidConfig::MOS6581;
    bool forceModel = false;
    bool filter = true;
    bool curveSet = false;
    double curve = 0.5;
    bool digiboost = false;
    unsigned int frequency = SidConfig::DEFAULT_SAMPLING_FREQ;
    unsigned int channels = 0;        // 0 = the tune's (2 for 2SID / 3SID)
    uint_least32_t lengthMs = 0;
    uint_least32_t fadeMs = 0;        // -fob: the fade ends at the length
    int delay = 0;                    // power-on delay (sidplayfp: random)
    unsigned int every = 1;
    int nice = 0;                     // added to the scheduling niceness
    std::string notes;                // --notes: the file the notes go to
    std::string file;
};

Options g_opt;
sidplayfp g_engine;
#ifdef SIDMIX_SIDLITE
SIDLiteBuilder* g_builder = nullptr;
#else
ReSIDfpBuilder* g_builder = nullptr;
#endif
SidTune* g_tune = nullptr;
Mixer g_mixer;
unsigned int g_channels = 1;
unsigned int g_chips = 1;
uint_least32_t g_stopMs = 0;
uint_least32_t g_bufFrames = 0;       // the WAV writer's buffer: one second
bool g_starting = true;
std::vector<short> g_buffer;

struct Snap
{
    uint32_t frame;
    pid_t pid;
    int fd;                           // write end of its command pipe
};
std::vector<Snap> g_snaps;

// The run reads the server's commands between emulation steps too (every
// POLL_STEPS calls of play(2000), ~30 ms of tune): a branch asked while it
// runs is forked at once, not after the one-second buffer in hand.  Not in
// a branch (g_run false there).
bool g_run = true;
bool g_open = true;                   // the run's input still open
std::string g_id = "-";               // a branch: its id (for its error lines)
std::string g_pending;
unsigned int g_steps = 0;
const unsigned int POLL_STEPS = 16;
bool commands(int timeout, std::string& pending);

// One write per line: lines from the processes sharing stdout never mix.
void say(const char* fmt, ...) __attribute__((format(printf, 1, 2)));
void say(const char* fmt, ...)
{
    char line[1024];
    va_list ap;
    va_start(ap, fmt);
    int n = std::vsnprintf(line, sizeof line - 1, fmt, ap);
    va_end(ap);
    if (n < 0)
        return;
    if (n > static_cast<int>(sizeof line) - 2)
        n = sizeof line - 2;
    line[n++] = '\n';
    const char* p = line;
    while (n > 0)
    {
        const ssize_t w = write(1, p, n);
        if (w < 0)
        {
            if (errno == EINTR)
                continue;
            _exit(0);                 // nobody reads us any more
        }
        p += w;
        n -= static_cast<int>(w);
    }
}

bool writeAll(int fd, const void* data, size_t len)
{
    const char* p = static_cast<const char*>(data);
    while (len)
    {
        const ssize_t w = write(fd, p, len);
        if (w < 0)
        {
            if (errno == EINTR)
                continue;
            return false;
        }
        p += w;
        len -= static_cast<size_t>(w);
    }
    return true;
}

// A line from fd (without the newline); false at end of input.
bool readLine(int fd, std::string& pending, std::string& line)
{
    for (;;)
    {
        const size_t nl = pending.find('\n');
        if (nl != std::string::npos)
        {
            line = pending.substr(0, nl);
            pending.erase(0, nl + 1);
            return true;
        }
        char buf[512];
        const ssize_t n = read(fd, buf, sizeof buf);
        if (n < 0 && errno == EINTR)
            continue;
        if (n <= 0)
            return false;
        pending.append(buf, static_cast<size_t>(n));
    }
}

bool parseSeconds(const char* s, uint_least32_t& ms)
{
    char* end = nullptr;
    const double v = std::strtod(s, &end);
    if (end == s || *end != '\0' || v < 0 || v > 86400)
        return false;
    ms = static_cast<uint_least32_t>(v * 1000.0 + 0.5);
    return true;
}

int usage(const char* why)
{
    std::fprintf(stderr, "sidmix: %s\n", why);
    std::fprintf(stderr, "usage: sidmix [sidplayfp options] [--every=<s>] -t<s> <file>\n");
    return 2;
}

int parseArgs(int argc, char** argv)
{
    for (int i = 1; i < argc; i++)
    {
        const char* a = argv[i];
        if (a[0] != '-' || a[1] == '\0')
        {
            if (!g_opt.file.empty())
                return usage("more than one file");
            g_opt.file = a;
            continue;
        }
        const char* o = a + 1;
        if (std::strcmp(o, "-version") == 0)
        {
            std::printf("sidmix %s (libsidplayfp %d.%d.%d)\n", SIDMIX_VERSION,
                        LIBSIDPLAYFP_VERSION_MAJ, LIBSIDPLAYFP_VERSION_MIN,
                        LIBSIDPLAYFP_VERSION_LEV);
            std::exit(0);
        }
        else if (std::strncmp(o, "-every=", 7) == 0)
        {
            const int v = std::atoi(o + 7);
            if (v < 1 || v > 3600)
                return usage("--every wants 1..3600");
            g_opt.every = static_cast<unsigned int>(v);
        }
        else if (std::strncmp(o, "-notes=", 7) == 0)
        {
            g_opt.notes = o + 7;
            if (g_opt.notes.empty())
                return usage("--notes wants a file");
        }
        else if (std::strncmp(o, "-nice=", 6) == 0)
        {
            g_opt.nice = std::atoi(o + 6);
            if (g_opt.nice < 0 || g_opt.nice > 19)
                return usage("--nice wants 0..19");
        }
        else if (std::strncmp(o, "-delay=", 7) == 0)
        {
            g_opt.delay = std::atoi(o + 7);
        }
        else if (std::strncmp(o, "-fcurve=", 8) == 0)
        {
            char* end = nullptr;
            const double v = std::strtod(o + 8, &end);
            if (end == o + 8 || *end != '\0' || v < 0.0 || v > 1.0)
                return usage("--fcurve wants 0..1");
            g_opt.curveSet = true;
            g_opt.curve = v;
        }
        else if (std::strcmp(o, "-digiboost") == 0)
            g_opt.digiboost = true;
        else if (std::strcmp(o, "-residfp") == 0)
            ;
        else if (std::strncmp(o, "fob", 3) == 0)
        {
            // (whole seconds, as the CLI reads it: std::atoi — "-fob2.5" fades 2 s)
            const int v = std::atoi(o + 3);
            if (v < 0)
                return usage("bad -fob");
            g_opt.fadeMs = static_cast<uint_least32_t>(v) * 1000;
        }
        else if (std::strcmp(o, "nf") == 0)
            g_opt.filter = false;
        else if (std::strcmp(o, "mof") == 0)
        {
            g_opt.model = SidConfig::MOS6581; g_opt.forceModel = true;
        }
        else if (std::strcmp(o, "mnf") == 0)
        {
            g_opt.model = SidConfig::MOS8580; g_opt.forceModel = true;
        }
        else if (std::strcmp(o, "mo") == 0)
        {
            g_opt.model = SidConfig::MOS6581;
        }
        else if (std::strcmp(o, "mn") == 0)
        {
            g_opt.model = SidConfig::MOS8580;
        }
        else if (std::strcmp(o, "s") == 0)
            g_opt.channels = 2;
        else if (std::strcmp(o, "m") == 0)
            g_opt.channels = 1;
        else if (o[0] == 'f' && o[1] != '\0')
        {
            const int v = std::atoi(o + 1);
            if (v < 8000 || v > 192000)
                return usage("bad -f");
            g_opt.frequency = static_cast<unsigned int>(v);
        }
        else if (o[0] == 't' && o[1] != '\0')
        {
            if (!parseSeconds(o + 1, g_opt.lengthMs))
                return usage("bad -t");
        }
        else if (o[0] == 'o' && o[1] != '\0')
            g_opt.track = std::atoi(o + 1);
        else if (o[0] == 'w' || o[0] == 'u' || o[0] == 'q' || o[0] == 'v')
            ;                         // (output file, mutes, verbosity: not ours)
        else
            return usage(a);
    }
    if (g_opt.file.empty())
        return usage("no file");
    if (g_opt.lengthMs == 0)
        return usage("-t is needed");
    return 0;
}

bool load()
{
    // The order sidplayfp's ConsolePlayer configures the engine in: the
    // settings first, with no tune and no emulation (ConsolePlayer::args) --
    // Player::config powers the C64 on with the settings it had BEFORE the
    // call, so the power-on delay must be in place before the tune comes --
    // then the tune, then the reSIDfp emulation (ConsolePlayer::open).
    SidConfig cfg = g_engine.config();
    cfg.forceC64Model = false;
    cfg.defaultC64Model = SidConfig::PAL;
    cfg.defaultSidModel = g_opt.model;
    cfg.forceSidModel = g_opt.forceModel;
    cfg.ciaModel = SidConfig::MOS6526;
    cfg.frequency = g_opt.frequency;
    cfg.samplingMethod = SidConfig::RESAMPLE_INTERPOLATE;
    cfg.digiBoost = g_opt.digiboost;
    cfg.powerOnDelay = static_cast<uint_least16_t>(g_opt.delay);
    cfg.sidEmulation = nullptr;
    if (!g_engine.config(cfg))
    {
        say("error - %s", g_engine.error());
        return false;
    }

    g_tune = new SidTune(g_opt.file.c_str());
    if (!g_tune->getStatus())
    {
        say("error - %s", g_tune->statusString());
        return false;
    }
    g_tune->selectSong(static_cast<unsigned int>(g_opt.track));
    if (!g_engine.load(g_tune))
    {
        say("error - %s", g_engine.error());
        return false;
    }
    const SidTuneInfo* info = g_tune->getInfo();

    // (libsidplayfp 3.x: the builder makes its emulations when config() asks)
#ifdef SIDMIX_SIDLITE
    g_builder = new SIDLiteBuilder("sidmix");
#else
    g_builder = new ReSIDfpBuilder("sidmix");
    g_builder->combinedWaveformsStrength(SidConfig::AVERAGE);
    g_builder->filter6581Range(0.5);
    g_builder->filter6581Curve(g_opt.curveSet ? g_opt.curve : 0.5);
    g_builder->filter8580Curve(g_opt.curveSet ? g_opt.curve : 0.5);
    g_builder->enableOld6581caps(false);
    // (sidplayfp 3.2's INI defaults, which it always sets: DacLeakage,
    // Offset6581, DCBlockerRes — libresidfp's own defaults too)
    g_builder->dacLeakage(1.0);
    g_builder->offset6581(1.0);
    g_builder->dcbRes(0.0);
#endif
    cfg.sidEmulation = g_builder;
    if (!g_engine.config(cfg))
    {
        say("error - %s", g_engine.error());
        return false;
    }
    for (unsigned int chip = 0; chip < 3; chip++)
        g_engine.filter(chip, g_opt.filter);

    g_chips = g_engine.installedSIDs();
    if (g_chips < 1 || g_chips > 3)
    {
        say("error - %u SID chips", g_chips);
        return false;
    }
    const unsigned int tuneChannels = (info && info->sidChips() > 1) ? 2 : 1;
    g_channels = g_opt.channels ? g_opt.channels : tuneChannels;
    g_mixer.initialize(g_chips, g_channels == 2);
    g_mixer.clear();
    g_mixer.setFastForward(32);
    g_mixer.setVolume(Mixer::VOLUME_MAX);

    g_stopMs = g_opt.lengthMs;
    g_bufFrames = g_opt.frequency;    // (sidplayfp's WAV writer: one second)
    g_buffer.resize(static_cast<size_t>(g_bufFrames) * g_channels);
    return true;
}

// ── --notes: the voices' registers after every emulation step ──────────────
FILE* g_notes = nullptr;
uint64_t g_total = 0;                 // output frames the emulation has made
int g_lastCtrl[9] = { -1, -1, -1, -1, -1, -1, -1, -1, -1 };
int g_lastFreq[9] = { -1, -1, -1, -1, -1, -1, -1, -1, -1 };

// The registers as they are now, at the end of a step that began at output
// frame `frame`: a line for each voice whose control register (gate, sync,
// ring, test, waveform) or frequency changed in it.
void traceNotes(uint64_t frame)
{
    for (unsigned int chip = 0; chip < g_chips && chip < 3; chip++)
    {
        uint8_t regs[32];
        if (!g_engine.getSidStatus(chip, regs))
            continue;
        for (unsigned int v = 0; v < 3; v++)
        {
            const unsigned int n = chip * 3 + v;
            const int freq = regs[v * 7] | (regs[v * 7 + 1] << 8);
            const int ctrl = regs[v * 7 + 4];
            if (ctrl == g_lastCtrl[n] && freq == g_lastFreq[n])
                continue;
            if (g_lastCtrl[n] < 0 && ctrl == 0 && freq == 0)
                continue;             // (nothing written to it yet)
            g_lastCtrl[n] = ctrl;
            g_lastFreq[n] = freq;
            std::fprintf(g_notes, "%llu %u %d %d\n",
                         static_cast<unsigned long long>(frame), n, ctrl, freq);
        }
    }
}

// Set when playBuffer stopped on a failure (an emulation error -- said --
// or a write that failed), not at the tune's end: a branch then ends in
// "error", never "done" (a short mix would pass for a whole one).
bool g_failed = false;
int g_writeErrno = 0;

// One buffer of the tune, as ConsolePlayer::play + getBufSize fill one for
// the WAV writer.  Writes it to fd (none: -1); false once the tune is through
// (nothing written), or on an emulation error or a failed write (g_failed).
// *frames: frames in it.
bool playBuffer(int fd, uint32_t* frames)
{
    *frames = 0;
    const uint_least32_t current = g_engine.timeMs();
    if (g_opt.fadeMs && (g_stopMs > g_opt.fadeMs))
    {
        const uint_least32_t timeleft = g_stopMs - current;
        if (timeleft <= g_opt.fadeMs)
        {
            double a = (double)timeleft / g_opt.fadeMs;
            double v = a / (1. + (1. - a) * 0.25);
            g_mixer.setVolume(Mixer::VOLUME_MAX * v);
        }
    }
    uint_least32_t n = g_bufFrames;
    if (g_starting)
    {
        g_starting = false;
        g_mixer.clear();
        g_mixer.setFastForward(1);
    }
    else if (current >= g_stopMs)
        return false;
    else
    {
        // (sidplayfp's own 32-bit arithmetic, kept: while more than ~97.4 s of
        // the tune is left (44.1 kHz) the product wraps, and one buffer comes
        // out short where about 97.4 s are left (and each further 97.4 s) --
        // the stream stays continuous, the buffers and fade steps sidplayfp's)
        const uint_least32_t remainingMs = g_stopMs - current;
        const uint_least32_t bufSize = static_cast<uint_least32_t>(remainingMs * g_opt.frequency) / 1000;
        if (bufSize < g_bufFrames)
            n = bufSize;
    }
    const uint_least32_t length = n * g_channels;
    g_mixer.begin(g_buffer.data(), length);
    short* buffers[3] = { nullptr, nullptr, nullptr };
    g_engine.buffers(buffers);
    do
    {
        const int samples = g_engine.play(2000);
        if (samples < 0)
        {
            say("error %s %s", g_id.c_str(), g_engine.error());
            g_failed = true;
            return false;
        }
        if (samples > 0)
        {
            if (g_notes)
                traceNotes(g_total);
            g_total += static_cast<uint64_t>(samples);
            g_mixer.doMix(buffers, samples);
        }
        else
            break;
        if (g_run && g_open && ++g_steps % POLL_STEPS == 0)
            g_open = commands(0, g_pending);
    }
    while (!g_mixer.isFull());
    *frames = n;
    if (fd >= 0 && length && !writeAll(fd, g_buffer.data(), length * sizeof(short)))
    {
        g_writeErrno = errno;
        g_failed = true;
        return false;
    }
    return true;
}

// ── a branch: this checkpoint with voices muted, rendered to the end ───────
[[noreturn]] void branch(const std::string& id, uint32_t mask, const std::string& path,
                         uint32_t frame)
{
    g_id = id;
    const int fd = open(path.c_str(), O_WRONLY | O_CREAT | O_TRUNC, 0600);
    if (fd < 0)
    {
        say("error %s cannot write %s: %s", id.c_str(), path.c_str(), std::strerror(errno));
        _exit(1);
    }
    for (unsigned int chip = 0; chip < g_chips; chip++)
        for (unsigned int v = 0; v < 3; v++)
            g_engine.mute(chip, v, !(mask & (1u << (chip * 3 + v))));
    uint32_t n = 0;
    while (playBuffer(fd, &n))
    {
        frame += n;
        struct stat st;
        if (fstat(fd, &st) == 0 && st.st_nlink == 0)
            _exit(0);                 // (its file was removed: nobody wants it)
    }
    if (g_failed)
    {
        struct stat st;
        if (fstat(fd, &st) == 0 && st.st_nlink == 0)
            _exit(0);                 // (removed while it wrote: nobody wants it)
        if (g_writeErrno)             // (an emulation error was said already)
            say("error %s cannot write %s: %s", id.c_str(), path.c_str(),
                std::strerror(g_writeErrno));
        _exit(1);
    }
    if (close(fd) != 0)
    {
        say("error %s cannot write %s: %s", id.c_str(), path.c_str(), std::strerror(errno));
        _exit(1);
    }
    say("done %s %u", id.c_str(), frame);
    _exit(0);
}

// ── a checkpoint: waits for branches of itself ────────────────────────────
[[noreturn]] void checkpoint(int fd, uint32_t frame)
{
    std::string pending, line;
    while (readLine(fd, pending, line))
    {
        char id[128];
        unsigned long mask = 0;
        int at = 0;
        if (std::sscanf(line.c_str(), "go %127s %lu %n", id, &mask, &at) != 2 || at <= 0
            || static_cast<size_t>(at) >= line.size())
            continue;
        const std::string path = line.substr(static_cast<size_t>(at));
        const pid_t pid = fork();
        if (pid == 0)
        {
            close(fd);
            g_run = false;
            branch(id, static_cast<uint32_t>(mask), path, frame);
        }
        if (pid < 0)
            say("error %s fork: %s", id, std::strerror(errno));
        else
            say("branch %s %u %d", id, frame, static_cast<int>(pid));
    }
    _exit(0);
}

void takeCheckpoint(uint32_t frame)
{
    int p[2];
    if (pipe(p) != 0)
    {
        say("error - pipe: %s", std::strerror(errno));
        return;
    }
    const pid_t pid = fork();
    if (pid == 0)
    {
        // (macOS: a forked child no longer has its exited children reaped for
        // it though SIGCHLD is still ignored -- measured: its branches stayed
        // zombies until the run ended; ignoring it again here brings that back)
        std::signal(SIGCHLD, SIG_IGN);
        {
            // Linux: a checkpoint is the first the out-of-memory killer takes
            const int oom = open("/proc/self/oom_score_adj", O_WRONLY);
            if (oom >= 0)
            {
                if (write(oom, "1000", 4) < 0) {}
                close(oom);
            }
        }
        g_run = false;
        close(p[1]);
        for (const Snap& s : g_snaps)
            close(s.fd);              // (the other checkpoints see the end of input)
        const int null = open("/dev/null", O_RDONLY);
        if (null >= 0)
        {
            dup2(null, 0);
            close(null);
        }
        checkpoint(p[0], frame);
    }
    close(p[0]);
    if (pid < 0)
    {
        close(p[1]);
        say("error - fork: %s", std::strerror(errno));
        return;
    }
    g_snaps.push_back({ frame, pid, p[1] });
    say("snap %u", frame);
}

// A command from the server; false at the end of its input.
bool command(const std::string& line)
{
    char id[128];
    unsigned long mask = 0, frame = 0;
    int at = 0;
    if (std::sscanf(line.c_str(), "branch %127s %lu %lu %n", id, &mask, &frame, &at) != 3
        || at <= 0 || static_cast<size_t>(at) >= line.size())
    {
        say("error - bad command");
        return true;
    }
    const std::string path = line.substr(static_cast<size_t>(at));
    const std::string go = "go " + std::string(id) + " " + std::to_string(mask) + " " + path + "\n";
    // The last checkpoint at or before the frame; one whose process is gone
    // (its pipe refuses the write) is dropped and the one before it tried.
    for (;;)
    {
        size_t best = g_snaps.size();
        for (size_t i = 0; i < g_snaps.size(); i++)
            if (g_snaps[i].frame <= frame)
                best = i;
        if (best == g_snaps.size())
        {
            say("error %s no checkpoint", id);
            return true;
        }
        if (writeAll(g_snaps[best].fd, go.data(), go.size()))
            return true;
        close(g_snaps[best].fd);
        g_snaps.erase(g_snaps.begin() + static_cast<long>(best));
    }
}

// Reads what has come in on stdin (waits up to timeout ms); false at its end.
bool commands(int timeout, std::string& pending)
{
    struct pollfd pfd = { 0, POLLIN, 0 };
    for (;;)
    {
        const int r = poll(&pfd, 1, timeout);
        if (r < 0 && errno == EINTR)
            continue;
        if (r <= 0)
            return true;
        char buf[4096];
        const ssize_t n = read(0, buf, sizeof buf);
        if (n < 0 && errno == EINTR)
            continue;
        if (n <= 0)
            return false;
        pending.append(buf, static_cast<size_t>(n));
        size_t nl;
        while ((nl = pending.find('\n')) != std::string::npos)
        {
            const std::string line = pending.substr(0, nl);
            pending.erase(0, nl + 1);
            if (!line.empty())
                command(line);
        }
        timeout = 0;
    }
}

} // namespace

int main(int argc, char** argv)
{
    const int bad = parseArgs(argc, argv);
    if (bad)
        return bad;
    std::signal(SIGPIPE, SIG_IGN);
    std::signal(SIGCHLD, SIG_IGN);    // (checkpoints and branches reap themselves)
    {
        // (the run keeps a pipe to each checkpoint: up to the hard limit of
        // open files, not a soft 256 — macOS's default for a launchd job)
        struct rlimit rl;
        if (getrlimit(RLIMIT_NOFILE, &rl) == 0 && rl.rlim_cur < rl.rlim_max)
        {
            rlim_t want = rl.rlim_max;
#ifdef OPEN_MAX
            if (want > OPEN_MAX)
                want = OPEN_MAX;      // (macOS refuses RLIM_INFINITY for files)
#endif
            if (want > rl.rlim_cur)
            {
                rl.rlim_cur = want;
                setrlimit(RLIMIT_NOFILE, &rl);
            }
        }
    }
    if (g_opt.nice > 0)
    {
        errno = 0;
        if (::nice(g_opt.nice) == -1 && errno != 0)
            {}                        // (not fatal: runs at the niceness it has)
    }
    if (!load())
        return 1;
    if (!g_opt.notes.empty())
    {
        // The tune's notes: one play of it, nothing rendered to a file.
        g_run = false;                // (no commands are read)
        g_notes = std::fopen(g_opt.notes.c_str(), "w");
        if (!g_notes)
        {
            say("error - %s: %s", g_opt.notes.c_str(), std::strerror(errno));
            return 1;
        }
        const SidTuneInfo* info = g_tune->getInfo();
        const bool ntsc = info && info->clockSpeed() == SidTuneInfo::CLOCK_NTSC;
        std::fprintf(g_notes, "notes %u %u %s\n", g_opt.frequency, g_chips, ntsc ? "ntsc" : "pal");
        uint32_t frames = 0, got = 0;
        while (playBuffer(-1, &got))
            frames += got;
        std::fprintf(g_notes, "end %u\n", frames);
        const bool bad = g_failed || std::ferror(g_notes);
        if (std::fclose(g_notes) != 0 || bad)
        {
            say("error - the notes could not be written");
            return 1;
        }
        say("end %u", frames);
        return 0;
    }
    say("ready %u %u %u %u", g_opt.frequency, g_channels, g_chips, g_opt.every);

    uint32_t frame = 0, n = 0;
    for (unsigned int buf = 0; g_open; buf++)
    {
        if (buf % g_opt.every == 0)
            takeCheckpoint(frame);
        g_open = commands(0, g_pending);
        if (!g_open || !playBuffer(-1, &n))
            break;
        frame += n;
    }
    if (g_open)
    {
        say("end %u", frame);
        while (commands(-1, g_pending)) {}
    }
    for (const Snap& s : g_snaps)
        close(s.fd);
    return 0;
}
