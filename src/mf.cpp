// Windows only: m4a, mp4 and aac (ADTS) through Media Foundation, so they load without ffmpeg there.
// A file of its own, as windows.h does not mix with the codec headers in decode.cpp
#ifdef _WIN32
#define NOMINMAX
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <mfapi.h>
#include <mferror.h>
#include <mfidl.h>
#include <mfreadwrite.h>

#include <algorithm>
#include <cmath>
#include <cstdint>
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
    bool alac = false;
    int bits = 16, rate = 0;
    size_t channels = 0, width = 2;
    uint64_t start = 0;  // the priming frames the edit list leaves out, Media Foundation does not
    uint64_t frames = 0; // where the reads stop, from the edit list or the duration, so the padding at the end stays out
    std::string held;    // decoded and converted, from held_at on not given out yet
    size_t held_at = 0;
    int64_t at = 0;      // the frame number of held[held_at], from the sample times
    uint64_t from = 0;   // frames before this one are dropped: the priming samples and what a seek reads early
    bool end = false;

    ~MfReader() {
        drop(r);
    }

    int64_t frame_of(LONGLONG t) const {
        return (int64_t)llround((double)t * rate / 1e7);
    }

    // one compressed packet decoded into held
    void fill() {
        DWORD flags = 0;
        LONGLONG t = 0;
        IMFSample *s = NULL;
        if (FAILED(r->ReadSample((DWORD)MF_SOURCE_READER_FIRST_AUDIO_STREAM, 0, NULL, &flags, &t, &s))) {
            fail();
        }
        if (flags & MF_SOURCE_READERF_CURRENTMEDIATYPECHANGED) {
            // shortcut: HE-AAC can switch its rate here, ffmpeg reads those files
            drop(s);
            fail();
        }
        if (flags & (MF_SOURCE_READERF_ENDOFSTREAM | MF_SOURCE_READERF_ERROR)) {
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
        size_t in_w = alac ? (size_t)(bits + 7) / 8 : 4, count = n / in_w;
        held.assign(count * width, 0);
        held_at = 0;
        at = frame_of(t);
        char *o = &held[0];
        for (size_t i = 0; i < count; i++) {
            const BYTE *q = p + i * in_w;
            if (!alac) {
                // same rounding and clipping as ffmpegs float to s16
                float f;
                memcpy(&f, q, 4);
                long v = lrintf(f * 32768.0f);
                int16_t x = v > 32767 ? 32767 : v < -32768 ? -32768 : (int16_t)v;
                memcpy(o + i * 2, &x, 2);
            } else if (in_w == 3) {
                // 24 bit goes into the top of 32, as ffmpeg gives it
                o[i * 4] = 0;
                memcpy(o + i * 4 + 1, q, 3);
            } else {
                memcpy(o + i * width, q, width);
            }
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
        // from a few packets early, so the decoder has settled where the read starts, as in a read from the start
        to += start;
        to = frames ? std::min(to, frames) : to;
        uint64_t early = to - std::min<uint64_t>(to, 4096);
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
    // the result does not matter: a thread that has COM in another mode still runs Media Foundation
    CoInitializeEx(NULL, COINIT_MULTITHREADED);
    static HRESULT up = MFStartup(MF_VERSION, MFSTARTUP_LITE);
    if (FAILED(up)) {
        fail();
    }
    std::unique_ptr<MfReader> d(new MfReader);
    InStream *s = new InStream(io);
    IMFByteStream *bs = NULL;
    HRESULT hr = MFCreateMFByteStreamOnStream(s, &bs);
    s->Release();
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
    UINT32 ch = 0, rate = 0, bits = 0;
    if (FAILED(r->SetStreamSelection((DWORD)MF_SOURCE_READER_ALL_STREAMS, FALSE)) ||
        FAILED(r->SetStreamSelection((DWORD)MF_SOURCE_READER_FIRST_AUDIO_STREAM, TRUE)) ||
        FAILED(r->GetNativeMediaType((DWORD)MF_SOURCE_READER_FIRST_AUDIO_STREAM, 0, &t))) {
        fail();
    }
    t->GetGUID(MF_MT_SUBTYPE, &sub);
    t->GetUINT32(MF_MT_AUDIO_NUM_CHANNELS, &ch);
    t->GetUINT32(MF_MT_AUDIO_SAMPLES_PER_SECOND, &rate);
    t->GetUINT32(MF_MT_AUDIO_BITS_PER_SAMPLE, &bits);
    drop(t);
    if (sub == MFAudioFormat_ALAC) {
        d->alac = true;
        if (bits != 16 && bits != 24 && bits != 32) {
            fail();
        }
        d->bits = (int)bits;
    } else if (sub != MFAudioFormat_AAC) {
        fail();
    }
    // shortcut: more than two channels go to ffmpeg, which puts them in wav order
    if (ch < 1 || ch > 2 || rate < 1 || rate > 2147483647u) {
        fail();
    }
    d->channels = ch;
    d->rate = (int)rate;
    d->width = d->alac && bits > 16 ? 4 : 2;
    IMFMediaType *o = NULL;
    if (FAILED(MFCreateMediaType(&o))) {
        fail();
    }
    o->SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Audio);
    o->SetGUID(MF_MT_SUBTYPE, d->alac ? MFAudioFormat_PCM : MFAudioFormat_Float);
    o->SetUINT32(MF_MT_AUDIO_BITS_PER_SAMPLE, d->alac ? bits : 32);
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

void mf_trim(MfReader *d, uint64_t skip, uint64_t len) {
    d->start = d->from = skip;
    d->frames = len ? skip + len : d->frames;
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
