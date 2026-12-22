#include <atomic>
#include <chrono>
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <mutex>
#include <optional>
#include <thread>
#include <vector>

#include <nanobind/nanobind.h>
#include <nanobind/stl/filesystem.h>
#include <nanobind/stl/optional.h>
#include <nanobind/stl/pair.h>
#include <nanobind/stl/string.h>
#include <nanobind/stl/vector.h>

#include "core.h"

namespace nb = nanobind;
using namespace pydub2;

// the gil let go of while the core works. A daemon thread that comes back when python has ended never gets it again: python
// before 3.13 unwinds the thread then, which a destructor turns into an abort of the whole process, so it waits here
struct Release {
    static thread_local Release *now;
    Release *before = now;
    bool ends = !Py_IsInitialized(); // the thread that ends python, it still runs __del__ methods
    PyThreadState *state = PyEval_SaveThread();
    Release() {
        now = this;
    }
    Release(const Release &) = delete;
    ~Release() {
        now = before;
        back();
    }
    void back() noexcept {
        try {
            if (!ends && !Py_IsInitialized()) {
                wait();
            }
            PyEval_RestoreThread(state);
        } catch (...) {
            wait(); // glibc ends the process when this catch is left
        }
    }
    [[noreturn]] static void wait() {
        for (;;) {
            std::this_thread::sleep_for(std::chrono::hours(1));
        }
    }
};
thread_local Release *Release::now = nullptr;

// the gil back for a moment inside a Release
struct Acquire {
    Release *r = Release::now;
    Acquire() {
        r->back();
    }
    Acquire(const Acquire &) = delete;
    ~Acquire() {
        PyEval_SaveThread();
    }
};

// signals only reach the main thread, the others get a check that does nothing
static unsigned long main_thread;
static std::atomic<int> fused_state{-1};

// decided on first use by asking the audioop of the user, the platform is the guess when there is none
static bool fused() {
    int f = fused_state.load();
    if (f >= 0) {
        return f;
    }
    f = 0;
#if defined(__aarch64__) && defined(__APPLE__)
    f = 1;
#elif defined(__aarch64__)
    f = nb::cast<int>(nb::module_::import_("sys").attr("version_info")[1]) >= 13;
#endif
    try {
        nb::dict d;
        nb::module_::import_("builtins").attr("exec")(
            "import warnings\n"
            "def probe(d):\n"
            "    with warnings.catch_warnings():\n"
            "        warnings.simplefilter('ignore')\n"
            "        import audioop\n"
            "    return audioop.rms(d, 4)\n", d);
        // these differ with and without the fused multiply add
        std::string probe(28, 0);
        for (int i = 0; i < 7; i++) {
            int32_t v = 2122901605;
            memcpy(&probe[i * 4], &v, 4);
        }
        long long got = nb::cast<long long>(d["probe"](nb::bytes(probe.data(), probe.size())));
        if (got == rms(probe, 4, true)) {
            f = 1;
        } else if (got == rms(probe, 4, false)) {
            f = 0;
        }
    } catch (nb::python_error &) {
    }
    fused_state = f;
    return f;
}

// every 100 ms the long loops take the gil to let python run its signal handlers
static Cancel interrupt() {
    if (PyThread_get_thread_ident() != main_thread) {
        return [] {};
    }
    auto last = std::chrono::steady_clock::now();
    return [last]() mutable {
        auto now = std::chrono::steady_clock::now();
        if (now - last < std::chrono::milliseconds(100)) {
            return;
        }
        last = now;
        Acquire g;
        if (PyErr_CheckSignals()) {
            throw nb::python_error();
        }
    };
}

// the caller holds the bytes and they cant change, so the core reads them in place
static std::string_view str(nb::bytes b) {
    return std::string_view(b.c_str(), b.size());
}

// bytes, or a slice of them seen through a memoryview, read in place
struct View {
    Py_buffer v{};
    explicit View(nb::handle h) {
        if (PyObject_GetBuffer(h.ptr(), &v, PyBUF_SIMPLE)) {
            throw nb::python_error();
        }
    }
    View(const View &) = delete;
    ~View() {
        PyBuffer_Release(&v);
    }
    std::string_view get() const {
        return std::string_view((const char *)v.buf, (size_t)v.len);
    }
};

