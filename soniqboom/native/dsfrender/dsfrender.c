/* SPDX-FileCopyrightText: 2026 S.F. Cyris
 * SPDX-License-Identifier: AGPL-3.0-or-later
 *
 * dsfrender — render a Sega Dreamcast / Naomi DSF rip (a `.dsf`, or a
 * `.minidsf` with the `.dsflib` libraries its `_lib` tags name) to a 16-bit
 * stereo 44.1 kHz WAV, with Highly Theoretical (the AICA sound chip and its
 * ARM7 CPU; GPL-3.0) and psflib (Christopher Snowhill, MIT).  Since 1.4 a
 * Sega Saturn SSF rip too (a `.ssf`, or a `.minissf` with its `.ssflib`
 * libraries): Highly Theoretical's SCSP sound chip and the 68000 CPU beside
 * it (C68K, Stephane Dallongeville's, GPL-2.0-or-later).  The file's PSF
 * version byte says which (0x12 Dreamcast, 0x11 Saturn).
 *
 *   dsfrender [-r rate] [-m max_seconds] [-f fade_ms] [-n KEYLOG] [-s DIR [-k max] [-D]]
 *             FILE OUT.wav
 *   dsfrender --version
 *
 * The rip plays for `max_seconds` (decimals allowed; at most 3600 — a value
 * at most a microsecond over is 3600) and fades out over its
 * last `fade_ms` milliseconds (a linear fade: frame k of an n-frame fade is
 * scaled by (n - k) / n).  Without -m it plays its `length` tag plus its
 * `fade` tag (PSF v1.4 times: ss, ss.ddd, mm:ss, h:mm:ss.ddd; a length over
 * an hour is no length; the fade is clamped to 60 s), and 180 s when it
 * states no length; without -f it fades over its `fade` tag (none when it has
 * none).  Each section is loaded into the 8 MB of sound RAM a Naomi board
 * has (a Saturn rip's: the 512 KB of the Saturn's sound RAM).  `rate` must
 * be 44100, the AICA's (and the SCSP's) own output rate.
 *
 * A library is looked up relative to FILE's folder: its path as written ("/"
 * or "\" separated), then its file name in any case, then a file of that
 * name beside FILE.  A ".." component or a leading separator in a library
 * path is not followed (only the file name beside FILE is then tried).
 *
 * The WAV is written as it renders (a 44-byte header first, its sizes patched
 * at the end), in 0.1-second blocks flushed as they are made, so a reader can
 * follow it.  Exit status 0 with audio written, 1 on a file it can't play (or
 * a write failure), 2 on usage.
 *
 * The AICA's 64 slots (the SCSP's 32) are handed out by the game's own
 * sound driver as it goes, so a slot is no voice; what a slot plays — a sample, by its start
 * address and format in sound RAM — is.  An "instrument" here is one such
 * sample, numbered from 0 in the order the tune first plays it.
 *
 * -n KEYLOG writes every key-on that starts a slot and every key-off of a
 * sounding slot (Highly Theoretical patched: patches/, README.md), a line
 * each after a "#" header line, at the output sample it happens at:
 *
 *   FRAME on SLOT SA PCMS LOOP LSA LEA OCT FNS TL DISDL DIPAN DSPLEVEL DSPCHAN INST
 *   FRAME off SLOT
 *
 * SA (6 hex digits) the sample's address, PCMS its format (0 16-bit, 1 8-bit,
 * 2 ADPCM; a Saturn rip's 0 or 1), LOOP 1 when it loops (a Saturn rip's: the
 * SCSP's loop mode, 0 none, 1 forward, 2 backward, 3 back and forth),
 * LSA / LEA the loop's start and end (samples), OCT (0..15, 8..15 below 0) and FNS (0..2047, as the register
 * holds its 11 bits) its pitch: it plays at 2^oct * ((fns ^ 1024) / 1024)
 * times 44100 samples a second — 2^oct * (1 + fns / 1024) for fns under
 * 1024 — and ADPCM at twice that for oct 2..7 (as Highly Theoretical plays
 * it); TL its attenuation (0.375 dB
 * steps), DISDL / DSPLEVEL its direct and effect send levels (0 off, 15 full,
 * 3 dB steps), DIPAN its pan (0..31), DSPCHAN the DSP input it sends to, INST
 * its instrument.  Then a line per instrument, "inst N SA PCMS PEAK" (PEAK
 * the largest sample in its -s file, -1 without -s), and last
 * "end FRAMES INSTRUMENTS RESIDUAL WORST": RESIDUAL is how far the
 * instruments' files added up are from the mix, the power of their
 * difference over the mix's in dB, WORST the same for the worst second
 * (against that second's mix, or the tune's mean second where it is
 * quieter); "-" without -s.  A log without its end line was cut off.
 *
 * -s DIR writes, besides OUT.wav (the mix, unchanged), each instrument's
 * slots alone as DIR/NNN.wav (NNN its number, from 000): their direct output
 * plus the DSP's output of their effect sends — the same DSP program, run
 * apart for each instrument with its own delay memory — scaled, clipped and
 * faded as the mix is, as long as the mix.  More than `max` instruments
 * (-k, 1..1000, default 256; 1000 with -n alone) is an error (exit 1).
 *
 * -D (with -s): the instruments' files are dry — their slots' direct output
 * alone, no DSP — and DIR/effects.wav is the mix minus all of them, sample by
 * sample (a sample past 16 bits clipped, and counted), so that they add up
 * to OUT.wav exactly.  RESIDUAL / WORST then measure the dry instruments
 * against the mix's own direct output (made in the same run), and a line
 * "effects CLIPPED PEAK" comes before the end line.
 *
 * None of these options changes the emulation or OUT.wav. */

