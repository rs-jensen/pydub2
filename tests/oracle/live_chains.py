"""
Random chains of calls in pydub 0.25.1 and pydub2 over a pool of segments that all stay alive.

test_chains.py reads the samples after every step. Here they are read at the end, so sums that are not joined yet reach
every call and a call that changes an older segment shows. Not run by pytest, it changes pydub.AudioSegment.set_channels.
Not for Windows, a pydub call that never comes back is stopped with SIGALRM.

    python live_chains.py FIRST_SEED SECONDS STEP
    python live_chains.py show SEED

DIFF is a difference with a shortened chain, KNOWN a call that raises in pydub, to hold against docs/differences.md.
Environment: ONLY=op,op weighs those up, BIG=40 makes long audio, PART=.15 more cut last frames, FF=1 aiff exports, SCIPY=1
the scipy filters.
"""
import sys, os, random, signal, time, json, array, io, importlib, warnings, itertools, math, types, copy, pickle
warnings.simplefilter("ignore")
import numpy as np
import pydub, pydub2, pydub.silence, pydub2.silence, pydub.utils, pydub2.utils, pydub.effects, pydub2.effects
import pydub.generators, pydub2.generators
if os.environ.get("SCIPY"):
    import pydub.scipy_effects, pydub2.scipy_effects
FF = bool(os.environ.get("FF"))
INF = float("inf")

class L: pass
def mk(m):
    l = L(); A = m.AudioSegment; l.AS = A; l.m = m; l.silence = m.silence; l.utils = m.utils; l.effects = m.effects; l.gen = m.generators
    l.new = m is pydub2
    class Sub(A): pass
    class SubInit(A):
        def __init__(self, *a, **k):
            super().__init__(*a, **k); self.tag = "t"
    class SubSpawn(A):
        def _spawn(self, data, overrides={}):
            o = super()._spawn(data, overrides); o.mark = 1; return o
    class SubGet(A):
        def __getitem__(self, k):
            if k == "all": return self
            return super().__getitem__(k)
    class SubLen(A):
        def __len__(self):
            return super().__len__()
    class SubRms(A):
        @property
        def rms(self): return super().rms // 2
    class SubApp(A):
        def append(self, seg, crossfade=0): return super().append(seg, crossfade=crossfade)
    l.cls = [A, Sub, SubInit, SubSpawn, SubGet, SubLen, SubRms, SubApp]
    return l
# documented: mono to 3 or more channels keeps the class
_sc = pydub.AudioSegment.set_channels
def _set_channels(self, channels):
    o = _sc(self, channels)
    return o if type(o) is type(self) else self._spawn(o._data, dict(channels=o.channels, frame_width=o.frame_width))
pydub.AudioSegment.set_channels = _set_channels
PD, P2 = mk(pydub), mk(pydub2)

class Hang(BaseException): pass
def onalarm(*a): raise Hang()
signal.signal(signal.SIGALRM, onalarm)

RATES = [8000, 8000, 11025, 16000, 22050, 44100, 48000, 24000, 32000]
def rate(r):
    k = r.random()
    if k < .75: return r.choice(RATES)
    if k < .9: return r.randint(400, 50000)
    return r.choice([1, 2, 3, 7, 100, 333, 499, 500, 501, 999, 1000, 1001, 1500, 1999, 2000, 2001, 96000, 8000.0, 22050.0])