static nb::object blank(uint64_t n) {
    if (n > (uint64_t)PY_SSIZE_T_MAX) {
        throw std::bad_alloc(); // more than 32 bit memory can hold
    }
    nb::object out = nb::steal(PyBytes_FromStringAndSize(NULL, (Py_ssize_t)n));
    if (!out.is_valid()) {
        throw nb::python_error();
    }
    return out;
}

// the core fills the bytes python gets, no second copy
static Alloc into(nb::object &out) {
    return [&out](uint64_t n) {
        Acquire g;
        out = blank(n);
        return PyBytes_AS_STRING(out.ptr());
    };
}

// each piece is bytes of its own at the end of the list
static Alloc append(nb::list &list) {
    return [&list](uint64_t n) {
        Acquire g;
        nb::object b = blank(n);
        list.append(b);
        return PyBytes_AS_STRING(b.ptr());
    };
}

static Audio audio(nb::bytes data, int rate, int channels, int width) {
    if (rate < 1 || channels < 1 || channels > 65535 || width < 1 || width > 4) {
        throw std::invalid_argument("bad rate, channels or sample width");
    }
    Audio a;
    a.rate = rate;
    a.channels = (size_t)channels;
    a.width = (size_t)width;
    a.data = str(data);
    if (a.data.size() % (a.channels * a.width)) {
        throw std::invalid_argument("data is not a whole number of frames");
    }
    return a;
}

static nb::list ranges(const Ranges &r) {
    nb::list out;
    for (auto &p : r) {
        nb::list x;
        x.append(p.first);
        x.append(p.second);
        out.append(x);
    }
    return out;
}

struct Stream {
    nb::bytes keep; // what the decoder reads from, if it is memory
    std::unique_ptr<Decoder> d;
    std::mutex lock{}; // seek and read from two threads
};

struct Writer {
    std::unique_ptr<Encoder> e;
    size_t frame; // bytes
    std::mutex lock{};
};

static Tags pairs(const std::vector<std::pair<nb::bytes, nb::bytes>> &tags) {
    Tags t;
    for (auto &p : tags) {
        t.push_back({std::string(p.first.c_str(), p.first.size()), std::string(p.second.c_str(), p.second.size())});
    }
    return t;
}

// n frames or all that is left, decoded straight into the bytes python gets
// the header can lie about frames, so unless d.exact it is only used for n frames and the whole file comes in pieces
static nb::bytes take(Stream &s, int64_t n) {
    Decoder &d = *s.d;
    size_t fw = d.channels * d.width;
    uint64_t left = n >= 0 ? (uint64_t)n : UINT64_MAX;
    uint64_t size = (n < 0 ? (d.exact ? d.frames : 0) : std::min<uint64_t>(left, d.exact ? d.frames : ((size_t)64 << 20) / fw)) * fw;
    nb::object out = blank(size);
    size_t room = (size_t)size, got = 0;
    std::vector<std::string> rest; // pieces, one string that grows would copy itself and hold twice the memory
    size_t more = 0;
    {
        char *p = PyBytes_AS_STRING(out.ptr());
        Cancel cancel = interrupt();
        Release g;
        std::lock_guard<std::mutex> hold(s.lock);
        size_t step = std::max<size_t>(1, ((size_t)16 << 20) / fw);
        while (got < room) {
            cancel();
            size_t m = std::min(step, (room - got) / fw);
            size_t r = d.read(p + got, m);
            got += r;
            left -= r / fw;
            if (r < m * fw) {
                break;
            }
        }
        bool full = got == room;
        while (full && left) {
            cancel();
            // grow with what came, a full step of zeros for a few frames is 16 MB of rss
            size_t m = std::min<uint64_t>(left, std::min(step, std::max<size_t>(more / fw, 4096)));
            std::string piece(m * fw, 0);
            size_t r = d.read(&piece[0], m);
            piece.resize(r);
            more += r;
            rest.push_back(std::move(piece));
            left -= r / fw;
            full = r == m * fw;
        }
    }
    if (got < room || more) {
        nb::object all = blank(got + more);
        memcpy(PyBytes_AS_STRING(all.ptr()), PyBytes_AS_STRING(out.ptr()), got);
        out = all;
        // let go of each piece as it is copied to keep the peak down
        char *q = PyBytes_AS_STRING(out.ptr()) + got;
        for (auto &piece : rest) {
            memcpy(q, piece.data(), piece.size());
            q += piece.size();
            std::string().swap(piece);
        }
    }
    return nb::borrow<nb::bytes>(out);
}

