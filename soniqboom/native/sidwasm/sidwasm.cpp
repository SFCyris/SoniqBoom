/*
 * sidwasm.cpp - C API around libsidplayfp + libresidfp (reSIDfp) for the
 * SoniqBoom WebAssembly SID engine (frontend/js/vendor/sidwasm.{js,wasm}).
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
 * One tune is loaded at a time. Settings made with sid_set_* apply to the
 * next sid_load. Every sid_load builds a new engine, builder and tune; the
 * previous ones are destroyed first. The engine is set up as the sidplayfp
 * 3.2 command-line player sets it up with its default settings and
 * -f44100: PAL, a MOS6526 CIA, a MOS6581 SID unless the tune names one
 * (sid_set_model), no ROMs, filter on, and its reSIDfp settings (combined
 * waveforms AVERAGE, 6581 filter range and curve 0.5, 8580 filter curve 0.5,
 * DAC leakage 1.0, 6581 offset 1.0, DC blocker 0.0); it is driven in the
 * same play(2000) steps (ConsolePlayer::play).
 *
 * Audio is mono, 16-bit, 44100 Hz. For a tune with one SID chip each sample
 * is that chip's output, as `sidplayfp -m` writes it. For a tune for two or
 * three SID chips (2SID / 3SID) each sample is sidplayfp's mono mix of the
 * chips (their sum divided by sqrt(chips)), clamped to 16 bits (sidplayfp
 * itself wraps around there).
 *
 * The per-voice peaks (sid_render_vu, sid_render_audio_vu) are 3 per SID
 * chip: |voice output| before the filter, chip 0's voices 0..2, then chip 1's,
 * then chip 2's (sid_chips() chips). The tap that records them is
 * patches/0001-residfp-per-voice-vu-tap.patch.
 *
 * The library is built without exception catching: input that libsidplayfp
 * rejects by throwing (malformed or truncated files, unsupported SID
 * addresses, a CPU halt during play) aborts the call with a JavaScript
 * exception instead of returning an error code.
 *
 * Exported functions (C linkage):
 *   int   sid_load(const uint8_t* data, int len, int tune)
 *           tune: 1-based tune number, 0 = the file's start song.
 *           Returns the tune's song count, or 0 on failure (see sid_error).
 *   int   sid_chips(void)
 *           SID chips of the loaded tune (1..3), 0 when nothing is loaded.
 *   int   sid_render(int16_t* out, int nsamples)
 *           Renders up to nsamples samples; returns the number produced.
 *   int   sid_render_vu(float* out, int nframes, int spf)
 *           Renders nframes frames of spf samples each, discarding the audio,
 *           and writes 3 * sid_chips() floats per frame: the peak |voice
 *           output| (pre-filter) of every voice over that frame. Returns the
 *           frames written; a frame in which the engine produced fewer than
 *           spf samples is the last one written. Successive calls continue
 *           the same tune.
 *   int   sid_render_audio_vu(int16_t* audio, float* vu, int nframes, int spf)
 *           As sid_render_vu, and also writes the frame's spf audio samples to
 *           audio + frame*spf (samples the engine did not produce are 0).
 *   void  sid_mute(int voice, int mute)
 *           voice 0..3*sid_chips()-1 of the loaded tune (voice v of chip c is
 *           3*c + v); nonzero mutes, 0 unmutes. libsidplayfp applies it at the
 *           voice's next control register write.
 *   void  sid_set_model(int model)
 *           0 = use the tune's SID model, 1 = force MOS6581, 2 = force MOS8580.
 *   void  sid_set_sampling(int method)
 *           0 = interpolate, nonzero = resample (RESAMPLE_INTERPOLATE).
 *   void  sid_set_power_delay(int delay)
 *           SidConfig::powerOnDelay (stored as a 16-bit value); 0 by default.
 *           Values 0..8191 give a fixed delay, 8192 and above a random one.
 *   int   sid_reg(int n)
 *           Last value written to register n % 32 of SID chip n / 32
 *           (n = 0..32*sid_chips()-1), or -1 when nothing is loaded or n is
 *           out of range.
 *   int   sid_is_playing(void)  1 while a tune is loaded and its emulation
 *                               has not failed, else 0
 *   int   sid_cur_song(void)     current 1-based song, 0 when nothing is loaded
 *   int   sid_songs(void)        song count, 0 when nothing is loaded
 *   int   sid_time_ms(void)      emulated time in ms, 0 when nothing is loaded
 *   const char* sid_error(void)  message for the last failure ("" if none)
 */

