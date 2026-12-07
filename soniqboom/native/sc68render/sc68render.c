/* SPDX-FileCopyrightText: 2026 S.F. Cyris
 * SPDX-License-Identifier: AGPL-3.0-or-later
 *
 * sc68render — an Atari ST / Amiga .sc68 disk rendered by sc68 2.2.1's own
 * libraries (api68, io68, emu68, file68, unice68: GPL-2.0-or-later), with
 * what the sc68 command line player lacks: a voice mask and a log of the
 * YM-2149 register writes.  README.md says how and why.
 *
 *   sc68render FILE [--track=N] [--ym=MASK] [--paula=MASK] [--wav=OUT.wav]
 *              [--home=DIR] [--data=DIR]
 *   sc68render FILE [--track=N] --stems=PREFIX | --log=LOGFILE
 *   sc68render FILE --info
 *   sc68render --version
 *
 * Without --ym / --paula the PCM (on stdout, or in --wav's WAV) is the sc68
 * player's (`sc68 FILE --track=N`) byte for byte: the same library calls in
 * the same order, the same 512-sample blocks, the same end.
 */
#include <errno.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>
#include <signal.h>
#include <sys/wait.h>
#include <unistd.h>

#include <config68.h>
#include "api68/api68.h"
#include "emu68/struct68.h"
#include "io68/ym_io.h"
#include "io68/ymemul.h"
#include "io68/paula_io.h"
#include "io68/paulaemul.h"

#define SC68RENDER_VERSION "1.0"
#ifndef SC68_RELEASE
# define SC68_RELEASE "2.2.1"        /* (build.sh checks the archive's SHA-256) */
#endif
#define BLOCK 512                       /* samples a write: the sc68 player's */

static api68_t *sc68;

/* ── the log: the YM's register writes at their output sample ────────────── */

typedef struct { unsigned cycle; unsigned char reg, val; } wr_t;

static FILE *logfp;
static unsigned long long emitted;      /* samples given out so far */
static unsigned long call_id;           /* api68_process calls so far */
static unsigned long pass_call = (unsigned long)-1;
static long passes = -1;                /* emulation passes started */
static unsigned long long pass_at;      /* the current pass's first sample */
static unsigned long long pass_len;     /* the last whole pass's samples */
static unsigned cycleperpass;
static int loop_logged;                /* the "L" line written */
static wr_t *pend;                      /* the current pass's writes */
static size_t npend, cappend;

static memwfunc68_t ym_w[3];
static void (*ym_adjust)(cycle68_t);
static void (*paula_adjust)(cycle68_t);

static void flush_pass(unsigned long long len)
{
  size_t i;
  if (!logfp) {
    npend = 0;
    return;
  }
  for (i = 0; i < npend; i++) {
    unsigned long long at = pass_at;
    if (cycleperpass && len) {
      unsigned c = pend[i].cycle;
      if (c > cycleperpass) {
        c = cycleperpass;
      }
      at += (unsigned long long)c * len / cycleperpass;
    }
    fprintf(logfp, "W %llu %u %u\n", at, pend[i].reg, pend[i].val);
  }
  npend = 0;
}

static void new_pass(void)
{
  /* (every IO plugged hears it at a pass's start, and the music's init code
     runs one of its own in the call that starts the track: one a call) */
  if (pass_call == call_id) {
    return;
  }
  pass_call = call_id;
  if (passes >= 0 && emitted > pass_at) {
    pass_len = emitted - pass_at;
  }
  flush_pass(pass_len);
  passes++;
  pass_at = emitted;
  if (logfp) {
    fprintf(logfp, "P %ld %llu\n", passes, pass_at);
  }
}

static void ym_adjust_hook(cycle68_t c)
{
  new_pass();
  ym_adjust(c);
}

static void paula_adjust_hook(cycle68_t c)
{
  new_pass();
  paula_adjust(c);
}

static void log_write(unsigned reg, unsigned v, cycle68_t cycle)
{
  if (!logfp || reg >= 14) {             /* (R14 / R15: the ports, no sound) */
    return;
  }
  if (npend == cappend) {
    size_t n = cappend ? cappend * 2 : 4096;
    wr_t *p = realloc(pend, n * sizeof(*p));
    if (!p) {
      fprintf(stderr, "sc68render: out of memory\n");
      exit(1);
    }
    pend = p;
    cappend = n;
  }
  pend[npend].cycle = (unsigned)cycle;
  pend[npend].reg = (unsigned char)reg;
  pend[npend].val = (unsigned char)v;
  npend++;
}

