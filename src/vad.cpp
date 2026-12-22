#include <algorithm>
#include <climits>
#include <cmath>
#include <cstring>
#include <stdexcept>
#include <memory>
#include <vector>

#include <samplerate.h>

#include "core.h"
#include "silero_weights.h"

namespace pydub2 {

// the weights flipped so the output index is last and the loops over outputs run on neighbours in memory
static std::vector<float> flip(const float *w, size_t rows, size_t cols) {
    std::vector<float> t(rows * cols);
    for (size_t r = 0; r < rows; r++) {
        for (size_t c = 0; c < cols; c++) {
            t[c * rows + r] = w[r * cols + c];
        }
    }
    return t;
}

struct Net {
    std::vector<float> basis; // [256][258], the cos part then the sin part
    std::vector<float> enc0, enc1, enc2, enc3; // [cin * 3][cout]
    std::vector<float> ih, hh; // [128][512]
};

static Net load() {
    Net n;
    // silero's stft weights are just a periodic hann times cos and sin, so build them instead of shipping them
    double pi = std::acos(-1.0);
    n.basis.resize(256 * 258);
    for (unsigned k = 0; k < 129; k++) {
        for (unsigned i = 0; i < 256; i++) {
            double win = 0.5 - 0.5 * std::cos(2 * pi * i / 256);
            double a = 2 * pi * ((k * i) % 256) / 256;
            n.basis[i * 258 + k] = (float)(win * std::cos(a));
            n.basis[i * 258 + 129 + k] = (float)(-win * std::sin(a));
        }
    }
    n.enc0 = flip(enc0_w, 128, 129 * 3);
    n.enc1 = flip(enc1_w, 64, 128 * 3);
    n.enc2 = flip(enc2_w, 64, 64 * 3);
    n.enc3 = flip(enc3_w, 128, 64 * 3);
    n.ih = flip(ih_w, 512, 128);
    n.hh = flip(hh_w, 512, 128);
    return n;
}

static void madd(float *__restrict out, const float *__restrict w, float v, int n) {
    for (int i = 0; i < n; i++) {
        out[i] += w[i] * v;
    }
}

// kernel 3, pad 1, then relu. in is [t][cin], out is [t out][cout]
static int conv(const float *in, int cin, int t, const std::vector<float> &w, const float *b, int cout, int stride,
                float *out) {
    int tout = (t - 1) / stride + 1;
    for (int j = 0; j < tout; j++) {
        std::copy(b, b + cout, out + j * cout);
    }
    for (int i = 0; i < cin; i++) {
        for (int k = 0; k < 3; k++) {
            for (int j = 0; j < tout; j++) {
                int p = j * stride + k - 1;
                if (p >= 0 && p < t) {
                    madd(out + j * cout, w.data() + (i * 3 + k) * cout, in[p * cin + i], cout);
                }
            }
        }
    }
    for (int i = 0; i < tout * cout; i++) {
        out[i] = out[i] > 0 ? out[i] : 0;
    }
    return tout;
}

static void gates(float *__restrict g, const float *__restrict a, float x, const float *__restrict b, float y) {
    for (int r = 0; r < 512; r++) {
        g[r] += a[r] * x + b[r] * y;
    }
}

static float sigmoid(float x) {
    return 1 / (1 + std::exp(-x));
}

static const Net &shared() {
    static const Net net = load();
    return net;
}

// x is fed in 16 khz mono, one probability per 512 samples like silero's get_speech_timestamps
struct Probs {
    const Net &net = shared();
    const Cancel *cancel = nullptr;
    std::vector<float> out;
    float buf[640] = {0}, h[128] = {0}, c[128] = {0}, win[512] = {0};
    size_t have = 0;

    void feed(const float *x, size_t n) {
        for (size_t i = 0; i < n; i++) {
            win[have++] = x[i];
            if (have == 512) {
                run();
            }
        }
    }

    void finish() {
        if (have) {
            run();
        }
    }

