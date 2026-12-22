#include <algorithm>
#include <climits>
#include <cmath>
#include <cstring>
#include <stdexcept>
#include <vector>

#include "core.h"

namespace pydub2 {

// the sum of squares of n samples in 128 bits, h and l
template <size_t W>
static void squares(const char *p, size_t n, uint64_t &h, uint64_t &l) {
    h = l = 0;
    // the low and high halves of the squares add up on their own, 2^32 of them fit before the carry
    for (size_t i = 0; i < n;) {
        uint64_t lo = 0, hi = 0;
        for (size_t end = i + std::min<size_t>(n - i, 1 << 20); i < end; i++) {
            int64_t v = get(p + i * W, W);
            uint64_t q = (uint64_t)(v * v);
            lo += q & 0xffffffff;
            hi += q >> 32;
        }
        uint64_t add = (hi << 32) + lo;
        h += (hi >> 32) + (add < lo);
        l += add;
        h += l < add;
    }
}

static void squares(const char *p, size_t width, size_t n, uint64_t &h, uint64_t &l) {
    (width == 1 ? squares<1> : width == 2 ? squares<2> : width == 3 ? squares<3> : squares<4>)(p, n, h, l);
}

Ranges detect_silence(const Audio &a, int min_silence_len, double silence_thresh, int seek_step, bool fused, const Cancel &cancel) {
    if (a.width < 1 || a.width > 4) {
        throw std::invalid_argument("bad sample width");
    }
    if (seek_step <= 0) {
        throw std::invalid_argument("seek_step must be positive");
    }
    if (min_silence_len < 0) {
        throw std::invalid_argument("min_silence_len must not be negative");
    }

    // python round, same as nearbyint
    size_t fw = a.channels * a.width;
    double frames = (double)(a.data.size() / fw);
    double ms = std::nearbyint(1000.0 * (frames / a.rate));
    if (ms > INT_MAX) {
        throw std::invalid_argument("too long for detect_silence");
    }
    int seg_len = (int)ms;
    if (seg_len < min_silence_len) {
        return {};
    }

    double thresh = std::pow(10.0, silence_thresh / 20) * (double)(1LL << (a.width * 8 - 1));

    // pydub compares the truncated rms, so rms <= thresh is about sum < (floor(thresh) + 1)^2 * n
    // audioop sums in a double that rounds, so close calls are decided by summing the slice like audioop
    // below 2^50 that sum is exact and one step is bigger than the sqrt and division can round, so no close calls
    // rms is never above 2^31 so a bigger thresh means everything is silent
    bool all = thresh >= 2147483648.0;
    uint64_t lim = thresh >= 0 && !all ? (uint64_t)thresh + 1 : 0;
    lim *= lim;

    // slice bounds truncate like _parse_position, and short slices count zeros at the end
    // the slices only move forward, so the 128 bit sum of squares is kept for the window and not for every ms
    double per_ms = a.rate / 1000.0;
    size_t total = a.data.size() / a.width;
    const char *p = a.data.data();
    size_t w = a.width;
    uint64_t h = 0, l = 0;
    size_t front = 0, back = 0;

    Ranges out;
    int cur = 0, prev = 0;
    bool any = false;
    auto check = [&](int i) {
        int j = i + min_silence_len;
        size_t s = (size_t)((double)i * per_ms), e = (size_t)((double)j * per_ms);
        size_t n = (e - s) * a.channels;
        uint64_t qh, ql;
        if (size_t end = std::min(e * a.channels, total); front < end) {
            squares(p + front * w, w, end - front, qh, ql);
            l += ql;
            h += qh + (l < ql);
            front = end;
        }
        if (size_t start = std::min(s * a.channels, total); back < start) {
            squares(p + back * w, w, start - back, qh, ql);
            h -= qh + (l < ql);
            l -= ql;
            back = start;
        }
        bool quiet = n == 0 ? thresh >= 0 : all;
        if (n > 0 && !all) {
            double sum = (double)h * 18446744073709551616.0 + (double)l;
            double top = (double)lim * (double)n;
            double slack = top * ((double)n + 16) * 0x1p-51;
            if (top < 0x1p50 || sum < top - slack || sum > top + slack) {
                quiet = sum < top;
            } else {
                size_t from = std::min(s * a.channels, total), to = std::min(e * a.channels, total);
                quiet = (unsigned int)sqrt(sumsq(std::string_view(p + from * w, (to - from) * w), w, fused) / (double)n) <= thresh;
            }
        }
        if (!quiet) {
            return;
        }
        if (any) {
            // two blips can make one slice loud while the silence runs on
            bool continuous = i == (long long)prev + seek_step;
            bool gap = i > prev + min_silence_len;
            if (!continuous && gap) {
                out.push_back({cur, prev + min_silence_len});
                cur = i;
            }
        } else {
            cur = i;
            any = true;
        }
        prev = i;
    };

    int last = seg_len - min_silence_len;
    for (long long i = 0; i <= last; i += seek_step) {
        if ((i / seek_step & 4095) == 0) {
            cancel();
        }
        check((int)i);
    }
    // last slice is always checked, like pydub
    if (last % seek_step) {
        check(last);
    }

    if (any) {
        out.push_back({cur, prev + min_silence_len});
    }
    return out;
}

long long quietest(const Audio &a, long long first, long long last, long long window, const Cancel &cancel) {
    if (a.width < 1 || a.width > 4 || a.channels < 1 || first < 0 || last < first || window < 1) {
        throw std::invalid_argument("bad range");
    }
    size_t total = a.data.size() / a.width;
    double per_ms = a.rate / 1000.0;
    auto at = [&](long long ms) {
        return std::min((size_t)((double)std::max(ms, 0LL) * per_ms) * a.channels, total);
    };
    // the power of each ms, from window / 2 before first to the end of the last window
    long long from = first - window / 2;
    std::vector<double> power((size_t)(last - first + window)), count(power.size());
    for (size_t i = 0; i < power.size(); i++) {
        if (i % 4096 == 0) {
            cancel();
        }
        for (size_t k = at(from + (long long)i), end = at(from + (long long)i + 1); k < end; k++) {
            double v = get(a.data.data() + k * a.width, a.width);
            power[i] += v * v;
            count[i]++;
        }
    }
    double best = INFINITY;
    long long start = first, run = 0, best_start = first, best_run = 0;
    for (long long ms = first; ms <= last; ms++) {
        if (ms % 4096 == 0) {
            cancel();
        }
        double sum = 0, n = 0;
        for (long long i = 0; i < window; i++) {
            sum += power[(size_t)(ms - first + i)];
            n += count[(size_t)(ms - first + i)];
        }
        // per sample, a window that hangs over the end is not quieter for it
        sum /= std::max(n, 1.0);
        if (sum > best) {
            run = 0;
            continue;
        }
        if (sum < best) {
            best = sum;
            run = best_run = 0;
        }
        if (!run++) {
            start = ms;
        }
        if (run > best_run) {
            best_run = run;
            best_start = start;
        }
    }
    return best_start + best_run / 2;
}

}