/* (io68/ym_io.c's: a byte at an even address selects the register, at
   address+2 writes it; a word writes its high byte; a long two words) */
static void ym_wb(u32 addr, u32 v, cycle68_t cycle)
{
  if (addr & 2) {
    log_write(ym.ctrl, v & 0xFF, cycle);
  }
  ym_w[0](addr, v, cycle);
}

static void ym_ww(u32 addr, u32 v, cycle68_t cycle)
{
  if (addr & 2) {
    log_write(ym.ctrl, (v >> 8) & 0xFF, cycle);
  }
  ym_w[1](addr, v, cycle);
}

static void ym_wl(u32 addr, u32 v, cycle68_t cycle)
{
  ym_ww(addr, v >> 16, cycle);
  ym_ww(addr + 2, v, cycle);
}

/* ── the Paula mask: a voice left out hears volume 0 (AUDxVOL is
   write-only: the replay never reads it back) ─────────────────────────── */

static int paula_mask = 0xF;
static memwfunc68_t paula_w[3];

static void paula_mute(void)
{
  int i;
  for (i = 0; i < 4; i++) {
    if (!(paula_mask >> i & 1)) {
      paula[PAULA_VOICE(i) + 8] = 0;
      paula[PAULA_VOICE(i) + 9] = 0;
    }
  }
}

static void paula_wb(u32 a, u32 v, cycle68_t c) { paula_w[0](a, v, c); paula_mute(); }
static void paula_ww(u32 a, u32 v, cycle68_t c) { paula_w[1](a, v, c); paula_mute(); }
static void paula_wl(u32 a, u32 v, cycle68_t c) { paula_w[2](a, v, c); paula_mute(); }

/* ── the play ───────────────────────────────────────────────────────────── */

static void spool_error_message(void)
{
  const char *s;
  if (s = api68_error(), s) {
    fprintf(stderr, "Stacked Error Message:\n");
    do {
      fprintf(stderr, "%s\n", s);
    } while (s = api68_error(), s != NULL);
  }
}

/* (malloc and free in the types api68 asks for) */
static void *alloc68(unsigned int n) { return malloc(n); }
static void free68(void *p) { free(p); }

static const char *home_dir, *data_dir;  /* --home / --data */

static int open_disk(const char *fname, int track)
{
  api68_init_t init68;
  memset(&init68, 0, sizeof(init68));
  init68.alloc = alloc68;
  init68.free = free68;
  init68.user_path = home_dir;          /* (0: SC68_HOME, else ~/.sc68) */
  init68.shared_path = data_dir;        /* (0: SC68_DATA, else the built-in) */
  sc68 = api68_init(&init68);
  if (!sc68) {
    return -1;
  }
  if (api68_verify_file(fname) < 0) {
    return -1;
  }
  if (api68_load_file(sc68, fname)) {
    return -1;
  }
  if (track > 0 && api68_play(sc68, track)) {
    return -1;
  }
  return 0;
}

/* The track's replay rate → the 68000 cycles of a pass, as api68 counts them
   (apply_change_track). */
static unsigned cycles_of(unsigned frq)
{
  unsigned c;
  if (!frq) {
    frq = 50;
  }
  c = (frq == 50) ? 160256 : (8000000 / frq);
  return (c + 31) & ~31u;
}

/* Render the disk as the sc68 player does into ``put(block, bytes)``; 0, or
   -1 on an error (the player's own exit). */
typedef int (*put_t)(void *cookie, const unsigned char *buf, size_t n);

static int play(int all, put_t put, void *cookie)
{
  static u32 buffer[BLOCK];
  if (all) {
    api68_play(sc68, 1);
  }
  for (;;) {
    int i, code = 0, ended = 0;
    if (!logfp) {
      /* the player's call: 512 samples */
      code = api68_process(sc68, buffer, BLOCK);
      if (code == API68_MIX_ERROR) {
        return -1;
      }
      emitted += BLOCK;
    } else for (i = 0; i < BLOCK; i++) {
      /* --log: a sample a call, so that each emulation pass is seen at the
         sample it starts.  The passes and the PCM are the player's, but at
         the very end: a track's last pass is cut where its 512-sample block
         would have gone on (the log's PCM differs from the play's there) */
      int c;
      if (ended) {
        buffer[i] = 0;
        continue;
      }
      call_id++;
      c = api68_process(sc68, &buffer[i], 1);
      if (c == API68_MIX_ERROR) {
        return -1;
      }
      code |= c;
      emitted++;
      if ((c & API68_LOOP) && !loop_logged) {
        /* (the track's last pass: what follows is past its end) */
        fprintf(logfp, "L %ld\n", passes);
        loop_logged = 1;
      }
      if (c & API68_END) {
        ended = 1;
      }
    }
    if (put(cookie, (const unsigned char *)buffer, sizeof(buffer))) {
      return -1;
    }
    if ((code & API68_END) || (!all && (code & API68_LOOP))) {
      return 0;
    }
  }
}

