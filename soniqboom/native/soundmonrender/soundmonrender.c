/* SPDX-FileCopyrightText: 2026 S.F. Cyris
 * SPDX-License-Identifier: AGPL-3.0-or-later
 *
 * The playback code (the identification, loading, the sequencer, the synth
 * effects, the end and sub-song detection, the channel mixing and the Amiga
 * filter) is ported from NostalgicPlayer's SoundMon player
 * (Source/Agents/Players/SoundMon at tag v3.6.0, commit
 * 18072a5cb65dc09b99988e07329ed03df4fe08df) and its mixer, Copyright (c) 2023
 * Thomas Neumann, MIT licence — the full permission text is in
 * NostalgicPlayer-LICENSE beside this file.  NostalgicPlayer's player mimics
 * Brian Postma's original replayers: SoundMon_v1_0.S (1.0), SoundMon_2_0.s
 * (1.1 - 2.0), SoundMon_v2_1.S (2.1) and SoundMon_v2_2.s (2.2).
 *
 * soundmonrender — render a SoundMon module (Brian Postma's SoundMon / BP
 * SoundMon: "BPSM" 1.0, "V.2" 1.1 - 2.1 and "V.3" 2.2 at byte 26) to a
 * 16-bit stereo WAV.
 *
 *   soundmonrender [-r rate] [-m max_seconds] [-f fade_ms] [-s subsong]
 *                  [-t type] FILE OUT.wav
 *   soundmonrender -i [same options] FILE
 *   soundmonrender --version
 *   (-v VU_FILE with either form: also write the per-channel levels)
 *
 * The module's version is identified as NostalgicPlayer identifies it (a
 * "V.2" module is a 2.1 one when it uses the effects 2.1 introduced or uses
 * effect 6 as a vibrato rather than a repeat count); -t 10, 11, 21 or 22
 * plays it as SoundMon 1.0, 1.1 - 2.0, 2.1 or 2.2 instead (a "BPSM" module
 * only as 1.0, a "V.2" / "V.3" one never as 1.0).
 *
 * Sub-songs are found as NostalgicPlayer's position-based duration finds
 * them: the song starts at position 0 and ends when it reaches a position
 * it has played before (not while a repeat loop runs); a position no
 * earlier sub-song reached starts the next one.  -s (0-based, default 0)
 * picks one.  It plays until its end — the tick that reports the end is
 * not played — or for -m seconds (default 1800, at most 7200), whose last
 * -f milliseconds (default 8000, at most 60000) fade out linearly.  -r
 * (default 44100, 8000 to 48000) is the output rate.
 *
 * The player runs 50 times a second; each tick lasts (int)(rate / 50)
 * frames.  The four channels are mixed as NostalgicPlayer's mixer mixes
 * them — channels 0 and 3 fully left and 1 and 2 fully right, the mix
 * shifted up 7 bits and clamped to 32 bits, its down-mixer's volume
 * scaling, the top 16 bits of the 32-bit result — but what is heard follows
 * Paula, as uade (SoniqBoom's engine for the other SoundMon versions, run
 * with --filter=A1200 --panning=0) emulates it:
 *   - a channel plays at the exact rate of its period, 3546895 / period
 *     samples a second, a period under 113.5 (two samples a PAL line, one
 *     DMA word) at 113.5 — uade's pitch, though not its timbre there (it
 *     emulates Paula waiting for DMA) — where NostalgicPlayer's mixer
 *     truncates the rate to whole Hz and its step to 1/2048 of a sample (up
 *     to 0.2 % flat) and plays 113;
 *   - each frame is the channel's output averaged over the frame's time
 *     (UAE's default resampling), where NostalgicPlayer's takes the sample
 *     at or before the frame (the images above the Nyquist frequency fold
 *     into the band: 2–8 dB more above 8 kHz);
 *   - the volume the player writes keeps its low 7 bits as AUDxVOL does,
 *     bit 6 meaning full volume, where NostalgicPlayer plays every value
 *     above 64 at 64 (128 to 191 are quiet on an Amiga);
 *   - a sample may be up to 65535 words (128 KiB) long, as AUDxLEN holds,
 *     where NostalgicPlayer's lengths wrap from 64 KiB on (a shorter sample
 *     keeps its 16-bit loop length);
 *   - the Amiga LED filter, while the module has it on, is uade's A1200
 *     model: three 7000 Hz one-pole low-passes (NostalgicPlayer's: a
 *     3275 Hz 2-pole Butterworth).
 * The WAV is written as it renders (a 44-byte
 * header first, its sizes patched at the end), flushed every 0.1 s of
 * audio, so a reader can follow it.  A FILE over 32 MiB is not read.
 * -i plays the sub-song the same way without writing it and prints
 * "seconds=" (the length a render with the same options has), "title=",
 * "format=" (SoundMon 1.0, SoundMon 1.1 - 2.0, SoundMon 2.1 or SoundMon
 * 2.2), "subsongs=", "positions=" and "channels=4".
 * -v VU_FILE (with a render or with -i) also writes each channel's level,
 * 30 times a second, as a VUMR v1 file (SoniqBoom's per-channel meter data,
 * docs/vu-cache-format.md): the peak of the channel's mixed sample (its
 * sample value times its volume, 0–1 as 0–255) over each 1/30 s of the
 * output, a last partial window included, and each channel's side (1 left
 * for channels 0 and 3, 2 right for 1 and 2, 0 for a channel never heard).
 * Exit status 0 with audio written, 1 on a file that isn't a SoundMon
 * module, a damaged one, a sub-song it hasn't, one with nothing to play, or
 * a failed write (a partial WAV may be left), 2 on usage (also a -t type the
 * module's mark rules out). */

#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* One rounding per floating-point operation (the LED filter's), the same on
 * every platform: keep the compiler from contracting a*b+c. */
#pragma STDC FP_CONTRACT OFF

#ifndef SOUNDMONRENDER_VERSION
#define SOUNDMONRENDER_VERSION "1.0"
#endif
#define NP_TAG "v3.6.0"
#define NP_COMMIT "18072a5"

#define MAX_FILE_BYTES (32L << 20)
#define FRAC_BITS 32                /* the mixer's position fraction (NostalgicPlayer's: 11) */
#define PAL_CLOCK 3546895u
#define PLAYING_FREQUENCY 50.0f     /* ticks a second (ModulePlayerAgentBase) */
#define VU_RATE 30                  /* level frames a second (-v) */
#define MAX_SUBSONGS 256

enum { T_NONE = 0, T_10, T_11, T_21, T_22 };
static const char *const TYPE_NAMES[] = {
  "", "SoundMon 1.0", "SoundMon 1.1 - 2.0", "SoundMon 2.1", "SoundMon 2.2"
};

/* The track optionals (Containers/Optional.cs) */
enum {
  O_ARPEGGIO_ONCE = 0x0, O_SET_VOLUME = 0x1, O_SET_SPEED = 0x2, O_FILTER = 0x3,
  O_PORT_UP = 0x4, O_PORT_DOWN = 0x5,
  O_SET_REP_COUNT = 0x6,      /* 1.0, 1.1 - 2.0 (Vibrato in 2.1, 2.2) */
  O_DBRA_REP_COUNT = 0x7,     /* 1.0, 1.1 - 2.0 (Jump in 2.1, 2.2) */
  O_SET_AUTO_SLIDE = 0x8, O_SET_ARPEGGIO = 0x9, O_TRANSPOSE = 0xa,
  O_CHANGE_FX = 0xb, O_CHANGE_INVERSION = 0xd, O_RESET_ADSR = 0xe, O_CHANGE_NOTE = 0xf
};

static const uint16_t PERIODS[84] = {
  6848, 6464, 6080, 5760, 5440, 5120, 4832, 4576, 4320, 4064, 3840, 3616,
  3424, 3232, 3040, 2880, 2720, 2560, 2416, 2288, 2160, 2032, 1920, 1808,
  1712, 1616, 1520, 1440, 1360, 1280, 1208, 1144, 1080, 1016,  960,  904,
   856,  808,  760,  720,  680,  640,  604,  572,  540,  508,  480,  452,
   428,  404,  380,  360,  340,  320,  302,  286,  270,  254,  240,  226,
   214,  202,  190,  180,  170,  160,  151,  143,  135,  127,  120,  113,
   107,  101,   95,   90,   85,   80,   76,   72,   68,   64,   60,   57
};
static const int16_t VIBRATO_TABLE[8] = { 0, 64, 128, 64, 0, -64, -128, -64 };

/* C# >> of a negative int is arithmetic; keep it so whatever the compiler. */
static int asr(int x, int n) {
  return x >= 0 ? x >> n : ~(~x >> n);
}

/* ── The module ──────────────────────────────────────────────────────────── */

typedef struct {
  int synth;
  uint16_t volume;
  /* a sample instrument */
  char name[25];
  uint32_t length, loop_length;   /* (bytes: up to 65535 words, as AUDxLEN holds) */
  uint16_t loop_start;
  int8_t *adr;
  /* a synth instrument */
  uint8_t wave_table;
  uint16_t wave_length;
  uint8_t adsr_control, adsr_table, adsr_speed;
  uint16_t adsr_length;
  uint8_t lfo_control, lfo_table, lfo_depth, lfo_speed;
  uint16_t lfo_length, lfo_delay;
  uint8_t eg_control, eg_table, eg_init, eg_speed;
  uint16_t eg_length, eg_delay;
  uint8_t fx_control, fx_speed, fx_delay;
  uint8_t mod_control, mod_table, mod_speed, mod_delay;
  uint16_t mod_length;
} Inst;