def spec(r, like=None):
    if like and r.random() < .6: rt, w, ch = like["rate"], like["w"], like["ch"]
    else: rt, w, ch = rate(r), r.choice([1, 2, 2, 2, 3, 4]), r.choice([1, 1, 1, 2, 2, 2, 3, 4, 6])
    k = r.random()
    if k < .05: n = 0
    elif k < .1: n = 1
    elif k < .15: n = r.randint(2, 30)
    else: n = int(rt * r.choice([r.randint(1, 60), r.randint(50, 300), r.randint(100, 700), r.uniform(1, 400)]) / 1000)
    n = min(n * BIG, 24000 * BIG // ch)
    return dict(rate=rt, w=w, ch=ch, n=n, kind=r.choice(["noise", "noise", "bursts", "bursts", "bursts", "sine", "zero", "full", "dc", "quiet"]),
                seed=r.getrandbits(30), part=r.random() < PART, cls=r.choice([0] * 14 + [1, 1, 2, 3, 4, 5, 6, 7]))

BIG = int(os.environ.get("BIG", 1))
PART = float(os.environ.get("PART", .01))
CACHE = {}
def build(l, sp):
    key = repr(sp)
    raw = CACHE.get(key)
    w, ch, n = sp["w"], sp["ch"], sp["n"]
    if raw is None:
        g = np.random.default_rng(sp["seed"]); hi = 2 ** (8 * w - 1) - 1; lo = -hi - 1; k = sp["kind"]
        if k == "zero": a = np.zeros((n, ch))
        elif k == "noise": a = g.integers(lo, hi, (n, ch), endpoint=True).astype(float) * g.choice([1, .3, .01])
        elif k == "quiet": a = g.integers(-3, 4, (n, ch)).astype(float)
        elif k == "full": a = np.where(g.random((n, ch)) < .5, hi, lo).astype(float) if g.random() < .5 else np.full((n, ch), float(g.choice([hi, lo])))
        elif k == "dc": a = np.full((n, ch), g.uniform(lo, hi) * .7) + g.integers(-20, 20, (n, ch))
        elif k == "sine": a = hi * g.choice([1, .5, .05]) * np.sin(np.arange(n)[:, None] * g.uniform(.001, 2) + g.uniform(0, 6, (1, ch)))
        else:
            a = g.integers(lo, hi, (n, ch), endpoint=True).astype(float)
            edges = np.sort(g.integers(0, n + 1, g.integers(1, 9)))
            env = np.zeros(n); at = 0
            for e in list(edges) + [n]:
                env[at:e] = g.choice([0, 0, .001, .01, .1, .5, 1]); at = e
            a = a * env[:, None]
        a = np.clip(np.round(a), lo, hi).astype({1: "<i1", 2: "<i2", 3: "<i4", 4: "<i4"}[w])
        if w == 3: a = np.frombuffer(a.tobytes(), np.uint8).reshape(-1, 4)[:, :3]
        raw = a.tobytes()
        if len(CACHE) > 200: CACHE.clear()
        CACHE[key] = raw
    s = l.cls[sp["cls"]](raw, sample_width=w, frame_rate=sp["rate"], channels=ch)
    if sp["part"]: s = s._spawn(s.raw_data + b"\x01")
    return s

def ms(r):
    k = r.random()
    if k < .45: return r.randint(0, 500)
    if k < .6: return -r.randint(1, 500)
    if k < .75: return r.uniform(-300, 600)
    return r.choice([0, 0, 1, -1, 2, None, None, INF, -INF, 10**6, -5000, .5, .4999, 1e-9, -.5, 99, 100, 101, True, np.int64(50), np.float64(33.3), np.float32(12.7)])
def key(r):
    k = r.random()
    if k < .1: return ms(r)
    if k < .75: return slice(ms(r), ms(r))
    if k < .82: return slice(ms(r), None)
    if k < .9: return slice(None, ms(r))
    return slice(r.choice([None, ms(r)]), r.choice([None, ms(r)]), r.choice([1, 7, 10, 50, 100, 100, 1000, -10, 0, None, 33.3]))
def db(r):
    k = r.random()
    if k < .6: return r.choice([0, 1, -1, 3, -3, 6, -6, 10, -10, 20, -20, -40, -120, .5, -.5, 0.0])
    if k < .97: return r.uniform(-60, 30)
    return r.choice([-INF, 200, -1000, None, "x", True, np.float64(3), np.float32(-3.3)])
def cf(r): return r.choice([0, 0, None, 1, 2, 5, 10, 10, 25, 50, 100, 100, .5, 12.5, 7.3, 0.01, r.randint(0, 200), r.randint(0, 200), r.uniform(0, 100), -5, INF, np.int64(10), np.float32(7.7), np.float64(12.5)])
def kwp(r, p=.5, **o): return {k: v for k, v in o.items() if r.random() < p}
def ref(r, ids): return ("@v", r.choice(ids[-4:]) if r.random() < .6 else r.choice(ids), r.randint(0, 5))
def thr(r, ids):
    k = r.random()
    if k < .35: return r.choice([-16, -50, -40, -30, -20, -60, -3, 0, 5, -INF])
    if k < .5: return r.uniform(-90, 0)
    return ("@db", ref(r, ids), r.randint(0, 300), r.choice([1, 5, 10, 50, 100]), r.choice([0, 0, 0, 1e-12, -1e-12, 1, -1, .01, 1e-15]))
def sil(r, ids): return kwp(r, .8, min_silence_len=r.choice([0, 1, 1, 5, 10, 10, 20, 50, 100, 300, r.randint(0, 200), r.randint(1, 60), -1, 20.5, 10.0]), silence_thresh=thr(r, ids),
                      seek_step=r.choice([1, 1, 1, 1, 2, 3, 5, 7, 10, 10, 50, 100, 1000, r.randint(1, 60), -1, 0, 1.5, True]))
def cutoff(r): return r.choice([1, 50, 100, 300, 1000, 3000, 8000, 20000, 440.5, 0, -5, r.randint(1, 20000)])
FADES = [lambda r: dict(to_gain=db(r), start=ms(r), end=ms(r)), lambda r: dict(to_gain=db(r), start=ms(r), duration=dur(r)), lambda r: dict(from_gain=db(r), end=ms(r), duration=dur(r)),
         lambda r: dict(from_gain=db(r), to_gain=db(r), start=ms(r), end=ms(r)), lambda r: dict(from_gain=db(r), to_gain=db(r), start=r.randint(0, 200), duration=dur(r)),
         lambda r: kwp(r, .5, from_gain=db(r), to_gain=db(r), start=ms(r), end=ms(r), duration=dur(r))]
def dur(r): return r.choice([0, 1, 2, 5, 10, 50, 99, 100, 100, 101, 101, 102, 150, 200, 500, 3000, .5, 50.5, 100.5, 120.5, r.randint(0, 400), r.randint(0, 400), r.uniform(0, 100), -1, None, np.float32(33.3), np.float64(20.1), np.int64(60), np.int64(150)])

def g_acc(r, i):
    n = r.choice([1, 2, 3, 5, 8, 12])
    mode = r.choice(["iadd", "iadd", "iadd", "append", "append", "append0", "mixed", "prefix"])
    return ([ref(r, i) for _ in range(n)], mode, r.choice(["empty", "first", "first", "silent"]), [cf(r) if r.random() < .3 else r.choice([5, 10, 20]) for _ in range(n)],
            [r.choice([None, None, None, "len", "raw", "last", "tail", "db", "keep", "slice", "fc", "gain", "hash"]) for _ in range(n)], r.getrandbits(20)), {}

OPS = {
 "new": (3, None),
 "acc": (10, g_acc),
 "sum": (3, lambda r, i: (([ref(r, i) for _ in range(r.randint(0, 6))], r.random() < .3), {})),
 "getitem": (8, lambda r, i: ((ref(r, i), key(r)), {})),
 "add": (5, lambda r, i: ((ref(r, i), ref(r, i) if r.random() < .7 else db(r)), {})),
 "sub": (1, lambda r, i: ((ref(r, i), db(r)), {})),
 "mul": (3, lambda r, i: ((ref(r, i), r.choice([0, 1, 2, 3, 4, -1, True, 1.5, ref(r, i), ref(r, i), ref(r, i)])), {})),
 "s.append": (12, lambda r, i: ((ref(r, i), ref(r, i)), kwp(r, .9, crossfade=cf(r)))),
 "s.overlay": (9, lambda r, i: ((ref(r, i), ref(r, i)), kwp(r, .45, position=r.choice([0, 0, 10, 50, 100, 1, 12.5, -10, -100, 10**6, INF, np.float32(33.3), np.int64(20), r.randint(0, 400), r.uniform(0, 300)]), loop=r.random() < .5,
               times=r.choice([None, 0, 1, 2, 3, 5, 50, -1, -2, 1.5, 2.0, True]), gain_during_overlay=r.choice([db(r), -6, -3, 0, None])))),
 "s.fade": (8, lambda r, i: ((ref(r, i),), r.choice(FADES)(r))),
 "s.fade_in": (3, lambda r, i: ((ref(r, i), dur(r)), {})),
 "s.fade_out": (3, lambda r, i: ((ref(r, i), dur(r)), {})),
 "s.apply_gain": (2, lambda r, i: ((ref(r, i), db(r)), {})),
 "s.set_frame_rate": (5, lambda r, i: ((ref(r, i), rate(r) if r.random() < .95 else r.choice([0, -1, 3.5, None])), {})),
 "s.set_channels": (5, lambda r, i: ((ref(r, i), r.choice([1, 1, 2, 2, 2, 3, 4, 6, 0, -1])), {})),
 "s.set_sample_width": (5, lambda r, i: ((ref(r, i), r.choice([1, 2, 2, 3, 4, 4, 0, 5])), {})),
 "s.split_to_mono": (4, lambda r, i: ((ref(r, i),), {})),
 "from_mono": (4, lambda r, i: (([ref(r, i) for _ in range(r.randint(0, 4))], r.random() < .7, r.randint(0, 7)), {})),
 "resplit": (2, lambda r, i: ((ref(r, i), r.random() < .5), {})),
 "s.get_sample_slice": (3, lambda r, i: ((ref(r, i),), kwp(r, .7, start_sample=r.choice([0, 1, 10, 100, 1000, -1, None, 10**9]), end_sample=r.choice([0, 1, 11, 500, 3000, -1, None, 10**9])))),
 "s.get_frame": (1, lambda r, i: ((ref(r, i), r.choice([0, 1, 5, -1, -2, 10**9])), {})),
 "s.frame_count": (1, lambda r, i: ((ref(r, i),), kwp(r, .7, ms=ms(r)))),
 "s.get_array_of_samples": (1, lambda r, i: ((ref(r, i),), {})),
 "peek": (4, lambda r, i: ((ref(r, i), r.choice(["raw_data", "rms", "dBFS", "max", "max_dBFS", "duration_seconds", "array_type", "max_possible_amplitude", "hash", "bool", "iter", "copy", "deepcopy", "pickle", "dict"])), {})),
 "eq": (1, lambda r, i: ((ref(r, i), ref(r, i)), {})),
 "mutarr": (1, lambda r, i: ((ref(r, i),), {})),
 "s.reverse": (3, lambda r, i: ((ref(r, i),), {})),
 "s.normalize": (2, lambda r, i: ((ref(r, i),), kwp(r, .5, headroom=r.choice([.1, 0, 1, 3, 20, -1])))),
 "s.speedup": (4, lambda r, i: ((ref(r, i),), kwp(r, .7, playback_speed=r.choice([1.5, 1.0, 1.1, 1.25, 1.3, 2, 2.0, 3, 1.01, .5, 0]), chunk_size=r.choice([150, 50, 50, 20, 10, 30, 1, r.randint(5, 100)]), crossfade=r.choice([25, 0, 5, 10, 2, 1, 100, -1, 2.5])))),
 "s.strip_silence": (7, lambda r, i: ((ref(r, i),), kwp(r, .9, silence_len=r.choice([10, 20, 20, 50, 100, 1, r.randint(1, 100)]), silence_thresh=thr(r, i), padding=r.choice([0, 1, 2, 5, 7, 10, 10, 20, 50])))),
 "s.pan": (2, lambda r, i: ((ref(r, i), r.choice([0, 1, -1, .5, -.5, r.uniform(-1, 1), 2])), {})),
 "s.apply_gain_stereo": (2, lambda r, i: ((ref(r, i),), kwp(r, .8, left_gain=db(r), right_gain=db(r)))),
 "s.invert_phase": (2, lambda r, i: ((ref(r, i),), kwp(r, .6, channels=r.choice([(1, 1), (1, 0), (0, 1)])))),
 "s.compress_dynamic_range": (.4, lambda r, i: ((("@short", ref(r, i)),), kwp(r, .5, threshold=r.choice([-20, -40, -10, 0]), ratio=r.choice([2, 4, 10, 1]), attack=r.choice([5, 0, 1, 50, .1]), release=r.choice([50, 0, 10, 300])))),
 "s.low_pass_filter": (.7, lambda r, i: ((("@short", ref(r, i)), cutoff(r)), {})),
 "s.high_pass_filter": (.7, lambda r, i: ((("@short", ref(r, i)), cutoff(r)), {})),
 "s.remove_dc_offset": (1, lambda r, i: ((ref(r, i),), kwp(r, .5, channel=r.choice([None, 1, 2]), offset=r.choice([None, 0, .1, -.05])))),
 "s.get_dc_offset": (1, lambda r, i: ((ref(r, i),), kwp(r, .5, channel=r.choice([1, 2])))),
 "monofilt": (1, lambda r, i: ((ref(r, i), r.choice(["reverse", "x2", "half", "gain"])), {})),
 "silence.detect_silence": (6, lambda r, i: ((ref(r, i),), sil(r, i))),
 "silence.detect_nonsilent": (4, lambda r, i: ((ref(r, i),), sil(r, i))),
 "silence.split_on_silence": (7, lambda r, i: ((ref(r, i),), dict(sil(r, i), **kwp(r, .8, keep_silence=r.choice([True, False, 0, 1, 5, 10, 10, 50, 100, 1000, -5, 7.5, 10.0]))))),
 "silence.detect_leading_silence": (3, lambda r, i: ((ref(r, i),), kwp(r, .7, silence_threshold=thr(r, i), chunk_size=r.choice([1, 2, 5, 10, 10, 33, 100, 7.5, 0])))),
 "utils.make_chunks": (3, lambda r, i: ((ref(r, i), r.choice([10, 20, 50, 100, 250, 37.5, 7, 0, -1, 10**6])), {})),
 "rejoin": (4, lambda r, i: ((ref(r, i), r.choice([10, 20, 50, 100, 33, 37.5]), r.choice(["sum", "iadd", "cross", "rev", "stretch"])), {})),
 "silent": (1, lambda r, i: (((r.choice([0, 1, 10, 100, 250.5, .5, r.randint(0, 400)])),), kwp(r, .6, frame_rate=rate(r)))),
 "empty": (1, lambda r, i: ((), {})),
 "gen": (1, lambda r, i: ((r.choice(["Sine", "Square", "Triangle", "Sawtooth"]), r.choice([440, 1000, 50.5]), r.randint(0, 100), r.choice([0, -3, -20.0]), r.choice([8, 16, 24, 32]), r.choice(RATES)), {})),
 "wav": (2, lambda r, i: ((ref(r, i),), {})),
 "raw": (1, lambda r, i: ((ref(r, i),), {})),
 "numpy": (3, lambda r, i: ((r.getrandbits(30), r.choice(["i1", "i2", "i4", "f4", "f8", "f2", ">i2"]), r.choice(["C", "F", "step", "rev", "1d", "list1"]), r.choice([0, 1, 100, 3000, 70000 if r.random() < .1 else 50]), r.choice([1, 2, 3])), {})),
}
if FF:
    OPS["ffexport"] = (25, lambda r, i: ((ref(r, i), "aiff"), kwp(r, .15, parameters=r.choice([["-ar", "16000"], ["-ac", "1"]]), tags=r.choice([{}, {"title": "x"}]))))
if os.environ.get("SCIPY"):
    OPS["s.band_pass_filter"] = (3, lambda r, i: ((("@short", ref(r, i)), r.choice([50, 200, 500]), r.choice([1000, 3000])), {}))
    OPS["s.low_pass_filter"] = (3, OPS["s.low_pass_filter"][1]); OPS["s.high_pass_filter"] = (3, OPS["s.high_pass_filter"][1])
    OPS["s.eq"] = (3, lambda r, i: ((("@short", ref(r, i)), r.choice([300, 1000])), kwp(r, .5, bandwidth=100, channel_mode="L+R", filter_mode=r.choice(["peak", "low_shelf", "high_shelf"]), gain_dB=r.choice([0, 3, -3]), order=r.choice([1, 2]))))
only = os.environ.get("ONLY")
NAMES = [k for k in OPS]; WEI = [OPS[k][0] * (12 if only and k in only.split(",") else 1) for k in NAMES]

def make(seed):
    r = random.Random(seed); base = spec(r); ids = [0]; steps = [(0, "new", (base,), {})]
    for i in range(1, r.choice([2, 3, 4, 5, 6, 8, 10, 14]) + 1):
        if i < 3 and r.random() < .7: op = "new"
        else: op = r.choices(NAMES, WEI)[0]
        if op == "new": a, k = (spec(r, base),), {}
        else: a, k = OPS[op][1](r, ids)
        steps.append((i, op, a, k)); ids.append(i)
    return steps

class Skip(Exception): pass
def res(l, V, x):
    if type(x) is tuple and x and type(x[0]) is str and x[0][:1] == "@":
        if x[0] == "@v":
            v = V.get(x[1]) or V.get(0) or []
            if not v: raise Skip()
            return v[x[2] % len(v)]
        if x[0] == "@short":
            return res(l, V, x[1])[:60 * (1 + BIG // 20)]
        if x[0] == "@db":
            v = res(l, V, x[1])[x[2]:x[2] + x[3]].dBFS
            return v + x[4]
    if type(x) in (list, tuple): return type(x)(res(l, V, i) for i in x)
    if type(x) is dict: return {k: res(l, V, v) for k, v in x.items()}
    return x

def segs_in(x, l, out):
    if isinstance(x, l.AS): out.append(x)
    elif type(x) in (list, tuple):
        for i in x: segs_in(i, l, out)
    return out

def guard(l, a, op):
    s = segs_in(a, l, [])
    if not s: return
    rt = max([x.frame_rate for x in s] + [y for y in (a[1:] if op == "s.set_frame_rate" else ()) if type(y) in (int, float)])
    tot = 0
    for x in s: tot += x.frame_count() / max(x.frame_rate, 1e-9) * rt * x.channels
    if tot > 150000 * BIG: raise Skip()

def acc(l, V, ss, mode, start, cfs, peeks, bits):
    keep = []; it = list(ss)
    if start == "empty": out = l.AS.empty()
    elif start == "silent": out = l.AS.silent(20)
    else: out = it.pop(0)
    log = []
    if out.frame_rate and max([out.frame_rate] + [s.frame_rate for s in it]) * sum(len(s) for s in ss) / 1000 > 200000 * BIG: raise Skip()
    for j, s in enumerate(it):
        m = mode if mode != "mixed" else ["iadd", "append", "append0", "prefix"][(bits >> (2 * j % 18)) & 3]
        if m == "iadd": out += s
        elif m == "append0": out = out.append(s, crossfade=0)
        elif m == "prefix": out = s + out
        else:
            c = cfs[j]
            if isinstance(c, (int, float)) and c > min(len(out), len(s)) and bits & 1: c = min(len(out), len(s))
            out = out.append(s, crossfade=c)
        p = peeks[j]
        if p == "len": log.append(len(out))
        elif p == "raw": log.append(out.raw_data)
        elif p == "last": log.append(out[-1])
        elif p == "tail": keep.append(out[-30:])
        elif p == "db": log.append(out.dBFS)
        elif p == "keep": keep.append(out)
        elif p == "slice": out = out[5:-5]
        elif p == "fc": log.append(out.frame_count())
        elif p == "gain": out = out - 1
        elif p == "hash": log.append(hash(out) == hash(out[:]))
    return [out] + keep + [("log", log)]

def rejoin(l, s, n, how):
    c = l.utils.make_chunks(s, n)
    if len(c) > 80: raise Skip()
    if how == "sum": return [sum(c)] + c[:2] if c else []
    if how == "iadd":
        o = l.AS.empty()
        for x in c: o += x
        return [o, s]
    if how == "cross":
        o = c[0]
        for x in c[1:]: o = o.append(x, crossfade=min(5, len(x), len(o)))
        return [o, s]
    if how == "rev":
        o = l.AS.silent(0, frame_rate=s.frame_rate)
        for x in reversed(c): o = x + o
        return [o]
    return [sum((x + x for x in c), l.AS.empty()), s]

def do(l, V, op, a, k):
    if op == "new": return build(l, a[0])
    if op == "silent": return l.AS.silent(*a, **k)
    if op == "empty": return l.AS.empty()
    if op == "numpy":
        seed, dt, lay, n, ch = a; g = np.random.default_rng(seed)
        x = (g.uniform(-1.2, 1.2, (n, ch)).astype(dt) if dt[0] == "f" else g.integers(-2**15 if dt == ">i2" else np.iinfo(dt).min, 2**15 - 1 if dt == ">i2" else np.iinfo(dt).max, (n, ch), endpoint=True).astype(dt))
        if lay == "F": x = np.asfortranarray(x)
        elif lay == "step": x = x[::2]
        elif lay == "rev": x = x[::-1]
        elif lay == "1d": x = x[:, 0]
        if l.new: return l.AS.from_numpy(x, 8000)
        if dt == ">i2": raise ValueError("dtype")
        if dt[0] == "f": x = np.rint(np.clip(x.astype("f4") if dt == "f2" else x, -1, 1) * 32767).astype("i2")
        return l.AS(np.ascontiguousarray(x).tobytes(), sample_width=x.itemsize, frame_rate=8000, channels=x.shape[1] if x.ndim == 2 else 1)
    if op == "gen":
        c, f, d, v, b, rt = a
        return getattr(l.gen, c)(f, sample_rate=rt, bit_depth=b).to_audio_segment(duration=d, volume=v)
    a = res(l, V, a); k = res(l, V, k); guard(l, a, op)
    if op in ("s.overlay", "mul") and isinstance(a[1], l.AS) and not a[1].raw_data and (op == "mul" or k.get("loop") or k.get("times") not in (None, 0, 1, 2, 3, 5, 50)): raise Skip()
    if op == "acc": return acc(l, V, *a)
    if op == "sum": return sum(a[0], l.AS.empty()) if a[1] else sum(a[0])
    if op == "getitem":
        x = a[0][a[1]]
        return list(itertools.islice(x, 30)) + ["gen"] if isinstance(x, types.GeneratorType) else x
    if op == "add": return a[0] + a[1]
    if op == "sub": return a[0] - a[1]
    if op == "mul": return a[0] * a[1]
    if op == "eq": return [a[0] == a[1], a[0] != a[1], hash(a[0]) == hash(a[1]), a[0] == a[0][:]]
    if op == "from_mono":
        ss, same, c = a
        if same and ss: ss = [ss[0].split_to_mono()[0].reverse() if i & 1 else ss[0].split_to_mono()[-1] for i in range(len(ss))]
        return l.cls[c].from_mono_audiosegments(*ss)
    if op == "resplit":
        m = a[0].split_to_mono(); return type(a[0]).from_mono_audiosegments(*(m[::-1] if a[1] else m))
    if op == "peek":
        s, p = a
        if p == "hash": return hash(s) == hash(s._spawn(s.raw_data))
        if p == "bool": return bool(s)
        if p == "iter": return list(itertools.islice(iter(s), 20))
        if p == "copy": return copy.copy(s)
        if p == "deepcopy": return copy.deepcopy(s)
        if p == "pickle": return pickle.loads(pickle.dumps(s)) if type(s) is l.AS else None
        if p == "dict": s.raw_data; return sorted(vars(s))
        return getattr(s, p)
    if op == "mutarr":
        x = a[0].get_array_of_samples()
        for i in range(0, len(x), 3): x[i] = 0
        return a[0]._spawn(x)
    if op == "monofilt":
        fn = {"reverse": lambda m: m.reverse(), "x2": lambda m: m * 2, "half": lambda m: m[:len(m) // 2], "gain": lambda m: m - 3}[a[1]]
        return a[0].apply_mono_filter_to_each_channel(fn)
    if op == "rejoin": return rejoin(l, *a)
    if op == "wav":
        if len(a[0].raw_data) % a[0].frame_width: raise Skip()
        b = io.BytesIO(); a[0].export(b, format="wav"); return [b.getvalue(), l.AS.from_wav(io.BytesIO(b.getvalue()))]
    if op == "raw":
        b = io.BytesIO(); a[0].export(b, format="raw"); return b.getvalue()
    if op == "ffexport":
        if len(a[0].raw_data) % a[0].frame_width: raise Skip()
        b = io.BytesIO(); a[0].export(b, format=a[1], **k); return b.getvalue()
    h, n = op.split(".")
    if h == "s": return getattr(a[0], n)(*a[1:], **k)
    return getattr(getattr(l, h), n)(*a, **k)

def light(l, x):
    if isinstance(x, l.AS): return (type(x).__name__, x.frame_rate, type(x.frame_rate).__name__, x.channels, x.sample_width, x.frame_width, len(x), x.frame_count(), getattr(x, "mark", None), getattr(x, "tag", None))
    if type(x) in (list, tuple): return [type(x).__name__] + [light(l, i) for i in x]
    if isinstance(x, array.array): return (x.typecode, x.tobytes())
    return (type(x).__name__, x if x == x else "nan")

def en(e):
    n = type(e).__name__
    return "audioop" if n in ("AudioopError", "error", "Error") else n

def run(l, steps, prev=None, lim=1.0 if BIG == 1 else 12):
    V, out = {}, []
    signal.setitimer(signal.ITIMER_REAL, lim)
    try:
        for j, (i, op, a, k) in enumerate(steps):
            if prev is not None:
                if j >= len(prev): break
                if prev[j][0] == "skip": out.append(prev[j]); continue
            random.seed(i)
            try:
                x = do(l, V, op, a, k); rec = ("ok", light(l, x))
            except Skip: rec = ("skip",); out.append(rec); continue
            except Exception as e: rec = ("exc", en(e), str(e)[:150]); out.append(rec); continue
            out.append(rec)
            if prev is not None and prev[j][0] == "exc": continue
            s = segs_in(x, l, [])[:6]
            if s: V[i] = s
        order = list(V); random.Random(len(steps)).shuffle(order)
        fin = {}
        for i in order:
            fin[i] = [(s.raw_data, len(s), type(s.raw_data).__name__) for s in V[i]]
        return out, fin
    except Hang:
        out.append(("hang",)); return out, None
    finally: signal.setitimer(signal.ITIMER_REAL, 0)

def compare(steps):
    a, fa = run(PD, steps)
    if a and a[-1] == ("hang",): a.pop(); return None, a, steps[min(len(a), len(steps) - 1)][1] + " hang"
    b, fb = run(P2, steps, a, 10)
    known = []
    for j, (x, y) in enumerate(zip(a, b)):
        op = steps[j][1]
        if y == ("hang",): return (op, "HANG"), a, None
        if x[0] == "exc" and y[0] == "ok": known.append((op, "pydub raised " + x[1], x[2])); continue
        if x[0] == "ok" and y[0] == "exc": return (op, "NEW RAISES " + y[1], y[2]), a, known
        if x[0] == "exc":
            if x[1] != y[1]: known.append((op, "exc %s vs %s" % (x[1], y[1]), x[2] + " | " + y[2]))
            continue
        if x != y: return (op, "result", diffat(x[1], y[1]) if x[0] == y[0] == "ok" else (x[0], y[0])), a, known
    if fa != fb:
        if fb is None: return ("final", "HANG"), a, known
        for i in sorted(fa):
            if fa[i] != fb.get(i): return ([s[1] for s in steps if s[0] == i][0], "samples"), a, known
    return None, a, known
def diffat(a, b):
    if type(a) is list and type(b) is list and len(a) == len(b):
        for x, y in zip(a, b):
            if x != y: return diffat(x, y)
    return repr(a)[:200] + "  VS  " + repr(b)[:200]

def shrink(steps, cls):
    ok = lambda s: (lambda c: c and c[:2] == cls)(compare(s)[0])
    ch = True
    while ch:
        ch = False
        for i in range(len(steps) - 1, 0, -1):
            s = steps[:i] + steps[i + 1:]
            if ok(s): steps = s; ch = True
    return steps

if __name__ == "__main__":
    if sys.argv[1] == "show":
        for s in make(int(sys.argv[2])): print(s)
        print(compare(make(int(sys.argv[2])))[0]); sys.exit()
    a, secs, step = int(sys.argv[1]), float(sys.argv[2]), int(sys.argv[3]); t0 = time.time()
    seen, known, hangs, cov, n, seed = {}, {}, {}, {}, 0, a
    while time.time() - t0 < secs:
        steps = make(seed)
        d, outs, kn = compare(steps); n += 1
        for st, o in zip(steps, outs): c = cov.setdefault(st[1], [0, 0, 0]); c[{"ok": 0, "exc": 1, "skip": 2}[o[0]]] += 1
        if isinstance(kn, str): hangs[kn] = hangs.get(kn, 0) + 1
        elif kn:
            for x in kn: e = known.setdefault(x[:2], [0, seed, x[2]]); e[0] += 1
        if d:
            c = d[:2]; e = seen.setdefault(c, [0, []]); e[0] += 1
            if len(e[1]) < 3:
                small = shrink(steps, c); e[1].append(seed)
                print("DIFF", seed, compare(small)[0], *("\n    " + repr(s) for s in small), flush=True)
        seed += step
    print("CHAINS", n, "from", a, "step", step, "cpu", round(time.process_time()))
    print("COV", {k: v for k, v in sorted(cov.items())}); print("HANGS", hangs)
    for k, v in sorted(seen.items(), key=lambda x: -x[1][0]): print("CLASS", k, v)
    for k, v in sorted(known.items(), key=lambda x: -x[1][0]): print("KNOWN", k, v)