static unsigned long long written;      /* bytes of PCM written */

static int put_file(void *cookie, const unsigned char *buf, size_t n)
{
  written += n;
  if (fwrite(buf, n, 1, (FILE *)cookie) != 1) {
    perror("sc68render");
    return -1;
  }
  return 0;
}

static void wav_header(FILE *f, unsigned rate, unsigned long long bytes)
{
  unsigned char h[44];
  unsigned v;
  if (bytes > 0xFFFFFFFFull - 36) {
    bytes = 0xFFFFFFFFull - 36;
  }
#define LE32(p, x) do { v = (unsigned)(x); (p)[0] = v; (p)[1] = v >> 8; \
                        (p)[2] = v >> 16; (p)[3] = v >> 24; } while (0)
#define LE16(p, x) do { v = (unsigned)(x); (p)[0] = v; (p)[1] = v >> 8; } while (0)
  memcpy(h, "RIFF", 4);
  LE32(h + 4, 36 + bytes);
  memcpy(h + 8, "WAVEfmt ", 8);
  LE32(h + 16, 16);
  LE16(h + 20, 1);
  LE16(h + 22, 2);
  LE32(h + 24, rate);
  LE32(h + 28, rate * 4);
  LE16(h + 32, 4);
  LE16(h + 34, 16);
  memcpy(h + 36, "data", 4);
  LE32(h + 40, bytes);
  fwrite(h, 1, sizeof(h), f);
}

static int info(void)
{
  api68_music_info_t mi;
  int t, n = api68_tracks(sc68);
  if (api68_music_info(sc68, &mi, 0, 0)) {
    return -1;
  }
  printf("tracks=%d\n", n);
  for (t = 1; t <= n; t++) {
    if (api68_music_info(sc68, &mi, t, 0)) {
      return -1;
    }
    printf("track=%d ym=%u ste=%u amiga=%u rate=%u time_ms=%u replay=%s\n", t, mi.hw.ym,
           mi.hw.ste, mi.hw.amiga, mi.rate, mi.time_ms, mi.replay ? mi.replay : "");
  }
  return 0;
}

static int int_param(const char *a, const char *what, int *res)
{
  size_t len = strlen(what);
  char *end;
  long v;
  if (strncmp(a, what, len) != 0) {
    return 0;
  }
  v = strtol(a + len, &end, 10);
  if (end == a + len || *end || v < 0 || v > 0xFFFF) {
    fprintf(stderr, "sc68render: bad value in \"%s\"\n", a);
    exit(2);
  }
  *res = (int)v;
  return 1;
}

static int usage(void)
{
  puts("sc68render " SC68RENDER_VERSION " (sc68 " SC68_RELEASE ")\n"
       "usage: sc68render FILE [options]   (the sc68 player's raw PCM on stdout)\n"
       "  --track=N      track to play (1..; 0: every track, one after another)\n"
       "  --ym=MASK      YM-2149 voices heard: 1 A, 2 B, 4 C (default 7)\n"
       "  --paula=MASK   Amiga Paula voices heard: 1, 2, 4, 8 (default 15)\n"
       "  --stems=PREFIX the voices, adding up to the play: PREFIX.A.wav .B .C (and\n"
       "                 .DMA for an STE track), PREFIX.1.wav … .4 for an Amiga track\n"
       "                 (no --log, --wav, --info, --ym, --paula beside it)\n"
       "  --log=FILE     the YM's register writes: \"W sample register value\",\n"
       "                 \"P pass sample\" where each emulation pass starts and\n"
       "                 \"L pass\": the track's last pass\n"
       "  --wav=FILE     a WAV file (16-bit stereo) instead of the PCM on stdout\n"
       "  --home=DIR     sc68's user folder (its config.txt): as SC68_HOME\n"
       "  --data=DIR     sc68's shared folder (Replay/): as SC68_DATA\n"
       "  --info         the disk's tracks and their hardware\n"
       "  --version      sc68render X (sc68 Y)");
  return 2;
}