#include <ctype.h>
#include <dirent.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/stat.h>

#include <sys/resource.h>

#include "psflib.h"
#include "sega.h"
#include "yam.h"

#ifndef DSFRENDER_VERSION
#define DSFRENDER_VERSION "1.4"
#endif
#ifndef HT_COMMIT
#define HT_COMMIT "unknown"
#endif
#ifndef PSFLIB_COMMIT
#define PSFLIB_COMMIT "unknown"
#endif

#define AICA_RATE 44100
#define SOUND_RAM_END 0x800000u     /* Naomi: 8 MB of AICA RAM */
#define SATURN_RAM_END 0x80000u     /* Saturn: 512 KB of SCSP RAM */
#define DEFAULT_SECONDS 180.0       /* a rip stating no length */
#define MAX_SECONDS 3600.0
#define MAX_FADE_SECONDS 60.0
#define OVER_MAX_SECONDS 1e-6       /* a -m / -f this far over the hour is the hour */
#define DEFAULT_MAX_INST 256
#define MAX_INST 1000

/* ── WAV ──────────────────────────────────────────────────────────────── */

static void put32(unsigned char *p, uint32_t v) {
  p[0] = v & 0xff; p[1] = (v >> 8) & 0xff; p[2] = (v >> 16) & 0xff; p[3] = (v >> 24) & 0xff;
}

static void put16(unsigned char *p, uint16_t v) {
  p[0] = v & 0xff; p[1] = (v >> 8) & 0xff;
}

static void wav_header(unsigned char *h, uint32_t rate, uint32_t data_bytes) {
  memcpy(h, "RIFF", 4);
  put32(h + 4, 36 + data_bytes);
  memcpy(h + 8, "WAVEfmt ", 8);
  put32(h + 16, 16);
  put16(h + 20, 1);              /* PCM */
  put16(h + 22, 2);              /* stereo */
  put32(h + 24, rate);
  put32(h + 28, rate * 4);       /* bytes per second */
  put16(h + 32, 4);              /* block align: 2 channels x 16 bits */
  put16(h + 34, 16);
  memcpy(h + 36, "data", 4);
  put32(h + 40, data_bytes);
}

/* ── Tags ─────────────────────────────────────────────────────────────── */

/* One ":"-separated field of a PSF time: a number (`whole`: a whole one),
   -1e300 when it isn't one. */
static double time_field(const char *s, size_t n, int whole) {
  char f[32];
  if (!n || n >= sizeof f) return -1e300;
  memcpy(f, s, n);
  f[n] = '\0';
  char *end;
  double x = whole ? (double)strtol(f, &end, 10) : strtod(f, &end);
  while (*end == ' ' || *end == '\t') end++;
  if (end == f || *end || !isfinite(x)) return -1e300;
  return x;
}

/* A PSF time ("ss", "ss.ddd", "mm:ss", "h:mm:ss.ddd") in seconds, its last
   three fields read (seconds, whole minutes, whole hours); -1 when it doesn't
   read as one.  Only its first line counts. */
static double psf_time(const char *v) {
  size_t end = strcspn(v, "\r\n");
  double secs = 0;
  for (int k = 0; k < 3; k++) {             /* seconds, then minutes, then hours */
    size_t start = end;
    while (start > 0 && v[start - 1] != ':') start--;
    double x = time_field(v + start, end - start, k > 0);
    if (x == -1e300) return -1;
    secs += k == 0 ? x : x * (k == 1 ? 60 : 3600);
    if (start == 0) break;
    end = start - 1;
  }
  return secs < 0 ? 0 : secs;
}

struct tags {
  const char *length, *fade;   /* the first `length` / `fade` of the tag block */
  char *store[2];
};