#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <string>
#include <vector>

#include <sidplayfp/sidplayfp.h>
#include <sidplayfp/SidConfig.h>
#include <sidplayfp/SidInfo.h>
#include <sidplayfp/SidTune.h>
#include <sidplayfp/SidTuneInfo.h>
#include <sidplayfp/builders/residfp.h>

// Per-voice level tap added to libresidfp by patches/0001-residfp-per-voice-vu-tap.patch.
extern bool sb_vu_tap;
extern float sb_vu_peak[9];

namespace
{

constexpr unsigned int RATE        = 44100;
constexpr unsigned int PLAY_CYCLES = 2000;   // sidplayfp::play's step, as ConsolePlayer::play
constexpr int          IDLE_MAX    = 64;     // steps without a sample before giving up

sidplayfp*      g_engine  = nullptr;
ReSIDfpBuilder* g_builder = nullptr;
SidTune*        g_tune    = nullptr;
std::string     g_error;
unsigned int    g_chips   = 0;
bool            g_playing = false;

// Mixed samples the engine made that were not handed out yet: play() makes
// as many samples as its emulation step gives, the callers ask for frames.
std::vector<short> g_fifo;
size_t             g_fifoPos = 0;

int g_sampling   = 0;   // 0 = INTERPOLATE, else RESAMPLE_INTERPOLATE
int g_powerDelay = 0;
int g_model      = 0;   // 0 = tune default, 1 = force 6581, 2 = force 8580

void release()
{
    // The engine holds the builder's emulations: destroy it first.
    delete g_engine;  g_engine  = nullptr;
    delete g_builder; g_builder = nullptr;
    delete g_tune;    g_tune    = nullptr;
    g_chips = 0;
    g_playing = false;
    g_fifo.clear();
    g_fifoPos = 0;
}

int fail(const char* msg)
{
    g_error = msg ? msg : "unknown error";
    release();
    return 0;
}

size_t pending()
{
    return g_fifo.size() - g_fifoPos;
}

// sidplayfp's mono mix of n chips (mixer.h mono<Chips>: the sum scaled by
// 1/sqrt(n) in 16.16 fixed point), clamped to 16 bits.
short mixMono(short* const* bufs, unsigned int chips, int i)
{
    static constexpr int_least64_t SCALE_FACTOR = 1 << 16;
    static constexpr int_least64_t SCALE[3] = {
        SCALE_FACTOR,
        static_cast<int_least64_t>((1.0 / 1.41421356237) * SCALE_FACTOR),
        static_cast<int_least64_t>((1.0 / 1.73205080757) * SCALE_FACTOR),
    };
    if (chips == 1)
        return bufs[0][i];
    int_least64_t sum = 0;
    for (unsigned int c = 0; c < chips; c++)
        sum += bufs[c][i];
    int_least64_t s = sum * SCALE[chips - 1] / SCALE_FACTOR;
    if (s > INT16_MAX) s = INT16_MAX;
    if (s < INT16_MIN) s = INT16_MIN;
    return static_cast<short>(s);
}

// Run the emulation until `want` mixed samples are pending; false when it
// stops first (an emulation error, see sid_error).
bool fill(size_t want)
{
    if (g_fifoPos > 0)
    {
        g_fifo.erase(g_fifo.begin(), g_fifo.begin() + static_cast<std::ptrdiff_t>(g_fifoPos));
        g_fifoPos = 0;
    }
    int idle = 0;
    while (g_fifo.size() < want)
    {
        if (!g_playing)
            return false;
        const int n = g_engine->play(PLAY_CYCLES);
        if (n < 0)
        {
            g_error = g_engine->error();
            g_playing = false;
            return false;
        }
        if (n == 0)
        {
            if (++idle > IDLE_MAX)
            {
                g_error = "the emulation produced no samples";
                g_playing = false;
                return false;
            }
            continue;
        }
        idle = 0;
        short* bufs[3] = { nullptr, nullptr, nullptr };
        g_engine->buffers(bufs);
        for (int i = 0; i < n; i++)
            g_fifo.push_back(mixMono(bufs, g_chips, i));
    }
    return true;
}

// Hand out up to count pending samples into dst (nullptr: drop them);
// returns how many.
int take(short* dst, int count)
{
    const size_t n = std::min(pending(), static_cast<size_t>(count > 0 ? count : 0));
    if (dst != nullptr && n > 0)
        std::memcpy(dst, g_fifo.data() + g_fifoPos, n * sizeof(short));
    g_fifoPos += n;
    return static_cast<int>(n);
}

void resetPeaks()
{
    for (float& p : sb_vu_peak)
        p = 0.f;
}

// Render one frame of spf samples into dst (nullptr: discarded) with the tap
// on; writes the frame's 3 * g_chips per-voice peaks to vu and returns the
// samples produced.
int renderFrame(short* dst, int spf, float* vu)
{
    resetPeaks();
    fill(static_cast<size_t>(spf));
    const int got = take(dst, spf);
    std::memcpy(vu, sb_vu_peak, 3 * g_chips * sizeof(float));
    return got;
}

} // namespace