typedef struct { uint16_t track; int8_t sound_transpose, transpose; } Step;
typedef struct { int8_t note; uint8_t inst, opt, data; } Row;

typedef struct {
  int type;
  char title[27];
  uint8_t wave_num;
  uint16_t step_num, track_num;
  Inst ins[15];
  Step *steps[4];           /* [channel][position]: the file's voice 0 is channel 3 */
  Row *tracks;              /* track_num * 16 rows */
  int8_t *wave_tables;      /* wave_num * 64 */
  int8_t byte_before;       /* the byte before the wave tables (the last track's) */
  int8_t *after;            /* the sample data after the wave tables */
  size_t after_len;
} Module;

/* ── Reading (NostalgicPlayer's ReaderStream: a short read returns what it
 *    got — 0 for a number — and sets EndOfStream, which the next full read
 *    clears; a seek sets it when it lands past the end) ──────────────────── */

typedef struct {
  const uint8_t *data;
  size_t len, pos;
  int eof;
} Reader;

static size_t rd_bytes(Reader *r, uint8_t *buf, size_t n) {
  size_t got = 0;
  if (r->pos < r->len) {
    got = r->len - r->pos;
    if (got > n)
      got = n;
    if (buf)
      memcpy(buf, r->data + r->pos, got);
    r->pos += got;
  }
  r->eof = got < n;
  return got;
}

static uint8_t rd_u8(Reader *r) {
  uint8_t b[1];
  return rd_bytes(r, b, 1) == 1 ? b[0] : 0;
}

static int8_t rd_s8(Reader *r) {
  return (int8_t)rd_u8(r);
}

static uint16_t rd_be16(Reader *r) {
  uint8_t b[2];
  return rd_bytes(r, b, 2) == 2 ? (uint16_t)((b[0] << 8) | b[1]) : 0;
}

static void rd_seek(Reader *r, long rel) {
  long np = (long)r->pos + rel;
  r->pos = np < 0 ? 0 : (size_t)np;
  r->eof = r->pos > r->len;
}

/* ReadString(Amiga encoding, n): n bytes, the text up to the first NUL. */
static void rd_name(Reader *r, char *out, size_t n) {
  uint8_t buf[32];
  size_t got = rd_bytes(r, buf, n);
  size_t i = 0;
  for (; i < got && buf[i]; i++)
    out[i] = (char)buf[i];
  out[i] = '\0';
}

/* SoundMonIdentifier.IsSoundMon21Module: a "V.2" module is 2.1 when it uses
 * an effect 2.1 introduced, or effect 6 more often as a vibrato than as the
 * repeat count before a jump that 1.1 - 2.0 loops with. */
static int is_repeat_count(uint8_t v) {
  return (v >= 1 && v <= 4) || v == 0xff;
}

static int is_soundmon21(const uint8_t *d, size_t len) {
  Reader r = { d, len, 30, 0 };
  uint16_t steps = rd_be16(&r);
  rd_seek(&r, 512 - (long)r.pos);
  size_t n = (size_t)steps * 4;
  uint16_t *step_tracks = malloc((n ? n : 1) * sizeof *step_tracks);
  uint8_t *used = calloc(65536, 1);
  if (!step_tracks || !used) {
    free(step_tracks);
    free(used);
    return 1;
  }
  uint16_t max_track = 0;
  for (size_t i = 0; i < n; i++) {
    uint16_t t = rd_be16(&r);
    rd_seek(&r, 2);
    step_tracks[i] = t;
    used[t] = 1;
    if (t > max_track)
      max_track = t;
  }
  if (r.eof) {
    free(step_tracks);
    free(used);
    return 1;
  }
  size_t want = (size_t)max_track * 48;
  uint8_t *track_data = malloc(want ? want : 1);
  if (!track_data) {
    free(step_tracks);
    free(used);
    return 1;
  }
  size_t tracks_read = rd_bytes(&r, track_data, want) / 48;
  int result = -1, vibrato_votes = 0;
  for (size_t i = 1; i <= tracks_read && result < 0; i++) {
    if (!used[i])
      continue;
    const uint8_t *t = track_data + (i - 1) * 48;
    for (int j = 0; j < 16; j++) {
      uint8_t opt = t[j * 3 + 1] & 0x0f, data = t[j * 3 + 2];
      if (opt >= O_RESET_ADSR) {
        result = 1;
        break;
      }
      if (opt == O_SET_REP_COUNT && data != 0 && !is_repeat_count(data))
        vibrato_votes++;
    }
  }
  if (result < 0) {
    int repeat_votes = 0, repeat_set = 0;
    for (size_t i = 0; i < steps; i++)
      for (int j = 0; j < 16; j++)
        for (int k = 0; k < 4; k++) {
          uint16_t t = step_tracks[i * 4 + k];
          if (t == 0 || t > tracks_read)
            continue;
          const uint8_t *row = track_data + ((size_t)(t - 1) * 16 + (size_t)j) * 3;
          uint8_t opt = row[1] & 0x0f, data = row[2];
          if (opt == O_SET_REP_COUNT && is_repeat_count(data)) {
            repeat_set = 1;
          } else if (opt == O_DBRA_REP_COUNT && repeat_set) {
            repeat_votes++;
            repeat_set = 0;
          }
        }
    result = repeat_votes == 0 || repeat_votes < vibrato_votes;
  }
  free(step_tracks);
  free(used);
  free(track_data);
  return result;
}

/* SoundMonIdentifier.TestModule */
static int identify(const uint8_t *d, size_t len) {
  if (len < 512)
    return T_NONE;
  if (memcmp(d + 26, "BPSM", 4) == 0)
    return T_10;
  if (memcmp(d + 26, "V.2", 3) == 0)
    return is_soundmon21(d, len) ? T_21 : T_11;
  if (memcmp(d + 26, "V.3", 3) == 0)
    return T_22;
  return T_NONE;
}

static void free_module(Module *m) {
  for (int i = 0; i < 15; i++)
    free(m->ins[i].adr);
  for (int i = 0; i < 4; i++)
    free(m->steps[i]);
  free(m->tracks);
  free(m->wave_tables);
  free(m->after);
  memset(m, 0, sizeof *m);
}

/* SoundMonWorker.Load.  Returns 0, or 2 for a damaged module (a short read
 * where NostalgicPlayer reports one, or no positions). */