static int info_cb(void *ctx, const char *name, const char *value) {
  struct tags *t = ctx;
  /* (psflib merges a repeated tag into one value, a line per occurrence in
     file order: psf_time reads the first) */
  int i = !strcasecmp(name, "length") ? 0 : !strcasecmp(name, "fade") ? 1 : -1;
  if (i >= 0) {
    char *copy = strdup(value ? value : "");
    if (!copy) return -1;
    free(t->store[i]);
    t->store[i] = copy;
    if (i == 0) t->length = copy; else t->fade = copy;
  }
  return 0;
}

/* ── Files: FILE, then the libraries its tags name ────────────────────── */

struct loader {
  const char *file;       /* FILE as given */
  char *dir;              /* its folder, "" for the current one, else ending in "/" */
  int opened;             /* FILE itself was opened */
  void *sega;
  int sections;
  uint32_t ram_end;       /* the sound RAM's size: SOUND_RAM_END or SATURN_RAM_END */
};

static int regular_file(const char *p) {
  struct stat st;
  return stat(p, &st) == 0 && S_ISREG(st.st_mode);
}

static char *join(const char *a, const char *b, const char *c) {
  size_t n = strlen(a) + strlen(b) + strlen(c) + 1;
  char *s = malloc(n);
  if (s) snprintf(s, n, "%s%s%s", a, b, c);
  return s;
}

/* `dir` + `name` when that is a regular file, else `dir` + the first (in
   byte order) entry of `dir` equal to `name` ignoring case.  NULL when
   neither is there. */
static char *find_in(const char *dir, const char *name) {
  char *p = join(dir, "", name);
  if (!p) return NULL;
  if (regular_file(p)) return p;
  free(p);
  DIR *d = opendir(*dir ? dir : ".");
  if (!d) return NULL;
  char *best = NULL;
  struct dirent *e;
  while ((e = readdir(d)) != NULL) {
    if (strcasecmp(e->d_name, name) != 0) continue;
    char *q = join(dir, "", e->d_name);
    if (!q) continue;
    if (regular_file(q) && (!best || strcmp(q, best) < 0)) {
      free(best);
      best = q;
    } else {
      free(q);
    }
  }
  closedir(d);
  return best;
}

/* The file library `lib` (as its tag states it) names, under FILE's folder
   `dir` (see the header comment); NULL when there is none. */
static char *resolve_lib(const char *dir, const char *lib) {
  char *rel = strdup(lib);
  if (!rel) return NULL;
  for (char *c = rel; *c; c++)
    if (*c == '\\') *c = '/';
  char *start = rel;
  int rooted = *start == '/';
  while (*start == '/') start++;
  size_t n = strlen(start);
  while (n && start[n - 1] == '/') start[--n] = '\0';
  char *slash = strrchr(start, '/');
  const char *base = slash ? slash + 1 : start;
  char *found = NULL;
  if (!*base || !strcmp(base, ".") || !strcmp(base, "..")) {
    free(rel);
    return NULL;
  }
  if (slash && !rooted) {
    /* its folders as written — none of them ".." */
    int ok = 1;
    *slash = '\0';
    for (char *seg = start; ok && seg;) {
      char *next = strchr(seg, '/');
      if (next) *next = '\0';
      if (!strcmp(seg, "..")) ok = 0;
      if (next) *next = '/';
      seg = next ? next + 1 : NULL;
    }
    if (ok) {
      char *sub = join(dir, start, "/");
      if (sub) {
        found = find_in(sub, base);
        free(sub);
      }
    }
  }
  if (!found)
    found = find_in(dir, base);           /* the file of that name beside FILE */
  free(rel);
  return found;
}

static void *f_open(void *ctx, const char *p) {
  struct loader *L = ctx;
  if (!L->opened) {
    /* (the first open is FILE: psflib's base folder + its name) */
    L->opened = 1;
    return regular_file(L->file) ? fopen(L->file, "rb") : NULL;
  }
  size_t dl = strlen(L->dir);
  if (strncmp(p, L->dir, dl) != 0) return NULL;
  char *lib = resolve_lib(L->dir, p + dl);
  if (!lib) {
    fprintf(stderr, "dsfrender: can't open library %s: no such file in the rip's folder\n",
            p + dl);
    return NULL;
  }
  FILE *fh = fopen(lib, "rb");
  free(lib);
  return fh;
}

static size_t f_read(void *b, size_t s, size_t n, void *h) { return fread(b, s, n, (FILE *)h); }
static int f_seek(void *h, int64_t o, int w) { return fseeko((FILE *)h, (off_t)o, w) ? -1 : 0; }
static int f_close(void *h) { return fclose((FILE *)h) ? -1 : 0; }
static long f_tell(void *h) { return ftell((FILE *)h); }

