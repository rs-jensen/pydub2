#include <algorithm>
#include <cstring>
#include <new>
#include <optional>
#include <stdexcept>

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#else
#include <sys/mman.h>
#endif

#include <FLAC/stream_encoder.h>
#include <vorbis/vorbisenc.h>
#include <opusenc.h>

#include "core.h"

namespace pydub2 {

// up to n frames of d as floats in wav order, a piece at a time so the whole file is never held as floats
static void floats(const Audio &a, std::string_view d, size_t n, std::vector<float> &out) {
    float scale = 1.0f / (float)(1u << (a.width * 8 - 1));
    out.resize(std::min(n * a.channels, d.size() / a.width));
    for (size_t i = 0; i < out.size(); i++) {
        out[i] = (float)get(d.data() + i * a.width, a.width) * scale;
    }
}

// the wav order of 3 to 8 channels is not the order vorbis and opus expect
static void vorbis_order(std::vector<float> &pcm, size_t c) {
    if (c < 3 || c > 8) {
        return;
    }
    float f[8];
    for (size_t i = 0; i < pcm.size() / c; i++) {
        for (size_t j = 0; j < c; j++) {
            f[order[c - 1][j]] = pcm[i * c + j];
        }
        memcpy(&pcm[i * c], f, c * sizeof(float));
    }
}

static void put32(std::string &s, size_t v) {
    for (int i = 0; i < 4; i++) {
        s += (char)(v >> (8 * i));
    }
}

static void put16(std::string &s, size_t v) {
    s += (char)v;
    s += (char)(v >> 8);
}

// same bytes as the wave module writes for pydub
std::string wav_head(const Audio &a) {
    if (a.data.size() > UINT32_MAX - 36) {
        throw std::runtime_error("a wav file holds 4 GB at most, flac has room for more");
    }
    uint32_t n = (uint32_t)a.data.size();
    std::string out = "RIFF";
    put32(out, 36 + n + (n & 1));
    out += "WAVEfmt ";
    put32(out, 16);
    put16(out, 1);
    put16(out, a.channels);
    put32(out, (size_t)a.rate);
    uint64_t byte_rate = (uint64_t)a.rate * a.channels * a.width;
    if (byte_rate > UINT32_MAX) {
        throw std::runtime_error("cant encode this");
    }
    put32(out, byte_rate);
    put16(out, a.channels * a.width);
    put16(out, a.width * 8);
    out += "data";
    put32(out, n);
    return out;
}

static void wav(const Audio &a, const Alloc &alloc) {
    uint32_t n = (uint32_t)a.data.size();
    std::string out = wav_head(a);
    size_t start = out.size();
    char *p = alloc(start + n + (n & 1));
    memcpy(p, out.data(), start);
    memcpy(p + start, a.data.data(), n);
    // 8 bit wav is unsigned
    if (a.width == 1) {
        for (size_t i = start; i < start + n; i++) {
            p[i] = (char)(p[i] + 128);
        }
    }
    if (n & 1) {
        p[start + n] = 0;
    }
}

// pages straight from the system, malloc can keep a freed block and the peak would not go down as they are copied out
static char *map(size_t n) {
#ifdef _WIN32
    void *p = VirtualAlloc(nullptr, n, MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE);
    if (!p) {
        throw std::bad_alloc();
    }
#else
    void *p = mmap(nullptr, n, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (p == MAP_FAILED) {
        throw std::bad_alloc();
    }
#endif
    return (char *)p;
}

static void unmap(char *p, size_t n) {
#ifdef _WIN32
    (void)n;
    VirtualFree(p, 0, MEM_RELEASE);
#else
    munmap(p, n);
#endif
}

// the encoded file in blocks, a string that grows is copied over and over and then once more into the bytes python gets
struct Sink {
    static constexpr size_t block = 1 << 20;
    std::vector<char *> blocks;
    uint64_t pos = 0, size = 0; // a writer goes past 4 GB on 32 bit too

    Sink() = default;
    Sink(const Sink &) = delete;
    ~Sink() {
        for (char *b : blocks) {
            if (b) {
                unmap(b, block);
            }
        }
    }

    void write(const char *buf, size_t len) {
        while ((uint64_t)blocks.size() * block < pos + len) {
            blocks.reserve(blocks.size() + 1);
            blocks.push_back(map(block));
        }
        for (size_t done = 0; done < len;) {
            size_t at = (size_t)((pos + done) % block), n = std::min(len - done, block - at);
            char *&b = blocks[(size_t)((pos + done) / block)];
            if (!b) {
                b = map(block); // drained already, libFLAC goes back to the stream info at the end
            }
            memcpy(b + at, buf + done, n);
            done += n;
        }
        pos += len;
        size = std::max(size, pos);
    }

    // bytes from to to, each block is let go once it has been copied
    char *drain(char *out, uint64_t from, uint64_t to) {
        while (from < to) {
            size_t at = (size_t)(from % block), n = (size_t)std::min<uint64_t>(to - from, block - at);
            char *&b = blocks[(size_t)(from / block)];
            memcpy(out, b + at, n);
            out += n;
            from += n;
            if (from % block == 0) {
                unmap(b, block);
                b = nullptr;
            }
        }
        return out;
    }

    // the same, one new piece at most a block long for each step, so the file is never held whole twice
    void pieces(const Alloc &piece, uint64_t from, uint64_t to) {
        while (from < to) {
            size_t n = (size_t)std::min<uint64_t>(to - from, block - from % block);
            drain(piece(n), from, from + n);
            from += n;
        }
    }
};

void Encoder::write(std::string_view data, const Cancel &cancel) {
    size_t full = step * a.channels * a.width;
    if (done) {
        throw std::runtime_error("cant encode this");
    }
    // an error leaves the codec in a state that cant go on
    done = true;
    if (!rest.empty()) {
        size_t k = std::min(full - rest.size(), data.size());
        rest.append(data.data(), k);
        data.remove_prefix(k);
        if (rest.size() == full) {
            frames(rest);
            rest.clear();
        }
    }
    for (; data.size() >= full; data.remove_prefix(full)) {
        cancel();
        frames(data);
    }
    rest.append(data.data(), data.size());
    done = false;
}

void Encoder::finish() {
    if (done) {
        throw std::runtime_error("cant encode this");
    }
    done = true;
    if (!rest.empty()) {
        frames(rest);
    }
    end();
}

void Encoder::whole(const Alloc &alloc, const Alloc &) {
    memcpy(alloc(out.size()), out.data(), out.size());
}

std::string Encoder::take() {
    std::string s;
    s.swap(out);
    return s;
}

// decode.cpp has structs of the same name
namespace {
struct Flac : Encoder {
    static constexpr size_t info = 42; // fLaC and the stream info, libFLAC fills in the length and the md5 at the end
    Sink s;
    std::string top = std::string(info, 0), comment;
    FLAC__StreamEncoder *enc = FLAC__stream_encoder_new();
    std::vector<FLAC__int32> buf;
    uint64_t given = 0;

    static FLAC__StreamEncoderWriteStatus put(const FLAC__StreamEncoder *, const FLAC__byte b[], size_t len, uint32_t,
                                              uint32_t, void *user) {
        Flac &f = *(Flac *)user;
        try {
            if (f.s.pos < info) {
                memcpy(&f.top[f.s.pos], b, std::min<size_t>(len, info - (size_t)f.s.pos));
            }
            f.s.write((const char *)b, len);
        } catch (...) {
            return FLAC__STREAM_ENCODER_WRITE_STATUS_FATAL_ERROR;
        }
        return FLAC__STREAM_ENCODER_WRITE_STATUS_OK;
    }

    static FLAC__StreamEncoderSeekStatus seek(const FLAC__StreamEncoder *, FLAC__uint64 pos, void *user) {
        ((Flac *)user)->s.pos = pos;
        return FLAC__STREAM_ENCODER_SEEK_STATUS_OK;
    }

    static FLAC__StreamEncoderTellStatus tell(const FLAC__StreamEncoder *, FLAC__uint64 *pos, void *user) {
        *pos = ((Flac *)user)->s.pos;
        return FLAC__STREAM_ENCODER_TELL_STATUS_OK;
    }

    Flac(const Audio &in, const Tags &tags) : Encoder(in) {
        if (!enc) {
            throw std::bad_alloc();
        }
        // its block size is the biggest standard one under 105 ms
        uint32_t sizes[] = {16, 192, 256, 512, 576, 1024, 1152, 2048, 2304, 4096, 4608, 8192, 16384};
        step = sizes[0];
        for (uint32_t b : sizes) {
            if (b <= (uint64_t)a.rate * 105 / 1000) {
                step = b;
            }
        }
        // a file of the samples as they are, a header on each block and the stream info, and the comment block that is put in
        if (!tags.empty()) {
            // not through libFLAC, its metadata calls drop keys and values ffmpeg writes as they are
            std::string c;
            put32(c, strlen(FLAC__VENDOR_STRING));
            c += FLAC__VENDOR_STRING;
            put32(c, tags.size());
            for (auto &t : tags) {
                put32(c, t.first.size() + 1 + t.second.size());
                c += t.first + "=" + t.second;
            }
            if (c.size() >= 1 << 24) {
                FLAC__stream_encoder_delete(enc);
                throw std::runtime_error("cant encode this");
            }
            comment = "\x84";
            comment += (char)(c.size() >> 16);
            comment += (char)(c.size() >> 8);
            comment += (char)c.size();
            comment += c;
        }
        buf.resize(step * a.channels);
    }

    ~Flac() override {
        FLAC__stream_encoder_delete(enc);
    }

    void start(size_t frames) {
        FLAC__stream_encoder_set_channels(enc, (uint32_t)a.channels);
        // ffmpeg writes 8 bit as 16 and 32 bit as 24, so do we
        FLAC__stream_encoder_set_bits_per_sample(enc, a.width == 1 ? 16 : a.width == 4 ? 24 : (uint32_t)a.width * 8);
        FLAC__stream_encoder_set_blocksize(enc, (uint32_t)step);
        FLAC__stream_encoder_set_sample_rate(enc, (uint32_t)a.rate);
        // rates over 65535 that are not a multiple of 10 are outside the subset, ffmpeg writes them
        FLAC__stream_encoder_set_streamable_subset(enc, false);
        FLAC__stream_encoder_set_total_samples_estimate(enc, frames);
        if (FLAC__stream_encoder_init_stream(enc, put, seek, tell, nullptr, this) != FLAC__STREAM_ENCODER_INIT_STATUS_OK) {
            throw std::runtime_error("cant encode this");
        }
    }

    void frames(std::string_view d) override {
        size_t n = std::min(d.size() / a.width, buf.size());
        for (size_t i = 0; i < n; i++) {
            int32_t v = get(d.data() + i * a.width, a.width);
            buf[i] = a.width == 1 ? v * 256 : a.width == 4 ? v >> 8 : v;
        }
        if (!FLAC__stream_encoder_process_interleaved(enc, buf.data(), (uint32_t)(n / a.channels))) {
            throw std::runtime_error("cant encode this");
        }
    }

    void end() override {
        if (!FLAC__stream_encoder_finish(enc)) {
            throw std::runtime_error("cant encode this");
        }
    }

    // libflac wrote its own comment block after the stream info, ours takes its place
    size_t old() const {
        if (comment.empty()) {
            return 0;
        }
        if (s.size < info + 4) {
            throw std::runtime_error("cant encode this");
        }
        const char *b = s.blocks[0];
        size_t n = 4 + ((uint8_t)b[43] << 16 | (uint8_t)b[44] << 8 | (uint8_t)b[45]);
        if (s.size < info + n) {
            throw std::runtime_error("cant encode this");
        }
        return n;
    }

    void whole(const Alloc &alloc, const Alloc &piece) override {
        size_t cut = old();
        uint64_t at = comment.empty() ? s.size : info;
        if (piece) {
            s.pieces(piece, 0, at);
            if (!comment.empty()) {
                memcpy(piece(comment.size()), comment.data(), comment.size());
            }
            s.pieces(piece, at + cut, s.size);
            return;
        }
        char *p = alloc(s.size - cut + comment.size());
        p = s.drain(p, 0, at);
        memcpy(p, comment.data(), comment.size());
        s.drain(p + comment.size(), at + cut, s.size);
    }

    std::string take() override {
        std::string r;
        if (!given) {
            size_t cut = old();
            r = top + comment;
            given = info + cut;
        }
        size_t at = r.size();
        r.resize(at + (size_t)(s.size - given));
        s.drain(&r[0] + at, given, s.size);
        given = s.size;
        return r;
    }

    std::string head() override {
        return top;
    }
};
}

static void pages(ogg_stream_state *os, std::string &out) {
    ogg_page og;
    while (ogg_stream_flush(os, &og)) {
        out.append((char *)og.header, (size_t)og.header_len);
        out.append((char *)og.body, (size_t)og.body_len);
    }
}

// audio pages cut where ffmpeg's muxer cuts them, as its demuxer only trims the end padding for some page layouts
struct Pager {
    ogg_stream_state *os;
    std::string &out;
    int64_t rate;
    int64_t start; // in samples, ffmpeg starts the first page half a short block before 0
    int64_t gran = -1;
    long segs = 0, size = 0;

    // ffmpeg's av_rescale_q to microseconds, nearest with halves away from zero
    int64_t us(int64_t g) const {
        int64_t r = ((g < 0 ? -g : g) * 1000000 + rate / 2) / rate;
        return g < 0 ? -r : r;
    }

    void flush() {
        ogg_page og;
        if (ogg_stream_flush_fill(os, &og, 0x7fffffff)) {
            out.append((char *)og.header, (size_t)og.header_len);
            out.append((char *)og.body, (size_t)og.body_len);
        }
        start = gran;
        gran = -1;
        segs = size = 0;
    }

    void add(ogg_packet &op) {
        if (size && 65025 - size < op.bytes) {
            flush();
        }
        ogg_stream_packetin(os, &op);
        long total = op.bytes / 255 + 1, left = op.bytes;
        for (long i = 0; i < total;) {
            long n = std::min(total - i, 255 - segs), len = std::min(left, n * 255);
            segs += n;
            size += len;
            left -= len;
            i += n;
            if (i == total) {
                gran = op.granulepos;
            }
            if (segs == 255 || us(gran) - us(start) >= 1000000) {
                flush();
            }
        }
    }
};

static void blocks(vorbis_dsp_state *vd, vorbis_block *vb, Pager &pg) {
    ogg_packet op;
    while (vorbis_analysis_blockout(vd, vb) == 1) {
        vorbis_analysis(vb, nullptr);
        vorbis_bitrate_addblock(vb);
        while (vorbis_bitrate_flushpacket(vd, &op)) {
            pg.add(op);
        }
    }
}

namespace {
struct Ogg : Encoder {
    // all zero is a state the clear calls take
    vorbis_info vi{};
    vorbis_comment vc{};
    vorbis_dsp_state vd{};
    vorbis_block vb{};
    ogg_stream_state os{};
    std::optional<Pager> pg;
    std::vector<float> pcm;

    explicit Ogg(const Audio &in) : Encoder(in) {
        // 64 frames at a time like ffmpeg, libvorbis extrapolates back from the start with what it has when it first can
        step = 64;
    }

    ~Ogg() override {
        ogg_stream_clear(&os);
        vorbis_block_clear(&vb);
        vorbis_dsp_clear(&vd);
        vorbis_comment_clear(&vc);
        vorbis_info_clear(&vi);
    }

    void start(int bitrate, const Tags &tags) {
        vorbis_info_init(&vi);
        // q 3 like ffmpeg when no bitrate is given, and with a bitrate ffmpeg turns the slow rate management off
        long ch = (long)a.channels;
        int err = bitrate ? vorbis_encode_setup_managed(&vi, ch, a.rate, -1, bitrate, -1)
                          : vorbis_encode_setup_vbr(&vi, ch, a.rate, 0.3f);
        if (!err && bitrate) {
            err = vorbis_encode_ctl(&vi, OV_ECTL_RATEMANAGE2_SET, nullptr);
        }
        if (!err) {
            err = vorbis_encode_setup_init(&vi);
        }
        if (err) {
            throw std::runtime_error("cant encode this");
        }
        vorbis_comment_init(&vc);
        for (auto &t : tags) {
            vorbis_comment_add(&vc, (t.first + "=" + t.second).c_str());
        }
        vorbis_analysis_init(&vd, &vi);
        vorbis_block_init(&vd, &vb);
        ogg_stream_init(&os, 1);
        ogg_packet h1, h2, h3;
        vorbis_analysis_headerout(&vd, &vc, &h1, &h2, &h3);
        ogg_stream_packetin(&os, &h1);
        ogg_stream_packetin(&os, &h2);
        ogg_stream_packetin(&os, &h3);
        pages(&os, out);
        pg.emplace(Pager{&os, out, a.rate, -vorbis_info_blocksize(&vi, 0) / 2});
    }

    void frames(std::string_view d) override {
        floats(a, d, step, pcm);
        vorbis_order(pcm, a.channels);
        size_t n = pcm.size() / a.channels;
        float **buf = vorbis_analysis_buffer(&vd, (int)n);
        for (size_t i = 0; i < n; i++) {
            for (size_t c = 0; c < a.channels; c++) {
                buf[c][i] = pcm[i * a.channels + c];
            }
        }
        vorbis_analysis_wrote(&vd, (int)n);
        blocks(&vd, &vb, *pg);
    }

    void end() override {
        vorbis_analysis_wrote(&vd, 0);
        blocks(&vd, &vb, *pg);
        pg->flush();
    }
};
}

static int opus_write(void *user, const unsigned char *p, opus_int32 len) {
    try {
        ((std::string *)user)->append((const char *)p, (size_t)len);
    } catch (...) {
        return 1;
    }
    return 0;
}

static int opus_close(void *) {
    return 0;
}

namespace {
struct Opus : Encoder {
    OggOpusEnc *enc = nullptr;
    std::vector<float> pcm;
    bool any = false;

    explicit Opus(const Audio &in) : Encoder(in) {
        step = 1 << 16; // it takes the frame count as an int
    }

    ~Opus() override {
        if (enc) {
            ope_encoder_destroy(enc);
        }
    }

    static void check(int err) {
        if (err) {
            throw std::runtime_error("cant encode this");
        }
    }

    void start(int bitrate, const Tags &tags) {
        static const OpusEncCallbacks cb = {opus_write, opus_close};
        OggOpusComments *com = ope_comments_create();
        for (auto &t : tags) {
            ope_comments_add(com, t.first.c_str(), t.second.c_str());
        }
        int err = 0;
        enc = ope_encoder_create_callbacks(&cb, &out, com, a.rate, (int)a.channels, a.channels > 2, &err);
        ope_comments_destroy(com);
        check(!enc);
        // ffmpeg: 64k per stream plus 32k per coupled pair, plain vbr, no padding in the tags
        int streams[] = {1, 1, 2, 2, 3, 4, 5, 5}, pairs[] = {0, 1, 1, 2, 2, 2, 2, 3};
        if (!bitrate && a.channels <= 8) {
            bitrate = 64000 * streams[a.channels - 1] + 32000 * pairs[a.channels - 1];
        }
        if (bitrate) {
            check(ope_encoder_ctl(enc, OPUS_SET_BITRATE(bitrate)));
        }
        check(ope_encoder_ctl(enc, OPUS_SET_VBR_CONSTRAINT(0)));
        check(ope_encoder_ctl(enc, OPE_SET_COMMENT_PADDING(0)));
        // ffmpeg encodes at the next rate opus has, which caps the bandwidth
        int band = a.rate <= 8000 ? OPUS_BANDWIDTH_NARROWBAND : a.rate <= 12000 ? OPUS_BANDWIDTH_MEDIUMBAND
                 : a.rate <= 16000 ? OPUS_BANDWIDTH_WIDEBAND : a.rate <= 24000 ? OPUS_BANDWIDTH_SUPERWIDEBAND
                                                                                : OPUS_BANDWIDTH_FULLBAND;
        check(ope_encoder_ctl(enc, OPUS_SET_MAX_BANDWIDTH(band)));
    }

    void frames(std::string_view d) override {
        floats(a, d, step, pcm);
        vorbis_order(pcm, a.channels);
        check(ope_encoder_write_float(enc, pcm.data(), (int)(pcm.size() / a.channels)));
        any = true;
    }

    void end() override {
        if (!any) {
            // libopusenc before 0.3 asserts in the drain when nothing was written, an empty write starts the stream first
            float none = 0;
            check(ope_encoder_write_float(enc, &none, 0));
        }
        check(ope_encoder_drain(enc));
    }
};
}

std::unique_ptr<Encoder> encoder(const Audio &a, const std::string &format, int bitrate, const Tags &tags) {
    if (a.width < 1 || a.width > 4) {
        throw std::invalid_argument("bad sample width");
    }
    if (format == "flac") {
        if (a.channels > 8) {
            throw std::runtime_error("cant encode this");
        }
        auto e = std::make_unique<Flac>(a, tags);
        e->start(a.data.size() / a.width / a.channels);
        return e;
    }
    if (format == "ogg") {
        auto e = std::make_unique<Ogg>(a);
        e->start(bitrate, tags);
        return e;
    }
    if (format == "opus") {
        // libopusenc corrupts the heap when it resamples up from below about 90 hz, and down from 1 GHz takes minutes
        if (a.rate < 100 || a.rate > 768000) {
            throw std::runtime_error("cant encode this");
        }
        auto e = std::make_unique<Opus>(a);
        e->start(bitrate, tags);
        return e;
    }
    throw std::invalid_argument("cant write this format");
}

void encode(const Audio &a, const std::string &format, int bitrate, const Tags &tags, const Cancel &cancel,
            const Alloc &alloc, const Alloc &piece) {
    if (format == "wav") {
        if (a.width < 1 || a.width > 4) {
            throw std::invalid_argument("bad sample width");
        }
        return wav(a, alloc);
    }
    std::unique_ptr<Encoder> e = encoder(a, format, bitrate, tags);
    e->write(a.data, cancel);
    e->finish();
    e->whole(alloc, piece);
}

}