// AudioSegment._data. A property costs about 40 ns more per read than a plain attribute and _data is read all the
// time, this is close to plain: the bytes from the instance dict, the class's _missing_data when they are not there
// (parts of an append not joined yet) and the class's _as_bytes on a set that is not bytes, like a numpy array
static PyObject *data_get(PyObject *self, PyObject *obj, PyObject *) {
    if (!obj) {
        Py_INCREF(self);
        return self;
    }
    static PyObject *key = PyUnicode_InternFromString("_data");
#ifndef Py_GIL_DISABLED
    // the dict without a new reference, with the gil nothing changes it during the lookup
    PyObject **dp = _PyObject_GetDictPtr(obj);
    if (dp && *dp) {
        PyObject *v = PyDict_GetItemWithError(*dp, key);
        if (v) {
            Py_INCREF(v);
            return v;
        }
        if (PyErr_Occurred()) {
            return NULL;
        }
    }
#endif
    PyObject *d = PyObject_GenericGetDict(obj, NULL);
    if (!d) {
        return NULL;
    }
    PyObject *v = NULL;
#if PY_VERSION_HEX >= 0x030D0000
    int r = PyDict_GetItemRef(d, key, &v);
#else
    v = PyDict_GetItemWithError(d, key);
    Py_XINCREF(v);
    int r = v ? 1 : PyErr_Occurred() ? -1 : 0;
#endif
    Py_DECREF(d);
    if (r) {
        return v;
    }
    return PyObject_CallMethod(obj, "_missing_data", NULL);
}

static int data_set(PyObject *, PyObject *obj, PyObject *v) {
    static PyObject *key = PyUnicode_InternFromString("_data");
    PyObject *d = PyObject_GenericGetDict(obj, NULL);
    if (!d) {
        return -1;
    }
    int r;
    if (!v) {
        r = PyDict_DelItem(d, key);
        if (r && PyErr_ExceptionMatches(PyExc_KeyError)) {
            PyErr_SetObject(PyExc_AttributeError, key);
        }
    } else if (PyBytes_CheckExact(v)) {
        r = PyDict_SetItem(d, key, v);
    } else {
        PyObject *b = PyObject_CallMethod(obj, "_as_bytes", "O", v);
        r = b ? PyDict_SetItem(d, key, b) : -1;
        Py_XDECREF(b);
    }
    Py_DECREF(d);
    return r;
}

static PyType_Slot data_slots[] = {{Py_tp_descr_get, (void *)data_get}, {Py_tp_descr_set, (void *)data_set}, {0, NULL}};
static PyType_Spec data_spec = {"_pydub2.DataSlot", sizeof(PyObject), 0, Py_TPFLAGS_DEFAULT, data_slots};

// python's float % float, the sign of the divisor
static double pymod(double x, double w) {
    double r = fmod(x, w);
    return r ? ((w < 0) != (r < 0) ? r + w : r) : copysign(0.0, w);
}

// the waves of pydub2.generators, the same samples as their python loops. kind 0 sine (a the step), 1 pulse (a the
// cycle, b the pulse), 2 sawtooth (a the cycle, b the midpoint, c the descent), 3 noise from words of random.getrandbits.
// false where the python loop raises, it then runs and raises
static bool wave(int kind, size_t n, double a, double b, double c, double top, double gain, int width,
                 std::string_view words, char *out) {
    double lo = -top - 1;
    for (size_t i = 0; i < n; i++) {
        double x = (double)i, v;
        if (kind == 0) {
            if (!std::isfinite(a * x)) {
                return false;
            }
            v = std::sin(a * x);
        } else if (kind == 3) {
            uint32_t w[2];
            memcpy(w, words.data() + i * 8, 8);
            double r = ((w[0] >> 5) * 67108864.0 + (w[1] >> 6)) * (1.0 / 9007199254740992.0);
            v = r * 2 - 1.0;
        } else {
            if (a == 0) {
                return false;
            }
            double p = pymod(x, a);
            if (kind == 1) {
                v = p < b ? 1.0 : -1.0;
            } else if (p < b) {
                if (b == 0) {
                    return false;
                }
                v = 2 * p / b - 1.0;
            } else {
                if (c == 0) {
                    return false;
                }
                v = 1.0 - 2 * (p - b) / c;
            }
        }
        double s = std::trunc(v * top * gain);
        if (!(s >= lo && s <= top)) {
            return false;
        }
        if (width == 1) {
            out[i] = (char)(int8_t)s;
        } else if (width == 2) {
            int16_t q = (int16_t)s;
            memcpy(out + i * 2, &q, 2);
        } else {
            int32_t q = (int32_t)s;
            memcpy(out + i * 4, &q, 4);
        }
    }
    return true;
}

