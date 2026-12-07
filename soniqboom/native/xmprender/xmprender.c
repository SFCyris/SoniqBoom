/* SPDX-FileCopyrightText: 2026 S.F. Cyris
 * SPDX-License-Identifier: AGPL-3.0-or-later
 *
 * xmprender — render a module that libxmp (MIT) plays to a 16-bit stereo
 * WAV: the tracker formats no other SoniqBoom engine reads (Archimedes
 * Tracker, Coconizer, FlexTrax, Funktracker, Liquid Tracker, Megatracker)
 * and the packed Amiga modules of libxmp's ProWizard loaders.
 *
 *   xmprender [-s sequence] [-r rate] [-m max_seconds] [-f fade_ms] [-l loops]
 *             FILE OUT.wav
 *   xmprender -i [-s sequence] [-r rate] [-m max_seconds] [-f fade_ms]
 *             [-l loops] FILE
 *   xmprender [-k channel] [-g ROWS.txt] [same options] FILE [OUT.wav]
 *   xmprender --version
 *
 * The sequence (a subsong; default 0) plays until it has looped `loops` times
 * (default 1) — its end, for a module that doesn't loop — or for
 * `max_seconds` (default 1800), whose last `fade_ms` (default 8000) fade
 * out.  Mixing: libxmp's defaults (full stereo separation) with cubic-spline
 * interpolation.  The WAV is written as it renders (a 44-byte header first,
 * its sizes patched at the end), flushed after every libxmp frame, so a
 * reader can follow it.
 * -i plays the sequence the same way without writing it and prints
 * "seconds=", "sequences=", "channels=", "format=" (libxmp's name for the
 * format) and "title=" — the length is the one a render with the same
 * options has (the playback is deterministic).  Exit status 0 with audio
 * written (-i: with the sequence played), 1 on a file libxmp can't load, an
 * empty module, a sequence that plays nothing or a failed write (a partial
 * WAV may be left), 2 on usage.
 *
 * 1.1: -k CHANNEL (from 1) plays the module with every other channel muted
 * (libxmp's xmp_channel_mute; one the module itself mutes stays muted) — the
 * same render otherwise, the same length and fade, so the channels add up to
 * the full render.  -g ROWS.txt writes a log of the rows the play passes:
 * the output frame each row starts at and the events of its pattern row
 * (log_header / log_row); with no OUT.wav (and no -i) the module is played
 * for the log alone. */

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "xmp.h"

#ifndef XMPRENDER_VERSION
#define XMPRENDER_VERSION "1.1"
#endif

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

/* One line of text with no control characters (a title may hold any byte). */
static void print_clean(const char *key, const char *s) {
  printf("%s=", key);
  for (; s && *s; s++)
    putchar((unsigned char)*s < 0x20 || *s == 0x7f ? ' ' : *s);
  putchar('\n');
}

static int usage(void) {
  fprintf(stderr, "usage: xmprender [-s sequence] [-r rate] [-m max_seconds] [-f fade_ms] "
                  "[-l loops] FILE OUT.wav\n"
                  "       xmprender -i [same options] FILE\n"
                  "       xmprender -g ROWS.txt [-k channel] [same options] FILE [OUT.wav]\n"
                  "       xmprender --version\n");
  return 2;
}

struct opts { long seq, rate, max_s, fade_ms, loops; };

/* A name in the log: at most `max` bytes, no control characters, no blanks
 * at its ends ("-" where nothing is left). */
static void log_name(FILE *lg, const char *s, size_t max) {
  size_t n = 0, end = 0;
  char buf[256];
  for (; s && n < max && n < sizeof buf && s[n]; n++) {
    unsigned char c = (unsigned char)s[n];
    buf[n] = c < 0x20 || c == 0x7f ? ' ' : (char)c;
    if (buf[n] != ' ')
      end = n + 1;
  }
  size_t start = 0;
  while (start < end && buf[start] == ' ')
    start++;
  if (start == end)
    fputs("-", lg);
  else
    fwrite(buf + start, 1, end - start, lg);
}

/* The log's head (-c):
 *   xmprender-rows 1
 *   rate R / channels N / vol_base V (the volume column's full scale)
 *   ins I NAME          (every instrument, I from 1: the events' numbering) */
static void log_header(FILE *lg, const struct xmp_module_info *mi, const struct opts *o) {
  const struct xmp_module *mod = mi->mod;
  fprintf(lg, "xmprender-rows 1\nrate %ld\nchannels %d\nvol_base %d\n", o->rate, mod->chn,
          mi->vol_base);
  for (int i = 0; i < mod->ins; i++) {
    fprintf(lg, "ins %d ", i + 1);
    log_name(lg, mod->xxi[i].name, sizeof mod->xxi[i].name);
    fputc('\n', lg);
  }
}

