#include <algorithm>
#include <cstdint>
#include <mutex>
#include <stdexcept>
#include <string>
#include <vector>

#include "third_party/ebur128.h"

#include "core.h"

namespace pydub2 {

double loudness(const Audio &a, const Cancel &cancel) {
    if (a.width < 1 || a.width > 4) {
        throw std::invalid_argument("bad sample width");
    }
    // a filter of the measure sits at 1682 Hz and grows without end at a rate under twice that
    if (a.rate < 3364) {
        std::string pcm;
        resample_each(a, 8000, cancel, [&](std::string_view piece) { pcm.append(piece); });
        Audio up = a;
        up.data = pcm;
        up.rate = 8000;
        return loudness(up, cancel);
    }
    // the library writes its constants at every init, so the first one runs alone
    static std::once_flag once;
    std::call_once(once, [] {
        ebur128_state *s = ebur128_init(1, 48000, EBUR128_MODE_I | EBUR128_MODE_HISTOGRAM);
        ebur128_destroy(&s);
    });
    ebur128_state *st = ebur128_init((unsigned)a.channels, (unsigned long)a.rate, EBUR128_MODE_I);
    if (!st) {
        throw std::runtime_error("cant measure loudness");
    }
    // the library leaves out what is past 5.1, in 7.1 that is a pair of surround channels
    if (a.channels == 7 || a.channels == 8) {
        for (unsigned c = 6; c < a.channels; c++) {
            ebur128_set_channel(st, c, EBUR128_LEFT_SURROUND);
        }
    }
    size_t frames = a.data.size() / (a.width * a.channels);
    int err = 0;
    try {
        size_t step = 1 << 15;
        for (size_t f = 0; !err && f < frames; f += step) {
            cancel();
            size_t n = std::min(step, frames - f), k = n * a.channels;
            const char *p = a.data.data() + f * a.channels * a.width;
            if (a.width == 1) {
                std::vector<short> buf(k);
                for (size_t i = 0; i < k; i++) {
                    buf[i] = ((int8_t)p[i]) * 256;
                }
                err = ebur128_add_frames_short(st, buf.data(), n);
            } else if (a.width == 2) {
                err = ebur128_add_frames_short(st, (const short *)p, n);
            } else if (a.width == 3) {
                std::vector<int> buf(k);
                for (size_t i = 0; i < k; i++) {
                    buf[i] = (int)((uint32_t)(uint8_t)p[i * 3] << 8 | (uint32_t)(uint8_t)p[i * 3 + 1] << 16 | (uint32_t)(uint8_t)p[i * 3 + 2] << 24);
                }
                err = ebur128_add_frames_int(st, buf.data(), n);
            } else {
                err = ebur128_add_frames_int(st, (const int *)p, n);
            }
        }
    } catch (...) {
        ebur128_destroy(&st);
        throw;
    }
    double out = 0;
    if (!err) {
        err = ebur128_loudness_global(st, &out);
    }
    ebur128_destroy(&st);
    if (err) {
        throw std::runtime_error("cant measure loudness");
    }
    return out;
}

}
