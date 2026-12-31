/* SPDX-FileCopyrightText: 2026 S.F. Cyris
 * SPDX-License-Identifier: AGPL-3.0-or-later
 *
 * oplvoices — SoniqBoom's AdLib / OPL renderer, and the per-channel side of
 * a tune: played by AdPlug (libadplug, LGPL-2.1-or-later) through the Nuked
 * OPL3 core that libadplug carries (OPL3_* in nukedopl.h) — the same player
 * and emulator as `adplay -e nuked --stereo -O disk`.  1.3: built with its
 * own AdPlug (build.sh: the release with patches/), and what the tune itself
 * is rendered with.
 *
 *   oplvoices [-s N] [-r RATE] [-m MASK] [-t MAXSECS] [-w OUT.wav]
 *             [-v OUT.vu] [-c OUT.raw] FILE
 *   oplvoices --serve [-s N] [-r RATE] -t SECS [--every=S] [--align=N]
 *             [--nice=N] FILE
 *   oplvoices --version
 *
 *   -n OUT.txt  write every register the tune's player writes to the chip
 *               (1.2), one line each: "<frame> <register> <value>" in hex
 *               but the frame — the output frame, at RATE, of the write (a
 *               register of the second OPL3 set or the second chip: 0x100 +
 *               its number) — after a first line "opl <rate>" and before a
 *               last "end <frames>".  The tune's notes and instruments are
 *               read from it (SoniqBoom's Logic Pro export:
 *               soniqboom/core/daw/oplnotes.py).  May be the only output.
 *   -s N        subsong (as adplay -s; without it the player's own default)
 *   -r RATE     output rate in Hz (default 49716, the chip's own rate)
 *   -m MASK     the OPL channels to hear (bit c = channel c, 0-17); every
 *               other channel is left out of the mix (default: all)
 *   -t MAXSECS  stop after this many seconds (default 3600)
 *   -w OUT.wav  write the mix as a 16-bit stereo WAV ("-": standard output,
 *               its sizes then left at 0xFFFFFFFF)
 *   -v OUT.vu   write each channel's level, 30 times a second, as a VUMR v1
 *               sidecar (docs/vu-cache-format.md) with the channel names
 *   -c OUT.raw  write each channel's output as 18 interleaved 16-bit
 *               little-endian mono samples per frame, at RATE ("-": stdout)
 *
 * Playback follows adplay's disk writer exactly: the player's update() runs
 * whenever the sample counter (freq per tick, refresh * samples per sample,
 * in adplay's float arithmetic) goes below zero, the emulator renders in
 * blocks of at most 512 samples, rounded to 4 samples per tick, and the song
 * ends with the 512-sample block in which the player reports its end.  So
 * the mix with every channel heard is the reference render sample for
 * sample (`adplay -q -O disk -e nuked --stereo -f RATE`).
 *
 * A channel is left out of the mix by clearing its output-enable masks
 * (cha/chb/chc/chd — the bits register C0-C8 sets in OPL3 mode, always on
 * in OPL2 mode) before every sample, so the chip emulates exactly as before
 * and the mix is the reference mix without that channel's term.
 *
 * Per-channel output (-v, -c) is read after every sample from the operator
 * outputs each channel's mix term is built from (*out[0..3], masked by the
 * left / right enables as the mix masks them): exactly each channel's own
 * share of the mix (the mix with only that channel heard), one chip sample
 * (20 microseconds) ahead of the left output and two ahead of the right
 * (Nuked OPL3's own output delays).  -v takes the peak of
 * max(|left|, |right|) over each 1/30 s window, scaled so the loudest
 * window of any channel is 255, and each channel's side from its summed
 * left and right magnitudes (left / right when one is 1.5 times the other,
 * else centre), keeping only the channels that made a sound; its names are
 * "OPL <n>" (n = 1-18, the channel number), with the percussion a channel
 * played in rhythm mode.
 *
 * --serve: the tune's mixes with some channels left out, from any point of
 * the tune, at once (SoniqBoom's voice mixer — api/voices.py — as
 * native/sidmix makes a SID tune's, with its protocol).  The tune plays once
 * with every channel heard, writing nothing, and a checkpoint — a forked
 * copy of this process, waiting on a pipe — is kept at the first 512-sample
 * block boundary of every --every seconds.  A branch is a fork of a
 * checkpoint that leaves the channels out from there on (the masks cleared
 * before every sample, as -m does: the chip emulates on unchanged, so what
 * follows is the -m render's, sample for sample) and writes the mix, raw
 * 16-bit little-endian stereo at RATE, to its file until the song ends or
 * -t is reached, or its file is removed.  --align=N: a branch's file starts
 * at the last multiple of N at or before its checkpoint, the samples before
 * the checkpoint (at most 1536) being the run's own (every channel heard) —
 * so a resampler fed from there lands on the same output grid as the
 * reference's (49716 Hz to 44.1 kHz: N = 1381).
 *   stdin:  branch <id> <mask> <frame> <path>   (from the checkpoint at or
 *           before <frame>; <mask>: the channels heard, bit c = channel c)
 *   stdout: ready <rate> 2 18 <every> / snap <frame> / end <frame> /
 *           branch <id> <file's first frame> <pid> / done <id> <frame> /
 *           error <id> <message>
 *   End of input ends the run and the checkpoints; branches go on.
 *
 * Exit status: 0 on success, 1 when AdPlug can't read FILE or an output
 * can't be written, 2 on usage.
 */