static int load_module(Module *m, const uint8_t *d, size_t len, int type) {
  Reader r = { d, len, 0, 0 };
  m->type = type;
  rd_name(&r, m->title, 26);
  if (type == T_10) {
    rd_seek(&r, 4);
    m->wave_num = 0;                     /* 1.0 has no wave tables */
  } else {
    rd_seek(&r, 3);
    m->wave_num = rd_u8(&r);
  }
  m->step_num = rd_be16(&r);
  if (r.eof || m->step_num == 0)
    return 2;

  for (int i = 0; i < 15; i++) {
    Inst *in = &m->ins[i];
    if (type != T_10) {
      if (rd_u8(&r) == 0xff) {
        in->synth = 1;
        in->wave_table = rd_u8(&r);
        in->wave_length = (uint16_t)(rd_be16(&r) * 2);
        in->adsr_control = rd_u8(&r);
        in->adsr_table = rd_u8(&r);
        in->adsr_length = rd_be16(&r);
        in->adsr_speed = rd_u8(&r);
        in->lfo_control = rd_u8(&r);
        in->lfo_table = rd_u8(&r);
        in->lfo_depth = rd_u8(&r);
        in->lfo_length = rd_be16(&r);
        if (type == T_22) {
          in->lfo_delay = rd_u8(&r);
          in->lfo_speed = rd_u8(&r);
          in->eg_control = rd_u8(&r);
          in->eg_table = rd_u8(&r);
          in->eg_init = 0;
          in->eg_length = rd_be16(&r);
          in->eg_delay = rd_u8(&r);
          in->eg_speed = rd_u8(&r);
          in->fx_control = rd_u8(&r);
          in->fx_speed = rd_u8(&r);
          in->fx_delay = rd_u8(&r);
          in->mod_control = rd_u8(&r);
          in->mod_table = rd_u8(&r);
          in->mod_speed = rd_u8(&r);
          in->mod_delay = rd_u8(&r);
          in->volume = rd_u8(&r);
          in->mod_length = rd_be16(&r);
        } else {
          in->lfo_delay = rd_be16(&r);
          in->lfo_speed = rd_u8(&r);
          in->eg_control = rd_u8(&r);
          in->eg_table = rd_u8(&r);
          in->eg_init = rd_u8(&r);
          in->eg_length = rd_be16(&r);
          in->eg_delay = rd_be16(&r);
          in->eg_speed = rd_u8(&r);
          in->fx_control = 0;
          in->fx_speed = 1;
          in->fx_delay = 0;
          in->mod_control = 0;
          in->mod_table = 0;
          in->mod_speed = 1;
          in->mod_delay = 0;
          in->volume = rd_u8(&r);
          in->mod_length = 0;
          rd_seek(&r, 6);
        }
        if (r.eof)
          return 2;
        continue;
      }
      rd_seek(&r, -1);                   /* a sample: read it from its start */
    }
    rd_name(&r, in->name, 24);
    for (int k = (int)strlen(in->name) - 1; k >= 0 && in->name[k] == ' '; k--)
      in->name[k] = '\0';
    /* the lengths in words, as Paula's AUDxLEN takes them: a sample of up to
     * 128 KiB (NostalgicPlayer keeps the bytes in 16 bits: from 64 KiB on
     * its samples wrap).  A sample under 64 KiB keeps NostalgicPlayer's
     * 16-bit loop length (a loop of 32768 words or more wraps), so it plays
     * as there whatever its loop says. */
    in->length = (uint32_t)rd_be16(&r) * 2;
    in->loop_start = rd_be16(&r);
    in->loop_length = (uint32_t)rd_be16(&r) * 2;
    if (in->length < 65536)
      in->loop_length = (uint16_t)in->loop_length;
    in->volume = rd_be16(&r);
    /* Fix for Karate.bp */
    if (in->loop_start + in->loop_length > in->length)
      in->loop_length = in->length >= in->loop_start
          ? in->length - in->loop_start
          : (uint16_t)(in->length - in->loop_start);   /* (its 16-bit wrap) */
    if (r.eof)
      return 2;
  }

  for (int c = 0; c < 4; c++) {
    m->steps[c] = calloc(m->step_num, sizeof(Step));
    if (!m->steps[c])
      return 2;
  }
  m->track_num = 0;
  for (int i = 0; i < m->step_num; i++) {
    /* the step's first voice plays in the last channel and so on */
    for (int j = 3; j >= 0; j--) {
      Step *s = &m->steps[j][i];
      s->track = rd_be16(&r);
      s->sound_transpose = rd_s8(&r);
      s->transpose = rd_s8(&r);
      if (s->track > m->track_num)
        m->track_num = s->track;
    }
    if (r.eof)
      return 2;
  }

  m->tracks = calloc((size_t)(m->track_num ? m->track_num : 1) * 16, sizeof(Row));
  if (!m->tracks)
    return 2;
  for (int i = 0; i < m->track_num; i++) {
    for (int j = 0; j < 16; j++) {
      Row *row = &m->tracks[i * 16 + j];
      row->note = rd_s8(&r);
      uint8_t b = rd_u8(&r);
      row->opt = b & 0x0f;
      row->inst = (uint8_t)((b & 0xf0) >> 4);
      row->data = rd_u8(&r);
    }
    if (r.eof)
      return 2;
  }
  /* The original players read the wave tables in the module's memory: the
   * averaging effect on the first one reads the byte before it, the last
   * byte of the tracks. */
  m->byte_before = m->track_num > 0 ? (int8_t)m->tracks[(m->track_num - 1) * 16 + 15].data : 0;

  size_t wt = (size_t)m->wave_num * 64;
  m->wave_tables = calloc(wt ? wt : 1, 1);
  if (!m->wave_tables)
    return 2;
  if (type != T_10) {
    rd_bytes(&r, (uint8_t *)m->wave_tables, wt);
    if (r.eof)
      return 2;
  }

  size_t total = 0;
  for (int i = 0; i < 15; i++)
    if (!m->ins[i].synth)
      total += m->ins[i].length;
  m->after = malloc(total ? total : 1);
  if (!m->after)
    return 2;
  for (int i = 0; i < 15; i++) {
    Inst *in = &m->ins[i];
    if (in->synth || in->length == 0)
      continue;
    in->adr = calloc(in->length, 1);
    if (!in->adr)
      return 2;
    rd_bytes(&r, (uint8_t *)in->adr, in->length);
    if (r.eof)
      return 2;
    memcpy(m->after + m->after_len, in->adr, in->length);
    m->after_len += in->length;
  }
  return 0;
}

/* ── The mixer's channels (NostalgicPlayer's Channel, ChannelParser and
 *    MixerNormal, for 8-bit mono samples played forwards) ──────────────── */

enum { CF_MUTE = 1, CF_TRIG = 2, CF_VOLUME = 4, CF_FREQUENCY = 8 };

typedef struct {
  /* what the player set since the last tick (Channel) */
  unsigned flags;
  const int8_t *data;
  uint32_t data_len, start, length;
  int loop_set;
  uint32_t loop_start, loop_length;
  uint32_t period;          /* 0: no sound */
  uint16_t volume;
#ifdef SM_TRACE
  uint32_t tr_period, tr_trig_start, tr_trig_len;
  int tr_trig;
#endif
  /* what the mixer plays (VoiceInfo) */
  int kick, active;
  const int8_t *v_data;
  uint32_t v_data_len, v_start, v_length;
  int v_loop;
  uint32_t v_loop_start, v_loop_length;
  uint32_t v_period;
  int v_volume;
  int64_t current, increment;
} Chan;

static void ch_play_sample(Chan *c, const int8_t *data, uint32_t data_len, uint32_t start,
                           uint32_t length) {
  c->flags |= CF_TRIG;
  c->flags &= ~(unsigned)CF_MUTE;
  c->loop_set = 0;
  c->data = data;
  c->data_len = data_len;
  c->start = start;
  c->length = length;
#ifdef SM_TRACE
  c->tr_trig = 1;
  c->tr_trig_start = start;
  c->tr_trig_len = length;
#endif
}

static void ch_set_loop(Chan *c, uint32_t start, uint32_t length) {
  c->loop_set = 1;
  c->loop_start = start;
  c->loop_length = length;
}

static void ch_mute(Chan *c) {
  c->flags |= CF_MUTE;
}

static void ch_set_period(Chan *c, uint32_t period) {
#ifdef SM_TRACE
  c->tr_period = period;
#endif
  if (period != 0 && period < 113)   /* the Amiga can't play a shorter period */
    period = 113;
  c->period = period;
  c->flags |= CF_FREQUENCY;
}

static void ch_set_volume(Chan *c, uint16_t amiga_volume) {
  c->volume = (uint16_t)(amiga_volume * 4);
  c->flags |= CF_VOLUME;
}

/* ChannelParser.ParseInfo: the player's changes reach the mixer. */
static void ch_parse(Chan *c) {
  if (c->flags & CF_VOLUME)
    c->v_volume = c->volume;
  if (c->flags & CF_FREQUENCY)
    c->v_period = c->period;
  if (c->flags & CF_MUTE) {
    c->active = 0;
    c->kick = 0;
  } else if (c->data && (c->flags & CF_TRIG)) {
    c->v_data = c->data;
    c->v_data_len = c->data_len;
    c->v_start = c->start;
    c->v_length = c->length;
    c->kick = 1;
    c->v_loop = c->loop_set && c->loop_length > 2;
    c->v_loop_start = c->loop_start;
    c->v_loop_length = c->loop_length;
    c->loop_set = 0;
  }
  c->flags = 0;
}

/* MixerNormal.Mixing + AddChannel for one channel at its full volume on its
 * side — with uade's (UAE's default) resampling in place of
 * NostalgicPlayer's sample at or before each frame: a frame is the
 * channel's output averaged over the frame's time, Paula's held sample
 * values weighted by how long each is heard (UAE's accumulator), so the
 * images above the output rate's Nyquist frequency aren't folded into the
 * band.  Adds 256 times that average, times the volume (0–256), to each of
 * `todo` frames of out[]. */
static void ch_mix(Chan *c, int32_t *out, int todo, long rate) {
  if (c->kick) {
    c->current = (int64_t)c->v_start << FRAC_BITS;
    c->kick = 0;
    c->active = 1;
  }
  if (c->v_period == 0)
    c->active = 0;
  if (!c->active)
    return;
  /* Paula's exact rate, 3546895 / period samples a second — at most two a
   * PAL line of 227 colour clocks (one DMA word a line): a shorter period
   * plays at 113.5, uade's pitch for it.  (uade plays each byte at the
   * shorter period and holds one for a period more whenever the next DMA
   * word isn't there yet — the same pitch, another timbre, not modelled
   * here.  NostalgicPlayer truncates the rate to whole Hz and the step to
   * 1/2048 of a sample — up to 0.2 % flat — and plays 113.) */
  uint64_t half_periods = 2 * (uint64_t)c->v_period;
  if (half_periods < 227)
    half_periods = 227;
  c->increment = (int64_t)(((uint64_t)PAL_CLOCK << (FRAC_BITS + 1))
                           / (half_periods * (uint64_t)rate));
  const int8_t *data = c->v_data;
  if (!data || c->increment <= 0) {
    c->current = 0;
    c->active = 0;
    return;
  }
  /* the end the position runs to (exclusive): the loop's end while the
   * sample loops (it plays from its start to there, then the loop over and
   * over), else the sample's */
  const int64_t loop_start = (int64_t)c->v_loop_start << FRAC_BITS;
  const int64_t end = c->v_loop
      ? ((int64_t)c->v_loop_start + c->v_loop_length) << FRAC_BITS
      : ((int64_t)c->v_start + c->v_length) << FRAC_BITS;
  const int64_t inc = c->increment;
  const int64_t vol = c->v_volume;
  for (int k = 0; k < todo && c->active; k++) {
    /* the frame's span, sample by sample: each sample value times the part
     * of the span it is heard */
    int64_t left = inc, acc = 0;
    while (left > 0) {
      if (c->current >= end) {
        if (!c->v_loop) {
          c->current = 0;
          c->active = 0;               /* (the rest of the frame: silence) */
          break;
        }
        c->current = loop_start;       /* (a segment never runs past the end) */
        continue;
      }
      int64_t idx = c->current >> FRAC_BITS;
      int64_t seg = ((idx + 1) << FRAC_BITS) - c->current;
      if (seg > end - c->current)
        seg = end - c->current;
      if (seg > left)
        seg = left;
      if (idx < (int64_t)c->v_data_len)  /* (past the data: silence) */
        acc += (int64_t)data[idx] * seg;
      c->current += seg;
      left -= seg;
    }
    if (vol != 0 && acc != 0) {
      /* (|acc| ≤ 128 × inc, inc < 2^35 at 8000 Hz: no overflow) */
      int64_t v = acc * 256 * vol;
      out[k] += (int32_t)(v >= 0 ? (v + inc / 2) / inc : -((-v + inc / 2) / inc));
    }
  }
}

