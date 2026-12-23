#include <algorithm>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <deque>
#include <memory>
#include <mutex>
#include <stdexcept>
#include <string>
#include <vector>

// from_file reads a wav at any rate, through python's wave module, so stream has to as well
#define DRWAV_MAX_SAMPLE_RATE 0x7FFFFFFF
#define DR_WAV_IMPLEMENTATION
#define DR_FLAC_IMPLEMENTATION
#define DR_MP3_IMPLEMENTATION
#define DR_MP3_FLOAT_OUTPUT
#include "third_party/dr_wav.h"
#include "third_party/dr_flac.h"
#include "third_party/dr_mp3.h"
#define STB_VORBIS_HEADER_ONLY
#include "third_party/stb_vorbis.c"
extern "C" void crc32_init(void); // not static in our copy
#include <opusfile.h>
#ifdef __APPLE__
#include <AudioToolbox/AudioToolbox.h>
#include <pthread.h>
#endif

#include "core.h"
#ifdef _WIN32
#include "mf.h"
#endif

#ifdef _WIN32
#define fseeko _fseeki64
#define ftello _ftelli64
#endif

namespace pydub2 {

static void fail() {
    throw std::runtime_error("cant read this file");
}

// same rounding and clipping as ffmpegs float to int. nan and huge values are whatever the cpu does, like in ffmpeg
static void put(char *out, const float *f, size_t n, int width) {
    for (size_t i = 0; i < n; i++) {
        if (width == 2) {
            long v = lrintf(f[i] * 32768.0f);
            int16_t s = v > 32767 ? 32767 : v < -32768 ? -32768 : (int16_t)v;
            memcpy(out + i * 2, &s, 2);
        } else {
            long long v = llrintf(f[i] * 2147483648.0f);
            int32_t s = v > INT32_MAX ? INT32_MAX : v < INT32_MIN ? INT32_MIN : (int32_t)v;
            memcpy(out + i * 4, &s, 4);
        }
    }
}

// a file or a piece of memory
struct Input {
    FILE *f = NULL;
    const uint8_t *buf = NULL;
    uint64_t len = 0, pos = 0;
    uint64_t base = 0;  // len and pos count from here, behind an id3 tag
    uint64_t file = 0;  // where f stands, counted from its start
    bool rf64 = false;  // the riff size of an rf64 is read as 0xffffffff, which is all dr_wav takes
};

static size_t in_read(void *u, void *out, size_t n) {
    Input *in = (Input *)u;
    n = (size_t)std::min<uint64_t>(n, in->len - std::min(in->len, in->pos));
    if (in->f) {
        n = fread(out, 1, n, in->f);
        in->file += n;
    } else if (n) {
        memcpy(out, in->buf + in->base + in->pos, n);
    }
    for (uint64_t i = in->pos; in->rf64 && i < 8 && i < in->pos + n; i++) {
        if (i >= 4) {
            ((uint8_t *)out)[i - in->pos] = 0xff;
        }
    }
    in->pos += n;
    return n;
}

// ffmpegs double to s64, it saturates and nan is whatever the cpu does
static int64_t to_s64(double x) {
    x *= 9223372036854775808.0;
    return x >= 9223372036854775808.0 ? INT64_MAX : x <= -9223372036854775808.0 ? INT64_MIN : llrint(x);
}

static uint32_t be32(const uint8_t *h) {
    return (uint32_t)h[0] << 24 | (uint32_t)h[1] << 16 | (uint32_t)h[2] << 8 | h[3];
}

static uint32_t le32(const uint8_t *p) {
    return (uint32_t)p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

static bool in_seek(Input *in, int64_t off, int origin) {
    int64_t at = off + (origin == SEEK_SET ? 0 : origin == SEEK_CUR ? (int64_t)in->pos : (int64_t)in->len);
    if (at < 0 || at > (int64_t)in->len) {
        return false;
    }
    if (in->f) {
        // a short step ahead is read, not sought: after fseeko macOS fills the whole buffer again, which took 10 s for a
        // million tiny chunks
        uint64_t to = in->base + (uint64_t)at;
        char b[4096];
        if (to < in->file || to - in->file > 1 << 16) {
            if (fseeko(in->f, (int64_t)to, SEEK_SET)) {
                return false;
            }
            in->file = to;
        }
        while (in->file < to) {
            size_t k = fread(b, 1, (size_t)std::min<uint64_t>(to - in->file, sizeof(b)), in->f);
            if (!k) {
                return false;
            }
            in->file += k;
        }
    }
    in->pos = (uint64_t)at;
    return true;
}

// a position that is too big turns negative and in_seek says no
static bool seek_to(Input *in, uint64_t at) {
    return in_seek(in, (int64_t)at, SEEK_SET);
}

static_assert(DRWAV_SEEK_CUR == SEEK_CUR && DRWAV_SEEK_END == SEEK_END && DRFLAC_SEEK_CUR == SEEK_CUR &&
              DRFLAC_SEEK_END == SEEK_END, "dr seek origins");

// the dr libs all want the same three, only the enum type differs
template <class O> static uint32_t dr_seek(void *u, int off, O origin) {
    return in_seek((Input *)u, off, (int)origin);
}

static uint32_t dr_tell(void *u, long long *at) {
    Input *in = (Input *)u;
    *at = (long long)in->pos;
    return 1;
}

struct Dec : Decoder {
    Input in;
    virtual void init() = 0;
    ~Dec() {
        if (in.f) {
            fclose(in.f);
        }
    }
};

// AC-3, DTS or S/PDIF behind a 16 bit pcm header, which ffmpeg reads. shortcut: only the first 8 KB are looked at,
// ffmpeg looks further in
static bool wav_coded(Input &in, uint64_t at, uint64_t size) {
    uint8_t b[8192];
    size_t n = seek_to(&in, at) ? in_read(&in, b, (size_t)std::min<uint64_t>(size, sizeof(b))) : 0;
    // an AC-3 or E-AC-3 frame from the first byte, and the next one where its length says
    auto sync = [&](size_t p) { return p + 6 <= n && b[p] == 0x0b && b[p + 1] == 0x77; };
    if (sync(0)) {
        static const int kbps[] = {32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384, 448, 512, 576, 640};
        int rate = b[4] >> 6, code = b[4] & 63, id = b[5] >> 3;
        if (id > 10 && id <= 16) {
            return sync(2 * (((size_t)(b[2] & 7) << 8 | b[3]) + 1));
        }
        if (id <= 10 && rate < 3 && code < 38) {
            int r = kbps[code >> 1];
            return sync(2 * (size_t)(rate == 0 ? r * 2 : rate == 1 ? r * 96000 / 44100 + (code & 1) : r * 3));
        }
    }
    // without a branch first, so the compiler does 8 samples at a time and nearly every wav ends here. the sync words
    // are written as the little endian samples they make
    uint16_t w[sizeof(b) / 2];
    memcpy(w, b, n);
    int hit = 0;
    for (size_t i = 0; i + 1 < n / 2; i++) {
        uint16_t x = w[i], y = w[i + 1];
        hit |= ((x == 0xf872) & (y == 0x4e1f)) | ((x == 0xfe7f) & (y == 0x0180)) | ((x == 0x7ffe) & (y == 0x8001)) |
               ((x == 0xff1f) & (y == 0x00e8)) | ((x == 0x1fff) & (y == 0xe800));
    }
    if (!hit) {
        return false;
    }
    // the S/PDIF preamble or one of the four DTS sync words, twice at least a frame apart. closer is a signal
    size_t seen[5] = {};
    uint32_t state = 0;
    for (size_t i = 0; i + 1 < n; i += 2) {
        state = state << 16 | b[i] << 8 | b[i + 1];
        int k;
        switch (state) {
        case 0x72f81f4e: k = 0; break;
        case 0x7ffe8001: k = 1; break;
        case 0xfe7f0180: k = 2; break;
        case 0x1fffe800: k = 3; break;
        case 0xff1f00e8: k = 4; break;
        default: continue;
        }
        if (seen[k]) {
            return i - seen[k] >= 96;
        }
        seen[k] = i;
    }
    return false;
}

struct Wav : Dec {
    drwav w;
    bool ok = false;
    size_t bits = 0;
    size_t frame = 0;

    ~Wav() {
        if (ok) {
            drwav_uninit(&w);
        }
    }

    void init() {
        if (!drwav_init(&w, in_read, dr_seek<drwav_seek_origin>, dr_tell, &in, NULL)) {
            fail();
        }
        ok = true;
        rate = (int)w.sampleRate;
        channels = w.channels;
        bits = w.bitsPerSample;
        frame = w.fmt.blockAlign;
        if (w.translatedFormatTag == DR_WAVE_FORMAT_PCM && (bits == 8 || bits == 16 || bits == 24 || bits == 32) && frame == channels * bits / 8) {
            width = bits == 24 ? 4 : bits / 8;
        } else if (w.translatedFormatTag == DR_WAVE_FORMAT_IEEE_FLOAT && bits == 64 && frame == channels * 8) {
            // pydub has ffmpeg turn this into 64 bit ints
            width = 8;
        } else if (w.translatedFormatTag == DR_WAVE_FORMAT_IEEE_FLOAT && frame) {
            width = 4;
            bits = 0;
            // dr_wav reads frames of this size whatever the block align says, so count them the same way
            frame = drwav_get_bytes_per_pcm_frame(&w);
        } else {
            fail();
        }
        // like ffmpeg: a data size of 0 or 0xffffffff (a pipe) runs to the end of the file, and a later data chunk wins
        uint8_t h[8];
        // an rf64 has its size in ds64. One that was written to a pipe or cut off while recording does not, and is read like a wav
        bool rf64 = w.container == drwav_container_rf64 && w.dataChunkDataSize;
        bool sized = !rf64 && w.dataChunkDataPos >= 4 && seek_to(&in, w.dataChunkDataPos - 4) && in_read(&in, h + 4, 4) == 4;
        // not by the number of samples in ds64, with a wrong one a seek went to the wrong place
        w.totalPCMFrameCount = rf64 ? w.dataChunkDataSize / frame : w.totalPCMFrameCount;
        for (uint64_t at = sized ? w.dataChunkDataPos : 0; at;) {
            uint64_t size = le32(h + 4);
            size = size && size != 0xffffffff ? std::min(size, in.len - at) : in.len - at;
            w.dataChunkDataPos = at;
            w.dataChunkDataSize = w.bytesRemaining = size;
            w.totalPCMFrameCount = size / frame;
            at = 0;
            // a thousand chunks at most, past that it is junk
            uint64_t next = w.dataChunkDataPos + size + (size & 1);
            for (int i = 0; i < 1000 && next + 8 <= in.len && seek_to(&in, next) && in_read(&in, h, 8) == 8; i++) {
                if (!memcmp(h, "data", 4)) {
                    at = next + 8;
                    break;
                }
                // in 64 bits, a size near 4 GB must not wrap round to a small step
                next += 8 + (uint64_t)le32(h + 4) + (h[4] & 1u);
            }
        }
        if (w.translatedFormatTag == DR_WAVE_FORMAT_PCM && bits == 16 && wav_coded(in, w.dataChunkDataPos, w.dataChunkDataSize)) {
            throw std::runtime_error("compressed audio in a wav, ffmpeg reads it");
        }
        seek_to(&in, w.dataChunkDataPos);
        // the header can claim any size, the file cant hold more
        frames = std::min<uint64_t>(w.totalPCMFrameCount, (in.len - std::min<uint64_t>(in.len, w.dataChunkDataPos)) / frame);
        exact = true;
    }

    size_t read(char *out, size_t n) {
        size_t done = 0, k;
        if (!bits) {
            float tmp[4096];
            while (done < n && (k = drwav_read_pcm_frames_f32(&w, std::min<size_t>(n - done, 4096 / channels), tmp)) > 0) {
                put(out + done * channels * 4, tmp, k * channels, 4);
                done += k;
            }
            return done * channels * 4;
        }
        if (bits != 24) {
            k = drwav_read_raw(&w, n * frame, out);
            k -= k % frame; // a data size that is not a whole number of frames leaves stray bytes
            for (size_t i = 0; bits == 64 && i < k; i += 8) {
                double x;
                memcpy(&x, out + i, 8);
                int64_t v = to_s64(x);
                memcpy(out + i, &v, 8);
            }
            if (bits == 8) {
                for (size_t i = 0; i < k; i++) {
                    out[i] = (char)(out[i] ^ 0x80);
                }
            }
            return k;
        }
        // pydub pads the low byte with 00 or ff, not zeros
        char tmp[3 * 4096];
        n *= channels;
        while (done < n && (k = drwav_read_raw(&w, std::min<size_t>(n - done, 4096) * 3, tmp) / 3) > 0) {
            for (size_t i = 0; i < k; i++) {
                char *o = out + (done + i) * 4;
                o[0] = (int8_t)tmp[i * 3 + 2] < 0 ? '\xff' : '\0';
                memcpy(o + 1, tmp + i * 3, 3);
            }
            done += k;
        }
        done -= done % channels;
        return done * 4;
    }

    void seek(uint64_t to) {
        drwav_seek_to_pcm_frame(&w, std::min(to, frames));
    }
};

static const uint32_t AIFC_V1 = 0xa2805140;

// uncompressed AIFF and AIFF-C. The chunks are walked the way ffmpeg walks them, so a damaged file
// gives the same frames, and ulaw, alaw and other codecs throw and are left to ffmpeg
struct Aiff : Dec {
    uint64_t start = 0, end = 0, at = 0, pos = 0;
    size_t bytes = 0; // per sample in the file
    bool little = false, flt = false, eof = false, lost = false;
    std::vector<uint8_t> tmp;

    // big endian, zeros past the end of the file and an eof flag after a read that came up short
    uint64_t get(size_t n) {
        uint8_t b[8] = {0};
        size_t got = pos < in.len && seek_to(&in, pos) ? in_read(&in, b, n) : 0;
        eof = eof || got < n;
        pos += got;
        uint64_t v = 0;
        for (size_t i = 0; i < n; i++) {
            v = v << 8 | b[i];
        }
        return v;
    }

    // inside the file a skip leaves the eof as it is. ffmpeg reads on to get over a short skip, so one that
    // runs off the end by less than its buffer is an error at the next chunk, a longer one is a seek
    void skip(int64_t n) {
        pos += n;
        if (pos > in.len) {
            lost = lost || pos - in.len <= 32768;
            eof = false;
        }
    }

    void init() {
        if (get(4) != 0x464f524d) { // FORM
            fail();
        }
        // ffmpeg keeps sizes in an int: one over 2 GB is read as 2 GB - 1 and the sums wrap
        uint32_t form = (uint32_t)get(4);
        form = (int32_t)form < 0 ? 0x7fffffff : form;
        uint32_t version = get(4) == 0x41494643 ? AIFC_V1 : 0; // AIFC
        int32_t left = (int32_t)(form - 4);
        uint32_t sub = 0;
        uint64_t data = 0, data_end = 0;
        // a million chunks at most. ffmpeg has no limit, so a file with more is left to it
        int i = 0;
        for (; left > 0 && i < 1000000; i++) {
            if (lost) {
                fail();
            }
            uint64_t from = pos;
            uint32_t tag = (uint32_t)get(4), size = (uint32_t)get(4);
            // a header cut in two is a chunk of nothing and an error after it, no header at all is the end of the file
            if (pos > from && pos - from < 8) {
                lost = true;
            } else if (eof) {
                // the end of the file before the end of FORM is fine once the sound was seen
                if (!data || !bytes) {
                    fail();
                }
                break;
            }
            uint32_t whole = size;
            size = (int32_t)size < 0 ? 0x7fffffff : size;
            left = (int32_t)((uint32_t)left - (size + 8));
            if (tag == 0x434f4d4d) { // COMM
                uint64_t n = size; // no pad byte after COMM
                if (n < 18) {
                    fail();
                }
                channels = (size_t)get(2);
                uint32_t count = (uint32_t)get(4);
                unsigned bits = (unsigned)get(2);
                int exp = (int)get(2) - (16383 + 63);
                uint64_t val = get(8);
                if (exp < -63 || exp > 63 || count > 0x7fffffff) { // ffmpeg refuses 2^31 frames and more
                    fail();
                }
                // the rate is kept in 32 bits and has to be positive there
                uint64_t r = exp >= 0 ? val << exp : (val + (1ull << (-exp - 1))) >> -exp;
                if ((int32_t)(uint32_t)r < 1) {
                    fail();
                }
                rate = (int)(uint32_t)r;
                n -= 18;
                if (n < 4) {
                    version = 0;
                } else if (version == AIFC_V1) {
                    sub = (uint32_t)get(4);
                    n -= 4;
                }
                skip((int64_t)n);
                // plain pcm has its width from the bits, aifc from the tag
                bool plain = version != AIFC_V1 || sub == 0x4e4f4e45 || sub == 0x74776f73; // NONE twos
                little = !plain && sub == 0x736f7774;                                        // sowt
                bool f32 = sub == 0x666c3332 || sub == 0x464c3332, f64 = sub == 0x666c3634 || sub == 0x464c3634;
                flt = !plain && (f32 || f64);
                if (plain) {
                    bytes = bits > 32 ? 0 : bits <= 8 ? 1 : bits <= 16 ? 2 : bits <= 24 ? 3 : 4;
                } else if (little) {
                    bytes = 2; // whatever the bits say
                } else if (flt) {
                    bytes = f32 ? 4 : 8;
                } else {
                    fail();
                }
                if (!bytes || !channels) {
                    fail();
                }
                width = flt ? bytes : bytes == 3 ? 4 : bytes;
                // ffmpeg takes 512 channels, and 64 of float, it refuses more
                if (channels > (flt ? 64 : 512)) {
                    fail();
                }
            } else if (tag == 0x46564552) { // FVER
                version = (uint32_t)get(4);
            } else if (tag == 0x4348414e) { // CHAN
                if (size < 12) {
                    fail();
                }
                skip((int64_t)size + (size & 1));
            } else if (tag == 0x53534e44) { // SSND
                if (size < 8) {
                    fail();
                }
                data_end = pos + whole; // the sound itself is not cut at 2 GB
                uint64_t off = get(4);
                get(4);
                data = pos + off;
                skip((int64_t)size - 8 + (size & 1)); // ffmpeg skips the pad byte
            } else {
                skip((int64_t)size + (size & 1));
            }
        }
        if (!bytes || !channels || (i == 1000000 && left > 0)) {
            fail();
        }
        start = at = data;
        end = std::min(data_end, in.len);
        frames = end > start ? (end - start) / (bytes * channels) : 0;
        exact = true;
    }

    size_t read(char *out, size_t n) {
        size_t fw = bytes * channels, done = 0;
        n = (size_t)std::min<uint64_t>(n, at < end ? (end - at) / fw : 0);
        tmp.resize(std::max<size_t>(fw, 1 << 14));
        while (done < n) {
            size_t k = std::min(n - done, tmp.size() / fw), c = k * channels;
            if (!seek_to(&in, at) || in_read(&in, tmp.data(), k * fw) < k * fw) {
                break;
            }
            at += k * fw;
            const uint8_t *p = tmp.data();
            char *o = out + done * channels * width;
            for (size_t i = 0; i < c; i++, p += bytes) {
                if (flt && bytes == 4) {
                    uint32_t u = be32(p);
                    float f;
                    memcpy(&f, &u, 4);
                    put(o + i * 4, &f, 1, 4);
                } else if (flt) {
                    uint64_t u = (uint64_t)be32(p) << 32 | be32(p + 4);
                    double x;
                    memcpy(&x, &u, 8);
                    int64_t v = to_s64(x);
                    memcpy(o + i * 8, &v, 8);
                } else if (bytes == 1) {
                    o[i] = (char)p[0];
                } else if (bytes == 2) {
                    o[i * 2] = (char)p[little ? 0 : 1];
                    o[i * 2 + 1] = (char)p[little ? 1 : 0];
                } else if (bytes == 3) {
                    // pydub pads the low byte with 00 or ff, not zeros
                    o[i * 4] = (int8_t)p[0] < 0 ? '\xff' : '\0';
                    o[i * 4 + 1] = (char)p[2];
                    o[i * 4 + 2] = (char)p[1];
                    o[i * 4 + 3] = (char)p[0];
                } else {
                    for (int j = 0; j < 4; j++) {
                        o[i * 4 + j] = (char)p[3 - j];
                    }
                }
            }
            done += k;
        }
        return done * channels * width;
    }

    void seek(uint64_t to) {
        at = start + std::min(to, frames) * bytes * channels;
    }
};

// a header can lie about the length, so only believe one the file could hold at that much compression
static bool plausible(uint64_t frames, size_t fw, uint64_t len, uint64_t ratio) {
    return frames <= (((uint64_t)64 << 20) + len * ratio) / fw;
}

struct Flac : Dec {
    drflac *f = NULL;
    bool end = false, lost = false, held = false, got = false;
    uint64_t pos = UINT64_MAX, owed = 0;
    int odd = 0;
    char one[32];

    ~Flac() {
        drflac_close(f);
    }

    void init() {
        f = drflac_open(in_read, dr_seek<drflac_seek_origin>, dr_tell, &in, NULL);
        if (!f) {
            fail();
        }
        // without a length dr_flac believes the seek table without a look at the frames
        f->_noSeekTableSeek = !f->totalPCMFrameCount;
        rate = (int)f->sampleRate;
        channels = f->channels;
        width = f->bitsPerSample <= 16 ? 2 : 4;
        frames = f->totalPCMFrameCount;
        exact = plausible(frames, channels * width, in.len, 20);
    }

    uint64_t first() {
        drflac_frame_header &h = f->currentFLACFrame.header;
        return h.pcmFrameNumber ? h.pcmFrameNumber : (uint64_t)h.flacFrameNumber * f->maxBlockSizeInPCMFrames;
    }

    uint64_t place() {
        return first() + f->currentFLACFrame.header.blockSizeInPCMFrames - f->currentFLACFrame.pcmFramesRemaining;
    }

    size_t pull(size_t n, char *out) {
        size_t k = width == 2 ? drflac_read_pcm_frames_s16(f, n, (int16_t *)out) : drflac_read_pcm_frames_s32(f, n, (int32_t *)out);
        if (k) {
            pos = place();
        }
        return k;
    }

    // like ffmpeg a frame with a bad crc stays in, silence here. a frame dr_flac gave up on is gone in both
    size_t read(char *out, size_t n) {
        size_t w = channels * width, done = 0, bad = 0;
        while (done < n && !end) {
            if (owed || held) {
                size_t k = (size_t)std::min<uint64_t>(owed ? owed : 1, n - done);
                if (owed) {
                    memset(out + done * w, 0, k * w);
                    owed -= k;
                } else {
                    memcpy(out + done * w, one, w);
                    held = false;
                }
                done += k;
            } else if (f->currentFLACFrame.pcmFramesRemaining) {
                done += pull(std::min<size_t>(n - done, f->currentFLACFrame.pcmFramesRemaining), out + done * w);
            } else if (bad < 64) {
                uint64_t was = pos, blk = f->currentFLACFrame.header.blockSizeInPCMFrames;
                if (!pull(1, one)) {
                    // dr_flac refuses a frame with another channel count, ffmpeg remixes it
                    drflac_frame_header &h = f->currentFLACFrame.header;
                    int c = h.channelAssignment < 8 ? h.channelAssignment + 1 : 2;
                    if (c != f->channels && h.bitsPerSample == f->bitsPerSample && ++odd > 1) {
                        fail();
                    }
                    bad++;
                    lost = true;
                    continue;
                }
                bad = 0;
                // ffmpeg resamples a new rate to the first one, that we leave to it. A frame of another depth dr_flac gives
                // out as noise
                drflac_frame_header &h = f->currentFLACFrame.header;
                if ((h.sampleRate && h.sampleRate != f->sampleRate) || h.bitsPerSample != f->bitsPerSample) {
                    fail();
                }
                // frame numbers count in max block size only when the frames before had that size
                bool counted = f->currentFLACFrame.header.pcmFrameNumber || blk == f->maxBlockSizeInPCMFrames;
                uint64_t gap = first() - was;
                owed = !lost && counted && was != UINT64_MAX && first() > was && gap <= 8ull * f->maxBlockSizeInPCMFrames ? gap : 0;
                lost = false;
                held = true;
            } else if (in.pos < in.len) {
                // 64 frames in a row that dr_flac refuses, like another file joined on. ffmpeg goes on behind them
                fail();
            } else {
                break;
            }
        }
        got = got || done;
        // not one frame decodes but there is one: ffmpeg fails on such a file (its error rate is 1), so it goes there.
        // ffmpeg skips less than 10 bytes, the smallest flac frame
        if (n && !got && in.len - std::min<uint64_t>(in.len, f->firstFLACFramePosInBytes) >= 10) {
            fail();
        }
        return done * w;
    }

    void seek(uint64_t to) {
        owed = 0;
        end = held = lost = false;
        // two files joined go on behind the length in the header, dr_flac would stop there. The frames are counted from the
        // start where damage keeps it from finding the place or makes it step over a frame without counting it, and in a file
        // cut out of a longer one, whose first number is not 0
        uint64_t at = f->totalPCMFrameCount ? std::min<uint64_t>(to, f->totalPCMFrameCount) : to;
        bool any = drflac_seek_to_pcm_frame(f, 0) && pull(1, one);
        got = got || any;
        if ((any && first()) || !drflac_seek_to_pcm_frame(f, at) || place() != at) {
            at = 0;
            end = !drflac_seek_to_pcm_frame(f, 0);
        }
        pos = at ? at : UINT64_MAX;
        std::vector<char> skip(4096 * channels * width);
        while (at < to && !end) {
            size_t k = read(skip.data(), (size_t)std::min<uint64_t>(to - at, 4096)) / channels / width;
            end = !k;
            at += k;
        }
    }
};

// ffmpegs header check. its parser takes no free format frames
static bool mp3_head(const uint8_t *h) {
    uint32_t v = be32(h);
    return (v & 0xffe00000) == 0xffe00000 && (v >> 19 & 3) != 1 && (v >> 17 & 3) && (v >> 12 & 15) &&
           (v >> 12 & 15) != 15 && (v >> 10 & 3) != 3;
}

static size_t mp3_size(const uint8_t *h) {
    return (size_t)(drmp3_hdr_frame_bytes(h, 0) + drmp3_hdr_padding(h));
}

static uint64_t mp3_id3(Input &in) {
    uint8_t h[10];
    uint64_t at = 0;
    // ffmpegs match: a version and flags below ff, a size of 7 bit bytes
    while (seek_to(&in, at) && in_read(&in, h, 10) == 10 && !memcmp(h, "ID3", 3) && h[3] != 255 && h[4] != 255 &&
           !((h[6] | h[7] | h[8] | h[9]) & 128)) {
        at += 10 + ((h[6] & 127u) << 21 | (h[7] & 127u) << 14 | (h[8] & 127u) << 7 | (h[9] & 127u)) + (h[5] & 16 ? 10u : 0u);
    }
    return at;
}

// ffmpeg drops the Info frame and takes the lame delay from it only right after the tags, returns where audio starts
static uint64_t mp3_tag(Input &in, uint64_t at, size_t &skip, size_t &cut, uint64_t &count) {
    std::vector<uint8_t> buf(4096);
    if (!seek_to(&in, at)) {
        return at;
    }
    size_t len = in_read(&in, buf.data(), buf.size());
    const uint8_t *f = buf.data();
    if (len < 4 || (f[1] & 6) != 2) {
        return at;
    }
    size_t n = std::min(mp3_size(f), len);
    bool mono = DRMP3_HDR_IS_MONO(f);
    // ffmpeg looks for the tag where it is in a frame without a crc
    size_t o = 4 + ((f[1] & 8) ? (mono ? 17 : 32) : (mono ? 9 : 17));
    auto word = [&](size_t q) { return q + 4 <= n ? be32(f + q) : 0u; };
    uint64_t size = 0, frames = 0;
    if (o + 8 <= n && (!memcmp(f + o, "Xing", 4) || !memcmp(f + o, "Info", 4))) {
        int flags = f[o + 7];
        o += 8;
        const size_t sizes[] = {4, 4, 100, 4};
        for (int i = 0; i < 4; i++) {
            if (flags >> i & 1) {
                if (i == 0) {
                    count = word(o);
                } else if (i == 1) {
                    size = word(o);
                }
                o += sizes[i];
            }
        }
        // a file much bigger than the tag says counts as files glued together, ffmpeg then forgets the frame count
        uint64_t have = in.len - at;
        if (size && have > size && have - size > size >> 4) {
            count = 0;
        }
        frames = count;
        if (o + 24 <= n && (!memcmp(f + o, "LAME", 4) || !memcmp(f + o, "Lavf", 4) || !memcmp(f + o, "Lavc", 4))) {
            skip = (size_t)((f[o + 21] << 4 | f[o + 22] >> 4) + 529);
            unsigned pad = (f[o + 22] & 15u) << 8 | f[o + 23];
            cut = pad > 529 ? pad - 529 : 0;
        }
    }
    if (54 <= n && !memcmp(f + 36, "VBRI", 4) && f[40] == 0 && f[41] == 1) {
        size = word(46);
        frames = word(50);
    }
    // a tag that counts neither frames nor bytes is audio to ffmpeg, its delay still counts
    return frames || size ? at + mp3_size(f) : at;
}

// priming, remainder and samples from the iTunSMPB comment in the id3v2 tags in front of end
static bool mp3_smpb(Input &in, uint64_t end, unsigned long long (&v)[3]) {
    auto safe = [](const uint8_t *p) { return (p[0] & 127u) << 21 | (p[1] & 127u) << 14 | (p[2] & 127u) << 7 | (p[3] & 127u); };
    uint8_t h[10], f[512];
    for (uint64_t tag = 0; tag < end && seek_to(&in, tag) && in_read(&in, h, 10) == 10;) {
        uint64_t p = tag + 10, next = p + safe(h + 6) + (h[5] & 16 ? 10u : 0u);
        if (h[3] > 2 && h[5] & 64 && in_read(&in, f, 4) == 4) {
            p += h[3] == 3 ? be32(f) + 4ull : safe(f);
        }
        size_t head = h[3] == 2 ? 6 : 10;
        while (p + head <= std::min(next, end) && seek_to(&in, p) && in_read(&in, f, head) == head && f[0]) {
            uint32_t n = h[3] == 2 ? f[3] << 16 | f[4] << 8 | f[5] : h[3] == 3 ? be32(f + 4) : safe(f + 4);
            bool comm = !memcmp(f, "COM", 3), txxx = !memcmp(f, "TXX", 3);
            p += head + n;
            if ((comm || txxx) && n <= sizeof(f) && in_read(&in, f, n) == n) {
                // the digits and the name are ascii in every encoding, the rest of utf-16 falls away
                std::string s;
                for (uint32_t i = comm ? 4 : 1; i < n; i++) {
                    if (f[i] && f[i] < 128) {
                        s += (char)f[i];
                    }
                }
                unsigned long long r;
                if (!s.rfind("iTunSMPB", 0) && sscanf(s.c_str() + 8, "%16llx %16llx %16llx %16llx", &r, v, v + 1, v + 2) == 4) {
                    return true;
                }
            }
        }
        tag = next;
    }
    return false;
}

static int bits(const uint8_t *o, size_t p, int n) {
    int v = 0;
    for (; n--; p++) {
        v = v << 1 | (o[p / 8] >> (7 - p % 8) & 1);
    }
    return v;
}

static bool mp3_side(const uint8_t *o, size_t n, size_t &p, size_t &gr, size_t &ng, size_t &nch, size_t &step) {
    bool v1 = o[1] & 8;
    nch = (o[3] >> 6) == 3 ? 1 : 2;
    ng = v1 ? 2 : 1;
    step = v1 ? 59 : 63;
    p = (4 + (o[1] & 1 ? 0u : 2u)) * 8;
    gr = p + (v1 ? 9 + (nch == 1 ? 5 : 3) + 4 * nch : 8 + nch);
    return gr + ng * nch * step <= n * 8;
}

// ffmpeg drops a frame with big_values over 288 or a window switch to block type 0
static bool mp3_bad(const uint8_t *o, size_t n) {
    size_t p, gr, ng, nch, step;
    if (!mp3_side(o, n, p, gr, ng, nch, step)) {
        return false;
    }
    size_t sc = ng == 2 ? 4 : 9;
    for (size_t i = 0; i < ng * nch; i++) {
        size_t q = gr + i * step;
        if (bits(o, q + 12, 9) > 288 || (bits(o, q + 29 + sc, 1) && !bits(o, q + 30 + sc, 2))) {
            return true;
        }
    }
    return false;
}

// ffmpeg zeroes the granules a missing bit reservoir would feed, minimp3 drops the frame
static int mp3_fix(uint8_t *o, size_t n, int have) {
    size_t p, gr, ng, nch, step;
    if (!mp3_side(o, n, p, gr, ng, nch, step)) {
        return 0;
    }
    auto set = [&](size_t at, int w, int v) {
        for (; w--; at++) {
            o[at / 8] = (uint8_t)((o[at / 8] & ~(128 >> at % 8)) | (v >> w & 1) << (7 - at % 8));
        }
    };
    bool v1 = ng == 2;
    int mdb = bits(o, p, v1 ? 9 : 8), acc = have * 8;
    size_t z = 0;
    if (mdb <= have) {
        return 0;
    }
    for (; z < ng && acc >> 3 < mdb; z++) {
        for (size_t c = 0; c < nch; c++) {
            acc += bits(o, gr + (z * nch + c) * step, 12);
        }
    }
    int rem = (mdb - have) * 8;
    for (size_t i = 0; i < z * nch; i++) {
        size_t q = gr + i * step;
        int m = bits(o, q, 12), d = std::min(m, rem);
        rem -= d;
        set(q, 12, m - d);
        set(q + 12, 9, 0);
        set(q + 21, 8, 0);
        set(q + 29, v1 ? 4 : 9, 0);
    }
    set(p, v1 ? 9 : 8, have);
    return (int)z;
}

// the start of a container that can hold mp3 frames in its payload
static bool mp3_container(const uint8_t *h, uint64_t len) {
    if (len >= 262 && !memcmp(h + 257, "ustar", 5)) {
        return true;
    }
    for (const char *m : {"RIFF", "RF64", "FORM", "caff", "OggS", "fLaC", "wvpk", "MAC ", "FLV\1", ".snd", "\x1a\x45\xdf\xa3", "\x30\x26\xb2\x75", "\0\0\1\xba", "PK\3\4", "%PDF"}) {
        if (!memcmp(h, m, 4)) {
            return true;
        }
    }
    for (const char *m : {"ftyp", "moov", "mdat", "free", "wide", "skip", "styp", "moof", "sidx"}) {
        if (!memcmp(h + 4, m, 4)) {
            return true;
        }
    }
    return false;
}

struct Mp3 : Dec {
    // a frame that gets to ffmpegs decoder. it drops a bad one, but the end of that goes in the bit reservoir
    struct Frame {
        uint64_t at;
        size_t n;
        bool bad;
    };
    std::vector<Frame> fr;
    size_t k = 0;
    drmp3dec dec;
    uint8_t head[4];
    bool eof = false;
    size_t skip = 0, cut = 0, spf = 0;
    // decoded floats from frame start on, pos is the next frame to hand out
    std::vector<float> buf;
    uint64_t start = 0, pos = 0;
    // padding ffmpeg drops in the middle, in decoded frames
    uint64_t hole = 0, hole_at = 0;

    void init() {
        uint64_t count = 0, len = in.len, at = mp3_id3(in), off = 0;
        std::vector<uint8_t> b;
        auto load = [&](uint64_t p) {
            if (p < off || std::min(len, p + 4096) > off + b.size()) {
                b.resize(65536);
                if (!seek_to(&in, p)) {
                    fail();
                }
                b.resize(in_read(&in, b.data(), b.size()));
                off = p;
                if (std::min(len, p + 4096) > off + b.size()) {
                    fail();
                }
            }
            return (const uint8_t *)b.data() + (p - off);
        };
        const uint8_t *h0 = at + 4 <= len ? load(at) : NULL;
        bool sync = h0 && h0[0] == 0xff && (h0[1] & 0xe0) == 0xe0, valid = h0 && mp3_head(h0);
        if (!at && !sync && (len < 8 || mp3_container(h0, len))) {
            fail();
        }
        bool layer3 = valid && (h0[1] & 6) == 2;
        auto chain = [&](uint64_t q, int n) {
            uint32_t a = 0;
            for (int k = 0; k < n; k++) {
                if (q + 4 > len) {
                    return false;
                }
                const uint8_t *h = load(q);
                if (!mp3_head(h) || (k && ((a ^ be32(h)) & 0xfffe0ccf))) {
                    return false;
                }
                a = be32(h);
                q += mp3_size(h);
            }
            return true;
        };
        // like ffmpegs demuxer: first place with two headers in a row, after 64k its parser starts at the beginning
        auto find = [&](uint64_t from) {
            for (uint64_t i = 0; i < 65536; i++) {
                if (from + i + 4 > len) {
                    fail();
                }
                const uint8_t *h = load(from + i);
                if (mp3_head(h) && chain(from + i, 2)) {
                    return from + i;
                }
            }
            return from;
        };
        uint64_t first = find(at);
        // a file that starts with junk needs four frames in a row, only in the first 1 MiB, junk past that goes to ffmpeg
        for (uint64_t i = 0; !at && !sync && !chain(i, 4); i++) {
            if (i >= (1 << 20)) {
                fail();
            }
        }
        uint64_t next = valid ? mp3_tag(in, at, skip, cut, count) : at;
        if (next != at) {
            first = find(next);
        }
        // like its parser: the 4 byte window starts empty after a frame, junk other than zeros drops the next frame
        uint64_t t = 0, e = count * drmp3_hdr_frame_samples(load(first)), drop = 0, out = 0, dur = 0;
        bool none = true, after = false;
        int gaps = 0, heads = 0;
        uint32_t last = 0;
        // like ffmpeg 9, without a LAME tag the iTunSMPB of iTunes says what to cut, if it fits the frame count
        unsigned long long v[3];
        if (!skip && layer3 && mp3_smpb(in, at, v) && v[0] <= 16384 && v[2] &&
            v[1] < 1ull << 40 && v[2] < 1ull << 40 && (!count || v[0] + v[1] + v[2] == e)) {
            skip = (size_t)v[0];
            cut = (size_t)v[1];
            e = v[0] + v[1] + v[2];
        }
        cut = e < cut ? 0 : cut;
        for (uint64_t p = first; p < len;) {
            uint64_t h = p;
            bool zero = true;
            for (; h + 4 <= len && !mp3_head(load(h)); h++) {
                zero = zero && !*load(h);
            }
            if (h + 4 > len) {
                break;
            }
            gaps += h != p && !none;
            uint8_t f[4096];
            size_t n = mp3_size(load(h)), got = (size_t)std::min<uint64_t>(n, len - h);
            memcpy(f, load(h), got);
            memset(f + got, 0, n - got);
            bool bad = (f[1] & 6) == 2 && mp3_bad(f, n), keep = zero && !bad;
            if (keep && none) {
                memcpy(head, f, 4);
                none = false;
            }
            // ffmpeg resamples to the rate of the first frame, that we leave to it
            if (keep && !drmp3_hdr_compare(head, f)) {
                throw std::runtime_error("the rate changes inside this mp3, ffmpeg reads it");
            }
            if (zero) {
                fr.push_back({h, n, bad});
            }
            // the padding goes by the time of all frames, dropped ones too, and only the first carries the delay. The
            // parser keeps the old duration for two frames after junk and three after a new version, layer or rate
            heads = last && ((be32(f) ^ last) & 0xfffe0c00) ? -3 : h != p ? -2 : heads;
            last = be32(f);
            dur = ++heads > 0 ? drmp3_hdr_frame_samples(f) : dur;
            if (keep && cut && t < e && t + dur > e - cut) {
                uint64_t d = std::min(t + dur - (e - cut), dur);
                hole_at = drop ? hole_at : out + dur - d;
                drop += d;
            }
            out += keep ? dur : 0;
            after = after || (keep && t >= e);
            skip = t || keep ? skip : 0;
            t += dur;
            p = h + n;
        }
        // a junk start with frames cut up again and again is another container, ts for one
        if (none || (head[1] & 6) != 2 || (!at && !sync && gaps > 2)) {
            fail();
        }
        rate = (int)drmp3_hdr_sample_rate_hz(head);
        channels = DRMP3_HDR_IS_MONO(head) ? 1 : 2;
        width = 2;
        spf = drmp3_hdr_frame_samples(head);
        uint64_t n = 0;
        for (Frame &f : fr) {
            n += f.bad ? 0 : spf;
        }
        // where the padding is not at the end ffmpeg drops it in the middle
        cut = after ? 0 : drop;
        hole = after && hole_at >= skip ? drop : 0;
        frames = n > skip + cut + hole ? n - skip - cut - hole : 0;
        exact = true;
        pos = skip;
        memset(&dec, 0, sizeof(dec));
    }

    size_t step(float *out) {
        Frame f = fr[k++];
        uint8_t b[4096];
        if (in.pos != f.at && !seek_to(&in, f.at)) {
            fail();
        }
        size_t got = in_read(&in, b, f.n);
        // ffmpeg reads zeros past the cut and stops the huffman data there
        memset(b + got, 0, f.n - got);
        dec.missing = (int)(f.n - got);
        if (f.bad) {
            size_t r = std::min<size_t>(511, f.n - 4);
            memcpy(dec.reserv_buf, b + f.n - r, r);
            dec.reserv = (int)r;
            return 0;
        }
        dec.zeroed = mp3_fix(b, f.n, dec.reserv);
        // so dr_mp3 takes the frame as it is and keeps its state
        memcpy(dec.header, b, 4);
        drmp3dec_frame_info fi;
        float pcm[1152 * 2];
        if (!drmp3dec_decode_frame(&dec, b, (int)f.n, pcm, &fi)) {
            memset(pcm, 0, sizeof(pcm));
        }
        // ffmpeg keeps the channels of the first frame and mixes the others like swresample
        size_t c = DRMP3_HDR_IS_MONO(b) ? 1 : 2;
        if (c == channels) {
            memcpy(out, pcm, spf * c * sizeof(float));
        }
        for (size_t i = 0; c != channels && i < spf; i++) {
            if (c == 2) {
                out[i] = (pcm[2 * i] + pcm[2 * i + 1]) * 0.5f;
            } else {
                out[2 * i] = out[2 * i + 1] = pcm[i] * 0.70710678f;
            }
        }
        return spf;
    }

    // j and to count decoded frames. end is where the padding starts, if known
    void convert(char *out, uint64_t j, uint64_t to, [[maybe_unused]] uint64_t end) {
        size_t c = channels;
        while (j < to) {
            uint64_t f = j / spf * spf;
            uint64_t stop = std::min<uint64_t>(to, f + spf);
#if defined(__aarch64__) || defined(_M_ARM64)
            // ffmpeg on arm converts each decoded frame with neon in blocks of 16, the rest like put
            uint64_t lo = std::max<uint64_t>(skip, f), hi = std::min<uint64_t>(f + spf, end);
            uint64_t simd = lo + ((hi - lo) & ~(uint64_t)15);
            for (; j < std::min(stop, simd); j++) {
                for (size_t i = 0; i < c; i++) {
                    double q = std::trunc(buf[(j - start) * c + i] * 2147483648.0);
                    int32_t v = q >= 2147483647.0 ? INT32_MAX : q <= -2147483648.0 ? INT32_MIN : (int32_t)q;
                    int16_t s = c > 1 ? (int16_t)(v >> 16) : (int16_t)std::min<int64_t>(((int64_t)v + 32768) >> 16, 32767);
                    memcpy(out, &s, 2);
                    out += 2;
                }
            }
#elif defined(__x86_64__) || defined(_M_X64)
            // ffmpeg on x86 converts each decoded frame with sse in blocks of 16, which gives -32768 for a sample past the
            // int32 range, and the rest with C, where such a sample wraps from a long to an int (on Windows the long
            // already is -2^31). Only damaged frames get that loud
            uint64_t lo = std::max<uint64_t>(skip, f), hi = std::min<uint64_t>(f + spf, end);
            uint64_t simd = std::min(stop, lo + ((hi - lo) & ~(uint64_t)15));
            const float *x = &buf[(j - start) * c];
            size_t m = (size_t)(stop - j) * c;
            put(out, x, m, 2);
            for (size_t i = 0; i < m; i++) {
                float v = x[i] * 32768.0f;
                if (std::fabs(v) < 2147483648.0f) {
                    continue;
                }
#ifdef _WIN32
                int32_t w = INT32_MIN;
#else
                int32_t w = i < (simd - std::min(simd, j)) * c ? INT32_MIN : (int32_t)(uint32_t)llrintf(v);
#endif
                int16_t s = w > 32767 ? 32767 : w < -32768 ? -32768 : (int16_t)w;
                memcpy(out + i * 2, &s, 2);
            }
            out += m * 2;
            j = stop;
#endif
            put(out, &buf[(j - start) * c], (stop - j) * c, 2);
            out += (stop - j) * c * 2;
            j = stop;
        }
    }

    size_t read(char *out, size_t n) {
        size_t c = channels, done = 0;
        while (done < n) {
            uint64_t have = start + buf.size() / c;
            uint64_t end = have - std::min<uint64_t>(have, cut);
            // a frame can only be converted once we know if the padding starts in it
            uint64_t lim = eof ? end : end / spf * spf, stop = eof ? end : UINT64_MAX;
            if (hole && pos == hole_at) {
                pos += hole;
            }
            if (hole && pos < hole_at) {
                lim = std::min(lim, hole_at);
                stop = std::min(stop, hole_at);
            }
            if (pos < lim) {
                size_t m = (size_t)std::min<uint64_t>(n - done, lim - pos);
                convert(out + done * c * 2, pos, pos + m, stop);
                pos += m;
                done += m;
                continue;
            }
            if (eof) {
                break;
            }
            size_t drop = (size_t)std::min<uint64_t>(pos - start, buf.size() / c);
            buf.erase(buf.begin(), buf.begin() + (ptrdiff_t)(drop * c));
            start += drop;
            size_t old = buf.size(), got = 0;
            buf.resize(old + 1152 * 2);
            while (!got && k < fr.size()) {
                got = step(&buf[old]);
            }
            buf.resize(old + got * c);
            eof = !got;
        }
        return done * c * 2;
    }

    void seek(uint64_t to) {
        to = std::min(to, frames) + skip;
        to += hole && to >= hole_at ? hole : 0;
        uint64_t want = to / spf, g = 0;
        size_t at = 0;
        for (; at < fr.size() && (fr[at].bad || g++ < want); at++) {
        }
        // the overlap comes from the last kept frame, its reservoir from up to 511 bytes of main data before it. A frame of
        // MPEG-2 is one granule, and the filter holds what the overlap of one more made
        k = at;
        for (int i = spf == 1152 ? 1 : 2; i > 0 && k > 0; i--) {
            while (k > 0 && fr[--k].bad) {
            }
        }
        size_t front = spf == 1152 ? 38 : 23;
        for (size_t b = 0, i = 0; k > 0 && b < 511 + front * i; i++) {
            b += fr[--k].n;
        }
        memset(&dec, 0, sizeof(dec));
        float tmp[1152 * 2];
        while (k < at) {
            step(tmp);
        }
        buf.clear();
        start = want * spf;
        pos = to;
        eof = false;
    }
};

// one whole ogg page onto the end of out. 0 at a clean end, -1 on anything else (a cut page still goes on)
static int ogg_page(Input &in, std::string &out) {
    uint8_t h[27 + 255];
    size_t k = in_read(&in, h, 27);
    if (!k) {
        return 0;
    }
    if (k < 27 || memcmp(h, "OggS", 4) || in_read(&in, h + 27, h[26]) < h[26]) {
        return -1;
    }
    size_t body = 0;
    for (int s = 0; s < h[26]; s++) {
        body += h[27 + s];
    }
    size_t at = out.size();
    out.append((const char *)h, 27 + h[26]);
    out.resize(out.size() + body);
    k = in_read(&in, &out[at + 27 + h[26]], body);
    if (k < body) {
        out.resize(at + 27 + h[26] + k);
        return -1;
    }
    return 1;
}

// whether the 4 bytes of id (an ogg page, a webm Cluster) come at or after at
static bool id_after(Input &in, uint64_t at, const char *id) {
    std::vector<uint8_t> b(65536 + 3);
    size_t keep = 0, k;
    seek_to(&in, at);
    while ((k = in_read(&in, &b[keep], 65536)) > 0) {
        size_t n = keep + k;
        for (size_t i = 0; i + 4 <= n; i++) {
            if (!memcmp(&b[i], id, 4)) {
                return true;
            }
        }
        keep = std::min<size_t>(3, n);
        memmove(&b[0], &b[n - keep], keep);
    }
    return false;
}

struct Packet {
    uint8_t b;
    int page;
    bool eos;
    int64_t gran;
};

struct Page {
    uint64_t at;
    int64_t gran;
    uint64_t end; // samples given out up to the end of the page
};

// the length ffmpeg gives, worked out like its ogg demuxer and vorbis parser do. -1 if unsure, -2 for a chained file
// or one ffmpeg cannot open
static int64_t vorbis_len(Input &in, std::vector<Page> &pages) {
    std::string head[3];
    std::vector<Packet> pk;
    int count = 0;
    size_t plen = 0;
    uint8_t first = 0;
    std::string pg;
    char serial[4];
    for (int page = 0;; page++) {
        uint64_t at = in.pos;
        pg.clear();
        int r = ogg_page(in, pg);
        if (!r) {
            break;
        }
        const uint8_t *buf = (const uint8_t *)pg.data();
        // junk after the last page ends the file. a broken page with more pages after it is damage, ffmpeg looks for
        // the next page and keeps decoding, stb would stop there and drop the rest
        if (r < 0) {
            // ffmpeg drops a page cut off by the end of the file and ends there, unless it runs over another page
            bool cut = in.pos == in.len;
            if (id_after(in, at + cut, "OggS")) {
                return -2;
            }
            if (cut) {
                break;
            }
            return -1;
        }
        if (page && (memcmp(buf + 14, serial, 4) || buf[5] & 2)) {
            return -2;
        }
        memcpy(serial, buf + 14, 4);
        int64_t gran;
        memcpy(&gran, buf + 6, 8);
        pages.push_back({at, gran, 0});
        size_t n = buf[26], j = 27 + n;
        for (size_t s = 0; s < n; s++) {
            size_t k = buf[27 + s];
            if (count < 3) {
                head[count].append((const char *)buf + j, k);
            } else if (!plen && k) {
                first = buf[j];
            }
            plen += k;
            j += k;
            if (k < 255) {
                if (count >= 3 && plen && !(first & 1)) {
                    pk.push_back({first, page, (buf[5] & 4) != 0, gran});
                }
                count++;
                plen = 0;
            }
        }
    }
    // ffmpeg opens the file only once it has read a whole page with the end of the first audio packet
    if (pk.empty()) {
        return -2;
    }
    if (head[0].size() < 30 || head[2].empty()) {
        return -1;
    }
    int bs[2] = {1 << (head[0][28] & 15), 1 << (head[0][28] >> 4 & 15)};
    // ffmpeg reads the mode block flags backwards from the end of the setup header
    const std::string &s = head[2];
    size_t nb = s.size() * 8, p = 0;
    auto bit = [&](size_t q) { return (uint8_t)s[s.size() - 1 - q / 8] >> (7 - q % 8) & 1; };
    auto get = [&](int n) {
        int v = 0;
        while (n--) {
            v = v << 1 | bit(p++);
        }
        return v;
    };
    while (nb - p > 97 && !bit(p)) {
        p++;
    }
    if (nb - p <= 97) {
        return -1;
    }
    size_t start = ++p;
    int nm = 0, modes = 0;
    while (nb - p >= 97) {
        if (get(8) > 63 || get(16) || get(16)) {
            break;
        }
        p++;
        if (++nm > 64) {
            break;
        }
        size_t back = p;
        if (get(6) + 1 == nm) {
            modes = nm;
        }
        p = back;
    }
    if (modes < 1 || modes > 63) {
        return -1;
    }
    int flag[64];
    p = start;
    for (int m = modes - 1; m >= 0; m--) {
        p += 40;
        flag[m] = bit(p++);
    }
    int b = 0;
    while ((modes - 1) >> b) {
        b++;
    }
    int mask = ((1 << b) - 1) << 1, pmask = (mask | 1) + 1;
    auto mode = [&](uint8_t c) { return modes == 1 ? 0 : (c & mask) >> 1; };
    for (Packet &x : pk) {
        if (mode(x.b) >= modes) {
            return -1;
        }
    }
    auto dur = [&](int &prev, uint8_t c) {
        int m = mode(c);
        if (flag[m]) {
            prev = bs[c & pmask ? 1 : 0];
        }
        int cur = bs[flag[m]];
        int d = (prev + cur) >> 2;
        prev = cur;
        return d;
    };
    int prev = bs[0], d = 0;
    // the granules are any 64 bits, so skip wraps instead of overflowing
    int64_t total = 0;
    uint64_t skip = 0 - (uint64_t)pk.back().gran;
    for (size_t k = 0; k < pk.size(); k++) {
        d = dur(prev, pk[k].b);
        total += k ? d : 0;
        pages[(size_t)pk[k].page].end = (uint64_t)total;
    }
    for (size_t i = 1; i < pages.size(); i++) {
        pages[i].end = std::max(pages[i].end, pages[i - 1].end);
    }
    if (!pk.back().eos || pk.size() < 2) {
        return total;
    }
    if (pk[0].eos) {
        prev = bs[0];
        for (Packet &x : pk) {
            skip += dur(prev, x.b);
        }
    } else {
        prev = bs[0];
        for (Packet &x : pk) {
            int e = dur(prev, x.b);
            skip += x.page == pk.back().page ? e : 0;
            if (x.page < pk.back().page) {
                skip = (uint64_t)x.gran - (uint64_t)pk.back().gran;
            }
        }
    }
    return skip && skip <= (uint64_t)d ? total - (int64_t)skip : total;
}

// stb in push mode, so we can feed it from a file and fix the last page on the way
struct Vorbis : Dec {
    stb_vorbis *v = NULL;
    std::unique_ptr<char[]> arena; // stb allocates whatever the setup header asks for, this caps it
    int64_t want = -1;
    std::vector<Page> pages;
    std::string win;
    size_t at = 0;
    uint64_t woff = 0; // where win starts in the file
    bool eof = false;
    std::vector<float> left;
    size_t lpos = 0;
    // pos is where left[lpos] sits in the output. after a seek it is unknown until stb has read past sync
    uint64_t pos = 0, target = 0, sync = 0;
    uint64_t shift = 0; // from granules to samples given out, a recording of a radio stream starts at any granule

    ~Vorbis() {
        if (v) {
            stb_vorbis_close(v);
        }
    }

    bool more() {
        if (eof) {
            return false;
        }
        win.erase(0, at);
        woff += at;
        at = 0;
        size_t had = win.size();
        // up to a page a packet ends in, stb goes through all pages of a packet again on each try
        for (bool open = true; open && !eof;) {
            uint64_t off = in.pos;
            size_t old = win.size();
            int r = ogg_page(in, win);
            eof = r <= 0;
            for (size_t s = 0; r > 0 && s < (uint8_t)win[old + 26]; s++) {
                open = open && (uint8_t)win[old + 27 + s] == 255;
            }
            if (r > 0 && want >= 0 && off == pages.back().at) {
                // push the last granule out so stb keeps the padding ffmpeg may keep too
                uint64_t gran;
                memcpy(&gran, &win[old + 6], 8);
                gran += 1 << 24;
                memcpy(&win[old + 6], &gran, 8);
            }
        }
        return win.size() > had;
    }

    void restart() {
        if (v) {
            stb_vorbis_close(v);
            v = NULL;
        }
        seek_to(&in, 0);
        win.clear();
        at = woff = 0;
        eof = false;
        left.clear();
        lpos = 0;
        pos = sync = 0;
        size_t scan = 0, ends = 0;
        while (!v) {
            if (!more()) {
                fail();
            }
            // stb parses all of win again on each try, so only try once the three header packets are in
            while (scan + 27 <= win.size() && scan + 27 + (uint8_t)win[scan + 26] <= win.size()) {
                size_t nseg = (uint8_t)win[scan + 26], body = 0;
                for (size_t s = 0; s < nseg; s++) {
                    body += (uint8_t)win[scan + 27 + s];
                    ends += (uint8_t)win[scan + 27 + s] < 255;
                }
                scan += 27 + nseg + body;
            }
            if (ends < 3 && !eof) {
                continue;
            }
            int used, err;
            if (!arena) {
                arena.reset(new char[32 << 20]);
            }
            static std::once_flag crc;
            std::call_once(crc, crc32_init);
            stb_vorbis_alloc mem = {arena.get(), 32 << 20};
            v = stb_vorbis_open_pushdata((const uint8_t *)win.data(), (int)win.size(), &used, &err, &mem);
            if (v) {
                at = (size_t)used;
            } else if (err != VORBIS_need_more_data) {
                fail();
            }
        }
    }

    void init() {
        want = vorbis_len(in, pages);
        if (want == -2) {
            fail();
        }
        restart();
        stb_vorbis_info info = stb_vorbis_get_info(v);
        rate = (int)info.sample_rate;
        channels = (size_t)info.channels;
        width = 4;
        frames = want > 0 ? (uint64_t)want : 0;
        exact = plausible(frames, channels * width, in.len, 64);
        if (!want) {
            fail();
        }
    }

    // decode the next packet into left, false at the end
    bool frame() {
        for (;;) {
            // stb stops at a page with nothing in it
            while (win.size() - at >= 27 && !memcmp(&win[at], "OggS", 4) && !win[at + 26]) {
                at += 27;
            }
            int k = 0;
            float **o;
            int used = stb_vorbis_decode_frame_pushdata(v, (const uint8_t *)win.data() + at, (int)(win.size() - at), NULL, &o, &k);
            at += (size_t)used;
            // more data does not help when it does not like the pages it has
            int err = stb_vorbis_get_error(v);
            if (!used && !k && (err == VORBIS_invalid_stream || !more())) {
                return false;
            }
            if (k <= 0 || (sync && woff + at < sync)) {
                continue;
            }
            size_t nk = (size_t)k;
            if (sync) {
                sync = 0;
                int64_t loc = stb_vorbis_get_sample_offset64(v);
                pos = (uint64_t)loc + shift - nk;
                if (loc < 0 || pos > target) {
                    restart(); // damage, count from the start
                    continue;
                }
            }
            size_t c = channels;
            left.resize(nk * c);
            for (size_t i = 0; i < nk; i++) {
                for (size_t j = 0; j < c; j++) {
                    left[i * c + j] = o[c <= 8 ? order[c - 1][j] : j][i];
                }
            }
            lpos = pos < target ? (size_t)std::min<uint64_t>(nk, target - pos) : 0;
            pos += lpos;
            if (lpos < nk) {
                return true;
            }
        }
    }

    size_t read(char *out, size_t n) {
        size_t c = channels, done = 0;
        while (done < n && (want < 0 || pos < (uint64_t)want)) {
            size_t have = left.size() / c - lpos;
            if (!have) {
                if (!frame()) {
                    // damage where stb stops and ffmpeg goes on, a few lost packets are fine
                    if (want > 0 && pos + (uint64_t)rate / 2 < (uint64_t)want) {
                        fail();
                    }
                    break;
                }
                continue;
            }
            size_t k = std::min(n - done, have);
            if (want >= 0) {
                k = (size_t)std::min<uint64_t>(k, (uint64_t)want - pos);
            }
            put(out + done * c * 4, &left[lpos * c], k * c, 4);
            done += k;
            lpos += k;
            pos += k;
        }
        return done * c * 4;
    }

    void seek(uint64_t to) {
        // restart after page q, positions are known again once stb is past page q + 1. A packet has to end in both, the
        // one in q can be cut off by the restart
        size_t q = 0;
        for (size_t i = 1; want >= 0 && i + 3 < pages.size(); i++) {
            if (pages[i - 1].end < pages[i].end && pages[i].end < pages[i + 1].end && pages[i + 1].end + 8192 <= to) {
                q = i;
            }
        }
        if (!q) {
            restart();
        } else {
            stb_vorbis_flush_pushdata(v);
            seek_to(&in, pages[q].at);
            win.clear();
            at = 0;
            woff = pages[q].at;
            eof = false;
            left.clear();
            lpos = 0;
            pos = 0;
            sync = pages[q + 2].at;
            shift = pages[q + 1].end - (uint64_t)pages[q + 1].gran;
        }
        target = to;
    }
};

static int op_read(void *u, unsigned char *out, int n) {
    return (int)in_read(u, out, (size_t)n);
}

static int op_seek(void *u, opus_int64 off, int whence) {
    return in_seek((Input *)u, off, whence) ? 0 : -1;
}

static opus_int64 op_tell(void *u) {
    return (opus_int64)((Input *)u)->pos;
}

struct Opus : Dec {
    OggOpusFile *of = NULL;
    bool end = false;

    ~Opus() {
        if (of) {
            op_free(of);
        }
    }

    void init() {
        OpusFileCallbacks cb = {op_read, op_seek, op_tell, NULL};
        of = op_open_callbacks(&in, &cb, NULL, 0, NULL);
        if (!of) {
            fail();
        }
        chained = op_link_count(of) > 1;
        rate = 48000;
        channels = (size_t)op_channel_count(of, -1);
        width = 4;
        ogg_int64_t n = op_pcm_total(of, -1);
        if (!n) {
            fail();
        }
        frames = n > 0 ? (uint64_t)n : 0;
        exact = plausible(frames, channels * width, in.len, 64);
    }

    size_t read(char *out, size_t n) {
        float tmp[5760 * 2];
        size_t c = channels, done = 0;
        int k, link;
        while (!end && done < n && (k = op_read_float(of, tmp, (int)(std::min<size_t>(n - done, 5760 * 2 / c) * c), &link)) != 0) {
            // a chained file can change channel count, k is sized for the new one
            if (k < 0 || (size_t)op_channel_count(of, link) != channels) {
                fail();
            }
            size_t got = (size_t)k;
            if (c > 2 && op_head(of, link)->mapping_family == 1) {
                float f[8];
                for (size_t i = 0; i < got; i++) {
                    for (size_t j = 0; j < c; j++) {
                        f[j] = tmp[i * c + order[c - 1][j]];
                    }
                    memcpy(&tmp[i * c], f, c * sizeof(float));
                }
            }
            put(out + done * c * 4, tmp, got * c, 4);
            done += got;
        }
        return done * c * 4;
    }

    void seek(uint64_t to) {
        // libopus needs about half a second to decode the same bits as a read from the start, give it two
        uint64_t back = std::min<uint64_t>(to, 96000);
        end = op_pcm_seek(of, (ogg_int64_t)(to - back)) != 0;
        // the end and past it is the end, anything else is damage on the way there
        if (end && to - back < frames) {
            fail();
        }
        std::vector<char> tmp(4096 * channels * 4);
        while (back && !end) {
            size_t k = read(tmp.data(), (size_t)std::min<uint64_t>(back, 4096));
            end = !k;
            back -= k / channels / 4;
        }
    }
};

// webm and matroska with opus, what a browser's MediaRecorder writes. ebml numbers, an id keeps its length marker
// and a size with all bits set is unknown. false at the end of the file or on a number that cant be
static bool ebml(Input &in, uint64_t &v, bool id) {
    uint8_t b[8];
    if (in_read(&in, b, 1) != 1 || !b[0]) {
        return false;
    }
    size_t n = 1;
    while (!(b[0] & (0x80 >> (n - 1)))) {
        n++;
    }
    if (id && n > 4) {
        return false;
    }
    if (in_read(&in, b + 1, n - 1) != n - 1) {
        return false;
    }
    v = id ? b[0] : b[0] & (0xff >> n);
    bool ones = v == (uint64_t)(0xff >> n);
    for (size_t i = 1; i < n; i++) {
        v = v << 8 | b[i];
        ones = ones && b[i] == 0xff;
    }
    if (!id && ones) {
        v = UINT64_MAX;
    }
    return true;
}

struct Webm : Dec {
    struct Packet {
        uint64_t at, start; // start is the first sample this packet gives out
        uint32_t size, n, front, keep; // n samples decoded, of them keep from front on are given out
        int64_t discard; // DiscardPadding in samples, below 0 it cuts the front
        bool side; // ffmpeg passes on any DiscardPadding but 0 ns, even one that rounds to 0 samples
    };
    std::deque<Packet> packets; // tiny blocks make a long list, a vector would hold it twice while it grows
    OpusMSDecoder *od = NULL;
    int family = 0;
    uint64_t skip = 0; // samples still to drop
    size_t next = 0;
    std::vector<float> buf;
    std::vector<unsigned char> data;
    size_t have = 0, used = 0; // frames in buf, frames of them already handed out

    ~Webm() {
        if (od) {
            opus_multistream_decoder_destroy(od);
        }
    }

    uint64_t uint(uint64_t size) {
        uint8_t b[8];
        if (size > 8 || in_read(&in, b, (size_t)size) != size) {
            fail();
        }
        uint64_t v = 0;
        for (size_t i = 0; i < size; i++) {
            v = v << 8 | b[i];
        }
        return v;
    }

    void init() {
        uint64_t id, size;
        if (!ebml(in, id, true) || id != 0x1a45dfa3 || !ebml(in, size, false) || size == UINT64_MAX ||
            !seek_to(&in, in.pos + size)) {
            fail();
        }
        struct Track {
            uint64_t number = 0, type = 0;
            std::string codec, priv;
        };
        std::vector<Track> tracks;
        Track *mine = NULL;
        uint64_t group = 0; // where the BlockGroup we are in ends
        bool pending = false;
        Packet p = {};
        uint32_t pre = 0;
        auto done = [&]() {
            if (pending) {
                packets.push_back(p);
            }
            pending = false;
        };
        // all levels in one loop, the elements we look into are read through and the rest skipped, so a Segment or
        // Cluster of unknown size works, that is how a browser writes them
        while (true) {
            if (group && in.pos >= group) {
                done();
                group = 0;
            }
            uint64_t at = in.pos;
            // a broken element with a Cluster after it is damage, ffmpeg goes on from that Cluster and we would stop
            auto stop = [&]() {
                if (id_after(in, at + 1, "\x1f\x43\xb6\x75")) {
                    fail();
                }
            };
            if (!ebml(in, id, true) || !ebml(in, size, false)) {
                stop();
                break;
            }
            if (id == 0x18538067 || id == 0x1f43b675 || id == 0x1654ae6b || id == 0xe1) {
                continue; // Segment, Cluster, Tracks, Audio
            }
            uint64_t end = in.pos + size;
            if (size == UINT64_MAX || end > in.len) {
                stop();
                break;
            }
            if (id == 0xae) { // TrackEntry
                if (mine) {
                    fail(); // a track after the blocks
                }
                if (tracks.size() == 1000) {
                    fail(); // an empty one takes 2 bytes in the file and 40 times that here
                }
                tracks.emplace_back();
                continue;
            }
            if (id == 0xa0) { // BlockGroup
                done();
                group = end;
                continue;
            }
            if (!tracks.empty() && !mine && (id == 0xd7 || id == 0x83 || id == 0x86 || id == 0x63a2)) {
                Track &t = tracks.back();
                if (id == 0xd7) {
                    t.number = uint(size);
                } else if (id == 0x83) {
                    t.type = uint(size);
                } else if (size <= 1024) {
                    std::string &s = id == 0x86 ? t.codec : t.priv;
                    s.resize((size_t)size);
                    if (in_read(&in, &s[0], s.size()) != s.size()) {
                        fail();
                    }
                }
            } else if (id == 0x75a2 && group && pending) { // DiscardPadding, signed ns
                uint64_t v = uint(size);
                bool neg = size && v >> (size * 8 - 1);
                uint64_t m = neg ? ((uint64_t)1 << (size * 8 - 1) << 1) - v : v; // 2**64 - v when size is 8
                // to samples rounded like ffmpeg, too many for a packet is ignored like ffmpeg does anyway
                m = m >= (uint64_t)1 << 40 ? (uint64_t)1 << 32 : m / 1000000 * 48 + (m % 1000000 * 48 + 500000) / 1000000;
                p.discard = neg ? -(int64_t)m : (int64_t)m;
                p.side = v != 0;
            } else if (id == 0xa3 || (id == 0xa1 && group)) { // SimpleBlock, Block
                if (!mine) {
                    // ffmpeg picks among several audio tracks, leave that to it
                    for (Track &t : tracks) {
                        if (t.type == 2) {
                            if (mine) {
                                fail();
                            }
                            mine = &t;
                        }
                    }
                    if (!mine || mine->codec != "A_OPUS") {
                        fail();
                    }
                    pre = init_opus(mine->priv);
                }
                uint64_t track;
                uint8_t h[3];
                if (!ebml(in, track, false) || in_read(&in, h, 3) != 3 || in.pos >= end) {
                    fail();
                }
                if (track == mine->number) {
                    if (h[2] & 6) {
                        // shortcut: laced blocks go to ffmpeg, no browser or ffmpeg writes them for opus
                        fail();
                    }
                    done();
                    unsigned char toc[2];
                    p = Packet();
                    p.at = in.pos;
                    if (end - in.pos > 1 << 20) {
                        fail();
                    }
                    p.size = (uint32_t)(end - in.pos);
                    int n = opus_packet_get_nb_samples(toc, (opus_int32)in_read(&in, toc, std::min<size_t>(2, p.size)), 48000);
                    if (n < 0) {
                        fail();
                    }
                    p.n = (uint32_t)n;
                    pending = true;
                    if (!group) {
                        done();
                    }
                }
            }
            if (!seek_to(&in, end)) {
                break;
            }
        }
        done();
        if (!mine) {
            fail();
        }
        // ffmpegs skip samples: the pre-skip first, a DiscardPadding replaces what is left of it
        uint64_t total = 0, left = pre;
        for (Packet &q : packets) {
            if (&q == &packets[0]) {
                // ffmpeg 9 ignores a DiscardPadding on the first packet, 6.1 then also drops the pre-skip
                q.side = false;
                q.discard = 0;
            }
            if (q.side) {
                left = q.discard < 0 ? (uint64_t)-q.discard : 0;
            }
            q.front = (uint32_t)std::min<uint64_t>(left, q.n);
            left -= q.front;
            q.keep = q.front == q.n ? 0 : q.n - q.front;
            if (q.discard > 0 && (uint64_t)q.discard <= q.keep) {
                q.keep -= (uint32_t)q.discard;
            }
            q.start = total;
            total += q.keep;
        }
        frames = total;
        if (!frames) {
            fail();
        }
        exact = true;
        restart(0, 0);
    }

    uint32_t init_opus(const std::string &priv) {
        OpusHead h;
        if (opus_head_parse(&h, (const unsigned char *)priv.data(), priv.size()) < 0) {
            fail();
        }
        int err;
        od = opus_multistream_decoder_create(48000, h.channel_count, h.stream_count, h.coupled_count, h.mapping, &err);
        if (!od || opus_multistream_decoder_ctl(od, OPUS_SET_GAIN(h.output_gain)) != OPUS_OK) {
            fail();
        }
        rate = 48000;
        channels = (size_t)h.channel_count;
        width = 4;
        family = h.mapping_family;
        buf.resize(5760 * channels);
        return h.pre_skip;
    }

    // decode from packet i on and drop the first n samples it gives out
    void restart(size_t i, uint64_t n) {
        opus_multistream_decoder_ctl(od, OPUS_RESET_STATE);
        next = i;
        skip = n;
        have = used = 0;
    }

    size_t read(char *out, size_t n) {
        size_t c = channels, done = 0;
        while (done < n) {
            if (used == have) {
                if (next == packets.size()) {
                    break;
                }
                Packet &q = packets[next++];
                data.resize(q.size);
                if (!seek_to(&in, q.at) || in_read(&in, data.data(), q.size) != q.size ||
                    opus_multistream_decode_float(od, data.data(), (opus_int32)q.size, buf.data(), 5760, 0) != (int)q.n) {
                    fail();
                }
                used = q.front + (size_t)std::min<uint64_t>(skip, q.keep);
                have = q.front + q.keep;
                skip -= used - q.front;
                if (c > 2 && c <= 8 && family == 1) {
                    float f[8];
                    for (size_t i = used; i < have; i++) {
                        for (size_t j = 0; j < c; j++) {
                            f[j] = buf[i * c + order[c - 1][j]];
                        }
                        memcpy(&buf[i * c], f, c * sizeof(float));
                    }
                }
                continue;
            }
            size_t m = std::min(n - done, have - used);
            put(out + done * c * 4, &buf[used * c], m * c, 4);
            used += m;
            done += m;
        }
        return done * c * 4;
    }

    void seek(uint64_t to) {
        // start two seconds early so the decoder settles, like the ogg opus seek
        uint64_t from = to - std::min<uint64_t>(to, 96000);
        size_t i = 0;
        // near the start from the first packet on, those inside the pre-skip start at 0 too
        while (from && i + 1 < packets.size() && packets[i + 1].start <= from) {
            i++;
        }
        restart(i, to - packets[i].start);
    }
};

#if defined(__APPLE__) || defined(_WIN32)
struct Box {
    uint64_t body, end;
};

// the next box of this type from *at on, before end. *at moves past it
static bool next_box(Input *in, uint64_t *at, uint64_t end, const char *type, Box *b) {
    for (int i = 0; i < 4096 && *at + 8 <= end; i++) {
        uint8_t h[16];
        if (!seek_to(in, *at) || in_read(in, h, 8) != 8) {
            return false;
        }
        uint64_t size = be32(h), head = 8;
        if (size == 1) {
            if (in_read(in, h + 8, 8) != 8) {
                return false;
            }
            size = (uint64_t)be32(h + 8) << 32 | be32(h + 12);
            head = 16;
        } else if (size == 0) {
            size = end - *at;
        }
        if (size < head || size > end - *at) {
            return false;
        }
        uint64_t from = *at;
        *at += size;
        if (!memcmp(h + 4, type, 4)) {
            b->body = from + head;
            b->end = from + size;
            return true;
        }
    }
    return false;
}

static bool read_at(Input *in, uint64_t at, uint8_t *out, size_t n) {
    return seek_to(in, at) && in_read(in, out, n) == n;
}

static bool child(Input *in, const Box &of, const char *type, Box *b) {
    uint64_t at = of.body;
    return next_box(in, &at, of.end, type, b);
}

// False for an mp4 the decoders of the system never come back from: AudioToolbox goes round and round over a box whose 64
// bit size is negative, and it makes a list of all packets a fragment claims, where a few bytes can ask for 2^32.
// An hour in fragments of 0.1 s took it 19 s to open, and the time grows with the square of their number. So it does with
// the boxes in one box, 80000 empty tracks (700 KB) took 42 s, and more than 1024 of them are in no real file
static bool mp4_boxes(Input *in, uint64_t at, uint64_t end, uint64_t *packets, int level = 0) {
    static const char *const holders[] = {"moov", "trak", "mdia", "minf", "stbl", "mvex", "moof", "traf"};
    int fragments = 0, boxes = 0;
    while (at + 8 <= end) {
        uint8_t h[16], n[8];
        if ((level && ++boxes > 1024) || !read_at(in, at, h, 8)) {
            return false;
        }
        uint64_t size = be32(h), head = 8;
        if (size == 1) {
            if (!read_at(in, at + 8, h + 8, 8)) {
                return true; // the file ends here
            }
            size = (uint64_t)be32(h + 8) << 32 | be32(h + 12);
            head = 16;
        } else if (size == 0) {
            size = end - at;
        }
        if (size < head || size >> 62) {
            return false;
        }
        uint64_t next = at + std::min(size, end - at);
        if (!memcmp(h + 4, "trun", 4) && read_at(in, at + head, n, 8) && (*packets += be32(n + 4)) > in->len) {
            return false;
        }
        // a recording in fragments with another behind it, AudioToolbox stops at the end of the first
        if (!level && fragments && !memcmp(h + 4, "moov", 4)) {
            return false;
        }
        if (!memcmp(h + 4, "moof", 4) && ++fragments > 32768) {
            return false;
        }
        bool holds = std::any_of(holders, holders + 8, [&](const char *t) { return !memcmp(h + 4, t, 4); });
        if (holds && (level > 8 || !mp4_boxes(in, at + head, next, packets, level + 1))) {
            return false;
        }
        at = next;
    }
    return true;
}

// faac writes its name into its first packet and starts with 1024 frames of nothing, which ffmpeg leaves out by that name
static bool faac(Input *in, uint64_t at) {
    char h[48] = {};
    std::string s(h, seek_to(in, at) ? in_read(in, h, sizeof(h)) : 0);
    size_t p = s.find("libfaac ");
    return p != std::string::npos && p + 8 < s.size() && s[p + 8] >= '0' && s[p + 8] <= '9';
}

// What an mp4 says about the packets of its sound track: which part of them is the sound. AudioToolbox and Media
// Foundation read little of it or guess, so it is read here, as ffmpeg reads it
struct Mp4 {
    uint32_t movie = 0, scale = 0;
    bool edit = false, empty = false; // one edit, and silence in front of it, which ffmpeg leaves out too
    bool frag = false;                // in fragments, the packets are not all in stts
    bool odd = false;                 // packets of different lengths before the last one, as in joined files
    bool tag = false;                 // iTunSMPB
    bool named = false;               // by faac
    uint64_t from = 0, dur = 0, front = 0, back = 0, valid = 0;
    std::vector<std::pair<uint32_t, uint32_t>> stts; // packets, length of each
    double total = 0;

    bool read(Input *in) {
        uint8_t h[256];
        uint64_t at = 0;
        Box moov, mvhd, trak, x, mdia, stbl;
        if (!next_box(in, &at, in->len, "moov", &moov) || !child(in, moov, "mvhd", &mvhd) || !read_at(in, mvhd.body, h, 24)) {
            return false;
        }
        movie = be32(h + (h[0] == 1 ? 20 : 12));
        frag = child(in, moov, "mvex", &x);
        int tracks = 0, on = 0;
        bool first_on = false;
        Box sound{};
        for (uint64_t t = moov.body; next_box(in, &t, moov.end, "trak", &trak);) {
            if (!child(in, trak, "mdia", &mdia) || !child(in, mdia, "hdlr", &x) || !read_at(in, x.body, h, 12) || memcmp(h + 8, "soun", 4)) {
                continue;
            }
            bool enabled = child(in, trak, "tkhd", &x) && read_at(in, x.body, h, 4) && (h[3] & 1);
            on += enabled;
            if (!tracks++) {
                sound = trak;
                first_on = enabled;
            }
        }
        // the first track is the one read here. ffmpeg takes the default one, and among several the one with most channels
        if (!tracks || (tracks > 1 && (on != 1 || !first_on))) {
            return false;
        }
        if (!child(in, sound, "mdia", &mdia) || !child(in, mdia, "mdhd", &x) || !read_at(in, x.body, h, 24)) {
            return false;
        }
        scale = be32(h + (h[0] == 1 ? 20 : 12));
        if (!scale || !movie || !child(in, mdia, "minf", &x) || !child(in, x, "stbl", &stbl) || !child(in, stbl, "stts", &x) ||
            !read_at(in, x.body, h, 8)) {
            return false;
        }
        uint64_t count = be32(h + 4);
        if (x.end - x.body < 8 || count > (x.end - x.body - 8) / 8) {
            return false;
        }
        std::vector<uint8_t> b((size_t)count * 8 + 1);
        if (!read_at(in, x.body + 8, b.data(), (size_t)count * 8)) {
            return false;
        }
        for (size_t i = 0; i < count; i++) {
            stts.push_back({be32(&b[i * 8]), be32(&b[i * 8 + 4])});
            total += (double)stts[i].first * stts[i].second;
            odd = odd || (stts[i].second != stts[0].second && (i + 1 < count || stts[i].first > 1));
        }
        // where the sound starts, co64 has it in 8 bytes
        bool wide = child(in, stbl, "co64", &x);
        size_t n = wide ? 16 : 12;
        if ((wide || child(in, stbl, "stco", &x)) && x.end - x.body >= n && read_at(in, x.body, h, n)) {
            named = faac(in, wide ? (uint64_t)be32(h + 8) << 32 | be32(h + 12) : be32(h + 8));
        }
        return edits(in, sound) && smpb(in, moov);
    }

    // false for several edits, only ffmpeg puts those together
    bool edits(Input *in, const Box &sound) {
        uint8_t h[20];
        Box x, y;
        if (!child(in, sound, "edts", &x) || !child(in, x, "elst", &y)) {
            return true;
        }
        if (!read_at(in, y.body, h, 8)) {
            return false;
        }
        size_t v = h[0] == 1 ? 8 : 4;
        uint32_t count = be32(h + 4);
        for (uint64_t p = y.body + 8; count--; p += 2 * v + 4) {
            if (p + 2 * v + 4 > y.end || !read_at(in, p, h, 2 * v)) {
                return false;
            }
            int64_t mt = v == 8 ? (int64_t)((uint64_t)be32(h + 8) << 32 | be32(h + 12)) : (int32_t)be32(h + 4);
            if (mt < 0) {
                empty = true;
                continue;
            }
            if (edit) {
                return false;
            }
            edit = true;
            from = (uint64_t)mt;
            dur = v == 8 ? (uint64_t)be32(h) << 32 | be32(h + 4) : be32(h);
        }
        return true;
    }

    // the tag iTunes and afconvert write in place of an edit: the priming frames, the padding and the frames between
    bool smpb(Input *in, const Box &moov) {
        Box x, y;
        if (!child(in, moov, "udta", &x) || !child(in, x, "meta", &y)) {
            return true;
        }
        y.body += 4;
        if (!child(in, y, "ilst", &x)) {
            return true;
        }
        for (uint64_t at = x.body; next_box(in, &at, x.end, "----", &y);) {
            char h[257] = {};
            size_t n = (size_t)std::min<uint64_t>(256, y.end - y.body);
            unsigned pre, pad;
            unsigned long long len;
            if (!read_at(in, y.body, (uint8_t *)h, n)) {
                return false;
            }
            std::string s(h, n);
            size_t name = s.find("iTunSMPB"), data = s.find("data", name == std::string::npos ? n : name);
            if (data != std::string::npos && data + 12 < n && sscanf(h + data + 12, "%*x %x %x %llx", &pre, &pad, &len) == 3 && len) {
                tag = true;
                front = pre;
                back = pad;
                valid = len;
                return true;
            }
        }
        return true;
    }

    // The frame at this time of the track, for a cut there (end) or a start. A packet decodes to fpp frames also when its
    // length says less, which is how joined files are. fpp 0 is for ALAC, where a packet has the frames it says
    uint64_t frame(double t, bool end, double rate, uint32_t fpp) const {
        double at = 0, each = scale / rate;
        uint64_t n = 0;
        for (size_t i = 0; fpp && i < stts.size(); i++) {
            double c = stts[i].first, d = stts[i].second;
            if (d > 0 && (end ? t <= at + c * d : t < at + c * d)) {
                double k = end ? std::max(0.0, std::ceil((t - at) / d) - 1) : std::floor((t - at) / d);
                return (n + (uint64_t)k) * fpp + (uint64_t)std::min<double>(fpp, std::round((t - at - k * d) / each));
            }
            at += c * d;
            n += stts[i].first;
        }
        return n * fpp + (uint64_t)std::min(1e15, std::round(std::max(0.0, t - at) / each));
    }

    // the frames of the sound, first to before last. last is UINT64_MAX for up to the end
    void range(double rate, uint32_t fpp, uint64_t *first, uint64_t *last) const {
        *first = edit ? frame((double)from, false, rate, fpp) : 0;
        *first = named ? std::max<uint64_t>(*first, 1024) : *first;
        // the edit is often in whole ms, rounded up past the end of the packets
        *last = frag ? UINT64_MAX : frame(edit && dur ? std::min(total, (double)from + (double)dur * scale / movie) : total, true, rate, fpp);
    }

    // the tag counts, unless an edit cuts away more. One whose frames end more than a packet before those of the file is
    // from before something was joined to it, or damaged like one that leaves out everything, and ffmpeg reads those
    bool tagged(double rate) const {
        if (!tag || (double)from * rate / scale > (double)front + 1) {
            return false;
        }
        double all = total * rate / scale;
        if (!frag && (all > (double)front + (double)valid + back + 1024 || all <= front)) {
            fail();
        }
        return true;
    }
};

static const int adts_rates[16] = {96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350};

// the length of the ADTS frame that starts here, 0 when none does
static size_t adts(const uint8_t *p, size_t left) {
    size_t n = left >= 7 && p[0] == 0xff && (p[1] & 0xf6) == 0xf0 ? (size_t)(p[3] & 3) << 11 | (size_t)p[4] << 3 | p[5] >> 5 : 0;
    return n < 7 ? 0 : n;
}

// the blocks of 1024 frames in an aac (ADTS) file, counted from its headers with the junk between them left out, and the
// rate the first one gives. Media Foundation guesses the length and AudioToolbox stops at junk. Files of different kinds
// joined go to ffmpeg, the decoders here play all of it at the rate of the first
static uint64_t adts_blocks(Input *in, int *rate) {
    const size_t most = 8191 + 7; // the longest frame and the header after it
    std::vector<uint8_t> b;
    uint64_t at = 0, n = 0, i = 0;
    int kind = -1;
    bool sync = false;
    *rate = 0;
    while (i < in->len) {
        if (i + most > at + b.size() && at + b.size() < in->len) {
            b.resize(1 << 16);
            at = i;
            b.resize(seek_to(in, i) ? in_read(in, b.data(), b.size()) : 0);
            if (b.empty()) {
                break;
            }
        }
        const uint8_t *p = b.data() + (i - at);
        size_t left = b.size() - (size_t)(i - at), k = adts(p, left);
        if (k && (sync || k >= left || adts(p + k, left - k))) {
            // out of step it takes two in a row, two bytes that look like a header can be anywhere
            int now = (p[2] & 0x3d) << 2 | p[3] >> 6;
            if (kind >= 0 && now != kind) {
                fail();
            }
            kind = now;
            n += (p[6] & 3) + 1;
            *rate = *rate ? *rate : adts_rates[p[2] >> 2 & 15];
            sync = true;
            i += k;
        } else {
            sync = false;
            i++;
        }
    }
    return n;
}
#endif

#ifdef __APPLE__
// AudioToolbox crashes or hangs in a process forked from one with threads, so it is not used in any forked one
static bool forked = false;
static int at_fork = pthread_atfork(NULL, NULL, [] { forked = true; });

// m4a, mp4, aac and caf through AudioToolbox, which comes with macOS. Gapless like ffmpeg, AAC within 1 LSB of it and
// ALAC the same bits. Elsewhere these go to ffmpeg
struct Apple : Dec {
    AudioFileID file = NULL;
    ExtAudioFileRef ext = NULL;
    // AAC as 32 bit, rounded to 16 here. It is within 1 of ffmpeg like the float output, and the float output changes
    // in its last bits from run to run. ALAC comes as the integers it holds
    bool aac = true;
    bool joined = false; // ALAC packets of different lengths, AudioToolbox seeks as if they were all the same
    // the cut where AudioToolbox does not take one: frames before the start and frames left to read
    uint64_t lead = 0, left = UINT64_MAX;
    uint64_t pos = 0; // frames before the next read

    ~Apple() {
        if (forked) {
            return;
        }
        if (ext) {
            ExtAudioFileDispose(ext);
        }
        if (file) {
            AudioFileClose(file);
        }
    }

    static OSStatus at(void *u, SInt64 pos, UInt32 n, void *out, UInt32 *got) {
        Input *in = (Input *)u;
        *got = pos >= 0 && seek_to(in, (uint64_t)pos) ? (UInt32)in_read(in, out, n) : 0;
        return noErr;
    }

    static SInt64 size(void *u) {
        return (SInt64)((Input *)u)->len;
    }

    // AudioToolbox stops at the first junk between two ADTS frames as if the file ended there. True when frames follow
    bool stopped() {
        AudioFileTypeID type = 0;
        UInt32 n = sizeof(type);
        if (AudioFileGetProperty(file, kAudioFilePropertyFileFormat, &n, &type) || type != kAudioFileAAC_ADTSType) {
            return false;
        }
        UInt64 count = 0;
        n = sizeof(count);
        int r;
        // a last frame that is cut is one more
        return !AudioFileGetProperty(file, kAudioFilePropertyAudioDataPacketCount, &n, &count) && adts_blocks(&in, &r) > count + 1;
    }

    bool packet(SInt64 i, std::vector<uint8_t> &p) {
        UInt32 most = 0, n = sizeof(most), one = 1;
        if (AudioFileGetProperty(file, kAudioFilePropertyPacketSizeUpperBound, &n, &most) || !most || most > 1 << 24) {
            return false;
        }
        p.resize(n = most);
        AudioStreamPacketDescription d{};
        if (AudioFileReadPacketData(file, false, &n, &d, i, &one, p.data()) || one != 1 || n < d.mDataByteSize) {
            return false;
        }
        p.resize(n);
        return true;
    }

    // HE-AAC can say so in its packets only. AudioToolbox looks there in ADTS files and only in the first packet, so a few
    // are opened as files of their own
    bool hidden(const AudioStreamBasicDescription &f, UInt64 packets) {
        size_t i = (size_t)(std::find(adts_rates, adts_rates + 13, (int)f.mSampleRate) - adts_rates), ch = f.mChannelsPerFrame;
        bool he = i == 13;
        for (UInt64 k = 0; packets && !he && k < 4; k++) {
            std::vector<uint8_t> p;
            if (!packet((SInt64)(packets * k / 4), p)) {
                return true;
            }
            size_t n = p.size() + 7;
            const uint8_t h[7] = {0xff, 0xf1, (uint8_t)(0x40 | i << 2), (uint8_t)(ch << 6 | n >> 11), (uint8_t)(n >> 3), (uint8_t)(n << 5 | 0x1f), 0xfc};
            p.insert(p.begin(), h, h + 7);
            Input one;
            one.buf = p.data();
            one.len = n;
            AudioFileID g = NULL;
            // the richest format comes first
            AudioFormatListItem all[8] = {};
            UInt32 size_of = sizeof(all);
            he = AudioFileOpenWithCallbacks(&one, at, NULL, size, NULL, kAudioFileAAC_ADTSType, &g) ||
                 AudioFileGetProperty(g, kAudioFilePropertyFormatList, &size_of, all) || all[0].mASBD.mFormatID != kAudioFormatMPEG4AAC;
            if (g) {
                AudioFileClose(g);
            }
        }
        return he;
    }

    // which part of the packets of an mp4 is sound. AudioToolbox makes up 2112 frames to leave out when it finds none or
    // does not like the edit, cuts joined files short and does not read the edit of ALAC
    void cut(const AudioStreamBasicDescription &f, SInt64 *count) {
        AudioFileTypeID type = 0;
        AudioFilePacketTableInfo t{};
        UInt64 packets = 0;
        UInt32 a = sizeof(type), b = sizeof(t), c = sizeof(packets);
        if (AudioFileGetProperty(file, kAudioFilePropertyFileFormat, &a, &type) ||
            AudioFileGetProperty(file, kAudioFilePropertyAudioDataPacketCount, &c, &packets) || packets > (UInt64)1 << 40 ||
            (aac && f.mSampleRate <= 24000 && hidden(f, packets))) {
            fail();
        }
        if (type == kAudioFileAAC_ADTSType) {
            if (faac(&in, 0) && *count > 1024) {
                lead = 1024;
                *count = (SInt64)(left = (uint64_t)*count - lead);
            }
            return;
        }
        // of a file cut off in its last packets AudioToolbox leaves out up to four whole ones, further in it refuses it
        std::vector<uint8_t> p;
        if (packets && !packet((SInt64)packets - 1, p)) {
            fail();
        }
        if (type == kAudioFileCAFType) {
            return;
        }
        Mp4 m;
        if (!m.read(&in) || !f.mFramesPerPacket) {
            fail();
        }
        // ALAC whose last packet is full has no table
        bool table = !AudioFileGetProperty(file, kAudioFilePropertyPacketTableInfo, &b, &t);
        if (aac && m.tagged(f.mSampleRate) && t.mPrimingFrames == (SInt64)m.front) {
            return;
        }
        // the table of ALAC comes from the tag too, and in a joined file that can be the one of the first part
        bool stale = m.tag && !m.frag && m.total * f.mSampleRate / m.scale > (double)m.front + (double)m.valid + m.back + f.mFramesPerPacket;
        uint64_t first, last, all = aac || !table || stale ? packets * f.mFramesPerPacket : (uint64_t)(t.mPrimingFrames + t.mNumberValidFrames);
        m.range(f.mSampleRate, aac ? f.mFramesPerPacket : 0, &first, &last);
        last = std::min(all, last);
        if ((all && first >= last) || first > INT32_MAX) {
            fail();
        }
        joined = m.odd && !aac;
        if (!table) {
            // it takes a new one without an error then and does not use it
            lead = first;
            left = last - first;
            *count = (SInt64)left;
            return;
        }
        t.mPrimingFrames = (SInt32)first;
        t.mNumberValidFrames = (SInt64)(last - first);
        t.mRemainderFrames = (SInt32)std::min<uint64_t>(INT32_MAX, packets * f.mFramesPerPacket - last);
        if (ExtAudioFileSetProperty(ext, kExtAudioFileProperty_PacketTable, sizeof(t), &t)) {
            fail();
        }
        *count = t.mNumberValidFrames;
    }

    void init() {
        if (forked) {
            fail();
        }
        AudioStreamBasicDescription f{};
        UInt32 n = sizeof(f);
        SInt64 count = 0;
        UInt32 m = sizeof(count);
        uint8_t h[8];
        bool is_mp4 = read_at(&in, 0, h, 8) && !memcmp(h + 4, "ftyp", 4);
        uint64_t packets = 0;
        if ((is_mp4 && !mp4_boxes(&in, 0, in.len, &packets)) ||
            AudioFileOpenWithCallbacks(&in, at, NULL, size, NULL, 0, &file) || ExtAudioFileWrapAudioFileID(file, false, &ext) ||
            ExtAudioFileGetProperty(ext, kExtAudioFileProperty_FileDataFormat, &n, &f) ||
            ExtAudioFileGetProperty(ext, kExtAudioFileProperty_FileLengthFrames, &m, &count) || count < 0 || stopped()) {
            fail();
        }
        // shortcut: more than two channels go to ffmpeg, which puts them in wav order. Reorder here to keep them
        if (f.mChannelsPerFrame < 1 || f.mChannelsPerFrame > 2 || !(f.mSampleRate >= 1 && f.mSampleRate < 2147483648.0)) {
            fail();
        }
        if (f.mFormatID == kAudioFormatAppleLossless) {
            static const size_t depth[] = {0, 16, 20, 24, 32};
            size_t bits = f.mFormatFlags >= 1 && f.mFormatFlags <= 4 ? depth[f.mFormatFlags] : 0;
            width = bits == 16 ? 2 : 4;
            aac = false;
            if (!bits) {
                fail();
            }
        } else if (f.mFormatID != kAudioFormatMPEG4AAC) {
            // HE-AAC is left to ffmpeg, AudioToolbox drops the treble and the stereo of some files without an error. mp3 in
            // these too, Apple's mp3 decoder never returns on some damaged files
            fail();
        }
        channels = f.mChannelsPerFrame;
        rate = (int)f.mSampleRate;
        width = aac ? 2 : width;
        cut(f, &count);
        AudioStreamBasicDescription c{};
        c.mSampleRate = f.mSampleRate;
        c.mFormatID = kAudioFormatLinearPCM;
        c.mChannelsPerFrame = f.mChannelsPerFrame;
        c.mFramesPerPacket = 1;
        // 24 bit comes as 32 with a zero low byte, like ffmpeg gives it
        c.mBitsPerChannel = aac ? 32 : (UInt32)width * 8;
        c.mFormatFlags = kAudioFormatFlagIsSignedInteger | kAudioFormatFlagIsPacked;
        c.mBytesPerFrame = c.mBytesPerPacket = c.mBitsPerChannel / 8 * c.mChannelsPerFrame;
        if (ExtAudioFileSetProperty(ext, kExtAudioFileProperty_ClientDataFormat, sizeof(c), &c) ||
            (lead && ExtAudioFileSeek(ext, (SInt64)lead))) {
            fail();
        }
        frames = (uint64_t)count;
        // the frame count comes from the packet table, which a damaged file can make up
        exact = plausible(frames, channels * width, in.len, aac ? 64 : 20);
    }

    size_t read(char *out, size_t n) {
        if (forked) {
            fail();
        }
        size_t done = 0, in_frame = (aac ? 4 : width) * channels;
        std::vector<char> tmp(4096 * in_frame);
        n = (size_t)std::min<uint64_t>(n, left);
        while (done < n) {
            AudioBufferList list;
            list.mNumberBuffers = 1;
            list.mBuffers[0].mNumberChannels = (UInt32)channels;
            list.mBuffers[0].mDataByteSize = (UInt32)tmp.size();
            list.mBuffers[0].mData = tmp.data();
            UInt32 k = (UInt32)std::min<size_t>(n - done, 4096);
            if (ExtAudioFileRead(ext, &k, &list)) {
                fail();
            }
            if (!k) {
                // it leaves out an ALAC packet it cannot decode without an error, ffmpeg writes some when loud noise
                // stops inside one
                if (!aac && pos + done < frames) {
                    fail();
                }
                break;
            }
            char *o = out + done * channels * width;
            if (aac) {
                for (size_t i = 0; i < k * channels; i++) {
                    int32_t v;
                    memcpy(&v, &tmp[i * 4], 4);
                    int16_t r = (int16_t)std::min(32767L, lrint(v / 65536.0));
                    memcpy(o + i * 2, &r, 2);
                }
            } else {
                memcpy(o, tmp.data(), k * in_frame);
            }
            done += k;
        }
        left -= left == UINT64_MAX ? 0 : done;
        pos += done;
        return done * channels * width;
    }

    void seek(uint64_t to) {
        // from a few packets early, so the decoder has settled where the read starts, as in a read from the start
        to = std::min(to, frames);
        uint64_t from = joined ? 0 : to - std::min<uint64_t>(to, 4096);
        if (ExtAudioFileSeek(ext, (SInt64)(lead + from))) {
            fail();
        }
        left = left == UINT64_MAX ? left : frames - from;
        pos = from;
        std::vector<char> skip(4096 * channels * width);
        while (from < to) {
            size_t n = (size_t)std::min<uint64_t>(to - from, 4096);
            if (read(skip.data(), n) != n * channels * width) {
                fail();
            }
            from += n;
        }
    }
};
#endif

#ifdef _WIN32
struct Windows : Dec {
    MfReader *r = NULL;
    bool adts = false;

    ~Windows() {
        if (r) {
            mf_close(r);
        }
    }

    static bool seek_cb(void *u, uint64_t at) {
        return seek_to((Input *)u, at);
    }

    void init() {
        // the boxes are read before Media Foundation reads the file on threads of its own
        Mp4 m;
        uint64_t packets = 0;
        if (!adts && (!mp4_boxes(&in, 0, in.len, &packets) || !m.read(&in))) {
            fail();
        }
        int base = 0;
        uint64_t blocks = adts ? adts_blocks(&in, &base) : 0;
        bool named = adts && faac(&in, 0);
        // shortcut: an aac file does not say that it is HE-AAC, whose headers give half the rate, so up to 24000 it goes to
        // ffmpeg. Look in the packets if people miss plain AAC at those rates
        if (adts && base <= 24000) {
            fail();
        }
        // one wrong byte in the index behind the fragments (mfra) and Media Foundation never comes back. Nothing here needs
        // it, so the file ends before it. In a file too broken to find it, only its last box (mfro) says it is there
        uint64_t len = in.len, at = 0, was = 1;
        Box b;
        uint8_t tail[16];
        while (!adts && at != was) {
            was = at;
            if (next_box(&in, &at, in.len, "mfra", &b)) {
                len = b.body - 8;
                break;
            }
        }
        if (!adts && len == in.len && read_at(&in, len - 16, tail, 16) && !memcmp(tail + 4, "mfro", 4)) {
            fail();
        }
        seek_to(&in, 0);
        MfIo io{&in, in_read, seek_cb, len};
        r = mf_open(io, adts);
        mf_info(r, &rate, &channels, &width, &frames);
        if (!adts) {
            auto most = std::max_element(m.stts.begin(), m.stts.end());
            uint64_t first, last;
            m.range(rate, 1024, &first, &last);
            uint64_t shift = m.edit ? m.frame((double)m.from, false, rate, 1024) : 0;
            if (m.tagged(rate)) {
                first = m.front;
                last = first + m.valid;
            }
            if (first >= last) {
                fail();
            }
            // the times are only frame numbers when every packet is as long as the frames in it
            bool counted = m.frag || m.odd || m.empty || most == m.stts.end() || (uint64_t)most->second * rate != (uint64_t)1024 * m.scale;
            mf_trim(r, first, last == UINT64_MAX ? 0 : last - first, shift, counted);
            mf_info(r, &rate, &channels, &width, &frames);
        }
        if (adts) {
            uint64_t first = named && blocks > 1 ? 1024 : 0;
            mf_trim(r, first, blocks * 1024 - first, 0, true);
            mf_info(r, &rate, &channels, &width, &frames);
        }
        // the duration comes from the header, which a damaged file can make up
        exact = plausible(frames, channels * width, in.len, 64);
    }

    size_t read(char *out, size_t n) {
        return mf_read(r, out, n);
    }

    void seek(uint64_t to) {
        mf_seek(r, to);
    }
};
#endif

// the first packet sits after the page header and its segment table
static bool ogg_has(const uint8_t *buf, size_t len, const char *magic, size_t n) {
    return len >= 27 && len >= 27 + buf[26] + n && !memcmp(buf, "OggS", 4) && !memcmp(buf + 27 + buf[26], magic, n);
}

// some taggers put an id3v2 tag in front of a flac. dr_flac skips it but then looks for the first frame in the wrong place
static bool flac_at(Input &in, uint64_t at) {
    uint8_t m[4];
    bool is = seek_to(&in, at) && in_read(&in, m, 4) == 4 && !memcmp(m, "fLaC", 4);
    seek_to(&in, 0);
    return is;
}

#if defined(__APPLE__) || defined(_WIN32)
// radio rips and podcasts put an id3v2 tag in front of aac (ADTS), which the decoders of the system do not skip
static void behind_tag(Input &in) {
    uint64_t at = mp3_id3(in);
    uint8_t h[2];
    if (at && read_at(&in, at, h, 2) && h[0] == 0xff && (h[1] & 0xf6) == 0xf0) {
        in.base = at;
        in.len -= at;
    }
    seek_to(&in, 0);
}
#endif

// a wav behind an id3 tag. mpeg audio in a wav is left to the mp3 decoder, which found it before
static bool wav_at(Input &in, uint64_t at) {
    uint8_t h[12];
    bool is = false;
    if (seek_to(&in, at) && in_read(&in, h, 12) == 12 && (!memcmp(h, "RIFF", 4) || !memcmp(h, "RF64", 4)) && !memcmp(h + 8, "WAVE", 4)) {
        uint64_t p = at + 12;
        for (int i = 0; i < 100 && seek_to(&in, p) && in_read(&in, h, 10) == 10; i++) {
            if (!memcmp(h, "fmt ", 4)) {
                is = !((h[8] == 0x50 || h[8] == 0x55) && !h[9]);
                break;
            }
            p += 8 + (uint64_t)le32(h + 4) + (h[4] & 1u);
        }
    }
    seek_to(&in, 0);
    return is;
}

static std::unique_ptr<Decoder> detect(Input in) {
#if defined(__APPLE__) || defined(_WIN32)
    behind_tag(in);
#endif
    uint8_t h[512];
    size_t len = in_read(&in, h, sizeof(h));
    seek_to(&in, 0);
    uint64_t tags = len >= 10 && !memcmp(h, "ID3", 3) ? mp3_id3(in) : 0;
    if (tags && (wav_at(in, tags) || flac_at(in, tags))) {
        in.base = tags;
        in.len -= tags;
        seek_to(&in, 0);
        len = in_read(&in, h, sizeof(h));
    }
    in.rf64 = len >= 8 && !memcmp(h, "RF64", 4) && le32(h + 4) != 0xffffffff;
    seek_to(&in, 0);
    std::unique_ptr<Dec> d;
    if (len >= 12 && (!memcmp(h, "RIFF", 4) || !memcmp(h, "RF64", 4)) && !memcmp(h + 8, "WAVE", 4)) {
        d.reset(new Wav);
    } else if (len >= 12 && !memcmp(h, "FORM", 4) && (!memcmp(h + 8, "AIFF", 4) || !memcmp(h + 8, "AIFC", 4))) {
        d.reset(new Aiff);
    } else if (len >= 4 && !memcmp(h, "fLaC", 4)) {
        d.reset(new Flac);
    } else if (len >= 4 && !memcmp(h, "\x1a\x45\xdf\xa3", 4)) {
        d.reset(new Webm);
    } else if (ogg_has(h, len, "OpusHead", 8)) {
        d.reset(new Opus);
    } else if (ogg_has(h, len, "\x01vorbis", 7)) {
        d.reset(new Vorbis);
#ifdef __APPLE__
    } else if ((len >= 8 && (!memcmp(h + 4, "ftyp", 4) || !memcmp(h, "caff", 4))) ||
               (len >= 2 && h[0] == 0xff && (h[1] & 0xf6) == 0xf0)) {
        d.reset(new Apple);
#elif defined(_WIN32)
    } else if (len >= 8 && !memcmp(h + 4, "ftyp", 4)) {
        d.reset(new Windows);
    } else if (len >= 2 && h[0] == 0xff && (h[1] & 0xf6) == 0xf0) {
        Windows *w = new Windows;
        w->adts = true;
        d.reset(w);
#endif
    } else {
        d.reset(new Mp3);
    }
    d->in = in;
    d->init();
    if (d->channels < 1 || d->channels > 65535 || d->rate < 1) {
        fail();
    }
    return d;
}

std::unique_ptr<Decoder> open(const uint8_t *buf, size_t len) {
    Input in;
    in.buf = buf;
    in.len = len;
    return detect(in);
}

std::unique_ptr<Decoder> open(const std::filesystem::path &path) {
    Input in;
#ifdef _WIN32
    in.f = _wfopen(path.c_str(), L"rb");
#else
    in.f = fopen(path.c_str(), "rb");
#endif
    if (!in.f) {
        throw std::runtime_error("cant open this file");
    }
    setvbuf(in.f, NULL, _IOFBF, 1 << 16);
    int64_t len = fseeko(in.f, 0, SEEK_END) ? -1 : ftello(in.f);
    if (len < 0 || fseeko(in.f, 0, SEEK_SET)) {
        fclose(in.f);
        throw std::runtime_error("cant open this file");
    }
    in.len = (uint64_t)len;
    return detect(in);
}

}