#include <inttypes.h>
#include <stdint.h>
// The Nuked OPL3 functions libadplug exports are C functions.  AdPlug 2.4's
// nukedopl.h declares them so (extern "C"); 2.3.3's does not — without this
// block a C++ build against it looks for mangled names and fails to link.  First, before any other AdPlug
// header can include it unwrapped.
extern "C" {
#include <adplug/nukedopl.h>
}
#include <adplug/adplug.h>
#include <adplug/database.h>
#include <adplug/opl.h>

#include <algorithm>
#include <cerrno>
#include <cmath>
#include <csignal>
#include <cstdarg>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <poll.h>
#include <string>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>
#include <vector>

#define OPLVOICES_VERSION "1.3"

static const int kChannels = 18;

// Nuked OPL3 1.8 has four output enables per channel (cha … chd), older
// cores two: clear whichever the libadplug headers declare.
template <typename C> static auto clear_cd(C *ch, int) -> decltype(ch->chc, void()) {
  ch->chc = ch->chd = 0;
}
template <typename C> static void clear_cd(C *, long) {}
static const long kBlock = 512;          // adplay's disk writer buffer, in samples
static const int kVuRate = 30;

class TapOpl : public Copl {
 public:
  TapOpl(int rate, uint32_t mask, bool taps)
      : rate_(rate), mask_(mask), taps_(taps) {
    currType = TYPE_OPL3;
    OPL3_Reset(&chip_, rate_);
  }

  void write(int reg, int val) override {
    if (log_)
      fprintf(log_, "%llu %x %x\n", (unsigned long long)frames_,
              (unsigned)((currChip << 8) | (reg & 0xFF)), (unsigned)(val & 0xFF));
    OPL3_WriteRegBuffered(&chip_, (uint16_t)((currChip << 8) | reg), (uint8_t)val);
  }

  // -n: the register writes go to ``f`` with the frame they are made at.
  void set_log(FILE *f) { log_ = f; }
  uint64_t frames() const { return frames_; }

  void init() override { OPL3_Reset(&chip_, rate_); }

  void set_mask(uint32_t mask) { mask_ = mask & 0x3FFFF; }

  // ``buf``: n stereo samples.  With taps on, ``tap`` gets n * 18 channel
  // samples (the left + right term each channel added, halved) and
  // ``tap_pk`` n * 18 levels (max(|left term|, |right term|)).
  void update(short *buf, int n) override {
    for (int i = 0; i < n; i++) {
      if (mask_ != 0x3FFFF) {
        for (int c = 0; c < kChannels; c++) {
          if (!(mask_ & (1u << c))) {
            opl3_channel *ch = &chip_.channel[c];
            ch->cha = ch->chb = 0;
            clear_cd(ch, 0);
          }
        }
      }
      OPL3_GenerateResampled(&chip_, (int16_t *)&buf[2 * i]);
      if (taps_) tap_sample();
    }
    frames_ += (uint64_t)(n > 0 ? n : 0);
  }

  // Per-channel results of the samples rendered since the last take.
  std::vector<int16_t> tap;               // 18 per sample (mono: (L + R) / 2)
  std::vector<uint16_t> tap_pk;           // 18 per sample: max(|L|, |R|)
  double sumL[kChannels] = {0}, sumR[kChannels] = {0};
  bool rhythm_used[3] = {false, false, false};
  bool sounded[kChannels] = {false};

 private:
  FILE *log_ = nullptr;
  uint64_t frames_ = 0;                   // samples rendered so far