/* A program section: a 4-byte little-endian load address, then its bytes —
   loaded into the sound RAM (8 MB; a Saturn's 512 KB), any part past its end
   left out.  A file without one (an empty program) loads nothing. */
static int load_cb(void *ctx, const uint8_t *exe, size_t n, const uint8_t *res, size_t rn) {
  struct loader *L = ctx;
  (void)res;
  (void)rn;
  if (n == 0) return 0;
  if (n <= 4) return -1;
  uint32_t start = (exe[0] | exe[1] << 8 | exe[2] << 16 | (uint32_t)exe[3] << 24)
                   & (L->ram_end - 1);
  size_t len = n - 4;
  if (len > L->ram_end - start) len = L->ram_end - start;
  uint8_t *sec = malloc(4 + len);
  if (!sec) return -1;
  put32(sec, start);
  memcpy(sec + 4, exe + 4, len);
  int r = len ? sega_upload_program(L->sega, sec, (uint32_t)(4 + len)) : 0;
  free(sec);
  L->sections++;
  return r ? -1 : 0;
}

/* ── Instruments: the key log and each one's own output (-n, -s) ──────── */

struct inst_file {
  FILE *fp;
  uint64_t written;          /* frames in it so far */
};

struct insts {
  FILE *log;                 /* -n */
  const char *dir;           /* -s */
  int max, n;                /* the most there may be, how many there are */
  uint32_t key[MAX_INST];    /* sample address | format << 24 */
  struct inst_file *files;   /* -s: one per instrument */
  uint64_t frames_total, fade_from, fade_frames;
  int failed, too_many;
  /* -s: the instruments added up, for the 0.1 s block being made (from frame
     `acc_from`, `acc_n` frames), against the mix */
  int32_t *acc;
  uint64_t acc_from;
  uint32_t acc_n;
  double residual, mix;      /* summed squares: (sum - mix), mix */
  double *win;               /* the same per second of the mix: [2 * s] residual, [2 * s + 1] mix */
  int peak[MAX_INST];        /* the largest sample of each one's file */
  /* -D: the instruments dry, against the mix's direct output (`drymix`, the
     block's); "Effects" = the mix minus the instruments, sample by sample */
  int dry;
  int16_t *drymix;
  FILE *fx;
  uint64_t fx_clipped;       /* its samples past 16 bits (clipped) */
  int fx_peak;
};

/* Sample s of output frame k, faded as the mix is (see main). */
static int16_t faded(const struct insts *I, int16_t s, uint64_t k) {
  if (k < I->fade_from) return s;
  double g = (double)(I->fade_frames - (k - I->fade_from)) / (double)I->fade_frames;
  return (int16_t)((double)s * g);
}

/* Instrument n's file, opened (its header first) when it isn't; NULL on a
   failure. */
static FILE *inst_fp(struct insts *I, int n) {
  struct inst_file *f = &I->files[n];
  if (f->fp || I->failed) return f->fp;
  size_t len = strlen(I->dir) + 16;
  char *name = malloc(len);
  if (!name) { I->failed = 1; return NULL; }
  snprintf(name, len, "%s/%03d.wav", I->dir, n);
  f->fp = fopen(name, "wb");
  if (!f->fp) {
    fprintf(stderr, "dsfrender: can't write %s\n", name);
    I->failed = 1;
  } else {
    unsigned char h[44];
    wav_header(h, AICA_RATE, 0);
    if (fwrite(h, 1, sizeof h, f->fp) != sizeof h) I->failed = 1;
  }
  free(name);
  return f->fp;
}

/* Instrument n's file up to frame `to` (not past the end) with silence. */
static void inst_pad(struct insts *I, int n, uint64_t to) {
  static const unsigned char zero[4 * 1024];
  struct inst_file *f = &I->files[n];
  FILE *fp = inst_fp(I, n);
  if (!fp) return;
  if (to > I->frames_total) to = I->frames_total;
  while (f->written < to) {
    uint64_t k = to - f->written;
    if (k > sizeof zero / 4) k = sizeof zero / 4;
    if (fwrite(zero, 4, (size_t)k, fp) != (size_t)k) { I->failed = 1; return; }
    f->written += k;
  }
}