    void run() {
        float acc[4 * 258], mag[4 * 129], e0[4 * 128], e1[2 * 64], e2[64], e3[128], g[512];
        (*cancel)();
        // 64 samples of context from the last window, then reflect pad 64 on the right
        std::memmove(buf, buf + 512, 64 * sizeof(float));
        for (size_t i = 0; i < 512; i++) {
            buf[64 + i] = i < have ? win[i] : 0;
        }
        have = 0;
        for (int i = 0; i < 64; i++) {
            buf[576 + i] = buf[574 - i];
        }

        memset(acc, 0, sizeof(acc));
        for (int n = 0; n < 256; n++) {
            for (int t = 0; t < 4; t++) {
                madd(acc + t * 258, net.basis.data() + n * 258, buf[t * 128 + n], 258);
            }
        }
        for (int t = 0; t < 4; t++) {
            for (int k = 0; k < 129; k++) {
                float re = acc[t * 258 + k], im = acc[t * 258 + 129 + k];
                mag[t * 129 + k] = std::sqrt(re * re + im * im);
            }
        }

        int t = conv(mag, 129, 4, net.enc0, enc0_b, 128, 1, e0);
        t = conv(e0, 128, t, net.enc1, enc1_b, 64, 2, e1);
        t = conv(e1, 64, t, net.enc2, enc2_b, 64, 2, e2);
        conv(e2, 64, t, net.enc3, enc3_b, 128, 1, e3);

        // lstm cell, torch gate order i f g o
        for (int r = 0; r < 512; r++) {
            g[r] = ih_b[r] + hh_b[r];
        }
        for (int i = 0; i < 128; i++) {
            gates(g, net.ih.data() + i * 512, e3[i], net.hh.data() + i * 512, h[i]);
        }
        float o = out_b[0];
        for (int i = 0; i < 128; i++) {
            c[i] = sigmoid(g[128 + i]) * c[i] + sigmoid(g[i]) * std::tanh(g[256 + i]);
            h[i] = sigmoid(g[384 + i]) * std::tanh(c[i]);
            o += out_w[i] * (h[i] > 0 ? h[i] : 0);
        }
        out.push_back(sigmoid(o));
    }
};

struct SpeechState {
    Probs probs;
    int rate;
    size_t channels, width;
    long long full; // 128, 32768, 2^23 or 2^31
    float scale;
    std::unique_ptr<SRC_STATE, decltype(&src_delete)> src{nullptr, src_delete};
    SRC_DATA d = {};
    long long in = 0, made = 0; // frames in, 16 khz frames out
    std::vector<float> buf, out, x;

    // integer frames to the net, mixed down like the samples of the file. n frames of v[frame * channels + channel]
    void mix(const long long *v, size_t n) {
        x.resize(n);
        for (size_t i = 0; i < n; i++) {
            float sum = 0;
            for (size_t ch = 0; ch < channels; ch++) {
                sum += (float)v[i * channels + ch];
            }
            x[i] = sum * scale;
        }
        probs.feed(x.data(), n);
    }