  void tap_sample() {
    const bool rhy = (chip_.rhy & 0x20) != 0;
    for (int c = 0; c < kChannels; c++) {
      opl3_channel *ch = &chip_.channel[c];
      // The channel's mix term, as Nuked OPL3 forms it: an int16_t sum of
      // its operator outputs, masked by the channel's output enables.
      int16_t accm = (int16_t)(*ch->out[0] + *ch->out[1] + *ch->out[2] + *ch->out[3]);
      int32_t l = (int16_t)(accm & ch->cha);
      int32_t r = (int16_t)(accm & ch->chb);
      if (!(mask_ & (1u << c))) l = r = 0;
      int32_t al = l < 0 ? -l : l, ar = r < 0 ? -r : r;
      int32_t pk = al > ar ? al : ar;
      tap_pk.push_back((uint16_t)pk);
      sumL[c] += al;
      sumR[c] += ar;
      if (pk) {
        sounded[c] = true;
        if (rhy && c >= 6 && c <= 8) rhythm_used[c - 6] = true;
      }
      tap.push_back((int16_t)((l + r) / 2));
    }
  }

  opl3_chip chip_;
  int rate_;
  uint32_t mask_;
  bool taps_;
};

static void put32(std::vector<uint8_t> &b, uint32_t v) {
  for (int i = 0; i < 4; i++) b.push_back((uint8_t)(v >> (8 * i)));
}

static void wav_header(FILE *f, int rate, uint32_t data_bytes) {
  std::vector<uint8_t> h;
  const char *riff = "RIFF", *wave = "WAVEfmt ", *data = "data";
  h.insert(h.end(), riff, riff + 4);
  put32(h, data_bytes == 0xFFFFFFFFu ? 0xFFFFFFFFu : 36 + data_bytes);
  h.insert(h.end(), wave, wave + 8);
  put32(h, 16);
  h.push_back(1); h.push_back(0);        // PCM
  h.push_back(2); h.push_back(0);        // stereo
  put32(h, (uint32_t)rate);
  put32(h, (uint32_t)rate * 4);
  h.push_back(4); h.push_back(0);
  h.push_back(16); h.push_back(0);
  h.insert(h.end(), data, data + 4);
  put32(h, data_bytes);
  fwrite(h.data(), 1, h.size(), f);
}

static bool host_little_endian() {
  const uint16_t one = 1;
  return *(const uint8_t *)&one == 1;
}

static void le16(int16_t *s, size_t n) {
  if (host_little_endian()) return;
  for (size_t i = 0; i < n; i++) {
    uint16_t v = (uint16_t)s[i];
    s[i] = (int16_t)((v >> 8) | (v << 8));
  }
}

static void usage() {
  fprintf(stderr,
          "usage: oplvoices [-s N] [-r RATE] [-m MASK] [-t MAXSECS] [-w OUT.wav]\n"
          "                 [-v OUT.vu] [-c OUT.raw] FILE\n"
          "       oplvoices --serve [-s N] [-r RATE] -t SECS [--every=S] [--align=N]\n"
          "                 [--nice=N] FILE\n"
          "       oplvoices --version\n");
}

static void load_databases(CAdPlugDatabase &db) {
  // The databases adplay reads: the user's, then the system one.
  const char *home = getenv("HOME");
  std::vector<std::string> paths;
  if (home && *home) paths.push_back(std::string(home) + "/.adplug/adplug.db");
  paths.push_back("/usr/share/adplug/adplug.db");
  paths.push_back("/usr/local/share/adplug/adplug.db");
  paths.push_back("/opt/homebrew/share/adplug/adplug.db");
  struct stat st;
  bool any = false;
  for (const std::string &p : paths) {
    if (stat(p.c_str(), &st) == 0 && S_ISREG(st.st_mode)) {
      db.load(p);
      any = true;
    }
  }
  if (any) CAdPlug::set_database(&db);
}

// ── --serve: mixes from checkpoints ───────────────────────────────────────