/* ── The player (SoundMonWorker) ─────────────────────────────────────────── */

typedef struct {
  int restart, dma_restart, synth_mode;
  int synth_offset;
  uint16_t period;
  uint8_t volume, instrument, note, arp_value;
  int8_t auto_slide;
  uint8_t auto_arp;
  uint16_t play_length;
  uint16_t eg_ptr, lfo_ptr, adsr_ptr, mod_ptr;
  uint16_t eg_count, lfo_count, adsr_count;
  uint8_t mod_count, fx_count, old_eg_value;
  uint8_t eg_control, lfo_control, adsr_control, mod_control, fx_control, vibrato;
} Cur;

typedef struct {
  const Module *m;
  int type;
  /* GlobalPlayingInfo */
  uint16_t bp_step;
  uint8_t vib_index, arp_count, bp_count, bp_delay;
  int8_t st, tr;
  uint8_t bp_pat_count, bp_rep_count;
  int repeat_active, next_step_flag;
  uint8_t next_step;
  int8_t *wave_tables;
  size_t wave_len;
  int8_t synth_buffer[4][32];
  Cur cur[4];
  Chan ch[4];
  int end_reached, has_end;
  int amiga_filter;
  /* the position-based end detection */
  int *visited;
  int subsong;
} Player;

static int8_t get_table_value(const Player *p, int offset) {
  if (offset < 0)
    return p->m->byte_before;
  if ((size_t)offset >= p->wave_len) {
    size_t a = (size_t)offset - p->wave_len;
    return a < p->m->after_len ? p->m->after[a] : 0;
  }
  return p->wave_tables[offset];
}

static void set_table_value(Player *p, int offset, int8_t v) {
  if (offset >= 0 && (size_t)offset < p->wave_len)
    p->wave_tables[offset] = v;
}

static uint16_t get_period(int note) {
  int i = note + 36 - 1;
  if (i < 0) i = 0;
  if (i > 83) i = 83;
  return PERIODS[i];
}

/* The replayer writes the volume to AUDxVOL, which keeps its low 7 bits, bit 6
 * set meaning full volume (64): 65–127 and 192–255 play at 64, 128–191 at
 * their low 6 bits.  (NostalgicPlayer plays every value above 64 at 64.) */
static void set_volume(Player *p, int voice, int volume) {
  unsigned v = (unsigned)volume & 0x7f;
  ch_set_volume(&p->ch[voice], (uint16_t)(v & 64 ? 64 : v));
}

static int has_position_been_visited(const Player *p, int pos) {
  if (pos >= p->m->step_num)
    return 1;
  return p->visited[pos] != -1;
}

static void mark_position_as_visited(Player *p, int pos) {
  if (pos < p->m->step_num && p->visited[pos] == -1)
    p->visited[pos] = p->subsong;
}

static void initialize_sound(Player *p, int start) {
  p->arp_count = 1;
  p->bp_count = 1;
  p->bp_delay = 6;
  p->bp_rep_count = 1;
  p->repeat_active = 0;
  p->vib_index = 0;
  p->bp_step = (uint16_t)start;
  p->bp_pat_count = 0;
  p->st = 0;
  p->tr = 0;
  p->next_step_flag = 0;
  p->next_step = 0;
  p->end_reached = 0;
  p->has_end = 0;
  memset(p->cur, 0, sizeof p->cur);
  for (int i = 0; i < 4; i++) {
    p->cur[i].synth_offset = -1;
    p->cur[i].play_length = 1;
  }
  memset(p->synth_buffer, 0, sizeof p->synth_buffer);
  if (p->wave_len)
    memcpy(p->wave_tables, p->m->wave_tables, p->wave_len);
}

static void save_synth_buffer(Player *p, int voice, int wave_offset) {
  p->cur[voice].synth_offset = wave_offset;
  for (int i = 0; i < 32; i++)
    p->synth_buffer[voice][i] = get_table_value(p, wave_offset + i);
}

static void restore_synth_buffer(Player *p, int voice) {
  int wave_offset = p->cur[voice].synth_offset;
  for (int i = 0; i < 32; i++)
    set_table_value(p, wave_offset + i, p->synth_buffer[voice][i]);
}

static void reset_adsr(Cur *cur) {
  cur->adsr_ptr = 0;
  if (cur->adsr_control == 0)
    cur->adsr_control = 1;
}

static void do_arpeggio(Player *p, int voice, Cur *cur) {
  int note = cur->note;
  if (p->arp_count == 0)
    note += ((cur->arp_value & 0xf0) >> 4) + ((cur->auto_arp & 0xf0) >> 4);
  else if (p->arp_count == 1)
    note += (cur->arp_value & 0x0f) + (cur->auto_arp & 0x0f);
  uint16_t period = get_period((int8_t)note);
  ch_set_period(&p->ch[voice], period);
  /* 2.x keeps the period, so the auto slide and vibrato go on from it */
  if (p->type == T_21 || p->type == T_22)
    cur->period = period;
}

static void stop_voices_without_retrig(Player *p) {
  for (int i = 0; i < 4; i++)
    if (p->cur[i].dma_restart) {
      p->cur[i].dma_restart = 0;
      ch_mute(&p->ch[i]);
    }
}

static void play_sample(Player *p, int voice, Cur *cur, const Inst *in) {
  Chan *ch = &p->ch[voice];
  if (p->type != T_10) {
    cur->synth_mode = 0;
    cur->lfo_control = 0;
    if (p->type != T_22) {
      cur->adsr_control = 0;
      cur->synth_offset = -1;
    }
  }
  int has_loop = in->loop_length > 2;
  cur->play_length = has_loop ? (uint16_t)(in->loop_length / 2) : 1;
  if (!in->adr) {
    ch_mute(ch);
    return;
  }
  /* only a stopped voice starts the sample; else it plays on */
  if (cur->dma_restart) {
    if (!has_loop) {
      ch_play_sample(ch, in->adr, in->length, 0, in->length);
    } else if (in->loop_start >= in->length) {
      ch_mute(ch);                       /* (NostalgicPlayer: an exception) */
      return;
    } else {
      if (p->type == T_10 || p->type == T_11)
        ch_play_sample(ch, in->adr, in->length, in->loop_start, in->loop_length);
      else
        ch_play_sample(ch, in->adr, in->length, 0, (uint32_t)in->loop_start + in->loop_length);
      ch_set_loop(ch, in->loop_start, in->loop_length);
    }
  }
  set_volume(p, voice, cur->volume == 0xff ? in->volume : cur->volume);
}

static void start_synth_sound(Player *p, int voice, Cur *cur, const Inst *in, int wave_offset) {
  cur->play_length = (uint16_t)(in->wave_length / 2);
  if (cur->dma_restart) {
    Chan *ch = &p->ch[voice];
    if (in->wave_length == 0 || (size_t)wave_offset >= p->wave_len
        || (size_t)wave_offset + in->wave_length > p->wave_len) {
      ch_mute(ch);                       /* (NostalgicPlayer: an exception) */
      return;
    }
    ch_play_sample(ch, p->wave_tables, (uint32_t)p->wave_len, (uint32_t)wave_offset,
                   in->wave_length);
    ch_set_loop(ch, (uint32_t)wave_offset, in->wave_length);
  }
}

static void initialize_synth_volume(Player *p, int voice, Cur *cur, const Inst *in) {
  if (in->adsr_control != 0) {
    int table_value = (uint8_t)(get_table_value(p, in->adsr_table * 64) + 128) >> 2;
    if (cur->volume == 0xff)
      cur->volume = (uint8_t)in->volume;
    set_volume(p, voice, (table_value * cur->volume) >> 6);
  } else {
    set_volume(p, voice, cur->volume == 0xff ? in->volume : cur->volume);
  }
}

/* the 1.1 - 2.0 and 2.1 way */
static void play_synth(Player *p, int voice, Cur *cur, const Inst *in) {
  cur->synth_mode = 1;
  cur->eg_ptr = 0;
  cur->lfo_ptr = 0;
  cur->adsr_ptr = 0;
  cur->eg_count = (uint16_t)(in->eg_delay + 1);
  cur->lfo_count = (uint16_t)(in->lfo_delay + 1);
  cur->adsr_count = 1;
  cur->eg_control = in->eg_control;
  cur->lfo_control = in->lfo_control;
  cur->adsr_control = in->adsr_control;
  cur->old_eg_value = in->eg_init;
  int wave_offset = in->wave_table * 64;
  start_synth_sound(p, voice, cur, in, wave_offset);
  initialize_synth_volume(p, voice, cur, in);
  /* 1.1 - 2.0 always saves the waveform, 2.1 only when the EG is used */
  if (p->type == T_11 || in->eg_control != 0)
    save_synth_buffer(p, voice, wave_offset);
  if (in->eg_control != 0 && in->eg_init != 0) {
    int count = in->eg_init / 8;
    cur->old_eg_value = (uint8_t)count;
    for (int i = 0; i < count; i++)
      set_table_value(p, wave_offset + i, (int8_t)-get_table_value(p, wave_offset + i));
  }
}

