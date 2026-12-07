/* SPDX-FileCopyrightText: 2026 S.F. Cyris
 * SPDX-License-Identifier: AGPL-3.0-or-later
 *
 * kssrender — render one song of an MSX / Sega Master System KSS file
 * (KSCC, KSSX: PSG, SCC, OPLL, MSX-AUDIO, SN76489) to a 16-bit stereo WAV,
 * with libkss (Mitsutaka Okazaki, ISC; its emu* chip cores MIT, kmz80 public
 * domain) — or an MGSDRV song (.mgs), which libkss plays with the MGSDRV
 * driver (Ain./Gigamix; free, used unmodified).  Built against libkss with
 * only that one of its kss-drivers (build.sh): a KSS file carries its own
 * driver.
 *
 *   kssrender [-s song] [-r rate] [-m max_seconds] [-f fade_ms] [-l loops]
 *             [-q quality] [-M device:mask]... [-L frames] [-n LOG] FILE OUT.wav
 *   kssrender -i [same options] FILE
 *   kssrender --version
 *
 * The song plays until it has looped `loops` times (default 1) or stopped,
 * or for `max_seconds` (default 180) — then fades over `fade_ms` (default
 * 8000).  A song that falls silent for 3 s stops there.  The WAV is written as
 * it renders (a 44-byte header first, its sizes patched at the end), in
 * 0.1-second blocks flushed as they are made, so a reader can follow it.
 * -i plays the song the same way without writing it and prints
 * "seconds=<length>" — the length a render with the same options has (the
 * emulation is deterministic).  Exit status 0 with audio written (-i: with
 * the song played), 1 on a bad file, 2 on usage.
 *
 * For a song's voices one at a time (1.3):
 *   -M device:mask  mutes channels of a sound chip (libkss's
 *                   KSSPLAY_set_channel_mask; device psg, scc, opll or opl;
 *                   mask decimal or 0x hex, bit n mutes channel n — opll /
 *                   opl bits 9-13 the rhythm's HH, CYM, TOM, SD, BD, opl bit
 *                   14 its ADPCM) — or, as device:off, the
 *                   whole chip (KSSPLAY_set_device_mute).  The song plays as
 *                   before (the driver, its timing and its loops are the
 *                   same), only the muted voices aren't heard; each voice is
 *                   at its level in the full render.  With -M the 3-second
 *                   silence stop is off (a voice alone may rest for longer):
 *                   -L gives the length of the full render to stop at.
 *   -L frames       stops after at most this many frames.
 *   -n LOG          writes the sound chips' register writes, each at the
 *                   output frame it is heard from, as text: a first line
 *                   "# kssrender-log 1 rate=R cpu=HZ fmpac=0|1 ..." and
 *                   then "FRAME io PORT VALUE" for every write the song's
 *                   driver makes to a sound port (PSG A0/A1, OPLL 7C/7D and
 *                   F0/F1, MSX-AUDIO C0/C1, 1-bit DAC AA/AB, SN76489 7E/7F
 *                   and 06), and "FRAME scc REG VALUE" for every change of
 *                   the SCC's registers in emu2212's map (00-9F waveforms,
 *                   C0-C9 frequencies, D0-D4 volumes, E1 the channels
 *                   enabled — every one after a reset; read from emu2212's
 *                   SCC struct, its register copy doesn't show it —, E2
 *                   flags), the ports and the values in hex; last
 *                   "# end FRAMES", the frames played.  While it logs, the
 *                   song is rendered a frame per KSSPLAY_calc call: an
 *                   MGSDRV song's audio is the same as without -n (its
 *                   driver counts its loops); a KSS file's loops are found
 *                   by libkss's loop detector, which runs once a call, so
 *                   its fade may start elsewhere (the same on the files
 *                   tried at 44.1 kHz). */

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "kssplay.h"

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

static int usage(void) {
  fprintf(stderr, "usage: kssrender [-s song] [-r rate] [-m max_seconds] [-f fade_ms] "
                  "[-l loops] [-q quality] [-M device:mask]... [-L frames] [-n LOG] FILE OUT.wav\n"
                  "       kssrender -i [same options] FILE\n");
  return 2;
}