namespace serve {

static const size_t kHist = 1536;        // the run's last samples a branch may start with

struct Snap { uint64_t frame; int fd; };

struct Play {
  TapOpl *opl;
  CPlayer *p;
  long rate;
  long minicnt;
  bool playing;
  uint64_t frames;
  uint64_t max_frames;
  std::vector<short> block;
  std::vector<short> hist;               // a ring of the last kHist stereo samples
  size_t hist_pos;                       // (where the next sample goes)
};

static std::vector<Snap> g_snaps;
static std::string g_pending;
static bool g_open = true;
static unsigned long g_align = 1;
static unsigned long g_every = 1;

// One write per line: lines from the processes sharing stdout never mix.
static void say(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void say(const char *fmt, ...) {
  char line[1024];
  va_list ap;
  va_start(ap, fmt);
  int n = vsnprintf(line, sizeof line - 1, fmt, ap);
  va_end(ap);
  if (n < 0) return;
  if (n > (int)sizeof line - 2) n = (int)sizeof line - 2;
  line[n++] = '\n';
  const char *q = line;
  while (n > 0) {
    const ssize_t w = write(1, q, (size_t)n);
    if (w < 0) {
      if (errno == EINTR) continue;
      _exit(0);                          // nobody reads us any more
    }
    q += w;
    n -= (int)w;
  }
}

static bool write_all(int fd, const void *data, size_t len) {
  const char *q = (const char *)data;
  while (len) {
    const ssize_t w = write(fd, q, len);
    if (w < 0) {
      if (errno == EINTR) continue;
      return false;
    }
    q += w;
    len -= (size_t)w;
  }
  return true;
}

static bool read_line(int fd, std::string &pending, std::string &line) {
  for (;;) {
    const size_t nl = pending.find('\n');
    if (nl != std::string::npos) {
      line = pending.substr(0, nl);
      pending.erase(0, nl + 1);
      return true;
    }
    char buf[512];
    const ssize_t n = read(fd, buf, sizeof buf);
    if (n < 0 && errno == EINTR) continue;
    if (n <= 0) return false;
    pending.append(buf, (size_t)n);
  }
}

// One 512-sample block, as main's loop renders it (adplay's disk writer),
// kept in the history and written to fd (fd < 0: nowhere).  False when it
// couldn't be written; *more: the song goes on after it.
static bool block(Play &r, int fd, bool *more) {
  long towrite = kBlock;
  short *pos = r.block.data();
  while (towrite > 0) {
    while (r.minicnt < 0) {
      r.minicnt += r.rate;
      r.playing = r.p->update();
    }
    long i = std::min(towrite, (long)(r.minicnt / r.p->getrefresh() + 4) & ~3L);
    r.opl->update(pos, (int)i);
    pos += i * 2;
    towrite -= i;
    r.minicnt -= (long)(r.p->getrefresh() * i);
  }
  for (size_t k = 0; k < (size_t)kBlock; k++) {
    r.hist[2 * r.hist_pos] = r.block[2 * k];
    r.hist[2 * r.hist_pos + 1] = r.block[2 * k + 1];
    r.hist_pos = (r.hist_pos + 1) % kHist;
  }
  r.frames += kBlock;
  *more = r.playing && r.frames < r.max_frames;
  if (fd >= 0) {
    std::vector<short> out(r.block);
    le16(out.data(), out.size());
    if (!write_all(fd, out.data(), out.size() * sizeof(short))) return false;
  }
  return true;
}

// ── a branch: this checkpoint with channels left out, to the end ──────────
// The branch's file: a regular file, or a FIFO (a resampler reads it) —
// waited for, at most 10 s, never for good: a branch the server gave up on
// whose reader is gone must not hang in open().
static int open_out(const std::string &path) {
  struct stat st;
  if (stat(path.c_str(), &st) != 0 || !S_ISFIFO(st.st_mode))
    return open(path.c_str(), O_WRONLY | O_CREAT | O_TRUNC, 0600);
  for (int i = 0; i < 1000; i++) {
    const int fd = open(path.c_str(), O_WRONLY | O_NONBLOCK);
    if (fd >= 0) {
      const int fl = fcntl(fd, F_GETFL);
      if (fl != -1) fcntl(fd, F_SETFL, fl & ~O_NONBLOCK);
      return fd;
    }
    if (errno != ENXIO && errno != EINTR) return -1;
    usleep(10000);
  }
  errno = ETIMEDOUT;
  return -1;
}

static void branch(Play &r, const std::string &id, uint32_t mask, const std::string &path,
                   uint64_t lead) {
  const int fd = open_out(path);
  if (fd < 0) {
    say("error %s cannot write %s: %s", id.c_str(), path.c_str(), strerror(errno));
    _exit(1);
  }
  // (the run's last ``lead`` samples first: the file starts on the --align grid)
  std::vector<short> pre(2 * lead);
  for (uint64_t k = 0; k < lead; k++) {
    const size_t at = (r.hist_pos + kHist - (size_t)lead + (size_t)k) % kHist;
    pre[2 * k] = r.hist[2 * at];
    pre[2 * k + 1] = r.hist[2 * at + 1];
  }
  le16(pre.data(), pre.size());
  if (lead && !write_all(fd, pre.data(), pre.size() * sizeof(short))) _exit(0);
  r.opl->set_mask(mask);
  bool more = r.frames < r.max_frames;
  while (more) {
    if (!block(r, fd, &more)) {
      say("error %s the mix could not be written", id.c_str());
      _exit(1);
    }
    struct stat st;
    if (fstat(fd, &st) == 0 && st.st_nlink == 0) _exit(0);   // (its file removed: nobody wants it)
  }
  // ("done" before the close: a resampler reading the FIFO exits at its
  // end, and the server takes a resampler gone before "done" for a failure)
  say("done %s %llu", id.c_str(), (unsigned long long)r.frames);
  close(fd);
  _exit(0);
}

// ── a checkpoint: waits for branches of itself ────────────────────────────
static void checkpoint(Play &r, int fd) {
  std::string pending, line;
  const uint64_t lead = std::min<uint64_t>(r.frames % g_align, kHist);
  const uint64_t first = r.frames - lead;
  while (read_line(fd, pending, line)) {
    char id[128];
    unsigned long mask = 0;
    int at = 0;
    if (sscanf(line.c_str(), "go %127s %lu %n", id, &mask, &at) != 2 || at <= 0
        || (size_t)at >= line.size())
      continue;
    const std::string path = line.substr((size_t)at);
    const pid_t pid = fork();
    if (pid == 0) {
      close(fd);
      branch(r, id, (uint32_t)mask, path, lead);
    }
    if (pid < 0) say("error %s fork: %s", id, strerror(errno));
    else say("branch %s %llu %d", id, (unsigned long long)first, (int)pid);
  }
  _exit(0);
}

static void take_checkpoint(Play &r) {
  int pfd[2];
  if (pipe(pfd) != 0) {
    say("error - pipe: %s", strerror(errno));
    return;
  }
  const pid_t pid = fork();
  if (pid == 0) {
    // (macOS: a forked child no longer has its exited children reaped for it
    // though SIGCHLD is still ignored — measured: its branches stayed
    // zombies; ignoring it again in the checkpoint brings that back)
    signal(SIGCHLD, SIG_IGN);
    {
      // Linux: a checkpoint is the first the out-of-memory killer takes
      const int oom = open("/proc/self/oom_score_adj", O_WRONLY);
      if (oom >= 0) {
        if (write(oom, "1000", 4) < 0) {}
        close(oom);
      }
    }
    close(pfd[1]);
    for (const Snap &sn : g_snaps) close(sn.fd);   // (the other checkpoints see the end of input)
    const int null = open("/dev/null", O_RDONLY);
    if (null >= 0) {
      dup2(null, 0);
      close(null);
    }
    checkpoint(r, pfd[0]);
  }
  close(pfd[0]);
  if (pid < 0) {
    close(pfd[1]);
    say("error - fork: %s", strerror(errno));
    return;
  }
  g_snaps.push_back({r.frames, pfd[1]});
  say("snap %llu", (unsigned long long)r.frames);
}

static void command(const std::string &line) {
  char id[128];
  unsigned long mask = 0;
  unsigned long long frame = 0;
  int at = 0;
  if (sscanf(line.c_str(), "branch %127s %lu %llu %n", id, &mask, &frame, &at) != 3 || at <= 0
      || (size_t)at >= line.size()) {
    say("error - bad command");
    return;
  }
  const std::string path = line.substr((size_t)at);
  const std::string go = "go " + std::string(id) + " " + std::to_string(mask) + " " + path + "\n";
  // The last checkpoint at or before the frame; one whose process is gone
  // (its pipe refuses the write) is dropped and the one before it tried.
  for (;;) {
    size_t best = g_snaps.size();
    for (size_t i = 0; i < g_snaps.size(); i++)
      if (g_snaps[i].frame <= frame) best = i;
    if (best == g_snaps.size()) {
      say("error %s no checkpoint", id);
      return;
    }
    if (write_all(g_snaps[best].fd, go.data(), go.size())) return;
    close(g_snaps[best].fd);
    g_snaps.erase(g_snaps.begin() + (long)best);
  }
}

// The commands in on stdin (waiting up to timeout ms); false at its end.
static bool commands(int timeout) {
  struct pollfd pfd = {0, POLLIN, 0};
  for (;;) {
    const int n = poll(&pfd, 1, timeout);
    if (n < 0 && errno == EINTR) continue;
    if (n <= 0) return true;
    char buf[4096];
    const ssize_t k = read(0, buf, sizeof buf);
    if (k < 0 && errno == EINTR) continue;
    if (k <= 0) return false;
    g_pending.append(buf, (size_t)k);
    size_t nl;
    while ((nl = g_pending.find('\n')) != std::string::npos) {
      const std::string line = g_pending.substr(0, nl);
      g_pending.erase(0, nl + 1);
      if (!line.empty()) command(line);
    }
    timeout = 0;
  }
}

static int run(const char *file, int subsong, long rate, double max_secs, int nice_by) {
  signal(SIGPIPE, SIG_IGN);
  signal(SIGCHLD, SIG_IGN);              // (checkpoints and branches reap themselves)
  {
    // (a pipe to each checkpoint: up to the hard limit of open files)
    struct rlimit rl;
    if (getrlimit(RLIMIT_NOFILE, &rl) == 0 && rl.rlim_cur < rl.rlim_max) {
      rlim_t want = rl.rlim_max;
#ifdef OPEN_MAX
      if (want > OPEN_MAX) want = OPEN_MAX;
#endif
      if (want > rl.rlim_cur) {
        rl.rlim_cur = want;
        setrlimit(RLIMIT_NOFILE, &rl);
      }
    }
  }
  if (nice_by > 0) {
    errno = 0;
    if (::nice(nice_by) == -1 && errno != 0) {}
  }
  CAdPlugDatabase db;
  load_databases(db);
  TapOpl opl((int)rate, 0x3FFFF, false);
  CPlayer *p = CAdPlug::factory(file, &opl);
  if (!p) {
    say("error - AdPlug can't read the tune");
    return 1;
  }
  if (subsong != -1) p->rewind(subsong);
  Play r = {&opl, p, rate, 0, true, 0, (uint64_t)(max_secs * rate),
            std::vector<short>(kBlock * 2), std::vector<short>(kHist * 2, 0), 0};
  say("ready %ld 2 18 %lu", rate, g_every);
  const uint64_t span = (uint64_t)g_every * (uint64_t)rate;
  uint64_t next = 0;
  bool more = true;
  while (g_open && more) {
    if (r.frames >= next) {
      take_checkpoint(r);
      while (next <= r.frames) next += span;
    }
    g_open = commands(0);
    if (!g_open) break;
    if (!block(r, -1, &more)) break;
  }
  if (g_open) {
    say("end %llu", (unsigned long long)r.frames);
    while (commands(-1)) {}
  }
  for (const Snap &sn : g_snaps) close(sn.fd);
  delete p;
  return 0;
}

}  // namespace serve

int main(int argc, char **argv) {
  int subsong = -1;
  long rate = 49716;
  uint32_t mask = 0x3FFFF;
  double max_secs = 3600;
  const char *wav_out = nullptr, *vu_out = nullptr, *raw_out = nullptr, *file = nullptr;
  const char *notes_out = nullptr;
  bool serve_mode = false, have_t = false;
  int nice_by = 0;

  for (int i = 1; i < argc; i++) {
    std::string a = argv[i];
    auto need = [&](const char *opt) -> const char * {
      if (i + 1 >= argc) { fprintf(stderr, "oplvoices: %s needs a value\n", opt); usage(); exit(2); }
      return argv[++i];
    };
    if (a == "--version") { printf("oplvoices %s (%s)\n", OPLVOICES_VERSION, CAdPlug::get_version().c_str()); return 0; }
    else if (a == "-s") subsong = atoi(need("-s"));
    else if (a == "-r") rate = atol(need("-r"));
    else if (a == "-m") mask = (uint32_t)strtoul(need("-m"), nullptr, 0) & 0x3FFFF;
    else if (a == "-t") { max_secs = atof(need("-t")); have_t = true; }
    else if (a == "--serve") serve_mode = true;
    else if (a.compare(0, 8, "--every=") == 0) serve::g_every = strtoul(a.c_str() + 8, nullptr, 10);
    else if (a.compare(0, 8, "--align=") == 0) serve::g_align = strtoul(a.c_str() + 8, nullptr, 10);
    else if (a.compare(0, 7, "--nice=") == 0) nice_by = atoi(a.c_str() + 7);
    else if (a == "-w") wav_out = need("-w");
    else if (a == "-v") vu_out = need("-v");
    else if (a == "-c") raw_out = need("-c");
    else if (a == "-n") notes_out = need("-n");
    else if (!a.empty() && a[0] == '-' && a != "-") { fprintf(stderr, "oplvoices: unknown option %s\n", a.c_str()); usage(); return 2; }
    else if (!file) file = argv[i];
    else { usage(); return 2; }
  }
  if (serve_mode) {
    if (!file || rate < 8000 || rate > 192000 || !have_t || !(max_secs > 0) || max_secs > 86400
        || serve::g_every < 1 || serve::g_every > 3600 || serve::g_align < 1
        || serve::g_align > serve::kHist || nice_by < 0 || nice_by > 19
        || wav_out || vu_out || raw_out || notes_out || mask != 0x3FFFF) {
      usage();
      return 2;
    }
    return serve::run(file, subsong, rate, max_secs, nice_by);
  }
  if (!file || rate < 8000 || rate > 192000 || !(max_secs > 0)
      || (!wav_out && !vu_out && !raw_out && !notes_out)) {
    usage();
    return 2;
  }

  CAdPlugDatabase db;
  load_databases(db);
  const bool taps = vu_out || raw_out;
  TapOpl opl((int)rate, mask, taps);
  FILE *nf = nullptr;
  if (notes_out) {
    // (before the player is made: a player writes registers as it loads)
    nf = fopen(notes_out, "w");
    if (!nf) { fprintf(stderr, "oplvoices: can't write %s: %s\n", notes_out, strerror(errno)); return 1; }
    fprintf(nf, "opl %ld\n", rate);
    opl.set_log(nf);
  }
  CPlayer *p = CAdPlug::factory(file, &opl);
  if (!p) { fprintf(stderr, "oplvoices: AdPlug can't read %s\n", file); return 1; }
  if (subsong != -1) p->rewind(subsong);

  FILE *wf = nullptr, *rf = nullptr;
  // Results go to standard output unless the audio does.
  FILE *info = ((wav_out && strcmp(wav_out, "-") == 0) || (raw_out && strcmp(raw_out, "-") == 0))
               ? stderr : stdout;
  bool wav_seekable = false;
  if (wav_out) {
    wf = strcmp(wav_out, "-") == 0 ? stdout : fopen(wav_out, "wb");
    if (!wf) { fprintf(stderr, "oplvoices: can't write %s: %s\n", wav_out, strerror(errno)); return 1; }
    wav_seekable = wf != stdout && fseek(wf, 0, SEEK_CUR) == 0;
    wav_header(wf, (int)rate, wav_seekable ? 0 : 0xFFFFFFFFu);
  }
  if (raw_out) {
    rf = strcmp(raw_out, "-") == 0 ? stdout : fopen(raw_out, "wb");
    if (!rf) { fprintf(stderr, "oplvoices: can't write %s: %s\n", raw_out, strerror(errno)); return 1; }
  }

  // adplay's EmuPlayer::frame(), one 512-sample block per call.
  std::vector<short> block(kBlock * 2);
  long minicnt = 0;
  bool playing = true;
  uint64_t frames_out = 0;
  const uint64_t max_frames = (uint64_t)(max_secs * rate);
  // -v: the window peaks of every channel (window w = frames [w*rate/30, (w+1)*rate/30)).
  std::vector<std::vector<uint16_t>> win(kChannels);
  uint64_t win_start = 0, win_end = (uint64_t)rate / kVuRate;
  int win_peak[kChannels] = {0};
  double sumL[kChannels] = {0}, sumR[kChannels] = {0};
  uint64_t w_index = 0;
  bool ok = true;

  do {
    long towrite = kBlock;
    short *pos = block.data();
    size_t tap0 = 0;
    opl.tap.clear();
    opl.tap_pk.clear();
    while (towrite > 0) {
      while (minicnt < 0) {
        minicnt += rate;
        playing = p->update();
      }
      long i = std::min(towrite, (long)(minicnt / p->getrefresh() + 4) & ~3L);
      opl.update(pos, (int)i);
      pos += i * 2;
      towrite -= i;
      minicnt -= (long)(p->getrefresh() * i);
    }
    if (wf) {
      le16(block.data(), block.size());
      if (fwrite(block.data(), sizeof(short), block.size(), wf) != block.size()) ok = false;
    }
    if (taps) {
      const std::vector<int16_t> &t = opl.tap;
      const size_t n = t.size() / kChannels;
      if (rf) {
        std::vector<int16_t> out(t);
        le16(out.data(), out.size());
        if (fwrite(out.data(), sizeof(int16_t), out.size(), rf) != out.size()) ok = false;
      }
      if (vu_out) {
        for (size_t s = 0; s < n; s++) {
          const uint64_t f = frames_out + s;
          while (f >= win_end) {
            for (int c = 0; c < kChannels; c++) { win[c].push_back((uint16_t)win_peak[c]); win_peak[c] = 0; }
            w_index++;
            win_start = win_end;
            win_end = (uint64_t)((w_index + 1) * (uint64_t)rate / kVuRate);
          }
          for (int c = 0; c < kChannels; c++) {
            int a = opl.tap_pk[tap0 + s * kChannels + c];
            if (a > win_peak[c]) win_peak[c] = a;
          }
        }
      }
      (void)win_start;
    }
    frames_out += kBlock;
    if (!ok) break;
  } while (playing && frames_out < max_frames);

  if (nf) {
    opl.set_log(nullptr);
    fprintf(nf, "end %llu\n", (unsigned long long)frames_out);
    if (ferror(nf)) ok = false;
    if (fclose(nf) != 0) ok = false;
  }

  if (vu_out) {
    // The last, partial window counts.
    bool partial = false;
    for (int c = 0; c < kChannels; c++) if (win_peak[c]) partial = true;
    if (partial || frames_out > win_start) {
      for (int c = 0; c < kChannels; c++) win[c].push_back((uint16_t)win_peak[c]);
    }
    for (int c = 0; c < kChannels; c++) { sumL[c] = opl.sumL[c]; sumR[c] = opl.sumR[c]; }
    std::vector<int> used;
    int top = 0;
    for (int c = 0; c < kChannels; c++) {
      if (!opl.sounded[c]) continue;
      used.push_back(c);
      for (uint16_t v : win[c]) top = std::max(top, (int)v);
    }
    std::vector<uint8_t> vu;
    const char *magic = "VUMR";
    const size_t frames = win.empty() ? 0 : win[0].size();
    if (used.empty() || top <= 0) {
      fprintf(stderr, "oplvoices: the tune made no sound\n");
      ok = false;
    } else {
      vu.insert(vu.end(), magic, magic + 4);
      vu.push_back(1);                              // version
      vu.push_back((uint8_t)used.size());           // channels
      vu.push_back(1);                              // flags: names follow the levels
      vu.push_back(0);
      put32(vu, kVuRate);
      put32(vu, (uint32_t)frames);
      for (int c : used) {
        const double L = sumL[c], R = sumR[c];
        vu.push_back(L + R == 0 ? 0 : L > R * 1.5 ? 1 : R > L * 1.5 ? 2 : 0);
      }
      for (size_t f = 0; f < frames; f++) {
        for (int c : used) vu.push_back((uint8_t)std::min(255L, (long)win[c][f] * 255 / top));
      }
      static const char *drums[3] = {"BD", "SD/HH", "TOM/CY"};
      for (int c : used) {
        std::string name = "OPL " + std::to_string(c + 1);
        if (c >= 6 && c <= 8 && opl.rhythm_used[c - 6]) name += std::string(" ") + drums[c - 6];
        vu.push_back((uint8_t)name.size());
        vu.insert(vu.end(), name.begin(), name.end());
      }
      std::string tmp = std::string(vu_out) + ".tmp";
      FILE *vf = fopen(tmp.c_str(), "wb");
      if (!vf || fwrite(vu.data(), 1, vu.size(), vf) != vu.size() || fclose(vf) != 0
          || rename(tmp.c_str(), vu_out) != 0) {
        fprintf(stderr, "oplvoices: can't write %s: %s\n", vu_out, strerror(errno));
        ok = false;
      }
    }
    if (ok) {
      fprintf(info, "channels=");
      for (size_t k = 0; k < used.size(); k++) fprintf(info, "%s%d", k ? "," : "", used[k]);
      fprintf(info, "\n");
    }
  }
  if (wf) {
    if (wav_seekable && frames_out * 4 < 0xFFFFFFF0ull) {
      if (fseek(wf, 0, SEEK_SET) == 0) wav_header(wf, (int)rate, (uint32_t)(frames_out * 4));
    }
    if (wf != stdout && fclose(wf) != 0) ok = false;
    else if (wf == stdout) fflush(stdout);
  }
  if (rf && rf != stdout && fclose(rf) != 0) ok = false;
  fprintf(info, "frames=%llu\nseconds=%.3f\n", (unsigned long long)frames_out,
          (double)frames_out / rate);
  delete p;
  return ok ? 0 : 1;
}