/* the 2.2 way */
static void play_synth22(Player *p, int voice, Cur *cur, const Inst *in) {
  cur->synth_mode = 1;
  cur->eg_ptr = 0;
  cur->lfo_ptr = 0;
  cur->adsr_ptr = 0;
  cur->mod_ptr = 0;
  cur->eg_count = (uint8_t)(in->eg_delay + 1);
  cur->lfo_count = (uint8_t)(in->lfo_delay + 1);
  cur->adsr_count = 1;
  cur->mod_count = (uint8_t)(in->mod_delay + 1);
  cur->fx_count = (uint8_t)(in->fx_delay + 1);
  cur->fx_control = in->fx_control;
  cur->eg_control = in->eg_control;
  cur->lfo_control = in->lfo_control;
  cur->adsr_control = in->adsr_control;
  cur->mod_control = in->mod_control;
  cur->old_eg_value = 0;
  int wave_offset = in->wave_table * 64;
  start_synth_sound(p, voice, cur, in, wave_offset);
  initialize_synth_volume(p, voice, cur, in);
  if (cur->eg_control != 0 || cur->mod_control != 0 || cur->fx_control != 0)
    save_synth_buffer(p, voice, wave_offset);
}

static void play_it(Player *p, int voice) {
  Cur *cur = &p->cur[voice];
  cur->restart = 0;
  /* 1.1 - 2.0 copies the saved waveform back here */
  if (p->type == T_11 && cur->synth_offset >= 0)
    restore_synth_buffer(p, voice);
  ch_set_period(&p->ch[voice], cur->period);
  if (cur->instrument == 0)
    return;
  const Inst *in = &p->m->ins[cur->instrument - 1];
  if (in->synth) {
    if (p->type == T_22)
      play_synth22(p, voice, cur, in);
    else
      play_synth(p, voice, cur, in);
  } else {
    play_sample(p, voice, cur, in);
  }
  cur->dma_restart = 0;
}

/* SoundMon 2.2's counters are bytes, the older versions' words */
static uint16_t decrement_counter(const Player *p, uint16_t counter) {
  if (p->type == T_22)
    return (uint8_t)(counter - 1);
  return (uint16_t)(counter - 1);
}

static void do_adsr(Player *p, int voice, Cur *cur, const Inst *in) {
  if (cur->adsr_control == 0)
    return;
  cur->adsr_count = decrement_counter(p, cur->adsr_count);
  if (cur->adsr_count != 0)
    return;
  cur->adsr_count = in->adsr_speed;
  int table_value = (uint8_t)(get_table_value(p, in->adsr_table * 64 + cur->adsr_ptr) + 128) >> 2;
  set_volume(p, voice, (table_value * cur->volume) >> 6);
  cur->adsr_ptr++;
  if (cur->adsr_ptr == in->adsr_length) {
    cur->adsr_ptr = 0;
    if (cur->adsr_control == 1)
      cur->adsr_control = 0;
  }
}

static void do_lfo(Player *p, int voice, Cur *cur, const Inst *in) {
  if (cur->lfo_control == 0)
    return;
  cur->lfo_count = decrement_counter(p, cur->lfo_count);
  if (cur->lfo_count != 0)
    return;
  cur->lfo_count = in->lfo_speed;
  int table_value = get_table_value(p, in->lfo_table * 64 + cur->lfo_ptr);
  if (in->lfo_depth != 0)
    table_value /= in->lfo_depth;
  ch_set_period(&p->ch[voice], (uint16_t)(cur->period + table_value));
  cur->lfo_ptr++;
  if (cur->lfo_ptr == in->lfo_length) {
    cur->lfo_ptr = 0;
    if (cur->lfo_control == 1)
      cur->lfo_control = 0;
  }
}

static void do_eg(Player *p, int voice, Cur *cur, const Inst *in) {
  if (cur->eg_control == 0)
    return;
  cur->eg_count = decrement_counter(p, cur->eg_count);
  if (cur->eg_count != 0 || cur->synth_offset < 0)
    return;
  cur->eg_count = in->eg_speed;
  int old_value = cur->old_eg_value;
  int new_value = (uint8_t)(get_table_value(p, in->eg_table * 64 + cur->eg_ptr) + 128) >> 3;
  cur->old_eg_value = (uint8_t)new_value;
  if (new_value != old_value) {
    const int8_t *source = p->synth_buffer[voice];
    int source_offset = old_value;
    int dest_offset = cur->synth_offset + old_value;
    if (new_value < old_value) {
      /* copy the original waveform back */
      for (int j = old_value - new_value; j > 0; j--)
        set_table_value(p, --dest_offset, source[--source_offset]);
    } else {
      /* negate the waveform */
      for (int j = new_value - old_value; j > 0; j--)
        set_table_value(p, dest_offset++, (int8_t)-source[source_offset++]);
    }
  }
  cur->eg_ptr++;
  if (cur->eg_ptr == in->eg_length) {
    cur->eg_ptr = 0;
    if (cur->eg_control == 1)
      cur->eg_control = 0;
  }
}

static void averaging(Player *p, int voice) {
  int so = p->cur[voice].synth_offset;
  int last_val = get_table_value(p, so - 1);
  for (int i = 0; i < 32 / 2; i++) {
    int new_val = asr(get_table_value(p, so + 1) + last_val, 1);
    set_table_value(p, so++, (int8_t)new_val);
    last_val = asr(get_table_value(p, so + 1) + new_val, 1);
    set_table_value(p, so++, (int8_t)last_val);
  }
}

static void transform_byte(Player *p, int8_t source_val, int dest_offset, int8_t delta) {
  int8_t dest_val = get_table_value(p, dest_offset);
  if (source_val < dest_val)
    set_table_value(p, dest_offset, (int8_t)(dest_val - delta));
  else if (source_val > dest_val)
    set_table_value(p, dest_offset, (int8_t)(dest_val + delta));
}

static void do_fx(Player *p, int voice, Cur *cur, const Inst *in) {
  int so = cur->synth_offset;
  switch (cur->fx_control) {
    case 1:
      cur->fx_count--;
      if (cur->fx_count == 0) {
        cur->fx_count = in->fx_speed;
        averaging(p, voice);
      }
      break;
    case 2:                              /* towards the saved waveform, reversed */
      for (int i = 0; i < 32; i++)
        transform_byte(p, p->synth_buffer[voice][31 - i], so + i, (int8_t)in->fx_speed);
      break;
    case 3:
    case 5:                              /* towards the saved waveform */
      for (int i = 0; i < 32; i++)
        transform_byte(p, p->synth_buffer[voice][i], so + i, (int8_t)in->fx_speed);
      break;
    case 4:                              /* towards the next wave table */
      for (int i = 0; i < 32; i++)
        transform_byte(p, get_table_value(p, so + 64 + i), so + i, (int8_t)in->fx_speed);
      break;
    case 6:
      cur->fx_count--;
      if (cur->fx_count == 0) {
        cur->fx_control = 0;
        cur->fx_count = 1;
        for (int i = 0; i < 32; i++)
          set_table_value(p, so + i, get_table_value(p, so + 64 + i));
      }
      break;
  }
}

static void do_mod(Player *p, Cur *cur, const Inst *in) {
  if (cur->mod_control == 0)
    return;
  cur->mod_count--;
  if (cur->mod_count != 0)
    return;
  cur->mod_count = in->mod_speed;
  set_table_value(p, cur->synth_offset + 32, get_table_value(p, in->mod_table * 64 + cur->mod_ptr));
  cur->mod_ptr++;
  if (cur->mod_ptr == in->mod_length) {
    cur->mod_ptr = 0;
    if (cur->mod_control == 1)
      cur->mod_control = 0;
  }
}

static void bp_synth(Player *p) {
  for (int i = 0; i < 4; i++) {
    Cur *cur = &p->cur[i];
    if (!cur->synth_mode || cur->instrument == 0)
      continue;
    const Inst *in = &p->m->ins[cur->instrument - 1];
    if (!in->synth)
      continue;
    do_adsr(p, i, cur, in);
    do_lfo(p, i, cur, in);
    if (p->type == T_22) {
      if (cur->synth_offset >= 0) {
        do_eg(p, i, cur, in);
        do_fx(p, i, cur, in);
        do_mod(p, cur, in);
      }
    } else {
      do_eg(p, i, cur, in);
    }
  }
}

