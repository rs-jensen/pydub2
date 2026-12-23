#pragma once
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <filesystem>
#include <functional>
#include <memory>
#include <optional>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

namespace pydub2 {

// ffmpeg hands 3 to 8 vorbis channels out in wav order, out[i] is vorbis channel order[n - 1][i]
inline constexpr uint8_t order[8][8] = {
    {0}, {0, 1}, {0, 2, 1}, {0, 1, 2, 3}, {0, 2, 1, 3, 4}, {0, 2, 1, 5, 3, 4}, {0, 2, 1, 6, 5, 3, 4}, {0, 2, 1, 7, 5, 6, 3, 4},
};

#if defined(__BYTE_ORDER__) && __BYTE_ORDER__ == __ORDER_BIG_ENDIAN__
#error samples are copied as little endian
#endif

// interleaved signed little endian pcm, the same bytes pydub keeps in _data
struct Audio {
    std::string_view data; // not owned
    int rate = 0;
    size_t channels = 0;
    size_t width = 0; // bytes per sample, 1 to 4 and 8 for a 64 bit wav
};

// one sample of 1 to 4 bytes
inline int get(const char *p, size_t width) {
    if (width == 1) {
        return (int8_t)*p;
    }
    if (width == 2) {
        int16_t v;
        memcpy(&v, p, 2);
        return v;
    }
    if (width == 3) {
        return (uint8_t)p[0] | (uint8_t)p[1] << 8 | (int8_t)p[2] * 65536;
    }
    int32_t v;
    memcpy(&v, p, 4);
    return v;
}

typedef std::vector<std::pair<int, int>> Ranges; // [start, end) in ms

typedef std::vector<std::pair<std::string, std::string>> Tags; // vorbis comments, key and value as bytes

// the long loops call this every so often, it throws to stop the work
typedef std::function<void()> Cancel;

// the result goes into memory the caller hands out, n bytes, so nothing is copied again. More than 32 bit memory has throws
typedef std::function<char *(uint64_t)> Alloc;

// decode.cpp
// wav, aiff, flac, mp3, ogg vorbis, opus and opus in webm, a piece at a time. open throws std::runtime_error on anything else
struct Decoder {
    int rate = 0;
    size_t channels = 0;
    size_t width = 0;
    bool chained = false; // opus with more than one link, libopus starts each link fresh where ffmpeg decodes across
    uint64_t frames = 0; // what a read from the start gives, from the header for flac and opus so it can lie
    bool exact = false; // frames is counted or fits the file size, a reader can size a buffer from it
    virtual ~Decoder() {}
    // up to n frames into out, returns bytes. less only at the end
    virtual size_t read(char *out, size_t n) = 0;
    virtual void seek(uint64_t frame) = 0;
};
// the memory has to outlive the decoder
std::unique_ptr<Decoder> open(const uint8_t *buf, size_t len);
std::unique_ptr<Decoder> open(const std::filesystem::path &path);

// encode.cpp
// format is wav, flac, ogg or opus. bitrate in bits per second, 0 picks a default
// throws std::invalid_argument for a format we dont have
// tags are written as vorbis comments to flac, ogg and opus, wav has none
// the 44 bytes in front of the samples, so a writer can send the samples as they are
std::string wav_head(const Audio &a);
// with piece, flac comes out as a run of pieces, each from its own call, and alloc is not used
void encode(const Audio &a, const std::string &format, int bitrate, const Tags &tags, const Cancel &cancel,
            const Alloc &alloc, const Alloc &piece = Alloc());

// flac, ogg or opus written a piece at a time. The file is the same however the audio is cut up
struct Encoder {
    virtual ~Encoder() {}
    void write(std::string_view data, const Cancel &cancel); // whole frames
    void finish();
    virtual std::string take(); // the bytes that are ready since the last call
    virtual std::string head() { return ""; } // after finish, what the start of the file has to be replaced with
    virtual void whole(const Alloc &alloc, const Alloc &piece); // the file at once, when take was never called

protected:
    explicit Encoder(const Audio &in) : a(in) { a.data = {}; }
    virtual void frames(std::string_view data) = 0; // starts with step frames, or is the shorter last piece
    virtual void end() = 0;
    Audio a;
    size_t step = 1;
    std::string out;

private:
    std::string rest;
    bool done = false;
};
// a.data is only looked at for its length, which may be 0
std::unique_ptr<Encoder> encoder(const Audio &a, const std::string &format, int bitrate, const Tags &tags);

// pcm.cpp
// these do the same math as the old audioop module so the numbers match pydub
// fused is audioops fused multiply add in the sum of squares, only the arm64 builds have it
double sumsq(std::string_view data, size_t width, bool fused);
// the exact sum of squares in 128 bits, h and l
void squares(std::string_view data, size_t width, uint64_t &h, uint64_t &l);
long long rms(std::string_view data, size_t width, bool fused);
long long max(std::string_view data, size_t width);
void mul(std::string_view data, size_t width, double factor, const Alloc &alloc);
void add(std::string_view a, std::string_view b, size_t width, const Alloc &alloc);
void lin2lin(std::string_view data, size_t width, size_t new_width, const Alloc &alloc, bool nearest = false);
// head and tail joined, with over added to the first n bytes of the tail and repeated to fill them. gain scales the tail first
void mix(std::string_view head, std::string_view tail, std::string_view over, size_t width, size_t n, bool gain, double factor,
         const Alloc &alloc);
// before at its gain, count 1 ms chunks of data from ms start at from_power + i * step, after at its gain. false: run the loop
bool fade(std::string_view before, std::optional<double> before_gain, std::string_view data, size_t width, size_t channels,
          double per_ms, long long start, long long count, double from_power, double step, std::string_view after,
          std::optional<double> after_gain, const Alloc &alloc);
// one gain step per frame, for count frames from frame start on
void fade_frames(std::string_view data, size_t width, size_t channels, double start, long long count, double from_power,
                 double step, const Alloc &alloc);
// 24 bit samples in 4 bytes, the way AudioSegment keeps them: the top three bytes of the 32 bit sample, then a padding byte in front
void widen24(std::string_view data, size_t width, const Alloc &alloc);
// samples index, index + channels, index + 2 * channels and so on, the way a python array slices them
void channel(std::string_view data, size_t width, size_t channels, size_t index, const Alloc &alloc);
// one mono part per channel, the frames a part does not have are 0
void interleave(const std::vector<std::string_view> &parts, size_t width, size_t frames, const Alloc &alloc);
void tomono(std::string_view data, size_t width, double lfac, double rfac, const Alloc &alloc);
void tostereo(std::string_view data, size_t width, double lfac, double rfac, const Alloc &alloc);
// pydubs set_channels(1) from 3 or more channels: each channel floor divided by the count, added up in the sample type
// throws std::overflow_error where the python array would
void downmix(std::string_view data, size_t width, size_t channels, const Alloc &alloc);
// a and b of the same length as one, a goes out along a cosine and b in along a sine, so the power stays even
void crossfade(std::string_view a, std::string_view b, size_t width, size_t channels, const Alloc &alloc);
// a second order filter on each channel, a0 is 1
void biquad(std::string_view data, size_t width, size_t channels, const std::vector<double> &b, const std::vector<double> &a,
            const Alloc &alloc);
void reverse(std::string_view data, size_t width, const Alloc &alloc);
// the mean of every step-th sample from first, floored. step 1 is all of them
int avg(std::string_view data, size_t width, size_t step = 1, size_t first = 0);
void bias(std::string_view data, size_t width, int bias, const Alloc &alloc);
// bias for the even samples and another for the odd ones, in one pass
void bias_pairs(std::string_view data, size_t width, int even, int odd, const Alloc &alloc);
// the loops of the low pass, high pass and compress_dynamic_range effects, alpha and the rest as pydub works them out
void lowpass(std::string_view data, size_t width, size_t channels, double alpha, const Alloc &alloc);
void highpass(std::string_view data, size_t width, size_t channels, double alpha, const Alloc &alloc);
void compress(std::string_view data, size_t width, size_t channels, double thresh, double ratio, double attack_frames,
              double release_frames, long long look, bool fused, const Cancel &cancel, const Alloc &alloc);
// state is always None in pydub so there is none here
void ratecv(std::string_view data, size_t width, size_t channels, int inrate, int outrate, const Alloc &alloc);

// silence.cpp
// same walk as pydub.silence.detect_silence, thresh is in dBFS
Ranges detect_silence(const Audio &a, int min_silence_len, double silence_thresh, int seek_step, bool fused, const Cancel &cancel);

// the ms from first to last with the least power in the window ms around it, the middle of the longest stretch when many tie
long long quietest(const Audio &a, long long first, long long last, long long window, const Cancel &cancel);

// resample.cpp
void resample(const Audio &a, int new_rate, const Cancel &cancel, const Alloc &alloc);
// the same result, handed over in pieces that are only good until the call returns
typedef std::function<void(std::string_view)> Piece;
void resample_each(const Audio &a, int new_rate, const Cancel &cancel, const Piece &emit);

// stretch.cpp
// wsola time stretch, rate 2 is twice as fast and the pitch stays. all channels move by the same offset
void stretch(const Audio &a, double rate, const Cancel &cancel, const Alloc &alloc);

// loudness.cpp
// integrated loudness in LUFS (EBU R128)
double loudness(const Audio &a, const Cancel &cancel);

// vad.cpp
// silero vad. ranges where somebody is talking
Ranges detect_speech(const Audio &a, double threshold, int min_speech_ms, int min_silence_ms, const Cancel &cancel);
// the same a piece at a time: the mixdown is resampled to 16 khz as it comes, only the probabilities are kept
struct SpeechState;
struct Speech {
    std::unique_ptr<SpeechState> s;
    Speech(int rate, size_t channels, size_t width);
    ~Speech();
    void feed(std::string_view pcm, const Cancel &cancel); // whole frames
    Ranges finish(double threshold, int min_speech_ms, int min_silence_ms, const Cancel &cancel);
};

} // namespace pydub2