#ifndef KSSRENDER_VERSION
#define KSSRENDER_VERSION "1.3"   /* 1.1: write / allocation failures exit 1;
                                     1.2: -i, MGSDRV;
                                     1.3: -M (voice masks), -L, -n (register log) */
#endif

/* -n: the register log.  The I/O handler runs inside KSSPLAY_calc, as the
   Z80 driver writes; the render calls KSSPLAY_calc one frame at a time
   while logging, so `frame` is the frame the write is heard from. */
typedef struct {
  FILE *fp;
  uint64_t frame;
  uint8_t scc[256];               /* the SCC registers last logged */
} RegLog;

static void log_io(void *context, uint32_t a, uint32_t d) {
  RegLog *lg = (RegLog *)context;
  switch (a & 0xff) {
    case 0xA0: case 0xA1: case 0xAA: case 0xAB:      /* PSG, 1-bit DAC */
    case 0x7C: case 0x7D: case 0xF0: case 0xF1:      /* OPLL */
    case 0xC0: case 0xC1:                            /* MSX-AUDIO */
    case 0x7E: case 0x7F: case 0x06:                 /* SN76489, Game Gear stereo */
      fprintf(lg->fp, "%llu io %02x %02x\n", (unsigned long long)lg->frame, a & 0xff, d & 0xff);
      break;
    default:
      break;
  }
}

/* The SCC's registers as emu2212 holds them (KSSPLAY_read_device_regs:
   what its own write decoding — the SCC / SCC+ mode, the enable — made of
   the driver's memory writes), each change logged.  E1 is the channels the
   chip has enabled (every one after a reset, which the register copy
   doesn't show: a driver may never write it). */
static void log_scc(RegLog *lg, KSSPLAY *kp) {
  uint8_t now[256];
  memset(now, 0, sizeof now);
  if (KSSPLAY_read_device_regs(kp, KSS_DEVICE_SCC, now) <= 0)
    return;
  now[0xE1] = (uint8_t)(kp->vm->scc->ch_enable_next & 0x1F);
  if (memcmp(now, lg->scc, sizeof now) == 0)
    return;
  for (int r = 0; r < 256; r++) {
    if (now[r] != lg->scc[r])
      fprintf(lg->fp, "%llu scc %02x %02x\n", (unsigned long long)lg->frame, r, now[r]);
  }
  memcpy(lg->scc, now, sizeof now);
}

/* -M device:mask — the device number, or -1. */
static int device_named(const char *s, size_t n) {
  static const char *const names[] = {"psg", "scc", "opll", "opl"};
  static const int devs[] = {KSS_DEVICE_PSG, KSS_DEVICE_SCC, KSS_DEVICE_OPLL, KSS_DEVICE_OPL};
  for (int i = 0; i < 4; i++)
    if (strlen(names[i]) == n && strncmp(s, names[i], n) == 0)
      return devs[i];
  return -1;
}
#ifndef LIBKSS_COMMIT
#define LIBKSS_COMMIT "unknown"
#endif