/* A row the play enters (its first frame), at output frame `at`:
 *   row AT ORDER PATTERN ROW SPEED BPM
 *   ev CHANNEL NOTE INS VOL FXT FXP F2T F2P   (each channel whose event isn't
 *     empty — libxmp's xmp_event: NOTE 0 none, 1.. a key (49: ProTracker's
 *     C-1), 0x81 key off, 0x82 cut, 0x83 fade; INS from 1, 0 none; VOL the
 *     volume column + 1, 0 none) */
static void log_row(FILE *lg, const struct xmp_frame_info *fi, uint64_t at, int chn) {
  fprintf(lg, "row %llu %d %d %d %d %d\n", (unsigned long long)at, fi->pos, fi->pattern,
          fi->row, fi->speed, fi->bpm);
  for (int c = 0; c < chn && c < XMP_MAX_CHANNELS; c++) {
    const struct xmp_event *e = &fi->channel_info[c].event;
    if (e->note || e->ins || e->vol || e->fxt || e->fxp || e->f2t || e->f2p)
      fprintf(lg, "ev %d %d %d %d %d %d %d %d\n", c, e->note, e->ins, e->vol, e->fxt, e->fxp,
              e->f2t, e->f2p);
  }
}

/* Plays the sequence of `in` once with the options `o`: into `out` (NULL:
 * nowhere), with only channel `solo` heard (-1: every channel), the rows
 * into `lg` (NULL: no log), and with `info` -i's lines on stdout.  0 when
 * played (and written), 1 on a failure (its message on stderr). */
static int play(const char *in, const struct opts *o, const char *out, int info, int solo,
                FILE *lg) {
  xmp_context ctx = xmp_create_context();
  if (!ctx) {
    fprintf(stderr, "xmprender: out of memory\n");
    return 1;
  }
  if (xmp_load_module(ctx, (char *)in) != 0) {
    fprintf(stderr, "xmprender: not a module libxmp plays: %s\n", in);
    xmp_free_context(ctx);
    return 1;
  }
  struct xmp_module_info mi;
  xmp_get_module_info(ctx, &mi);
  long seq = o->seq, rate = o->rate;
  if (!mi.mod || mi.mod->len < 1 || mi.num_sequences < 1 || seq >= mi.num_sequences) {
    fprintf(stderr, "xmprender: %s: %s\n", in,
            seq > 0 && mi.mod && seq >= mi.num_sequences ? "no such sequence" : "an empty module");
    xmp_release_module(ctx);
    xmp_free_context(ctx);
    return 1;
  }
  if (xmp_start_player(ctx, (int)rate, 0) != 0) {
    fprintf(stderr, "xmprender: can't play %s\n", in);
    xmp_release_module(ctx);
    xmp_free_context(ctx);
    return 1;
  }
  xmp_set_player(ctx, XMP_PLAYER_INTERP, XMP_INTERP_SPLINE);
  if (seq > 0)
    xmp_set_position(ctx, mi.seq_data[seq].entry_point);
  if (solo >= mi.mod->chn) {
    fprintf(stderr, "xmprender: %s: no channel %d (the module has %d)\n", in, solo + 1,
            mi.mod->chn);
    xmp_end_player(ctx);
    xmp_release_module(ctx);
    xmp_free_context(ctx);
    return 1;
  }
  if (solo >= 0) {
    /* (a channel the module mutes stays muted: it is silent in the mix too) */
    for (int c = 0; c < mi.mod->chn; c++)
      if (c != solo)
        xmp_channel_mute(ctx, c, 1);
  }
  if (lg)
    log_header(lg, &mi, o);

  FILE *fp = out ? fopen(out, "wb") : NULL;
  int failed = 0;
  if (out && !fp) {
    fprintf(stderr, "xmprender: can't write %s\n", out);
    failed = 1;
  }
  unsigned char h[44];
  wav_header(h, (uint32_t)rate, 0);
  if (fp && (fwrite(h, 1, sizeof h, fp) != sizeof h || fflush(fp) != 0))
    failed = 1;

  uint64_t frames = 0, max_frames = (uint64_t)o->max_s * (uint64_t)rate;
  uint64_t fade_frames = (uint64_t)o->fade_ms * (uint64_t)rate / 1000;
  if (fade_frames > max_frames)
    fade_frames = max_frames;
  uint64_t fade_at = max_frames - fade_frames;
  unsigned char *le = NULL;
  size_t le_size = 0;
  struct xmp_frame_info fi;
  while (!failed && frames < max_frames) {
    if (xmp_play_frame(ctx) != 0)
      break;                                   /* the module ended */
    xmp_get_frame_info(ctx, &fi);
    if (fi.loop_count >= o->loops)
      break;
    if (lg && fi.frame == 0)
      log_row(lg, &fi, frames, mi.mod->chn);
    uint64_t n = (uint64_t)fi.buffer_size / 4;   /* stereo 16-bit frames */
    if (frames + n > max_frames)
      n = max_frames - frames;
    if (fp) {
      if (le_size < n * 4) {
        free(le);
        le_size = n * 4;
        le = malloc(le_size);
        if (!le) {
          fprintf(stderr, "xmprender: out of memory\n");
          failed = 1;
          break;
        }
      }
      const int16_t *s = (const int16_t *)fi.buffer;
      for (uint64_t k = 0; k < n; k++) {
        uint64_t at = frames + k;
        int32_t l = s[2 * k], r = s[2 * k + 1];
        if (at >= fade_at && fade_frames > 0) {
          /* (the faded part: linear, to silence at max_seconds) */
          double g = (double)(max_frames - at) / (double)fade_frames;
          l = (int32_t)(l * g);
          r = (int32_t)(r * g);
        }
        put16(le + 4 * k, (uint16_t)(int16_t)l);
        put16(le + 4 * k + 2, (uint16_t)(int16_t)r);
      }
      if (fwrite(le, 1, (size_t)(n * 4), fp) != (size_t)(n * 4) || fflush(fp) != 0) {
        failed = 1;                              /* a full disk, a closed pipe */
        break;
      }
    }
    frames += n;
  }
  if (!failed && frames == 0) {
    fprintf(stderr, "xmprender: %s: nothing to play\n", in);
    failed = 1;
  }
  if (lg)
    fprintf(lg, "end %llu\n", (unsigned long long)frames);

  if (info) {
    if (!failed) {
      printf("seconds=%.3f\n", (double)frames / (double)rate);
      printf("sequences=%d\n", mi.num_sequences);
      printf("channels=%d\n", mi.mod->chn);
      print_clean("format", mi.mod->type);
      print_clean("title", mi.mod->name);
    }
  } else if (fp) {
    uint64_t bytes = frames * 4;
    wav_header(h, (uint32_t)rate, (uint32_t)bytes);
    if (!failed && (fseek(fp, 0, SEEK_SET) != 0 || fwrite(h, 1, sizeof h, fp) != sizeof h))
      failed = 1;
    if (fclose(fp) != 0)
      failed = 1;
    if (failed)
      fprintf(stderr, "xmprender: can't write %s\n", out);
  }
  free(le);
  xmp_end_player(ctx);
  xmp_release_module(ctx);
  xmp_free_context(ctx);
  return failed ? 1 : 0;
}