/* Install the hooks (they only listen, but for the Paula mask: the IO
   functions they wrap do as before). */
static void hook(void)
{
  ym_w[0] = ym_io.Wfunc[0]; ym_w[1] = ym_io.Wfunc[1]; ym_w[2] = ym_io.Wfunc[2];
  ym_io.Wfunc[0] = ym_wb; ym_io.Wfunc[1] = ym_ww; ym_io.Wfunc[2] = ym_wl;
  ym_adjust = ym_io.adjust_cycle; ym_io.adjust_cycle = ym_adjust_hook;
  paula_adjust = paula_io.adjust_cycle; paula_io.adjust_cycle = paula_adjust_hook;
  if (paula_mask != 15) {
    paula_w[0] = paula_io.Wfunc[0]; paula_w[1] = paula_io.Wfunc[1];
    paula_w[2] = paula_io.Wfunc[2];
    paula_io.Wfunc[0] = paula_wb; paula_io.Wfunc[1] = paula_ww; paula_io.Wfunc[2] = paula_wl;
  }
}

/* ── --stems: the voices, adding up to the play ─────────────────────────── */

/* A child renders the play with the voices of ``mask`` alone into ``fd``
   (the libraries hold one play: a fresh process for each). */
static pid_t spawn_subset(const char *fname, int track, int amiga, int mask, FILE **in)
{
  int fd[2];
  pid_t pid;
  if (pipe(fd)) {
    return -1;
  }
  fflush(NULL);
  pid = fork();
  if (pid < 0) {
    close(fd[0]);
    close(fd[1]);
    return -1;
  }
  if (pid == 0) {
    FILE *w;
    close(fd[0]);
    w = fdopen(fd[1], "wb");
    if (amiga) {
      paula_mask = mask;
    } else {
      YM_set_activeVoices(mask);
    }
    hook();
    if (!w || open_disk(fname, track) || play(track == 0, put_file, w) < 0 || fclose(w)) {
      _exit(1);
    }
    _exit(0);
  }
  close(fd[1]);
  *in = fdopen(fd[0], "rb");
  if (!*in) {
    close(fd[0]);
    kill(pid, SIGKILL);
    waitpid(pid, NULL, 0);
    return -1;
  }
  return pid;
}

static short clamp16(long v)
{
  return (short)(v < -32768 ? -32768 : v > 32767 ? 32767 : v);
}

/* ``prefix``.A.wav, .B.wav, .C.wav (+ .DMA.wav for an STE track) of a YM
   track, ``prefix``.1.wav … .4.wav of an Amiga one: the voices, each a 16-bit
   stereo WAV as long as the play, that add up to it.
   * Paula mixes its four voices linearly: a voice is the play with it alone
     heard (--paula).
   * The YM-2149's three voices are mixed by a measured, non-linear table
     (ym_fixed_vol.h: three voices at full volume are 65535, one alone
     36754), so a voice alone isn't its part of the mix.  A voice is its
     Shapley share of the play instead: the mean, over the orders the three
     can come in, of what the play gains when it joins the voices before it —
     from the plays of the 8 subsets of voices (--ym).  The three add up to
     the play less the subset of none: the STE's DMA sound (.DMA.wav), or
     silence.  Each is rounded to 16 bits: the four add up to the play to
     within 2 of 32768. */
