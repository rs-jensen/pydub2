// Windows only: m4a, mp4 and aac (ADTS) through Media Foundation, so they load without ffmpeg there.
// A file of its own, as windows.h does not mix with the codec headers in decode.cpp
#ifdef _WIN32
#define NOMINMAX
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <objbase.h>
#include <mfapi.h>
#include <mferror.h>
#include <mfidl.h>
#include <mfreadwrite.h>

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <memory>
#include <mutex>
#include <stdexcept>
#include <string>

#include "mf.h"

namespace pydub2 {

static void fail() {
    throw std::runtime_error("cant read this file");
}

// the stream Media Foundation reads from, on top of the file or memory decode.cpp opened
struct InStream : IStream {
    LONG refs = 1;
    MfIo io;
    uint64_t pos = 0;
    std::mutex m;

    explicit InStream(const MfIo &i) : io(i) {}

    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID id, void **out) override {
        if (id == __uuidof(IUnknown) || id == __uuidof(IStream) || id == __uuidof(ISequentialStream)) {
            *out = static_cast<IStream *>(this);
            AddRef();
            return S_OK;
        }
        *out = NULL;
        return E_NOINTERFACE;
    }
    ULONG STDMETHODCALLTYPE AddRef() override {
        return (ULONG)InterlockedIncrement(&refs);
    }
    ULONG STDMETHODCALLTYPE Release() override {
        LONG r = InterlockedDecrement(&refs);
        if (!r) {
            delete this;
        }
        return (ULONG)r;
    }
    HRESULT STDMETHODCALLTYPE Read(void *out, ULONG n, ULONG *got) override {
        std::lock_guard<std::mutex> g(m);
        ULONG k = 0;
        if (pos < io.len && io.seek(io.u, pos)) {
            k = (ULONG)io.read(io.u, out, (size_t)std::min<uint64_t>(n, io.len - pos));
        }
        pos += k;
        if (got) {
            *got = k;
        }
        return k < n ? S_FALSE : S_OK;
    }
    HRESULT STDMETHODCALLTYPE Write(const void *, ULONG, ULONG *) override {
        return STG_E_ACCESSDENIED;
    }
    HRESULT STDMETHODCALLTYPE Seek(LARGE_INTEGER move, DWORD origin, ULARGE_INTEGER *at) override {
        std::lock_guard<std::mutex> g(m);
        int64_t base = origin == STREAM_SEEK_SET ? 0 : origin == STREAM_SEEK_CUR ? (int64_t)pos : (int64_t)io.len;
        int64_t to = base + move.QuadPart;
        if (origin > STREAM_SEEK_END || to < 0) {
            return STG_E_INVALIDFUNCTION;
        }
        pos = (uint64_t)to;
        if (at) {
            at->QuadPart = pos;
        }
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE Stat(STATSTG *s, DWORD) override {
        memset(s, 0, sizeof(*s));
        s->type = STGTY_STREAM;
        s->cbSize.QuadPart = io.len;
        s->grfMode = STGM_READ;
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE SetSize(ULARGE_INTEGER) override {
        return E_NOTIMPL;
    }
    HRESULT STDMETHODCALLTYPE CopyTo(IStream *, ULARGE_INTEGER, ULARGE_INTEGER *, ULARGE_INTEGER *) override {
        return E_NOTIMPL;
    }
    HRESULT STDMETHODCALLTYPE Commit(DWORD) override {
        return E_NOTIMPL;
    }
    HRESULT STDMETHODCALLTYPE Revert() override {
        return E_NOTIMPL;
    }
    HRESULT STDMETHODCALLTYPE LockRegion(ULARGE_INTEGER, ULARGE_INTEGER, DWORD) override {
        return E_NOTIMPL;
    }
    HRESULT STDMETHODCALLTYPE UnlockRegion(ULARGE_INTEGER, ULARGE_INTEGER, DWORD) override {
        return E_NOTIMPL;
    }
    HRESULT STDMETHODCALLTYPE Clone(IStream **) override {
        return E_NOTIMPL;
    }
};

template <class T> static void drop(T *&p) {
    if (p) {
        p->Release();
        p = NULL;
    }
}

struct MfReader {
    IMFSourceReader *r = NULL;
    InStream *s = NULL;
    int rate = 0;
    size_t channels = 0, width = 2;
    uint64_t start = 0;  // the priming frames the edit list or a tag leaves out, Media Foundation does not
    uint64_t frames = 0; // where the reads stop, counted from the packets and the edit list, 0 for the end of the file, so the padding at the end stays out
    std::string held;    // decoded and converted, from held_at on not given out yet
    size_t held_at = 0;
    int64_t at = 0;      // the frame number in the file of held[held_at], the priming frames included
    int64_t next = 0;    // the frame number of the next packet, -1 after a seek: then it comes from the sample time

    uint64_t from = 0;   // frames before this one are dropped: the priming samples and what a seek reads early
    bool end = false;
    // the start of the edit list. The sample times count from there, but in newer Windows 11 (seen in build 26200) from the
    // first packet. The first time above 0 shows which, then shift is 0 there
    uint64_t shift = 0;
    bool known = false;
    bool counted = false; // the times are no frame numbers, or in ADTS a guess of Media Foundation. A seek reads from the start

    ~MfReader() {
        drop(r);
        if (s) {
            // Media Foundation can hold on to the stream and have a read waiting on a thread of its own, and the file or
            // memory below it goes away after this
            std::lock_guard<std::mutex> g(s->m);
            s->io.len = 0;
        }
        drop(s);
    }

    int64_t frame_of(LONGLONG t) const {
        return (int64_t)llround((double)t * rate / 1e7);
    }

    // one compressed packet decoded into held
    void fill() {
        DWORD flags = 0;
        LONGLONG t = 0;
        IMFSample *s = NULL;
        if (FAILED(r->ReadSample((DWORD)MF_SOURCE_READER_FIRST_AUDIO_STREAM, 0, NULL, &flags, &t, &s)) || (flags & MF_SOURCE_READERF_ERROR)) {
            drop(s);
            fail();
        }
        if (flags & MF_SOURCE_READERF_CURRENTMEDIATYPECHANGED) {
            // at 24000 Hz and less it says so at the start, with the type as it was
            IMFMediaType *now = NULL;
            GUID sub = GUID_NULL;
            UINT32 ch = 0, hz = 0;
            if (SUCCEEDED(r->GetCurrentMediaType((DWORD)MF_SOURCE_READER_FIRST_AUDIO_STREAM, &now))) {
                now->GetGUID(MF_MT_SUBTYPE, &sub);
                now->GetUINT32(MF_MT_AUDIO_NUM_CHANNELS, &ch);
                now->GetUINT32(MF_MT_AUDIO_SAMPLES_PER_SECOND, &hz);
            }
            drop(now);
            if (sub != MFAudioFormat_Float || ch != channels || hz != (UINT32)rate) {
                drop(s);
                fail();
            }
        }
        if (flags & MF_SOURCE_READERF_ENDOFSTREAM) {
            // nothing at all after a seek to a place inside the file: the packets there are damaged
            if (!s && next < 0 && from < frames) {
                fail();
            }
            end = true;
        }
        if (!s) {
            return;
        }
        IMFMediaBuffer *b = NULL;
        BYTE *p = NULL;
        DWORD n = 0;
        if (FAILED(s->ConvertToContiguousBuffer(&b)) || FAILED(b->Lock(&p, NULL, &n))) {
            drop(b);
            drop(s);
            fail();
        }
        size_t count = n / 4;
        held.assign(count * width, 0);
        held_at = 0;
        // Media Foundation leaves the priming frames of the edit list out of the sample times, and gives the first packet
        // time 0 like the second, so from the start of the file the packets are counted
        bool sought = next < 0;
        at = next >= 0 ? next : frame_of(t) + (int64_t)shift;
        // a seek goes to a place after the ones with time 0, and a bit early: past from, damaged packets were left out
        bool lost = sought && (t <= 0 || at > (int64_t)from);
        next = at + (int64_t)(count / channels);
        int64_t off = at - frame_of(t);
        if (!counted && !known && t > 0) {
            shift = std::abs(off) < std::abs(off - (int64_t)shift) ? 0 : shift;
            known = true;
        }
        // when the count and the times do not fit, Media Foundation left out packets or cut differently
        if (!counted && (lost || (t > 0 && std::abs(off - (int64_t)shift) > 512))) {
            b->Unlock();
            drop(b);
            drop(s);
            fail();
        }
        char *o = &held[0];
        for (size_t i = 0; i < count; i++) {
            // same rounding and clipping as ffmpegs float to s16
            float f;
            memcpy(&f, p + i * 4, 4);
            long v = lrintf(f * 32768.0f);
            int16_t x = v > 32767 ? 32767 : v < -32768 ? -32768 : (int16_t)v;
            memcpy(o + i * 2, &x, 2);
        }
        b->Unlock();
        drop(b);
        drop(s);
        held.resize(count / channels * channels * width);
    }

    size_t read(char *out, size_t n) {
        size_t fw = channels * width, done = 0;
        while (done < n) {
            if (held_at >= held.size()) {
                if (end) {
                    break;
                }
                fill();
                continue;
            }
            uint64_t k = (held.size() - held_at) / fw;
            if (at < (int64_t)from) {
                uint64_t skip = std::min<uint64_t>(k, (uint64_t)((int64_t)from - at));
                held_at += (size_t)skip * fw;
                at += (int64_t)skip;
                continue;
            }
            if (frames && (uint64_t)at >= frames) {
                break;
            }
            uint64_t m = std::min<uint64_t>(std::min<uint64_t>(k, n - done), frames ? frames - (uint64_t)at : k);
            memcpy(out + done * fw, &held[held_at], (size_t)m * fw);
            held_at += (size_t)m * fw;
            at += (int64_t)m;
            done += (size_t)m;
        }
        return done * fw;
    }

    void seek(uint64_t to) {
        while (!counted && !known && !end) {
            fill();
        }
        // from a few packets early, so the decoder has settled where the read starts, as in a read from the start
        to += start;
        to = frames ? std::min(to, frames) : to;
        uint64_t early = to - std::min<uint64_t>(to, 4096);
        // near the start it reads from the first packet on and counts, as all times before the edit can be 0
        early = early > shift + 4096 && !counted ? early - shift : 0;
        next = early ? -1 : 0;
        PROPVARIANT v;
        PropVariantInit(&v);
        v.vt = VT_I8;
        v.hVal.QuadPart = (LONGLONG)((double)early * 1e7 / rate);
        HRESULT hr = r->SetCurrentPosition(GUID_NULL, v);
        PropVariantClear(&v);
        if (FAILED(hr)) {
            fail();
        }
        held.clear();
        held_at = 0;
        end = false;
        from = to;
    }
};

MfReader *mf_open(const MfIo &io, bool adts) {
    // the N editions of Windows and Server Core come without Media Foundation. The dlls are delay loaded, so pydub2
    // imports there and these files go to ffmpeg
    static bool have = LoadLibraryExW(L"mfplat.dll", NULL, LOAD_LIBRARY_SEARCH_SYSTEM32) &&
                       LoadLibraryExW(L"mfreadwrite.dll", NULL, LOAD_LIBRARY_SEARCH_SYSTEM32);
    if (!have) {
        fail();
    }
    // keeps COM up for threads that have none without choosing for them: CoInitializeEx here would leave the thread
    // multithreaded and a GUI could not start COM its own way on it after. The result does not matter
    static CO_MTA_USAGE_COOKIE mta;
    static HRESULT com = CoIncrementMTAUsage(&mta);
    (void)com;
    static HRESULT up = MFStartup(MF_VERSION, MFSTARTUP_LITE);
    if (FAILED(up)) {
        fail();
    }
    std::unique_ptr<MfReader> d(new MfReader);
    d->s = new InStream(io);
    IMFByteStream *bs = NULL;
    HRESULT hr = MFCreateMFByteStreamOnStream(d->s, &bs);
    if (FAILED(hr)) {
        fail();
    }
    // the source is picked by the content type, there is no file name to go by
    IMFAttributes *a = NULL;
    if (SUCCEEDED(bs->QueryInterface(IID_PPV_ARGS(&a)))) {
        a->SetString(MF_BYTESTREAM_CONTENT_TYPE, adts ? L"audio/aac" : L"audio/mp4");
        drop(a);
    }
    hr = MFCreateSourceReaderFromByteStream(bs, NULL, &d->r);
    drop(bs);
    if (FAILED(hr)) {
        fail();
    }
    IMFSourceReader *r = d->r;
    IMFMediaType *t = NULL;
    GUID sub = GUID_NULL;
    UINT32 ch = 0, rate = 0;
    if (FAILED(r->SetStreamSelection((DWORD)MF_SOURCE_READER_ALL_STREAMS, FALSE)) ||
        FAILED(r->SetStreamSelection((DWORD)MF_SOURCE_READER_FIRST_AUDIO_STREAM, TRUE)) ||
        FAILED(r->GetNativeMediaType((DWORD)MF_SOURCE_READER_FIRST_AUDIO_STREAM, 0, &t))) {
        fail();
    }
    t->GetGUID(MF_MT_SUBTYPE, &sub);
    t->GetUINT32(MF_MT_AUDIO_NUM_CHANNELS, &ch);
    t->GetUINT32(MF_MT_AUDIO_SAMPLES_PER_SECOND, &rate);
    // 12 bytes about the format, then the AudioSpecificConfig of the file
    UINT8 c[64] = {};
    UINT32 n = 0;
    t->GetBlob(MF_MT_USER_DATA, c, sizeof(c), &n);
    drop(t);
    // shortcut: HE-AAC goes to ffmpeg, Media Foundation gives it without treble and stereo at half the rate. The config
    // names it as its type (5 or 29) or behind the one of plain AAC. Up to 24000 it can also be in the packets alone, only a
    // config that says it is not there tells
    bool says = c[14] == 0x56 && c[15] == 0xe5;
    if (c[12] >> 3 == 5 || c[12] >> 3 == 29 || (says ? c[16] & 0x80 : !adts && rate <= 24000)) {
        fail();
    }
    // shortcut: ALAC goes to ffmpeg, Windows has a decoder for it only on some editions and it is not tested here
    if (sub != MFAudioFormat_AAC) {
        fail();
    }
    // shortcut: more than two channels go to ffmpeg, which puts them in wav order
    if (ch < 1 || ch > 2 || rate < 1 || rate > 2147483647u) {
        fail();
    }
    d->channels = ch;
    d->rate = (int)rate;
    d->width = 2;
    IMFMediaType *o = NULL;
    if (FAILED(MFCreateMediaType(&o))) {
        fail();
    }
    o->SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Audio);
    o->SetGUID(MF_MT_SUBTYPE, MFAudioFormat_Float);
    o->SetUINT32(MF_MT_AUDIO_BITS_PER_SAMPLE, 32);
    o->SetUINT32(MF_MT_AUDIO_NUM_CHANNELS, ch);
    o->SetUINT32(MF_MT_AUDIO_SAMPLES_PER_SECOND, rate);
    hr = r->SetCurrentMediaType((DWORD)MF_SOURCE_READER_FIRST_AUDIO_STREAM, NULL, o);
    drop(o);
    if (FAILED(hr)) {
        fail();
    }
    PROPVARIANT v;
    PropVariantInit(&v);
    if (SUCCEEDED(r->GetPresentationAttribute((DWORD)MF_SOURCE_READER_MEDIASOURCE, MF_PD_DURATION, &v)) && v.vt == VT_UI8) {
        d->frames = (uint64_t)llround((double)v.uhVal.QuadPart * rate / 1e7);
    }
    PropVariantClear(&v);
    return d.release();
}

size_t mf_read(MfReader *d, char *out, size_t n) {
    return d->read(out, n);
}

void mf_seek(MfReader *d, uint64_t frame) {
    d->seek(frame);
}

void mf_trim(MfReader *d, uint64_t skip, uint64_t len, uint64_t shift, bool counted) {
    d->start = d->from = skip;
    d->frames = len ? skip + len : 0;
    d->shift = shift;
    d->counted = counted;
}

void mf_info(const MfReader *d, int *rate, size_t *channels, size_t *width, uint64_t *frames) {
    *rate = d->rate;
    *channels = d->channels;
    *width = d->width;
    *frames = d->frames - std::min(d->frames, d->start);
}

void mf_close(MfReader *d) {
    delete d;
}

}
#endif