int main(int argc, char **argv) {
  struct opts o = {0, 44100, 1800, 8000, 1};
  long solo = 0;
  if (argc == 2 && strcmp(argv[1], "--version") == 0) {
    printf("xmprender %s (libxmp %s)\n", XMPRENDER_VERSION, xmp_version);
    return 0;
  }
  const char *in = NULL, *out = NULL, *rows = NULL;
  int info = 0;
  for (int i = 1; i < argc; i++) {
    if (strcmp(argv[i], "-i") == 0) {
      info = 1;
    } else if (strcmp(argv[i], "-g") == 0 && i + 1 < argc && !rows) {
      rows = argv[++i];
    } else if (argv[i][0] == '-' && argv[i][1] && argv[i][2] == '\0' && i + 1 < argc
        && strchr("srmflk", argv[i][1])) {
      char *end;
      long v = strtol(argv[i + 1], &end, 10);
      if (*argv[i + 1] == '\0' || *end != '\0')
        return usage();
      switch (argv[i][1]) {
        case 's': o.seq = v; break;
        case 'r': o.rate = v; break;
        case 'm': o.max_s = v; break;
        case 'f': o.fade_ms = v; break;
        case 'l': o.loops = v; break;
        case 'k': solo = v; break;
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
  if (!in || (!info && !out && !rows) || (info && out) || o.seq < 0 || o.rate < 8000
      || o.rate > 48000 || o.max_s < 1 || o.max_s > 7200 || o.fade_ms < 0 || o.fade_ms > 60000
      || o.loops < 1 || o.loops > 16 || solo < 0 || solo > XMP_MAX_CHANNELS)
    return usage();
  FILE *lg = NULL;
  if (rows && !(lg = fopen(rows, "w"))) {
    fprintf(stderr, "xmprender: can't write %s\n", rows);
    return 1;
  }
  int failed = play(in, &o, out, info, (int)solo - 1, lg);
  if (lg && fclose(lg) != 0 && !failed) {
    fprintf(stderr, "xmprender: can't write %s\n", rows);
    failed = 1;
  }
  return failed;
}