static int stems(const char *fname, int track, int amiga, int ste, const char *prefix,
                 unsigned rate)
{
  enum { MAXS = 8 };
  FILE *in[MAXS] = {0}, *out[4] = {0};
  pid_t pid[MAXS];
  int nsub = amiga ? 4 : 8, nout = amiga ? 4 : (ste ? 4 : 3), i, k, rc = -1;
  static const char *ym_names[4] = {"A", "B", "C", "DMA"};
  static const char *pl_names[4] = {"1", "2", "3", "4"};
  static unsigned char buf[MAXS][BLOCK * 4];
  unsigned long long bytes = 0;
  size_t plen = strlen(prefix) + 16;
  char *path = malloc(plen);

  for (i = 0; i < MAXS; i++) {
    pid[i] = -1;
  }
  if (!path) {
    return -1;
  }
  for (i = 0; i < nsub; i++) {
    pid[i] = spawn_subset(fname, track, amiga, amiga ? 1 << i : i, &in[i]);
    if (pid[i] < 0) {
      perror("sc68render");
      goto out;
    }
  }
  for (k = 0; k < nout; k++) {
    snprintf(path, plen, "%s.%s.wav", prefix, amiga ? pl_names[k] : ym_names[k]);
    out[k] = fopen(path, "wb");
    if (!out[k]) {
      perror(path);
      goto out;
    }
    wav_header(out[k], rate, 0);
  }
  for (;;) {
    size_t got = fread(buf[0], 1, sizeof(buf[0]), in[0]);
    short res[4][BLOCK * 2];
    int j;
    if (got == 0) {
      break;
    }
    for (i = 1; i < nsub; i++) {
      if (fread(buf[i], 1, got, in[i]) != got) {
        fprintf(stderr, "sc68render: the plays of the voices differ in length\n");
        goto out;
      }
    }
    for (j = 0; j < (int)(got / 2); j++) {
      long r[MAXS];
      for (i = 0; i < nsub; i++) {
        short v;
        memcpy(&v, buf[i] + 2 * j, 2);
        r[i] = v;
      }
      if (amiga) {
        for (k = 0; k < 4; k++) {
          res[k][j] = (short)r[k];
        }
      } else {
        /* (6 × the share: 2 alone, 1 + 1 joining one other, 2 joining both) */
        long a = 2 * (r[1] - r[0]) + (r[3] - r[2]) + (r[5] - r[4]) + 2 * (r[7] - r[6]);
        long b = 2 * (r[2] - r[0]) + (r[3] - r[1]) + (r[6] - r[4]) + 2 * (r[7] - r[5]);
        long c = 2 * (r[4] - r[0]) + (r[5] - r[1]) + (r[6] - r[2]) + 2 * (r[7] - r[3]);
        long q[3];
        q[0] = a; q[1] = b; q[2] = c;
        for (k = 0; k < 3; k++) {
          long v = q[k];
          res[k][j] = clamp16(v >= 0 ? (v + 3) / 6 : -((-v + 3) / 6));
        }
        if (ste) {
          res[3][j] = (short)r[0];
        }
      }
    }
    for (k = 0; k < nout; k++) {
      if (fwrite(res[k], 1, got, out[k]) != got) {
        perror("sc68render");
        goto out;
      }
    }
    bytes += got;
  }
  for (i = 1; i < nsub; i++) {
    if (fgetc(in[i]) != EOF) {
      fprintf(stderr, "sc68render: the plays of the voices differ in length\n");
      goto out;
    }
  }
  rc = 0;
 out:
  for (i = 0; i < nsub; i++) {
    int status = 0;
    if (in[i]) {
      fclose(in[i]);
    }
    if (pid[i] > 0) {
      if (rc) {
        kill(pid[i], SIGKILL);
      }
      waitpid(pid[i], &status, 0);
      if (!WIFEXITED(status) || WEXITSTATUS(status)) {
        rc = -1;
      }
    }
  }
  for (k = 0; k < nout; k++) {
    if (!out[k]) {
      continue;
    }
    fflush(out[k]);
    if (fseek(out[k], 0, SEEK_SET) == 0) {
      wav_header(out[k], rate, bytes);
    }
    if (fclose(out[k])) {
      rc = -1;
    }
  }
  free(path);
  return rc;
}