/* Returns 1 when the position was changed directly. */
static int do_optionals(Player *p, int voice, uint8_t optional, uint8_t data) {
  Cur *cur = &p->cur[voice];
  int v1 = p->type == T_10 || p->type == T_11;
  switch (optional) {
    case O_ARPEGGIO_ONCE:
      cur->arp_value = data;
      break;
    case O_SET_VOLUME:
      cur->volume = data;
      /* 2.2 leaves a synth sound's volume to its ADSR */
      if (p->type != T_22 || !cur->synth_mode)
        set_volume(p, voice, data);
      break;
    case O_SET_SPEED:
      p->bp_count = data;
      p->bp_delay = data;
      break;
    case O_FILTER:
      p->amiga_filter = data != 0;
      break;
    case O_PORT_UP:
      cur->period = (uint16_t)(cur->period - data);
      cur->arp_value = 0;
      if (p->type == T_10)               /* 1.0 sets the new period at once */
        ch_set_period(&p->ch[voice], cur->period);
      break;
    case O_PORT_DOWN:
      cur->period = (uint16_t)(cur->period + data);
      cur->arp_value = 0;
      if (p->type == T_10)
        ch_set_period(&p->ch[voice], cur->period);
      break;
    case O_SET_REP_COUNT:                /* (a vibrato in 2.x) */
      if (v1) {
        /* a count set inside a running loop: the loop never ends */
        if (p->repeat_active) {
          p->repeat_active = 0;
          p->end_reached = 1;
        }
        p->bp_rep_count = data;
      } else {
        cur->vibrato = data;
      }
      break;
    case O_DBRA_REP_COUNT:               /* (a jump in 2.x) */
      if (v1) {
        /* The step changes at once: the following voices read the new
         * one.  The row counter is not reset. */
        p->bp_rep_count--;
        if (p->bp_rep_count != 0) {
          p->bp_step = data;
          /* (NostalgicPlayer: a step past the end is an exception) */
          if (p->bp_step >= p->m->step_num)
            p->bp_step = 0;
          /* a small count is a loop: no end check while it runs; a larger
           * one an endless jump */
          p->repeat_active = p->bp_rep_count < 15;
          return 1;
        }
        p->repeat_active = 0;
      } else {
        p->next_step = data;
        p->next_step_flag = 1;
      }
      break;
    case O_SET_AUTO_SLIDE:
      cur->auto_slide = (int8_t)data;
      break;
    case O_SET_ARPEGGIO:
      cur->auto_arp = data;
      if (!v1)
        reset_adsr(cur);
      break;
    case O_CHANGE_FX:
      if (p->type == T_22)
        cur->fx_control = data;
      break;
    case O_CHANGE_INVERSION:
      if (p->type == T_22) {
        cur->auto_arp = data;
        cur->fx_control = (uint8_t)(cur->fx_control ^ 1);
        reset_adsr(cur);
      }
      break;
    case O_RESET_ADSR:
      if (!v1) {
        cur->auto_arp = data;
        reset_adsr(cur);
      }
      break;
    case O_CHANGE_NOTE:
      if (!v1)
        cur->auto_arp = data;
      break;
  }
  return 0;
}

static void bp_next(Player *p) {
  const Module *m = p->m;
  int v1 = p->type == T_10 || p->type == T_11;
  int position_changed = 0;
  /* the optional from which a voice is not retrigged */
  int no_retrig_from = p->type == T_22 ? O_CHANGE_INVERSION
                       : p->type == T_21 ? O_RESET_ADSR : 0x10;
  static const Row empty = { 0, 0, 0, 0 };

  for (int i = 0; i < 4; i++) {
    Cur *cur = &p->cur[i];
    /* (1.0 and 1.1 - 2.0 can change the step in the middle of this loop) */
    const Step *step = &m->steps[i][p->bp_step];
    p->st = step->sound_transpose;
    p->tr = step->transpose;
    /* (NostalgicPlayer: track 0 is an exception; an empty row here) */
    const Row *row = step->track >= 1 && step->track <= m->track_num
        ? &m->tracks[(step->track - 1) * 16 + p->bp_pat_count] : &empty;

    int8_t note = row->note;
    if (note != 0) {
      cur->auto_slide = 0;
      cur->auto_arp = 0;
      if (p->type == T_22)
        cur->vibrato = 0;
      if (row->opt != O_TRANSPOSE || (row->data & 0xf0) == 0)
        note = (int8_t)(note + p->tr);
      cur->note = (uint8_t)note;
      cur->period = get_period(note);
      if (row->opt < no_retrig_from) {
        cur->restart = 1;
        cur->volume = 0xff;
      }
      uint8_t inst = row->inst;
      if (inst == 0)
        inst = cur->instrument;
      if (inst != 0 && (row->opt != O_TRANSPOSE || (row->data & 0x0f) == 0)) {
        inst = (uint8_t)(inst + (uint8_t)p->st);
        if (inst < 1 || inst > 15)
          inst = (uint8_t)(inst - (uint8_t)p->st);
      }
      int restart_sample;
      if (v1)
        restart_sample = cur->play_length == 1 || cur->instrument != inst;
      else if (p->type == T_22 && row->opt >= O_CHANGE_INVERSION)
        restart_sample = 0;
      else
        restart_sample = !cur->synth_mode || cur->instrument != inst;
      if (restart_sample) {
        cur->instrument = inst;
        cur->dma_restart = 1;
      }
    }
    if (do_optionals(p, i, row->opt, row->data))
      position_changed = 1;
  }

  if (p->next_step_flag) {
    p->next_step_flag = 0;
    p->bp_pat_count = 0;
    /* only the step's low byte changes */
    p->bp_step = (uint16_t)((p->bp_step & 0xff00) | p->next_step);
    /* a jump past the end starts over (the original plays garbage) */
    if (p->bp_step >= m->step_num)
      p->bp_step = 0;
    position_changed = 1;
  } else {
    p->bp_pat_count++;
    if (p->bp_pat_count == 16) {
      p->bp_pat_count = 0;
      p->bp_step++;
      if (p->bp_step == m->step_num)
        p->bp_step = 0;
      position_changed = 1;
    }
  }
  if (position_changed && !p->repeat_active) {
    /* (while a repeat loop runs, its positions play again: no end check) */
    if (has_position_been_visited(p, p->bp_step))
      p->end_reached = 1;
    mark_position_as_visited(p, p->bp_step);
  }
}

/* the 1.0 and 1.1 - 2.0 way */
static void bp_music11(Player *p) {
  /* 1.1 - 2.0 runs the synth effects first */
  if (p->type == T_11)
    bp_synth(p);
  p->arp_count--;
  for (int i = 0; i < 4; i++) {
    Cur *cur = &p->cur[i];
    cur->period = (uint16_t)(cur->period + cur->auto_slide);
    /* a running LFO has set the period already */
    if (cur->lfo_control == 0)
      ch_set_period(&p->ch[i], cur->period);
    if (cur->arp_value != 0 || cur->auto_arp != 0)
      do_arpeggio(p, i, cur);
  }
  /* the arpeggio runs in a cycle of 3 */
  if (p->arp_count == 0)
    p->arp_count = 3;
  p->bp_count--;
  if (p->bp_count == 0) {
    p->bp_count = p->bp_delay;
    bp_next(p);
    for (int i = 0; i < 4; i++)
      if (p->cur[i].restart)
        play_it(p, i);
    stop_voices_without_retrig(p);
  }
}

/* the 2.1 and 2.2 way */
static void bp_music21(Player *p) {
  /* the arpeggio runs in a cycle of 4 */
  p->arp_count = (uint8_t)((p->arp_count - 1) & 3);
  p->vib_index = (uint8_t)((p->vib_index + 1) & 7);
  for (int i = 0; i < 4; i++) {
    Cur *cur = &p->cur[i];
    cur->period = (uint16_t)(cur->period + cur->auto_slide);
    if (cur->vibrato != 0)
      ch_set_period(&p->ch[i],
                    (uint16_t)(cur->period + (VIBRATO_TABLE[p->vib_index] / cur->vibrato)));
    else
      ch_set_period(&p->ch[i], cur->period);
    if (cur->arp_value != 0 || cur->auto_arp != 0)
      do_arpeggio(p, i, cur);
  }
  /* the synth effects run after the period is set: the LFO overrules it
   * only on the ticks it is updated */
  bp_synth(p);
  p->bp_count--;
  if (p->bp_count == 0) {
    p->bp_count = p->bp_delay;
    bp_next(p);
    /* the saved waveforms go back before any voice is retrigged */
    for (int i = 0; i < 4; i++) {
      Cur *cur = &p->cur[i];
      if (cur->restart && cur->synth_offset >= 0) {
        restore_synth_buffer(p, i);
        if (p->type == T_22)
          cur->synth_offset = -1;
      }
    }
    for (int i = 0; i < 4; i++)
      if (p->cur[i].restart)
        play_it(p, i);
    stop_voices_without_retrig(p);
  }
}

/* SoundMonWorker.Play: one tick; has_end is set on the tick that reports
 * the song's end. */
static void play_tick(Player *p) {
  if (p->type == T_10 || p->type == T_11)
    bp_music11(p);
  else
    bp_music21(p);
  if (p->end_reached) {
    p->has_end = 1;
    p->end_reached = 0;
    mark_position_as_visited(p, p->bp_step);
  }
}

/* ── Sub-songs (ModulePlayerWithPositionDurationAgentBase.CalculateDuration) */

typedef struct {
  int start;
  uint64_t ticks;           /* ticks before the one that reports the end */
  int ended;                /* 0: still playing at the tick limit */
  int amiga_filter;         /* the filter state its playback starts with */
  int *visited;             /* the positions marked when it starts */
} SubSong;

static int find_subsongs(Player *p, SubSong *subs, uint64_t max_ticks) {
  const int n = p->m->step_num;
  int count = 0;
  for (int i = 0; i < n; i++)
    p->visited[i] = -1;
  p->amiga_filter = 0;
  while (count < MAX_SUBSONGS) {
    int start = -1;
    for (int i = 0; i < n; i++)
      if (p->visited[i] == -1) {
        start = i;
        break;
      }
    if (start < 0)
      break;
    SubSong *s = &subs[count];
    p->subsong = count;
    initialize_sound(p, start);
    mark_position_as_visited(p, start);
    s->start = start;
    s->amiga_filter = p->amiga_filter;
    s->visited = malloc((size_t)n * sizeof(int));
    if (!s->visited)
      return -1;
    memcpy(s->visited, p->visited, (size_t)n * sizeof(int));
    s->ticks = 0;
    s->ended = 0;
    while (s->ticks < max_ticks) {
      play_tick(p);
      if (p->has_end) {
        s->ended = 1;
        break;
      }
      s->ticks++;
    }
    count++;
    if (!s->ended)
      break;           /* a song that doesn't end: no positions left to find */
  }
  return count;
}