static sint32 on_key(void *ctx, const struct yam_sb_key *k) {
  struct insts *I = ctx;
  if (!k->on) {
    if (I->log) fprintf(I->log, "%u off %u\n", (unsigned)k->frame, (unsigned)k->ch);
    return -1;
  }
  uint32_t key = (k->sa & 0x7fffffu) | (uint32_t)k->pcms << 24;
  int n = 0;
  while (n < I->n && I->key[n] != key) n++;
  if (n == I->n) {
    if (I->n >= I->max) {
      I->too_many = 1;
      n = -1;
    } else {
      I->key[I->n++] = key;
    }
  }
  if (I->log)
    fprintf(I->log, "%u on %u %06X %u %u %u %u %u %u %u %u %u %u %u %d\n", (unsigned)k->frame,
            (unsigned)k->ch, (unsigned)(k->sa & 0x7fffffu), (unsigned)k->pcms,
            (unsigned)k->looptype, (unsigned)(k->loopstart & 0xffffu),
            (unsigned)(k->loopend & 0xffffu), (unsigned)k->oct, (unsigned)k->fns,
            (unsigned)k->tl, (unsigned)k->disdl, (unsigned)k->dipan, (unsigned)k->dsplevel,
            (unsigned)k->dspchan, n);
  return n;
}

static void on_out(void *ctx, sint32 n, uint32 frame, const sint16 *buf, uint32 count) {
  struct insts *I = ctx;
  unsigned char le[4 * 256];
  if (n == -1 && I->drymix) {                /* (-D: the mix's direct output) */
    for (uint32_t i = 0; i < count; i++) {
      uint64_t k = (uint64_t)frame + i;
      if (k >= I->acc_from && k - I->acc_from < I->acc_n)
        for (int c = 0; c < 2; c++)
          I->drymix[2 * (k - I->acc_from) + c] = faded(I, buf[2 * i + c], k);
    }
    return;
  }
  if (I->failed || n < 0 || n >= I->n) return;
  inst_pad(I, n, frame);
  FILE *fp = I->files[n].fp;
  if (!fp || I->files[n].written != frame) return;   /* (past the end, or a failure) */
  uint64_t end = (uint64_t)frame + count;
  if (end > I->frames_total) end = I->frames_total;
  uint32_t i = 0;
  while (frame + (uint64_t)i < end) {
    uint32_t m = 0;
    for (; m < 256 && frame + (uint64_t)i < end; m++, i++)
      for (int c = 0; c < 2; c++) {
        uint64_t k = frame + (uint64_t)i;
        int16_t v = faded(I, buf[2 * i + c], k);
        put16(le + 4 * m + 2 * c, (uint16_t)v);
        if (abs(v) > I->peak[n]) I->peak[n] = abs(v);
        if (k >= I->acc_from && k - I->acc_from < I->acc_n)
          I->acc[2 * (k - I->acc_from) + c] += v;
      }
    if (fwrite(le, 4, m, fp) != m) { I->failed = 1; return; }
    I->files[n].written += m;
  }
}

/* Every instrument's file as long as the mix, its header's sizes set, closed. */
static void insts_finish(struct insts *I, uint64_t frames) {
  if (!I->files) return;
  if (frames < I->frames_total) I->frames_total = frames;
  for (int n = 0; n < I->n; n++) {
    inst_pad(I, n, I->frames_total);
    FILE *fp = I->files[n].fp;
    if (!fp) continue;
    unsigned char h[44];
    wav_header(h, AICA_RATE, (uint32_t)(I->files[n].written * 4));
    if (fseek(fp, 0, SEEK_SET) != 0 || fwrite(h, 1, sizeof h, fp) != sizeof h) I->failed = 1;
    if (fclose(fp) != 0) I->failed = 1;
    I->files[n].fp = NULL;
  }
}

/* ── Main ─────────────────────────────────────────────────────────────── */

static int usage(void) {
  fprintf(stderr, "usage: dsfrender [-r rate] [-m max_seconds] [-f fade_ms] [-n KEYLOG]"
                  " [-s DIR [-k max] [-D]] FILE OUT.wav\n");
  return 2;
}