int main(int na, char **a)
{
  int i, track = -1, ym_mask = 7, want_info = 0, err = 1;
  const char *fname = 0, *logname = 0, *wavname = 0, *stems_prefix = 0;
  FILE *out = stdout;
  api68_music_info_t mi;

  for (i = 1; i < na; i++) {
    if (!strcmp(a[i], "--version")) {
      printf("sc68render " SC68RENDER_VERSION " (sc68 " SC68_RELEASE ")\n");
      return 0;
    }
    if (!strcmp(a[i], "--help")) {
      return usage();
    }
  }
  for (i = 1; i < na; i++) {
    if (int_param(a[i], "--track=", &track) || int_param(a[i], "--ym=", &ym_mask)
        || int_param(a[i], "--paula=", &paula_mask)) {
      continue;
    } else if (!strcmp(a[i], "--info")) {
      want_info = 1;
    } else if (!strncmp(a[i], "--log=", 6)) {
      logname = a[i] + 6;
    } else if (!strncmp(a[i], "--wav=", 6)) {
      wavname = a[i] + 6;
    } else if (!strncmp(a[i], "--stems=", 8)) {
      stems_prefix = a[i] + 8;
    } else if (!strncmp(a[i], "--home=", 7)) {
      home_dir = a[i] + 7;
    } else if (!strncmp(a[i], "--data=", 7)) {
      data_dir = a[i] + 7;
    } else if (a[i][0] == '-' && a[i][1] == '-') {
      fprintf(stderr, "sc68render: unknown option \"%s\"\n", a[i]);
      return 2;
    } else if (fname) {
      fprintf(stderr, "sc68render: one file at a time (\"%s\")\n", a[i]);
      return 2;
    } else {
      fname = a[i];
    }
  }
  if (!fname) {
    return usage();
  }
  ym_mask &= 7;
  paula_mask &= 15;
  if (stems_prefix && (logname || wavname || want_info || ym_mask != 7 || paula_mask != 15)) {
    fprintf(stderr, "sc68render: --stems goes alone (no --log, --wav, --info, --ym, --paula)\n");
    return 2;
  }

  if (stems_prefix) {
    /* the track's hardware and the output rate, from a child too: this
       process keeps the libraries untouched for the plays' children */
    unsigned rate = 0;
    int amiga = 0, ym = 0, ste = 0, fd[2], status = 0;
    pid_t pid;
    FILE *r;
    if (pipe(fd)) {
      perror("sc68render");
      return 1;
    }
    fflush(NULL);
    pid = fork();
    if (pid < 0) {
      perror("sc68render");
      return 1;
    }
    if (pid == 0) {
      FILE *w;
      close(fd[0]);
      w = fdopen(fd[1], "w");
      if (!w || open_disk(fname, track) || api68_music_info(sc68, &mi, track > 0 ? track : -1, 0)) {
        spool_error_message();
        _exit(1);
      }
      fprintf(w, "%u %u %u %u\n", api68_sampling_rate(sc68, 0), mi.hw.ym, mi.hw.ste,
              mi.hw.amiga);
      _exit(fclose(w) ? 1 : 0);
    }
    close(fd[1]);
    r = fdopen(fd[0], "r");
    if (!r || fscanf(r, "%u %d %d %d", &rate, &ym, &ste, &amiga) != 4) {
      rate = 0;
    }
    if (r) {
      fclose(r);
    }
    waitpid(pid, &status, 0);
    if (!rate || !WIFEXITED(status) || WEXITSTATUS(status)) {
      return 1;
    }
    if (amiga && (ym || ste)) {
      fprintf(stderr, "sc68render: a track of both the Amiga's and the ST's sound\n");
      return 1;
    }
    return stems(fname, track, amiga, ste, stems_prefix, rate) ? 1 : 0;
  }

  YM_set_activeVoices(ym_mask);
  if (open_disk(fname, track)) {
    goto error;
  }
  if (want_info) {
    err = info() ? 1 : 0;
    goto end;
  }
  memset(&mi, 0, sizeof(mi));
  api68_music_info(sc68, &mi, track > 0 ? track : -1, 0);
  if (wavname) {
    out = fopen(wavname, "wb");
    if (!out) {
      perror(wavname);
      goto error;
    }
    wav_header(out, api68_sampling_rate(sc68, 0), 0);
  }
  if (logname) {
    logfp = fopen(logname, "w");
    if (!logfp) {
      perror(logname);
      goto error;
    }
    cycleperpass = cycles_of(mi.rate);
  }
  hook();
  if (play(track == 0, put_file, out) < 0) {
    goto error;
  }
  flush_pass(pass_len ? pass_len : (emitted - pass_at));
  if (logfp && fclose(logfp)) {
    perror(logname);
    goto error;
  }
  if (wavname) {
    fflush(out);
    if (fseek(out, 0, SEEK_SET) == 0) {
      wav_header(out, api68_sampling_rate(sc68, 0), written);
    }
    if (fclose(out)) {
      perror(wavname);
      goto error;
    }
  } else if (fflush(stdout)) {
    perror("sc68render");
    goto error;
  }
  err = 0;
  goto end;
 error:
  spool_error_message();
 end:
  api68_shutdown(sc68);
  return err ? 1 : 0;
}