    // what resample gives: each channel at 16 khz, rounded back to integers, up to the rounded length at the end
    void push(const float *data, long long n, bool end) {
        d.data_in = data;
        d.input_frames = n;
        d.end_of_input = end;
        long long want = end ? std::llrint((double)in * d.src_ratio) : LLONG_MAX; // half to even, like python round
        std::vector<long long> v;
        do {
            d.data_out = out.data();
            d.output_frames = (long)std::min<long long>((long long)(out.size() / channels), want - made);
            if (!d.output_frames) {
                break;
            }
            if (int err = src_process(src.get(), &d)) {
                throw std::runtime_error(src_strerror(err));
            }
            size_t k = (size_t)d.output_frames_gen;
            v.resize(k * channels);
            for (size_t i = 0; i < k * channels; i++) {
                long long q = std::llround(out[i] * (float)full);
                v[i] = std::min(full - 1, std::max(-full, q));
            }
            mix(v.data(), k);
            made += (long long)k;
            d.data_in += d.input_frames_used * (long)channels;
            d.input_frames -= d.input_frames_used;
        } while (d.input_frames > 0 || (end && d.output_frames_gen > 0));
        // zeros where libsamplerate makes fewer frames than the rounded length
        if (end && made < want) {
            v.assign((size_t)(want - made) * channels, 0);
            mix(v.data(), (size_t)(want - made));
            made = want;
        }
    }
};

Speech::Speech(int rate, size_t channels, size_t width) : s(new SpeechState) {
    if (width < 1 || width > 4) {
        throw std::invalid_argument("bad sample width");
    }
    if (channels < 1 || channels > 65535 || rate < 1) {
        throw std::invalid_argument("bad rate or channels");
    }
    if (rate != 16000 && (16000LL > 256LL * rate || rate > 256LL * 16000)) {
        throw std::runtime_error("rates too far apart");
    }
    s->rate = rate;
    s->channels = channels;
    s->width = width;
    s->full = 1LL << (8 * width - 1);
    s->scale = (float)(1.0 / ((double)s->full * (double)channels));
    if (rate != 16000) {
        int err = 0;
        s->src.reset(src_new(SRC_SINC_MEDIUM_QUALITY, (int)channels, &err));
        if (!s->src) {
            throw std::runtime_error(src_strerror(err));
        }
        s->d.src_ratio = 16000.0 / rate;
        s->out.resize(32768 * channels);
    }
}

Speech::~Speech() {}

void Speech::feed(std::string_view pcm, const Cancel &cancel) {
    SpeechState &t = *s;
    t.probs.cancel = &cancel;
    size_t fw = t.width * t.channels;
    if (pcm.size() % fw) {
        throw std::invalid_argument("not whole frames");
    }
    const uint8_t *p = (const uint8_t *)pcm.data();
    size_t left = pcm.size() / fw;
    std::vector<long long> v;
    while (left) {
        size_t k = std::min<size_t>(left, 65536);
        v.resize(k * t.channels);
        for (size_t i = 0; i < k * t.channels; i++, p += t.width) {
            long long q = 0;
            for (size_t j = t.width; j--;) {
                q = q * 256 + p[j];
            }
            v[i] = q >= t.full ? q - 2 * t.full : q;
        }
        t.in += (long long)k;
        if (t.src) {
            t.buf.resize(k * t.channels);
            for (size_t i = 0; i < k * t.channels; i++) {
                t.buf[i] = (float)v[i] / (float)t.full;
            }
            t.push(t.buf.data(), (long long)k, false);
        } else {
            t.mix(v.data(), k);
            t.made += (long long)k;
        }
        left -= k;
    }
}

Ranges Speech::finish(double threshold, int min_speech_ms, int min_silence_ms, const Cancel &cancel) {
    SpeechState &t = *s;
    t.probs.cancel = &cancel;
    if (t.src) {
        t.push(nullptr, 0, true);
    }
    t.probs.finish();
    const std::vector<float> &probs = t.probs.out;
    long long n = t.made;

    // get_speech_timestamps from silero with no padding and no max speech length, in samples
    long long min_speech = 16LL * min_speech_ms, min_silence = 16LL * min_silence_ms;
    double neg = std::max(threshold - 0.15, 0.01); // at 0 or below no speech would end
    Ranges out;
    bool on = false;
    long long start = 0, temp_end = 0;
    for (size_t i = 0; i < probs.size(); i++) {
        long long pos = 512LL * (long long)i;
        if (probs[i] >= threshold) {
            temp_end = 0;
        }
        if (probs[i] >= threshold && !on) {
            on = true;
            start = pos;
            continue;
        }
        if (probs[i] < neg && on) {
            if (!temp_end) {
                temp_end = pos;
            }
            if (pos - temp_end < min_silence) {
                continue;
            }
            if (temp_end - start > min_speech) {
                out.push_back({(int)(start / 16), (int)(temp_end / 16)});
            }
            on = false;
            temp_end = 0;
        }
    }
    if (on && n - start > min_speech) {
        out.push_back({(int)(start / 16), (int)(n / 16)});
    }
    return out;
}

Ranges detect_speech(const Audio &in, double threshold, int min_speech_ms, int min_silence_ms, const Cancel &cancel) {
    Speech sp(in.rate, in.channels, in.width);
    sp.feed(in.data, cancel);
    return sp.finish(threshold, min_speech_ms, min_silence_ms, cancel);
}

}