int main(int argc, char **argv) {
  if (argc == 2 && strcmp(argv[1], "--version") == 0) {
    printf("dsfrender %s (Highly Theoretical %s, psflib %s)\n", DSFRENDER_VERSION,
           HT_COMMIT, PSFLIB_COMMIT);
    return 0;
  }
  long rate = AICA_RATE;
  double max_s = 0, fade_ms = 0;
  int have_m = 0, have_f = 0;
  const char *in = NULL, *out = NULL, *keylog = NULL, *stems = NULL;
  double max_inst = DEFAULT_MAX_INST;
  int have_k = 0;
  int dry = 0;
  for (int i = 1; i < argc; i++) {
    if (strcmp(argv[i], "-D") == 0) {
      dry = 1;
    } else if (argv[i][0] == '-' && argv[i][1] && i + 1 < argc && strchr("ns", argv[i][1])
        && argv[i][2] == '\0') {
      if (!*argv[i + 1]) return usage();
      if (argv[i][1] == 'n') keylog = argv[i + 1]; else stems = argv[i + 1];
      i++;
    } else if (argv[i][0] == '-' && argv[i][1] && i + 1 < argc && strchr("rmfk", argv[i][1])
        && argv[i][2] == '\0') {
      char *end;
      double v = strtod(argv[i + 1], &end);
      if (end == argv[i + 1] || *end || !isfinite(v)) return usage();
      switch (argv[i][1]) {
        case 'r': if (v != AICA_RATE) return usage(); break;
        case 'm': max_s = v; have_m = 1; break;
        case 'f': fade_ms = v; have_f = 1; break;
        case 'k': max_inst = v; have_k = 1; break;
      }
      i++;
    } else if (!in) {
      in = argv[i];
    } else if (!out) {
      out = argv[i];
    } else {
      return usage();
    }
  }
  if (have_m && max_s > MAX_SECONDS && max_s <= MAX_SECONDS + OVER_MAX_SECONDS)
    max_s = MAX_SECONDS;
  if (have_f && fade_ms > MAX_SECONDS * 1000 && fade_ms <= (MAX_SECONDS + OVER_MAX_SECONDS) * 1000)
    fade_ms = MAX_SECONDS * 1000;
  if (!in || !out || (have_m && (max_s <= 0 || max_s > MAX_SECONDS))
      || (have_f && (fade_ms < 0 || fade_ms > MAX_SECONDS * 1000))
      || (have_k && (!stems || max_inst != floor(max_inst) || max_inst < 1 || max_inst > MAX_INST))
      || (dry && !stems))
    return usage();

  if (sega_init()) {
    fprintf(stderr, "dsfrender: the sound core failed to start\n");
    return 1;
  }
  /* Its PSF version: 0x11 a Saturn rip, else (0x12) a Dreamcast one */
  int saturn = 0;
  {
    unsigned char head[4];
    FILE *probe = regular_file(in) ? fopen(in, "rb") : NULL;
    if (probe) {
      saturn = fread(head, 1, 4, probe) == 4 && !memcmp(head, "PSF\x11", 4);
      fclose(probe);
    }
  }
  struct loader L = {0};
  L.file = in;
  L.ram_end = saturn ? SATURN_RAM_END : SOUND_RAM_END;
  const char *slash = strrchr(in, '/');
  L.dir = slash ? strndup(in, (size_t)(slash - in + 1)) : strdup("");
  L.sega = malloc(sega_get_state_size(saturn ? 1 : 2));
  if (!L.dir || !L.sega) {
    fprintf(stderr, "dsfrender: out of memory\n");
    return 1;
  }
  /* 2: Dreamcast (AICA + ARM7), 1: Saturn (SCSP + 68000) */
  sega_clear_state(L.sega, saturn ? 1 : 2);
  sega_enable_dry(L.sega, 1);
  sega_enable_dsp(L.sega, 1);
  sega_enable_dsp_dynarec(L.sega, 0);

  struct tags t = {0};
  /* Only "/" separates FILE's folder ("\" is a file-name character here);
     a library path's "\" is handled by resolve_lib. */
  static const psf_file_callbacks cb = {"/", NULL, f_open, f_read, f_seek, f_close, f_tell};
  psf_file_callbacks cbs = cb;
  cbs.context = &L;
  int want = saturn ? 0x11 : 0x12;
  int v = psf_load(in, &cbs, (uint8_t)want, load_cb, &L, info_cb, &t, 0, NULL, NULL);
  if (v != want || L.sections == 0) {
    fprintf(stderr, "dsfrender: not a Dreamcast DSF or Saturn SSF this build can play: %s\n", in);
    return 1;
  }

  /* How long it plays, and its fade (see the header comment). */
  double length = t.length ? psf_time(t.length) : -1;
  int has_length = length > 0 && length <= MAX_SECONDS;
  double fade = t.fade ? psf_time(t.fade) : -1;
  if (!(fade > 0)) fade = 0;
  if (fade > MAX_FADE_SECONDS) fade = MAX_FADE_SECONDS;
  if (has_length && fade > MAX_SECONDS - length) fade = MAX_SECONDS - length;
  double total = have_m ? max_s : has_length ? length + fade : DEFAULT_SECONDS;
  double fade_s = have_f ? fade_ms / 1000.0 : fade;
  free(t.store[0]);
  free(t.store[1]);

  uint64_t frames_total = (uint64_t)nearbyint(total * (double)rate);
  uint64_t fade_frames = (uint64_t)nearbyint(fade_s * (double)rate);
  if (fade_frames > frames_total) fade_frames = frames_total;
  uint64_t fade_from = frames_total - fade_frames;

  static struct insts I;
  I.max = stems ? (int)max_inst : MAX_INST;
  I.dir = stems;
  I.frames_total = frames_total;
  I.fade_from = fade_from;
  I.fade_frames = fade_frames;
  if (keylog || stems) {
    if (keylog) {
      I.log = fopen(keylog, "w");
      if (!I.log) {
        fprintf(stderr, "dsfrender: can't write %s\n", keylog);
        return 1;
      }
      fprintf(I.log, "# dsfrender %s key log: FRAME on SLOT SA PCMS LOOP LSA LEA OCT FNS TL DISDL"
              " DIPAN DSPLEVEL DSPCHAN INST / FRAME off SLOT\n", DSFRENDER_VERSION);
    }
    if (stems) {
      I.files = calloc((size_t)I.max, sizeof *I.files);
      I.acc = malloc(sizeof(int32_t) * 2 * (AICA_RATE / 10));
      I.win = calloc(2 * (size_t)(frames_total / AICA_RATE + 1), sizeof(double));
      /* (a file open per instrument: room for them all) */
      struct rlimit rl;
      if (getrlimit(RLIMIT_NOFILE, &rl) == 0 && rl.rlim_cur != RLIM_INFINITY
          && rl.rlim_cur < (rlim_t)I.max + 32) {
        rl.rlim_cur = rl.rlim_max == RLIM_INFINITY || rl.rlim_max > (rlim_t)I.max + 32
                      ? (rlim_t)I.max + 32 : rl.rlim_max;
        setrlimit(RLIMIT_NOFILE, &rl);
      }
    }
    if (stems && dry) {
      size_t len = strlen(stems) + 16;
      char *name = malloc(len);
      I.dry = 1;
      I.drymix = malloc(sizeof(int16_t) * 2 * (AICA_RATE / 10));
      if (name) {
        snprintf(name, len, "%s/effects.wav", stems);
        I.fx = fopen(name, "wb");
        if (!I.fx) {
          fprintf(stderr, "dsfrender: can't write %s\n", name);
          free(name);
          return 1;
        }
        free(name);
        unsigned char fh[44];
        wav_header(fh, AICA_RATE, 0);
        if (fwrite(fh, 1, sizeof fh, I.fx) != sizeof fh) I.failed = 1;
      }
    }
    if ((stems && (!I.files || !I.acc || !I.win || (dry && (!I.drymix || !I.fx))))
        || yam_sb_hooks(on_key, stems ? on_out : NULL, &I, stems ? I.max : 0) != 0) {
      fprintf(stderr, "dsfrender: out of memory\n");
      return 1;
    }
    if (dry) yam_sb_dry(1);
  }

  FILE *fp = fopen(out, "wb");
  if (!fp) {
    fprintf(stderr, "dsfrender: can't write %s\n", out);
    return 1;
  }
  unsigned char h[44];
  wav_header(h, (uint32_t)rate, 0);
  int failed = fwrite(h, 1, sizeof h, fp) != sizeof h || fflush(fp) != 0;
  int emu_error = 0;

  const uint32_t block = (uint32_t)rate / 10;              /* 0.1 s */
  int16_t *buf = malloc(sizeof(int16_t) * 2 * block);
  unsigned char *le = malloc(4 * block);
  if (!buf || !le) {
    fprintf(stderr, "dsfrender: out of memory\n");
    failed = 1;
  }
  uint64_t frames = 0;
  while (!failed && frames < frames_total) {
    uint32_t want = frames_total - frames < block ? (uint32_t)(frames_total - frames) : block;
    uint32_t done = 0;
    if (I.acc) {
      I.acc_from = frames;
      I.acc_n = want;
      memset(I.acc, 0, sizeof(int32_t) * 2 * want);
      if (I.drymix) memset(I.drymix, 0, sizeof(int16_t) * 2 * want);
    }
    while (done < want) {
      uint32_t got = want - done;
      sint32 r = sega_execute(L.sega, 0x7fffffff, buf + 2 * done, &got);
      if (r < 0 || got == 0) {
        fprintf(stderr, "dsfrender: the emulation stopped at %.1f s (error %d)\n",
                (double)(frames + done) / rate, (int)r);
        emu_error = 1;
        break;
      }
      done += got;
    }
    for (uint32_t i = 0; i < done; i++) {
      uint64_t k = frames + i;
      for (int c = 0; c < 2; c++) {
        int16_t s = buf[2 * i + c];
        if (k >= fade_from) {
          /* frame k - fade_from of the fade: scaled by (n - j) / n */
          double g = (double)(fade_frames - (k - fade_from)) / (double)fade_frames;
          s = (int16_t)((double)s * g);
        }
        put16(le + 4 * i + 2 * c, (uint16_t)s);
        if (I.acc) {
          /* (-D: the dry instruments against the mix's direct output) */
          double ref = I.dry ? (double)I.drymix[2 * i + c] : (double)s;
          double d = (double)I.acc[2 * i + c] - ref;
          double *w = I.win + 2 * (k / AICA_RATE);
          I.residual += d * d;
          I.mix += ref * ref;
          w[0] += d * d;
          w[1] += ref * ref;
        }
        if (I.fx) {
          int32_t e = (int32_t)s - I.acc[2 * i + c];
          if (e > 32767 || e < -32768) {
            I.fx_clipped++;
            e = e > 0 ? 32767 : -32768;
          }
          if (abs(e) > I.fx_peak) I.fx_peak = abs(e);
          I.acc[2 * i + c] = e;                    /* (its sample, for the write below) */
        }
      }
    }
    if (I.fx && done) {
      unsigned char *fx = (unsigned char *)I.drymix;   /* (read: its bytes are free now) */
      for (uint32_t i = 0; i < 2 * done; i++)
        put16(fx + 2 * i, (uint16_t)(int16_t)I.acc[i]);
      if (fwrite(fx, 1, 4 * (size_t)done, I.fx) != 4 * (size_t)done) I.failed = 1;
    }
    if (done && (fwrite(le, 1, 4 * (size_t)done, fp) != 4 * (size_t)done || fflush(fp) != 0)) {
      failed = 1;                                 /* a full disk, a closed pipe */
      break;
    }
    frames += done;
    if (emu_error) break;
    if (I.too_many || I.failed) break;
  }

  uint64_t bytes = frames * 4;
  wav_header(h, (uint32_t)rate, (uint32_t)bytes);
  if (fseek(fp, 0, SEEK_SET) != 0 || fwrite(h, 1, sizeof h, fp) != sizeof h)
    failed = 1;
  if (fclose(fp) != 0)
    failed = 1;
  if (failed)
    fprintf(stderr, "dsfrender: can't write %s\n", out);
  insts_finish(&I, frames);
  if (I.fx) {
    unsigned char fh[44];
    wav_header(fh, AICA_RATE, (uint32_t)(frames * 4));
    if (fseek(I.fx, 0, SEEK_SET) != 0 || fwrite(fh, 1, sizeof fh, I.fx) != sizeof fh) I.failed = 1;
    if (fclose(I.fx) != 0) I.failed = 1;
  }
  if (I.too_many)
    fprintf(stderr, "dsfrender: more than %d instruments\n", I.max);
  if (I.log && !I.too_many) {
    /* each instrument (its peak: -1 without -s), then how the files add up to
       the mix (dB of their sum's difference from it; "-" without -s) */
    for (int n = 0; n < I.n; n++)
      fprintf(I.log, "inst %d %06X %u %d\n", n, (unsigned)(I.key[n] & 0x7fffffu),
              (unsigned)(I.key[n] >> 24), I.files ? I.peak[n] : -1);
    if (I.files && I.mix > 0) {
      /* the worst second: its difference against its own mix, or the tune's
         mean second where it is quieter */
      uint64_t secs = (frames + AICA_RATE - 1) / AICA_RATE;
      double mean = I.mix / (double)(secs ? secs : 1), worst = 0;
      for (uint64_t w = 0; w < secs; w++) {
        double floor_ = I.win[2 * w + 1] > mean ? I.win[2 * w + 1] : mean;
        if (I.win[2 * w] / floor_ > worst) worst = I.win[2 * w] / floor_;
      }
      if (I.fx)
        fprintf(I.log, "effects %llu %d\n", (unsigned long long)I.fx_clipped, I.fx_peak);
      fprintf(I.log, "end %llu %d %.2f %.2f\n", (unsigned long long)frames, I.n,
              I.residual > 0 ? 10 * log10(I.residual / I.mix) : -200.0,
              worst > 0 ? 10 * log10(worst) : -200.0);
    } else {
      fprintf(I.log, "end %llu %d - -\n", (unsigned long long)frames, I.n);
    }
  }
  if (I.log && fclose(I.log) != 0) {
    fprintf(stderr, "dsfrender: can't write %s\n", keylog);
    I.failed = 1;
  }
  if (I.too_many || I.failed) failed = 1;
  free(le);
  free(buf);
  free(I.acc);
  free(I.drymix);
  free(I.win);
  free(I.files);
  free(L.sega);
  free(L.dir);
  if (!failed && frames == 0) {
    fprintf(stderr, "dsfrender: nothing rendered (%g s)\n", total);
    return 1;
  }
  return failed || emu_error ? 1 : 0;
}