extern "C" {

int sid_load(const uint8_t* data, int len, int tune)
{
    g_error.clear();
    release();

    if (data == nullptr || len <= 0)
        return fail("empty tune buffer");

    g_engine = new sidplayfp();

    // The order sidplayfp's ConsolePlayer configures the engine in: the
    // settings first, with no tune and no emulation -- Player::config powers
    // the C64 on with the settings it had BEFORE the call, so the power-on
    // delay must be in place before the tune comes -- then the tune, then the
    // reSIDfp emulation (libsidplayfp 3.x: the builder makes its chips when
    // config() asks for them).
    SidConfig cfg = g_engine->config();
    cfg.forceC64Model   = false;
    cfg.defaultC64Model = SidConfig::PAL;
    cfg.ciaModel        = SidConfig::MOS6526;
    cfg.frequency       = RATE;
    cfg.samplingMethod  = g_sampling ? SidConfig::RESAMPLE_INTERPOLATE
                                     : SidConfig::INTERPOLATE;
    cfg.digiBoost       = false;
    cfg.powerOnDelay    = static_cast<uint_least16_t>(g_powerDelay);
    cfg.defaultSidModel = (g_model == 2) ? SidConfig::MOS8580 : SidConfig::MOS6581;
    cfg.forceSidModel   = (g_model == 1 || g_model == 2);
    cfg.sidEmulation    = nullptr;
    if (!g_engine->config(cfg))
        return fail(g_engine->error());

    g_tune = new SidTune(data, static_cast<uint_least32_t>(len));
    if (!g_tune->getStatus())
    {
        std::string msg = "SidTune parse failed: ";
        msg += g_tune->statusString();
        return fail(msg.c_str());
    }
    g_tune->selectSong(tune > 0 ? static_cast<unsigned int>(tune) : 0u);
    if (!g_engine->load(g_tune))
        return fail(g_engine->error());

    g_builder = new ReSIDfpBuilder("sidwasm");
    g_builder->combinedWaveformsStrength(SidConfig::AVERAGE);
    g_builder->filter6581Range(0.5);
    g_builder->filter6581Curve(0.5);
    g_builder->filter8580Curve(0.5);
    g_builder->enableOld6581caps(false);
    g_builder->dacLeakage(1.0);
    g_builder->offset6581(1.0);
    g_builder->dcbRes(0.0);
    cfg.sidEmulation = g_builder;
    if (!g_engine->config(cfg))
        return fail(g_engine->error());
    for (unsigned int chip = 0; chip < 3; chip++)
        g_engine->filter(chip, true);

    g_chips = g_engine->installedSIDs();
    if (g_chips < 1 || g_chips > 3)
        return fail("unsupported number of SID chips");
    g_playing = true;

    return static_cast<int>(g_tune->getInfo()->songs());
}

int sid_chips(void)
{
    return g_engine ? static_cast<int>(g_chips) : 0;
}

void sid_set_power_delay(int delay)
{
    g_powerDelay = delay;
}

void sid_set_model(int model)
{
    g_model = model;
}

void sid_set_sampling(int method)
{
    g_sampling = method;
}

int sid_songs(void)
{
    return g_tune ? static_cast<int>(g_tune->getInfo()->songs()) : 0;
}

int sid_cur_song(void)
{
    return g_tune ? static_cast<int>(g_tune->getInfo()->currentSong()) : 0;
}

void sid_mute(int voice, int mute)
{
    if (g_engine == nullptr || voice < 0 || voice >= static_cast<int>(3 * g_chips))
        return;
    // sidplayfp::mute(sid, voice, enable) forwards `enable` to
    // sidemu::voice(voice, mute): true mutes the voice.
    g_engine->mute(static_cast<unsigned int>(voice / 3),
                   static_cast<unsigned int>(voice % 3), mute != 0);
}

int sid_render(int16_t* out, int nsamples)
{
    if (out == nullptr || nsamples <= 0 || g_engine == nullptr)
        return 0;
    fill(static_cast<size_t>(nsamples));
    return take(out, nsamples);
}

int sid_render_vu(float* out, int nframes, int spf)
{
    if (out == nullptr || nframes <= 0 || spf <= 0 || g_engine == nullptr)
        return 0;

    int frames = 0;
    sb_vu_tap = true;
    while (frames < nframes)
    {
        const int got = renderFrame(nullptr, spf, out + static_cast<size_t>(frames) * 3 * g_chips);
        frames++;
        if (got < spf)
            break;
    }
    sb_vu_tap = false;
    return frames;
}

int sid_render_audio_vu(int16_t* audio, float* vu, int nframes, int spf)
{
    if (audio == nullptr || vu == nullptr || nframes <= 0 || spf <= 0 || g_engine == nullptr)
        return 0;

    int frames = 0;
    sb_vu_tap = true;
    while (frames < nframes)
    {
        short* dst = audio + static_cast<size_t>(frames) * spf;
        const int got = renderFrame(dst, spf, vu + static_cast<size_t>(frames) * 3 * g_chips);
        frames++;
        if (got < spf)
        {
            std::memset(dst + got, 0, static_cast<size_t>(spf - got) * sizeof(short));
            break;
        }
    }
    sb_vu_tap = false;
    return frames;
}

int sid_time_ms(void)
{
    return g_engine ? static_cast<int>(g_engine->timeMs()) : 0;
}

int sid_is_playing(void)
{
    return (g_engine && g_playing) ? 1 : 0;
}

int sid_reg(int n)
{
    if (g_engine == nullptr || n < 0 || n >= static_cast<int>(32 * g_chips))
        return -1;
    uint8_t regs[32];
    if (!g_engine->getSidStatus(static_cast<unsigned int>(n / 32), regs))
        return -1;
    return regs[n % 32];
}

const char* sid_error(void)
{
    return g_error.c_str();
}

} // extern "C"