/* ── Output ──────────────────────────────────────────────────────────────── */

/* DownMixer (stereo to stereo, factor 1): the sample is scaled by a float
 * that drops, for the rest of the song, whenever a scaled sample would not
 * fit 32 bits (float rounding makes the clamped full scale overflow). */
static float adjust_volume_by = 1.0f;

static int32_t down_mix(int32_t src) {
  for (;;) {
    float v = (float)src * adjust_volume_by;
    if (v < 2147483648.0f && v >= -2147483648.0f)
      return (int32_t)v;
    float nv = (float)INT32_MAX / (float)(src < 0 ? -(int64_t)src : (int64_t)src);
    if (nv == adjust_volume_by)
      nv -= 0.0001f;
    adjust_volume_by = nv;
  }
}

/* The Amiga LED filter as uade models it for the A1200 (UAE's audio.c, as
 * SoniqBoom runs uade: --filter=A1200): three one-pole RC low-passes at
 * 7000 Hz, their coefficient corrected for the bilinear transform (1 when
 * 7000 Hz is at or above the output's Nyquist frequency); the A1200 has no
 * other filter.  The stages always run — the LED's switching heard as on
 * hardware, with no start-up transient — and are heard while the module
 * has the LED on.  (NostalgicPlayer's is a 2-pole Butterworth at 3275 Hz,
 * 12–50 dB below uade's above 8 kHz.) */
typedef struct { double rc2, rc3, rc4; } FilterState;
static double filter_a0;

static void filter_init(long rate) {
  const double pi = 3.14159265358979323846;
  const double cutoff = 7000.0;
  if (cutoff >= (double)rate / 2.0) {
    filter_a0 = 1.0;
    return;
  }
  double omega = 2.0 * pi * cutoff / (double)rate;
  omega = tan(omega / 2.0) * 2.0;
  filter_a0 = 1.0 / (1.0 + 1.0 / omega);
}

static int32_t filter_apply(FilterState *f, int32_t in, int led) {
  const double a = filter_a0, b = 1.0 - filter_a0;
  f->rc2 = a * (double)in + b * f->rc2;
  f->rc3 = a * f->rc2 + b * f->rc3;
  f->rc4 = a * f->rc3 + b * f->rc4;
  if (!led)
    return in;
  double o = f->rc4;
  if (o < (double)INT32_MIN)
    return INT32_MIN;
  if (o > (double)INT32_MAX)
    return INT32_MAX;
  return (int32_t)o;
}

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

/* The module name, decoded as Latin-1 (the Amiga's character set) to
 * UTF-8, control characters as spaces, trailing spaces dropped. */
static void print_title(const char *s) {
  char out[27 * 2 + 1];
  size_t n = 0, keep = 0;
  for (const unsigned char *c = (const unsigned char *)s; *c; c++) {
    unsigned v = *c;
    if (v < 0x20 || v == 0x7f || (v >= 0x80 && v < 0xa0)) {
      out[n++] = ' ';
    } else if (v < 0x80) {
      out[n++] = (char)v;
      keep = n;
    } else {
      out[n++] = (char)(0xc0 | (v >> 6));
      out[n++] = (char)(0x80 | (v & 0x3f));
      keep = n;
    }
  }
  out[keep] = '\0';
  printf("title=%s\n", out);
}

static int usage(void) {
  fprintf(stderr, "usage: soundmonrender [-r rate] [-m max_seconds] [-f fade_ms] [-s subsong] "
                  "[-t 10|11|21|22] FILE OUT.wav\n"
                  "       soundmonrender -i [same options] FILE\n"
                  "       (either form: -v VU_FILE also writes the per-channel levels)\n"
                  "       soundmonrender --version\n");
  return 2;
}

/* -v: append one level frame (each channel's peak, 0–1 as 0–255) to *buf,
 * growing it as needed, and start the next window.  0 when out of memory. */
static int vu_emit(unsigned char **buf, uint64_t *cap, uint64_t *frames, double *peak,
                   int *heard) {
  if (*frames >= *cap) {
    uint64_t ncap = *cap ? *cap * 2 : 1024;
    unsigned char *nb = realloc(*buf, (size_t)(ncap * 4));
    if (!nb) {
      fprintf(stderr, "soundmonrender: out of memory\n");
      return 0;
    }
    *buf = nb;
    *cap = ncap;
  }
  unsigned char *row = *buf + *frames * 4;
  for (int c = 0; c < 4; c++) {
    double v = peak[c] > 1.0 ? 1.0 : peak[c];
    row[c] = (unsigned char)(v * 255.0);
    if (row[c])
      heard[c] = 1;
    peak[c] = 0.0;
  }
  (*frames)++;
  return 1;
}

static uint8_t *read_file(const char *name, size_t *len) {
  FILE *f = fopen(name, "rb");
  if (!f)
    return NULL;
  size_t cap = 1 << 16, n = 0;
  uint8_t *buf = malloc(cap);
  while (buf) {
    if (n == cap) {
      if (cap >= (size_t)MAX_FILE_BYTES) {
        if (fgetc(f) == EOF && !ferror(f))
          break;                       /* exactly the limit */
        free(buf);
        buf = NULL;
        break;
      }
      uint8_t *nb = realloc(buf, cap * 2);
      if (!nb) {
        free(buf);
        buf = NULL;
        break;
      }
      buf = nb;
      cap *= 2;
    }
    size_t got = fread(buf + n, 1, cap - n, f);
    n += got;
    if (got == 0) {
      if (ferror(f)) {
        free(buf);
        buf = NULL;
      }
      break;
    }
  }
  fclose(f);
  *len = n;
  return buf;
}