int main(int argc, char **argv) {
  long song = 0, rate = 44100, max_s = 180, fade_ms = 8000, loops = 1, quality = 1;
  if (argc == 2 && strcmp(argv[1], "--version") == 0) {
    printf("kssrender %s (libkss %s)\n", KSSRENDER_VERSION, LIBKSS_COMMIT);
    return 0;
  }
  const char *in = NULL, *out = NULL, *log_path = NULL;
  int info = 0, masked = 0;
  long long limit = 0;
  /* -M: per device, the channels muted (-1: none set) and the whole chip */
  long mask[KSS_DEVICE_MAX];
  int dev_off[KSS_DEVICE_MAX];
  for (int d = 0; d < KSS_DEVICE_MAX; d++) {
    mask[d] = -1;
    dev_off[d] = 0;
  }
  for (int i = 1; i < argc; i++) {
    if (strcmp(argv[i], "-i") == 0) {
      info = 1;
    } else if (strcmp(argv[i], "-M") == 0 && i + 1 < argc) {
      const char *spec = argv[++i], *colon = strchr(spec, ':');
      int dev = colon ? device_named(spec, (size_t)(colon - spec)) : -1;
      if (dev < 0 || !colon[1])
        return usage();
      if (strcmp(colon + 1, "off") == 0) {
        dev_off[dev] = 1;
      } else {
        /* (decimal, or hex after 0x) */
        const char *num = colon + 1;
        int hex = num[0] == '0' && (num[1] == 'x' || num[1] == 'X');
        char *end = NULL;
        unsigned long v = strtoul(hex ? num + 2 : num, &end, hex ? 16 : 10);
        if (!end || *end || end == (hex ? num + 2 : num) || v > 0x7fff)
          return usage();
        mask[dev] = (long)v;
      }
      masked = 1;
    } else if (strcmp(argv[i], "-n") == 0 && i + 1 < argc) {
      log_path = argv[++i];
    } else if (strcmp(argv[i], "-L") == 0 && i + 1 < argc) {
      char *end = NULL;
      limit = strtoll(argv[++i], &end, 10);
      if (!end || *end || limit < 1)
        return usage();
    } else if (argv[i][0] == '-' && argv[i][1] && i + 1 < argc && strchr("srmflq", argv[i][1])
        && argv[i][2] == '\0') {
      long v = strtol(argv[i + 1], NULL, 10);
      switch (argv[i][1]) {
        case 's': song = v; break;
        case 'r': rate = v; break;
        case 'm': max_s = v; break;
        case 'f': fade_ms = v; break;
        case 'l': loops = v; break;
        case 'q': quality = v; break;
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
  if (!in || (!info && !out) || (info && out) || song < 0 || song > 255 || rate < 8000 || rate > 192000
      || max_s < 1 || max_s > 3600 || fade_ms < 0 || loops < 1)
    return usage();

  KSS *kss = KSS_load_file((char *)in);
  if (!kss) {
    fprintf(stderr, "kssrender: not a KSS file this build can play: %s\n", in);
    return 1;
  }
  FILE *fp = info ? NULL : fopen(out, "wb");
  if (!info && !fp) {
    fprintf(stderr, "kssrender: can't write %s\n", out);
    KSS_delete(kss);
    return 1;
  }
  unsigned char h[44];
  wav_header(h, (uint32_t)rate, 0);
  int failed = fp && (fwrite(h, 1, sizeof h, fp) != sizeof h || fflush(fp) != 0);

  KSSPLAY *kp = KSSPLAY_new((uint32_t)rate, 2, 16);
  if (!kp) {
    fprintf(stderr, "kssrender: out of memory\n");
    if (fp) fclose(fp);
    KSS_delete(kss);
    return 1;
  }
  KSSPLAY_set_data(kp, kss);
  KSSPLAY_reset(kp, (uint32_t)song, 0);
  KSSPLAY_set_device_quality(kp, KSS_DEVICE_PSG, (uint32_t)quality);
  KSSPLAY_set_device_quality(kp, KSS_DEVICE_SCC, (uint32_t)quality);
  KSSPLAY_set_device_quality(kp, KSS_DEVICE_OPLL, (uint32_t)quality);
  KSSPLAY_set_device_quality(kp, KSS_DEVICE_OPL, (uint32_t)quality);
  /* The stereo image kss2wav gives: PSG left of centre, SCC right, the
     OPLL's channels alternating. */
  KSSPLAY_set_device_pan(kp, KSS_DEVICE_PSG, -32);
  KSSPLAY_set_device_pan(kp, KSS_DEVICE_SCC, 32);
  kp->opll_stereo = 1;
  for (uint32_t ch = 0; ch < 6; ch++)
    KSSPLAY_set_channel_pan(kp, KSS_DEVICE_OPLL, ch, (ch & 1) ? 2 : 1);
  /* (a voice alone may rest for longer than the song does: -L ends it) */
  KSSPLAY_set_silent_limit(kp, masked ? 0 : 3000);
  /* -M, after KSSPLAY_reset (a chip's reset clears its mask) */
  for (int d = 0; d < KSS_DEVICE_MAX; d++) {
    if (mask[d] >= 0)
      KSSPLAY_set_channel_mask(kp, (KSS_DEVICE)d, (uint32_t)mask[d]);
    if (dev_off[d])
      KSSPLAY_set_device_mute(kp, (KSS_DEVICE)d, 1);
  }
  RegLog *lg = NULL;
  if (log_path) {
    lg = calloc(1, sizeof *lg);
    if (lg)
      lg->fp = fopen(log_path, "w");
    if (!lg || !lg->fp) {
      fprintf(stderr, "kssrender: can't write %s\n", log_path);
      failed = 1;
    } else {
      fprintf(lg->fp, "# kssrender-log 1 rate=%ld cpu=%u fmpac=%d msx_audio=%d sn76489=%d "
                      "pal=%d type=%s\n", rate, (unsigned)kp->vm->clock, kss->fmpac ? 1 : 0,
              kss->msx_audio ? 1 : 0, kss->sn76489 ? 1 : 0, kss->pal_mode ? 1 : 0,
              kss->type == MGSDATA ? "mgs" : "kss");
      KSSPLAY_set_iowrite_handler(kp, lg, log_io);
    }
  }

  const uint32_t block = (uint32_t)rate / 10;              /* 0.1 s */
  int16_t *buf = malloc(sizeof(int16_t) * 2 * block);
  unsigned char *le = malloc(4 * block);
  if (!buf || !le) {
    fprintf(stderr, "kssrender: out of memory\n");
    failed = 1;
  }
  uint64_t frames = 0, max_frames = (uint64_t)max_s * (uint64_t)rate;
  uint64_t fade_frames = (uint64_t)fade_ms * (uint64_t)rate / 1000;
  while (!failed && frames < max_frames && (!limit || frames < (uint64_t)limit)) {
    uint32_t n = block;
    if (limit && (uint64_t)limit - frames < n)
      n = (uint32_t)((uint64_t)limit - frames);
    if (lg) {
      /* (frame by frame: the writes each at the frame it's heard from) */
      for (uint32_t k = 0; k < n; k++) {
        lg->frame = frames + k;
        KSSPLAY_calc(kp, buf + 2 * k, 1);
        log_scc(lg, kp);
      }
    } else {
      KSSPLAY_calc(kp, buf, n);
    }
    for (uint32_t i = 0; i < 2 * n && fp; i++)
      put16(le + 2 * i, (uint16_t)buf[i]);
    if (fp && (fwrite(le, 1, 4 * n, fp) != 4 * n || fflush(fp) != 0)) {
      failed = 1;                                 /* a full disk, a closed pipe */
      break;
    }
    frames += n;
    if (KSSPLAY_get_fade_flag(kp) == KSSPLAY_FADE_NONE
        && (KSSPLAY_get_loop_count(kp) >= loops
            || frames + fade_frames >= max_frames)) {
      if (fade_frames == 0)
        break;
      KSSPLAY_fade_start(kp, (uint32_t)fade_ms);
    }
    if (KSSPLAY_get_fade_flag(kp) == KSSPLAY_FADE_END || KSSPLAY_get_stop_flag(kp))
      break;
  }

  if (lg) {
    if (lg->fp) {
      if (!failed)
        fprintf(lg->fp, "# end %llu\n", (unsigned long long)frames);
      int bad = ferror(lg->fp);
      if ((fclose(lg->fp) != 0 || bad) && !failed) {
        fprintf(stderr, "kssrender: can't write %s\n", log_path);
        failed = 1;
      }
    }
    free(lg);
  }
  if (info) {
    if (!failed)
      printf("seconds=%.3f\n", (double)frames / (double)rate);
  } else {
    uint64_t bytes = frames * 4;
    wav_header(h, (uint32_t)rate, (uint32_t)bytes);
    if (fseek(fp, 0, SEEK_SET) != 0 || fwrite(h, 1, sizeof h, fp) != sizeof h)
      failed = 1;
    if (fclose(fp) != 0)
      failed = 1;
    if (failed)
      fprintf(stderr, "kssrender: can't write %s\n", out);
  }
  free(le);
  free(buf);
  KSSPLAY_delete(kp);
  KSS_delete(kss);
  return failed ? 1 : 0;
}