NB_MODULE(_pydub2, m) {
    // a stream or writer that a daemon thread still has at exit is no leak to print about
    nb::set_leak_warnings(false);
    {
        PyObject *t = PyType_FromSpec(&data_spec);
        PyObject *one = t ? PyObject_CallNoArgs(t) : NULL;
        Py_XDECREF(t);
        if (!one) {
            throw nb::python_error();
        }
        m.attr("_data_slot") = nb::steal(one);
    }
    // pydub raises audioop.error or wave.Error for most of what the core refuses, pydub2.exceptions has a ValueError
    // that is both, made when it is first raised so audioop is not imported before it is needed
    nb::register_exception_translator([](const std::exception_ptr &p, void *) {
        try {
            std::rethrow_exception(p);
        } catch (const std::invalid_argument &e) {
            PyObject *cls = PyExc_ValueError;
            nb::object made;
            try {
                made = nb::module_::import_("pydub2.exceptions").attr("_value_error")();
                cls = made.ptr();
            } catch (nb::python_error &) {
            }
            PyErr_SetString(cls, e.what());
        }
    });
    main_thread = nb::cast<unsigned long>(nb::module_::import_("threading").attr("main_thread")().attr("ident"));

    nb::class_<Stream>(m, "Decoder")
        .def("__init__", [](Stream *s, nb::bytes data) {
            std::unique_ptr<Decoder> d;
            {
                const uint8_t *buf = (const uint8_t *)data.c_str();
                size_t len = data.size();
                Release g;
                d = open(buf, len);
            }
            new (s) Stream{data, std::move(d)};
        })
        .def("__init__", [](Stream *s, std::filesystem::path path) {
            std::unique_ptr<Decoder> d;
            {
                Release g;
                d = open(path);
            }
            new (s) Stream{nb::bytes(), std::move(d)};
        })
        .def_prop_ro("rate", [](Stream &s) { return s.d->rate; })
        .def_prop_ro("channels", [](Stream &s) { return s.d->channels; })
        .def_prop_ro("width", [](Stream &s) { return s.d->width; })
        .def_prop_ro("frames", [](Stream &s) { return s.d->frames; })
        .def_prop_ro("exact", [](Stream &s) { return s.d->exact; })
        .def_prop_ro("chained", [](Stream &s) { return s.d->chained; })
        .def("seek", [](Stream &s, uint64_t frame) {
            Release g;
            std::lock_guard<std::mutex> hold(s.lock);
            s.d->seek(frame);
        })
        .def("read", &take, nb::arg("n") = -1);

    nb::class_<Writer>(m, "Encoder")
        .def("__init__", [](Writer *w, int rate, int channels, int width, std::string format, int bitrate,
                            std::vector<std::pair<nb::bytes, nb::bytes>> tags) {
            Audio a = audio(nb::bytes("", 0), rate, channels, width);
            new (w) Writer{encoder(a, format, bitrate, pairs(tags)), a.channels * a.width};
        }, nb::arg("rate"), nb::arg("channels"), nb::arg("width"), nb::arg("format"), nb::arg("bitrate") = 0,
           nb::arg("tags") = nb::list(),
           nb::sig("def __init__(self, rate: int, channels: int, width: int, format: str, bitrate: int = 0, "
                   "tags: collections.abc.Sequence[tuple[bytes, bytes]] = []) -> None"))
        .def("write", [](Writer &w, nb::bytes data) {
            if (data.size() % w.frame) {
                throw std::invalid_argument("data is not a whole number of frames");
            }
            std::string s;
            {
                std::string_view d = str(data);
                Cancel cancel = interrupt();
                Release g;
                std::lock_guard<std::mutex> hold(w.lock);
                w.e->write(d, cancel);
                s = w.e->take();
            }
            return nb::bytes(s.data(), s.size());
        })
        .def("finish", [](Writer &w) {
            std::string s, head;
            {
                Release g;
                std::lock_guard<std::mutex> hold(w.lock);
                w.e->finish();
                s = w.e->take();
                head = w.e->head();
            }
            return nb::make_tuple(nb::bytes(s.data(), s.size()), nb::bytes(head.data(), head.size()));
        }, nb::sig("def finish(self) -> tuple[bytes, bytes]"));

    m.def("decode", [](nb::bytes data) {
        std::unique_ptr<Decoder> d;
        {
            const uint8_t *buf = (const uint8_t *)data.c_str();
            size_t len = data.size();
            Release g;
            d = open(buf, len);
        }
        Stream s{data, std::move(d)};
        return nb::make_tuple(take(s, -1), s.d->rate, s.d->channels, s.d->width);
    }, nb::sig("def decode(arg: bytes, /) -> tuple[bytes, int, int, int]"));

    m.def("encode", [](nb::bytes data, int rate, int channels, int width, std::string format, int bitrate,
                       std::vector<std::pair<nb::bytes, nb::bytes>> tags, bool parts) {
        Audio a = audio(data, rate, channels, width);
        Tags t = pairs(tags);
        nb::object out;
        nb::list list;
        {
            Release g;
            encode(a, format, bitrate, t, interrupt(), into(out), parts ? append(list) : Alloc());
        }
        if (!parts) {
            return out;
        }
        // only flac comes in pieces, the other formats are one
        if (out.is_valid()) {
            list.append(out);
        }
        return nb::object(list);
    }, nb::arg("data"), nb::arg("rate"), nb::arg("channels"), nb::arg("width"), nb::arg("format"),
       nb::arg("bitrate") = 0,
       nb::arg("tags") = nb::list(), nb::arg("parts") = false,
       nb::sig("def encode(data: bytes, rate: int, channels: int, width: int, format: str, bitrate: int = 0, "
               "tags: collections.abc.Sequence[tuple[bytes, bytes]] = [], parts: bool = False) -> bytes | list[bytes]"));

    m.def("wav_head", [](nb::bytes data, int rate, int channels, int width) {
        std::string s = wav_head(audio(data, rate, channels, width));
        return nb::bytes(s.data(), s.size());
    }, nb::arg("data"), nb::arg("rate"), nb::arg("channels"), nb::arg("width"));

    m.def("rms", [](nb::bytes data, long long width) {
        std::string_view s = str(data);
        bool f = fused();
        Release g;
        return rms(s, width, f);
    }, nb::arg("data"), nb::arg("width"));

    m.def("max", [](nb::bytes data, long long width) {
        std::string_view s = str(data);
        Release g;
        return pydub2::max(s, width);
    }, nb::arg("data"), nb::arg("width"));

    m.def("mul", [](nb::object data, long long width, double factor) {
        View v(data);
        std::string_view s = v.get();
        nb::object out;
        {
            Release g;
            mul(s, width, factor, into(out));
        }
        return nb::borrow<nb::bytes>(out);
    }, nb::arg("data"), nb::arg("width"), nb::arg("factor"));

    m.def("lowpass", [](nb::bytes data, long long width, long long channels, double alpha) {
        std::string_view s = str(data);
        nb::object out;
        {
            Release g;
            lowpass(s, width, channels, alpha, into(out));
        }
        return nb::borrow<nb::bytes>(out);
    }, nb::arg("data"), nb::arg("width"), nb::arg("channels"), nb::arg("alpha"));

    m.def("highpass", [](nb::bytes data, long long width, long long channels, double alpha) {
        std::string_view s = str(data);
        nb::object out;
        {
            Release g;
            highpass(s, width, channels, alpha, into(out));
        }
        return nb::borrow<nb::bytes>(out);
    }, nb::arg("data"), nb::arg("width"), nb::arg("channels"), nb::arg("alpha"));

    m.def("compress", [](nb::bytes data, long long width, long long channels, double thresh, double ratio, double attack_frames,
                         double release_frames, long long look) {
        std::string_view s = str(data);
        nb::object out;
        Cancel cancel = interrupt();
        bool f = fused();
        try {
            Release g;
            compress(s, width, channels, thresh, ratio, attack_frames, release_frames, look, f, cancel, into(out));
        } catch (std::domain_error &e) {
            // pydub divides by a threshold of 0 in python
            PyErr_SetString(PyExc_ZeroDivisionError, e.what());
            throw nb::python_error();
        }
        return nb::borrow<nb::bytes>(out);
    }, nb::arg("data"), nb::arg("width"), nb::arg("channels"), nb::arg("thresh"), nb::arg("ratio"),
       nb::arg("attack_frames"), nb::arg("release_frames"), nb::arg("look"));

    m.def("add", [](nb::bytes a, nb::bytes b, long long width) {
        std::string_view x = str(a), y = str(b);
        nb::object out;
        {
            Release g;
            add(x, y, width, into(out));
        }
        return nb::borrow<nb::bytes>(out);
    }, nb::arg("a"), nb::arg("b"), nb::arg("width"));

    m.def("mix", [](nb::object head, nb::object tail, nb::object over, long long width, size_t n, std::optional<double> gain) {
        View h(head), t(tail), o(over);
        std::string_view hs = h.get(), ts = t.get(), os = o.get();
        nb::object out;
        {
            Release g;
            mix(hs, ts, os, width, n, gain.has_value(), gain.value_or(0), into(out));
        }
        return nb::borrow<nb::bytes>(out);
    }, nb::arg("head"), nb::arg("tail"), nb::arg("over"), nb::arg("width"), nb::arg("n"), nb::arg("gain").none());

    m.def("fade", [](nb::object before, std::optional<double> before_gain, nb::object data, long long width, long long channels,
                     double per_ms, long long start, long long count, double from_power, double step, nb::object after,
                     std::optional<double> after_gain) {
        View b(before), d(data), a(after);
        std::string_view bs = b.get(), ds = d.get(), as = a.get();
        nb::object out;
        bool done;
        {
            Release g;
            done = fade(bs, before_gain, ds, width, channels, per_ms, start, count, from_power, step, as, after_gain, into(out));
        }
        return done ? out : nb::object(nb::none());
    }, nb::arg("before"), nb::arg("before_gain").none(), nb::arg("data"), nb::arg("width"), nb::arg("channels"),
       nb::arg("per_ms"), nb::arg("start"), nb::arg("count"), nb::arg("from_power"), nb::arg("step"), nb::arg("after"),
       nb::arg("after_gain").none(),
       nb::sig("def fade(before: object, before_gain: float | None, data: object, width: int, channels: int, "
               "per_ms: float, start: int, count: int, from_power: float, step: float, after: object, "
               "after_gain: float | None) -> bytes | None"));

    m.def("fade_frames", [](nb::bytes data, long long width, long long channels, double start, long long count,
                            double from_power, double step) {
        std::string_view s = str(data);
        nb::object out;
        {
            Release g;
            fade_frames(s, width, channels, start, count, from_power, step, into(out));
        }
        return nb::borrow<nb::bytes>(out);
    }, nb::arg("data"), nb::arg("width"), nb::arg("channels"), nb::arg("start"), nb::arg("count"), nb::arg("from_power"),
       nb::arg("step"));

    m.def("widen24", [](nb::bytes data, long long width) {
        std::string_view s = str(data);
        nb::object out;
        {
            Release g;
            widen24(s, width, into(out));
        }
        return nb::borrow<nb::bytes>(out);
    }, nb::arg("data"), nb::arg("width"));

    m.def("channel", [](nb::bytes data, long long width, long long channels, long long index) {
        std::string_view s = str(data);
        nb::object out;
        {
            Release g;
            channel(s, width, channels, index, into(out));
        }
        return nb::borrow<nb::bytes>(out);
    }, nb::arg("data"), nb::arg("width"), nb::arg("channels"), nb::arg("index"));

    m.def("interleave", [](nb::list parts, long long width, unsigned long long frames) {
        if (frames > SIZE_MAX) {
            throw std::bad_alloc();  // more than 32 bit memory can hold
        }
        // held here, another thread can take them out of the list while the gil is released
        std::vector<nb::bytes> held;
        std::vector<std::string_view> views;
        for (nb::handle h : parts) {
            held.push_back(nb::cast<nb::bytes>(h));
            views.push_back(str(held.back()));
        }
        nb::object out;
        {
            Release g;
            interleave(views, width, frames, into(out));
        }
        return nb::borrow<nb::bytes>(out);
    }, nb::arg("parts"), nb::arg("width"), nb::arg("frames"));

    m.def("lin2lin", [](nb::bytes data, long long width, long long new_width, bool nearest) {
        std::string_view s = str(data);
        nb::object out;
        {
            Release g;
            lin2lin(s, width, new_width, into(out), nearest);
        }
        return nb::borrow<nb::bytes>(out);
    }, nb::arg("data"), nb::arg("width"), nb::arg("new_width"), nb::arg("nearest") = false);

    m.def("tomono", [](nb::bytes data, long long width, double lfac, double rfac) {
        std::string_view s = str(data);
        nb::object out;
        {
            Release g;
            tomono(s, width, lfac, rfac, into(out));
        }
        return nb::borrow<nb::bytes>(out);
    }, nb::arg("data"), nb::arg("width"), nb::arg("lfac"), nb::arg("rfac"));

    m.def("tostereo", [](nb::bytes data, long long width, double lfac, double rfac) {
        std::string_view s = str(data);
        nb::object out;
        {
            Release g;
            tostereo(s, width, lfac, rfac, into(out));
        }
        return nb::borrow<nb::bytes>(out);
    }, nb::arg("data"), nb::arg("width"), nb::arg("lfac"), nb::arg("rfac"));

    m.def("downmix", [](nb::bytes data, long long width, long long channels) {
        std::string_view s = str(data);
        nb::object out;
        {
            Release g;
            downmix(s, width, channels, into(out));
        }
        return nb::borrow<nb::bytes>(out);
    }, nb::arg("data"), nb::arg("width"), nb::arg("channels"));

    m.def("crossfade", [](nb::bytes a, nb::bytes b, long long width, long long channels) {
        std::string_view x = str(a), y = str(b);
        nb::object out;
        {
            Release g;
            crossfade(x, y, width, channels, into(out));
        }
        return nb::borrow<nb::bytes>(out);
    }, nb::arg("a"), nb::arg("b"), nb::arg("width"), nb::arg("channels"));

    m.def("biquad", [](nb::bytes data, long long width, long long channels, std::vector<double> b, std::vector<double> a) {
        std::string_view s = str(data);
        nb::object out;
        {
            Release g;
            biquad(s, width, channels, b, a, into(out));
        }
        return nb::borrow<nb::bytes>(out);
    }, nb::arg("data"), nb::arg("width"), nb::arg("channels"), nb::arg("b"), nb::arg("a"));

    m.def("reverse", [](nb::bytes data, long long width) {
        std::string_view s = str(data);
        nb::object out;
        {
            Release g;
            reverse(s, width, into(out));
        }
        return nb::borrow<nb::bytes>(out);
    }, nb::arg("data"), nb::arg("width"));

    m.def("avg", [](nb::bytes data, long long width, long long step, long long first) {
        if (step < 1 || first < 0) {
            throw std::invalid_argument("step should be >= 1 and first >= 0");
        }
        std::string_view s = str(data);
        Release g;
        // a step or start past the end of 32 bit memory reads what one at the end reads
        return avg(s, width, (size_t)std::min<unsigned long long>(step, SIZE_MAX), (size_t)std::min<unsigned long long>(first, SIZE_MAX));
    }, nb::arg("data"), nb::arg("width"), nb::arg("step") = 1, nb::arg("first") = 0);

    m.def("wave", [](int kind, size_t n, double a, double b, double c, double top, double gain, int width, nb::bytes words) -> nb::object {
        std::string_view w = str(words);
        if ((width != 1 && width != 2 && width != 4) || (kind == 3 && w.size() < n * 8) || n > PY_SSIZE_T_MAX / 4) {
            throw std::invalid_argument("bad wave");
        }
        nb::object out = nb::steal(PyBytes_FromStringAndSize(NULL, (Py_ssize_t)(n * width)));
        if (!out.is_valid()) {
            throw nb::python_error();
        }
        bool ok;
        {
            Release g;
            ok = wave(kind, n, a, b, c, top, gain, width, w, PyBytes_AS_STRING(out.ptr()));
        }
        return ok ? out : nb::none();
    }, nb::arg("kind"), nb::arg("n"), nb::arg("a"), nb::arg("b"), nb::arg("c"), nb::arg("top"), nb::arg("gain"),
       nb::arg("width"), nb::arg("words"));
    m.def("bias", [](nb::bytes data, long long width, int bias_) {
        std::string_view s = str(data);
        nb::object out;
        {
            Release g;
            bias(s, width, bias_, into(out));
        }
        return nb::borrow<nb::bytes>(out);
    }, nb::arg("data"), nb::arg("width"), nb::arg("bias"));

    m.def("bias_pairs", [](nb::bytes data, long long width, int even, int odd) {
        std::string_view s = str(data);
        nb::object out;
        {
            Release g;
            bias_pairs(s, width, even, odd, into(out));
        }
        return nb::borrow<nb::bytes>(out);
    }, nb::arg("data"), nb::arg("width"), nb::arg("even"), nb::arg("odd"));

    m.def("ratecv", [](nb::bytes data, long long width, long long channels, int inrate, int outrate) {
        std::string_view s = str(data);
        nb::object out;
        {
            Release g;
            ratecv(s, width, channels, inrate, outrate, into(out));
        }
        return nb::borrow<nb::bytes>(out);
    }, nb::arg("data"), nb::arg("width"), nb::arg("channels"), nb::arg("inrate"), nb::arg("outrate"));

    m.def("detect_silence", [](nb::bytes data, int rate, int channels, int width, int min_silence_len,
                               double silence_thresh, int seek_step) {
        Audio a = audio(data, rate, channels, width);
        Ranges r;
        bool f = fused();
        {
            Release g;
            r = detect_silence(a, min_silence_len, silence_thresh, seek_step, f, interrupt());
        }
        return ranges(r);
    }, nb::arg("data"), nb::arg("rate"), nb::arg("channels"), nb::arg("width"), nb::arg("min_silence_len"),
       nb::arg("silence_thresh"), nb::arg("seek_step"));

    m.def("quietest", [](nb::bytes data, int rate, int channels, int width, long long first, long long last, long long window) {
        Audio a = audio(data, rate, channels, width);
        Release g;
        return quietest(a, first, last, window, interrupt());
    }, nb::arg("data"), nb::arg("rate"), nb::arg("channels"), nb::arg("width"), nb::arg("first"), nb::arg("last"),
       nb::arg("window"));

    m.def("resample", [](nb::bytes data, int rate, int channels, int width, int new_rate) {
        Audio a = audio(data, rate, channels, width);
        if (new_rate < 1) {
            throw std::invalid_argument("bad rate");
        }
        nb::object out;
        {
            Release g;
            resample(a, new_rate, interrupt(), into(out));
        }
        return nb::borrow<nb::bytes>(out);
    }, nb::arg("data"), nb::arg("rate"), nb::arg("channels"), nb::arg("width"), nb::arg("new_rate"));

    m.def("stretch", [](nb::bytes data, int rate, int channels, int width, double speed) {
        Audio a = audio(data, rate, channels, width);
        nb::object out;
        {
            Release g;
            stretch(a, speed, interrupt(), into(out));
        }
        return nb::borrow<nb::bytes>(out);
    }, nb::arg("data"), nb::arg("rate"), nb::arg("channels"), nb::arg("width"), nb::arg("speed"));

    m.def("loudness", [](nb::bytes data, int rate, int channels, int width) {
        Audio a = audio(data, rate, channels, width);
        Release g;
        return loudness(a, interrupt());
    }, nb::arg("data"), nb::arg("rate"), nb::arg("channels"), nb::arg("width"));

    // detect_speech a piece at a time, for a stream
    nb::class_<Speech>(m, "Speech")
        .def(nb::init<int, size_t, size_t>(), nb::arg("rate"), nb::arg("channels"), nb::arg("width"))
        .def("feed", [](Speech &s, nb::bytes data) {
            std::string_view v = str(data);
            Release g;
            s.feed(v, interrupt());
        }, nb::arg("data"))
        .def("finish", [](Speech &s, double threshold, int min_speech_ms, int min_silence_ms) {
            Ranges r;
            {
                Release g;
                r = s.finish(threshold, min_speech_ms, min_silence_ms, interrupt());
            }
            return ranges(r);
        }, nb::arg("threshold"), nb::arg("min_speech_ms"), nb::arg("min_silence_ms"));

    m.def("detect_speech", [](nb::bytes data, int rate, int channels, int width, double threshold,
                              int min_speech_ms, int min_silence_ms) {
        Audio a = audio(data, rate, channels, width);
        Ranges r;
        {
            Release g;
            r = detect_speech(a, threshold, min_speech_ms, min_silence_ms, interrupt());
        }
        return ranges(r);
    }, nb::arg("data"), nb::arg("rate"), nb::arg("channels"), nb::arg("width"), nb::arg("threshold"),
       nb::arg("min_speech_ms"), nb::arg("min_silence_ms"));
}