int main(int argc, char **argv) {
  long rate = 44100, max_s = 1800, fade_ms = 8000, subsong = 0, force = 0;
  if (argc == 2 && strcmp(argv[1], "--version") == 0) {
    printf("soundmonrender %s (NostalgicPlayer %s %s)\n", SOUNDMONRENDER_VERSION, NP_TAG,
           NP_COMMIT);
    return 0;
  }
  const char *in = NULL, *out = NULL, *vu_out = NULL;
  int info = 0;
  for (int i = 1; i < argc; i++) {
    if (strcmp(argv[i], "-i") == 0) {
      info = 1;
    } else if (strcmp(argv[i], "-v") == 0 && i + 1 < argc && argv[i + 1][0] != '\0') {
      vu_out = argv[++i];
    } else if (argv[i][0] == '-' && argv[i][1] && argv[i][2] == '\0' && i + 1 < argc
               && strchr("rmfst", argv[i][1])) {
      char *end;
      long v = strtol(argv[i + 1], &end, 10);
      if (*argv[i + 1] == '\0' || *end != '\0')
        return usage();
      switch (argv[i][1]) {
        case 'r': rate = v; break;
        case 'm': max_s = v; break;
        case 'f': fade_ms = v; break;
        case 's': subsong = v; break;
        case 't': force = v; break;
      }
      i++;
    } else if (argv[i][0] == '-' && argv[i][1]) {
      return usage();
    } else if (!in) {
      in = argv[i];
    } else if (!out) {
      out = argv[i];
    } else {
      return usage();
    }
  }
  if (!in || (!info && !out) || (info && out) || rate < 8000 || rate > 48000
      || max_s < 1 || max_s > 7200 || fade_ms < 0 || fade_ms > 60000
      || subsong < 0 || subsong >= MAX_SUBSONGS
      || (force != 0 && force != 10 && force != 11 && force != 21 && force != 22))
    return usage();

  size_t len = 0;
  uint8_t *data = read_file(in, &len);
  if (!data) {
    fprintf(stderr, "soundmonrender: can't read %s\n", in);
    return 1;
  }
  int type = identify(data, len);
  if (type != T_NONE && force) {
    int want = force == 10 ? T_10 : force == 11 ? T_11 : force == 21 ? T_21 : T_22;
    if ((type == T_10) != (want == T_10)) {
      fprintf(stderr, "soundmonrender: %s: a %s module can't play as %s\n", in,
              TYPE_NAMES[type], TYPE_NAMES[want]);
      free(data);
      return 2;
    }
    type = want;
  }
  Module mod;
  memset(&mod, 0, sizeof mod);
  int lr = type == T_NONE ? 1 : load_module(&mod, data, len, type);
  free(data);
  if (lr != 0) {
    fprintf(stderr, "soundmonrender: %s: %s\n", in,
            lr == 1 ? "not a SoundMon module" : "a damaged SoundMon module");
    free_module(&mod);
    return 1;
  }

  Player pl;
  memset(&pl, 0, sizeof pl);
  pl.m = &mod;
  pl.type = type;
  pl.wave_len = (size_t)mod.wave_num * 64;
  pl.wave_tables = calloc(pl.wave_len ? pl.wave_len : 1, 1);
  pl.visited = malloc((size_t)mod.step_num * sizeof(int));
  SubSong *subs = calloc(MAX_SUBSONGS, sizeof *subs);
  const int fpt = (int)((float)rate / PLAYING_FREQUENCY);     /* frames per tick */
  const uint64_t max_frames = (uint64_t)max_s * (uint64_t)rate;
  const uint64_t max_ticks = (max_frames + (uint64_t)fpt - 1) / (uint64_t)fpt;
  const size_t block_frames = (size_t)rate / 10;
  unsigned char *obuf = malloc((block_frames + (size_t)fpt) * 4);
  int32_t *chbuf = malloc((size_t)fpt * 4 * sizeof *chbuf);
  int32_t *mix = malloc((size_t)fpt * 2 * sizeof *mix);
  int nsubs = (pl.wave_tables && pl.visited && subs && obuf && chbuf && mix)
      ? find_subsongs(&pl, subs, max_ticks) : -1;
  int failed = 0;
  if (nsubs < 0) {
    fprintf(stderr, "soundmonrender: out of memory\n");
    failed = 1;
  } else if (subsong >= nsubs) {
    fprintf(stderr, "soundmonrender: %s: no sub-song %ld (it has %d)\n", in, subsong, nsubs);
    failed = 1;
  }

  FILE *fp = NULL;
  unsigned char h[44];
  if (!failed && !info) {
    fp = fopen(out, "wb");
    if (!fp) {
      fprintf(stderr, "soundmonrender: can't write %s\n", out);
      failed = 1;
    } else {
      wav_header(h, (uint32_t)rate, 0);
      if (fwrite(h, 1, sizeof h, fp) != sizeof h || fflush(fp) != 0)
        failed = 1;
    }
  }

  uint64_t frames = 0;
  uint64_t fade_frames = (uint64_t)fade_ms * (uint64_t)rate / 1000;
  if (fade_frames > max_frames)
    fade_frames = max_frames;
  const uint64_t fade_at = max_frames - fade_frames;
  size_t pending = 0;          /* frames in obuf */
  const uint64_t vu_win = (uint64_t)rate / VU_RATE;
  double vu_peak[4] = { 0 };
  int vu_heard[4] = { 0 };
  uint64_t vu_fill = 0, vu_frames = 0, vu_cap = 0;
  unsigned char *vu_buf = NULL;
  const int synth = fp != NULL || vu_out != NULL;   /* (mixed: a render, or -i -v) */

  if (!failed) {
    const SubSong *s = &subs[subsong];
    /* SetSubSong: the snapshot taken when the duration pass started it */
    memcpy(pl.visited, s->visited, (size_t)mod.step_num * sizeof(int));
    pl.subsong = (int)subsong;
    pl.amiga_filter = s->amiga_filter;
    initialize_sound(&pl, s->start);
    memset(pl.ch, 0, sizeof pl.ch);
    for (int c = 0; c < 4; c++)
      pl.ch[c].v_period = PAL_CLOCK / 10000;   /* (MixerBase.ClearVoices: 10000 Hz) */
    filter_init(rate);
    FilterState fl = { 0, 0, 0 }, fr = { 0, 0, 0 };

    if (!synth) {
      /* -i alone: the length is the duration pass's */
      uint64_t f = s->ticks * (uint64_t)fpt;
      frames = f < max_frames ? f : max_frames;
    }
    while (synth && !failed && frames < max_frames) {
      /* Play, then the mixer's check of HasEndReached: the tick that
       * reports the end is not played. */
      play_tick(&pl);
      if (pl.has_end)
        break;
#ifdef SM_TRACE
      {
        static unsigned long tick = 0;
        fprintf(stderr, "T %lu", tick++);
        for (int c = 0; c < 4; c++) {
          Chan *t = &pl.ch[c];
          fprintf(stderr, " | %u %u %s%u,%u", t->tr_period, t->volume / 4,
                  t->flags & CF_MUTE ? "M" : t->tr_trig ? "S" : "-", t->tr_trig_start, t->tr_trig_len);
          t->tr_trig = 0;
        }
        fprintf(stderr, "\n");
      }
#endif
      for (int c = 0; c < 4; c++)
        ch_parse(&pl.ch[c]);
      uint64_t n = (uint64_t)fpt;
      if (frames + n > max_frames)
        n = max_frames - frames;
      memset(chbuf, 0, (size_t)fpt * 4 * sizeof *chbuf);
      for (int c = 0; c < 4; c++)
        ch_mix(&pl.ch[c], chbuf + (size_t)c * (size_t)fpt, (int)n, rate);
      if (vu_out) {
        for (uint64_t k = 0; k < n && !failed; k++) {
          for (int c = 0; c < 4; c++) {
            int32_t v = chbuf[(size_t)c * (size_t)fpt + k];
            double a = (double)(v < 0 ? -(int64_t)v : v) / 8388608.0;   /* 128 * 256 * 256 */
            if (a > vu_peak[c])
              vu_peak[c] = a;
          }
          if (++vu_fill == vu_win) {
            if (!vu_emit(&vu_buf, &vu_cap, &vu_frames, vu_peak, vu_heard))
              failed = 1;
            vu_fill = 0;
          }
        }
      }
      if (fp) {
        for (uint64_t k = 0; k < n; k++) {
          /* channels 0 and 3 left, 1 and 2 right; MixConvertTo32: << 7, clamped */
          int64_t l = ((int64_t)chbuf[k] + chbuf[3 * (size_t)fpt + k]) * 128;
          int64_t r = ((int64_t)chbuf[(size_t)fpt + k] + chbuf[2 * (size_t)fpt + k]) * 128;
          mix[2 * k] = (int32_t)(l >= 2147483647 ? 2147483647 - 1 : l < -2147483647 ? -2147483647 : l);
          mix[2 * k + 1] = (int32_t)(r >= 2147483647 ? 2147483647 - 1 : r < -2147483647 ? -2147483647 : r);
        }
        /* DownMixer.ConvertToOutputFormat, the left channel then the right */
        for (int side = 0; side < 2; side++)
          for (uint64_t k = 0; k < n; k++)
            mix[2 * k + side] = down_mix(mix[2 * k + side]);
        /* the Amiga LED filter, heard while the module has it on */
        for (uint64_t k = 0; k < n; k++) {
          mix[2 * k] = filter_apply(&fl, mix[2 * k], pl.amiga_filter);
          mix[2 * k + 1] = filter_apply(&fr, mix[2 * k + 1], pl.amiga_filter);
        }
        for (uint64_t k = 0; k < n; k++) {
          /* the top 16 bits of the 32-bit output */
          int32_t lo = mix[2 * k] >> 16, ro = mix[2 * k + 1] >> 16;
          uint64_t at = frames + k;
          if (at >= fade_at && fade_frames > 0) {
            /* (the faded part: linear, to silence at max_seconds) */
            double g = (double)(max_frames - at) / (double)fade_frames;
            lo = (int32_t)(lo * g);
            ro = (int32_t)(ro * g);
          }
          put16(obuf + 4 * pending, (uint16_t)(int16_t)lo);
          put16(obuf + 4 * pending + 2, (uint16_t)(int16_t)ro);
          pending++;
        }
        if (pending >= block_frames) {
          if (fwrite(obuf, 1, pending * 4, fp) != pending * 4 || fflush(fp) != 0)
            failed = 1;                              /* a full disk, a closed pipe */
          pending = 0;
        }
      }
      frames += n;
    }
  }
  if (fp && !failed && pending > 0
      && (fwrite(obuf, 1, pending * 4, fp) != pending * 4 || fflush(fp) != 0))
    failed = 1;
  if (vu_out && !failed && vu_fill > 0
      && !vu_emit(&vu_buf, &vu_cap, &vu_frames, vu_peak, vu_heard))
    failed = 1;
  if (!failed && frames == 0) {
    fprintf(stderr, "soundmonrender: %s: nothing to play\n", in);
    failed = 1;
  }

  if (info) {
    if (!failed) {
      printf("seconds=%.3f\n", (double)frames / (double)rate);
      print_title(mod.title);
      printf("format=%s\n", TYPE_NAMES[type]);
      printf("subsongs=%d\n", nsubs);
      printf("positions=%d\n", mod.step_num);
      printf("channels=4\n");
    }
  } else if (fp) {
    uint64_t bytes = frames * 4;
    wav_header(h, (uint32_t)rate, (uint32_t)bytes);
    if (!failed && (fseek(fp, 0, SEEK_SET) != 0 || fwrite(h, 1, sizeof h, fp) != sizeof h))
      failed = 1;
    if (fclose(fp) != 0)
      failed = 1;
    if (failed)
      fprintf(stderr, "soundmonrender: can't write %s\n", out);
  }
  if (vu_out && !failed && frames > 0) {
    unsigned char vh[16];
    memcpy(vh, "VUMR", 4);
    vh[4] = 1;                                     /* version */
    vh[5] = 4;                                     /* channels */
    vh[6] = vh[7] = 0;
    put32(vh + 8, VU_RATE);
    put32(vh + 12, (uint32_t)vu_frames);
    unsigned char side[4];
    for (int c = 0; c < 4; c++)
      side[c] = !vu_heard[c] ? 0 : (c == 0 || c == 3) ? 1 : 2;
    FILE *vf = fopen(vu_out, "wb");
    if (!vf || fwrite(vh, 1, 16, vf) != 16 || fwrite(side, 1, 4, vf) != 4
        || (vu_frames && fwrite(vu_buf, 4, (size_t)vu_frames, vf) != (size_t)vu_frames))
      failed = 1;
    if (vf && fclose(vf) != 0)
      failed = 1;
    if (failed)
      fprintf(stderr, "soundmonrender: can't write %s\n", vu_out);
  }
  free(vu_buf);
  if (subs)
    for (int i = 0; i < MAX_SUBSONGS; i++)
      free(subs[i].visited);
  free(subs);
  free(pl.visited);
  free(pl.wave_tables);
  free(obuf);
  free(chbuf);
  free(mix);
  free_module(&mod);
  return failed ? 1 : 0;
}
