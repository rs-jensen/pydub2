import ctypes
import hashlib
import io
import os
import pickle
import shutil
import subprocess
import sys
import sysconfig
import threading
import time

import pytest

import _pydub2
from pydub2 import AudioSegment, silence
from pydub2.generators import Sine, WhiteNoise

# PYDUB2_SOAK=1 for the long run
SOAK = bool(os.environ.get("PYDUB2_SOAK"))
SECONDS = 300 if SOAK else 3
THREADS = 16
EXTS = ["wav", "flac", "ogg", "opus", "mp3"]


class Ctx:
    pass


SEG = (Sine(440).to_audio_segment(600) + AudioSegment.silent(700, 44100) +
       WhiteNoise().to_audio_segment(700) + AudioSegment.silent(500, 44100)).set_channels(2)


def build(d):
    c = Ctx()
    c.seg = SEG
    c.files, c.blobs = {}, {}
    for ext in EXTS:
        path = os.path.join(str(d), "x." + ext)
        try:
            c.seg.export(path, format=ext)
        except Exception:
            if ext != "mp3":
                raise
            continue
        c.files[ext] = path
        with open(path, "rb") as f:
            c.blobs[ext] = f.read()
    return c


def h(x):
    if isinstance(x, AudioSegment):
        return (x.frame_rate, x.channels, x.sample_width, hashlib.sha1(x.raw_data).hexdigest())
    if isinstance(x, bytes):
        return hashlib.sha1(x).hexdigest()
    return repr(x)


def tasks(c):
    t = {}
    seg = c.seg
    for ext in c.files:
        path, blob = c.files[ext], c.blobs[ext]
        t["path " + ext] = lambda path=path: h(AudioSegment.from_file(path))
        t["fileobj " + ext] = lambda path=path: h(AudioSegment.from_file(open(path, "rb")))
        t["bytesio " + ext] = lambda blob=blob, ext=ext: h(AudioSegment.from_file(io.BytesIO(blob), format=ext))
        t["same bytes " + ext] = lambda blob=blob: h(_pydub2.decode(blob)[0])
        t["decoder bytes " + ext] = lambda blob=blob: h(_pydub2.Decoder(blob).read())
        t["decoder seek " + ext] = lambda path=path: h((lambda d: (d.seek(1000), d.read(5000))[1])(_pydub2.Decoder(path)))
        t["stream " + ext] = lambda path=path: [h(x) for x in AudioSegment.stream(path, chunk_ms=300)]
        # roundtrip, opus and ogg writers pick a random stream serial
        t["export " + ext] = lambda ext=ext: h(AudioSegment.from_file(io.BytesIO(seg.export(format=ext).read()), format=ext))
    t["export raw"] = lambda: h(seg.export(format="raw").read())
    if shutil.which("ffmpeg"):
        t["export m4a"] = lambda: h(seg.export(format="m4a").read())
    t["slice"] = lambda: h(seg[123:2001])
    t["overlay"] = lambda: h(seg.overlay(seg[300:900], position=250, loop=True, gain_during_overlay=-6))
    t["gain"] = lambda: h(seg.apply_gain(-3.5) + seg[:100] * 3)
    t["append"] = lambda: h(seg.append(seg, crossfade=50))
    t["fade"] = lambda: h(seg.fade_in(200).fade_out(300).reverse())
    t["resample"] = lambda: h(seg.set_frame_rate(16000))
    t["resample 48k"] = lambda: h(seg.set_frame_rate(48000).set_channels(1).set_sample_width(4))
    t["measure"] = lambda: (seg.rms, seg.max, seg.dBFS, seg.loudness())
    t["detect silence"] = lambda: (silence.detect_silence(seg, 200, -40), silence.detect_nonsilent(seg, 200, -40))
    t["split on silence"] = lambda: [h(x) for x in silence.split_on_silence(seg, 200, -40)]
    t["detect speech"] = lambda: silence.detect_speech(seg)
    t["normalize"] = lambda: h(seg.normalize(2.0))
    t["compress"] = lambda: h(seg[:200].compress_dynamic_range())
    t["filter"] = lambda: h(seg[:300].low_pass_filter(3000).high_pass_filter(200))
    t["mono"] = lambda: [h(x) for x in seg.split_to_mono()]
    t["samples"] = lambda: hashlib.sha1(seg.get_array_of_samples().tobytes()).hexdigest()
    return t


@pytest.fixture(scope="module")
def ctx(tmp_path_factory):
    return build(tmp_path_factory.mktemp("t"))


@pytest.fixture(scope="module")
def want(ctx):
    return {k: f() for k, f in tasks(ctx).items()}


def hammer(fns, n, seconds):
    """every thread cycles through all fns from a different start, returns what went wrong"""
    names = list(fns)
    bad = []
    go = threading.Barrier(n)
    end = [0]

    def work(i):
        k = i
        try:
            go.wait()
            end[0] = end[0] or time.time() + seconds
            while time.time() < end[0] and not bad:
                name = names[k % len(names)]
                k += 1
                fns[name]()
        except BaseException as e:
            bad.append((names[(k - 1) % len(names)], repr(e)))

    ts = [threading.Thread(target=work, args=(i,)) for i in range(n)]
    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-5)
    try:
        for x in ts:
            x.start()
        for x in ts:
            x.join()
    finally:
        sys.setswitchinterval(old)
    return bad


def test_same_result_in_threads(ctx, want):
    t = tasks(ctx)

    def check(k):
        if t[k]() != want[k]:
            raise AssertionError(k + " gave another result")

    assert hammer({k: (lambda k=k: check(k)) for k in t}, THREADS, SECONDS) == []


def test_private_objects(tmp_path, want):
    # every thread writes its own files and builds its own segments
    def one(i):
        d = tmp_path / str(i)
        d.mkdir()
        t = tasks(build(d))
        for k, f in t.items():
            if "m4a" not in k:
                assert f() == want[k], k

    bad = []

    def own(i):
        try:
            one(i)
        except BaseException as e:
            bad.append(repr(e))

    ts = [threading.Thread(target=own, args=(i,)) for i in range(THREADS)]
    for x in ts:
        x.start()
    for x in ts:
        x.join()
    assert bad == []


DECODER = """
import sys, threading
import _pydub2
path = sys.argv[1]
d = _pydub2.Decoder(path)
n = d.frames
errors = []
def work(i):
    for k in range(300):
        try:
            if i % 2:
                d.seek((k * 977) % max(n, 1))
            else:
                d.read(1000 + k)
        except (RuntimeError, ValueError, OverflowError) as e:
            errors.append(e)
ts = [threading.Thread(target=work, args=(i,)) for i in range(4)]
[x.start() for x in ts]
[x.join() for x in ts]
print("done", len(errors))
"""


@pytest.mark.parametrize("ext", EXTS)
def test_one_decoder_two_threads(ctx, ext):
    # safe or a clean exception, never a crash
    if ext not in ctx.files:
        pytest.skip("no " + ext)
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path))
    p = subprocess.run([sys.executable, "-c", DECODER, ctx.files[ext]], capture_output=True, env=env, timeout=120)
    assert p.returncode == 0, p.stderr.decode()[-500:]


def test_stream_handed_between_threads(ctx):
    path = ctx.files["flac"]
    want = [h(x) for x in AudioSegment.stream(path, chunk_ms=100)]
    gen = AudioSegment.stream(path, chunk_ms=100)
    lock, got = threading.Lock(), []

    def pull():
        while True:
            with lock:
                x = next(gen, None)
                if x is None:
                    return
                got.append(h(x))

    ts = [threading.Thread(target=pull) for _ in range(8)]
    for x in ts:
        x.start()
    for x in ts:
        x.join()
    assert got == want


@pytest.mark.skipif(sysconfig.get_config_var("Py_GIL_DISABLED"), reason="free threaded cpython crashes when threads advance one generator, plain python code does it too")
def test_stream_advanced_without_lock(ctx):
    # generators refuse a second thread, anything else would be memory corruption
    gen = AudioSegment.stream(ctx.files["flac"], chunk_ms=10)
    bad = []

    def pull():
        try:
            for _ in gen:
                pass
        except ValueError:
            pass
        except BaseException as e:
            bad.append(repr(e))

    ts = [threading.Thread(target=pull) for _ in range(8)]
    for x in ts:
        x.start()
    for x in ts:
        x.join()
    assert bad == []


def test_declares_free_threading():
    code = "import sys, _pydub2; print(sys._is_gil_enabled())"
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                       env=dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path)))
    if not sysconfig.get_config_var("Py_GIL_DISABLED"):
        pytest.skip("this python has a gil")
    assert p.stdout.strip() == "False", p.stderr


def test_summed_segment_read_by_16_threads_gives_equal_bytes():
    parts = [SEG[i * 100:(i + 1) * 100] for i in range(25)]
    want = b"".join(p.raw_data for p in parts)
    for _ in range(200):
        seg = sum(parts)
        go = threading.Barrier(16)
        got, errors = [], []

        def read(i):
            try:
                go.wait()
                got.append(seg.raw_data if i % 2 else vars(seg).get("_data") or seg._data)
            except BaseException as e:
                errors.append(e)

        ts = [threading.Thread(target=read, args=(i,)) for i in range(16)]
        for x in ts:
            x.start()
        for x in ts:
            x.join()
        assert not errors and len(got) == 16 and all(g == want for g in got)
        assert "_parts" not in vars(seg)


def test_pickle_while_another_thread_joins():
    seg = (SEG[:500] + SEG[:500]).append(SEG[:500], crossfade=100)
    parts = vars(seg)["_parts"]
    seg._data
    vars(seg)["_parts"] = parts  # the other thread has joined them and not dropped them yet
    assert pickle.loads(pickle.dumps(seg)) == seg


@pytest.mark.skipif(sys.platform == "win32", reason="no setitimer")
def test_signal_handler_reading_summed_segment_does_not_deadlock():
    code = """
import signal, pydub2
chunk = pydub2.AudioSegment(b"\\1" * (20 << 20), sample_width=2, frame_rate=44100, channels=2)
big = sum([chunk] * 5)
seen = []
signal.signal(signal.SIGALRM, lambda *a: seen.append(len(big.raw_data)))
signal.setitimer(signal.ITIMER_REAL, 0.001)
size = len(big.raw_data)
signal.setitimer(signal.ITIMER_REAL, 0)
# the timer may not fire before the read is over, when it does the handler must see the whole segment
assert size == 5 * (20 << 20) and seen in ([], [size])
"""
    subprocess.run([sys.executable, "-c", code], check=True, timeout=120)


def test_interleave_keeps_its_parts_while_another_thread_changes_the_list():
    code = """
import sys, threading, _pydub2
sys.setswitchinterval(10)
n = 1 << 24
for _ in range(5):
    parts = [bytes(n), bytes(n)]
    go = threading.Event()
    # takes the gil once interleave lets go of it, and frees what the list held
    t = threading.Thread(target=lambda: go.wait() and parts.__setitem__(0, b""))
    t.start()
    go.set()
    assert len(_pydub2.interleave(parts, 2, n // 2)) == 2 * n
    t.join()
"""
    subprocess.run([sys.executable, "-c", code], check=True, timeout=120)


def test_lame_fills_its_tables_once():
    # a second init writing them again races with the encoders of other threads, tsan sees it
    from pydub2 import _mp3
    lame = _mp3.lib()
    if lame is None:
        pytest.skip("no lame")
    try:
        pow43 = (ctypes.c_float * 2).in_dll(lame, "pow43")
    except ValueError:
        pytest.skip("this lame does not export its tables")
    SEG[:100].export(io.BytesIO(), format="mp3")
    pow43[1] = 7.0
    try:
        SEG[:100].export(io.BytesIO(), format="mp3")
        assert pow43[1] == 7.0
    finally:
        pow43[1] = 1.0


@pytest.mark.parametrize("work", [
    "seg + 3", "seg.set_frame_rate(48000, resample_quality='high')", "seg.export(io.BytesIO(), format='flac')",
    "(next(AudioSegment.stream(io.BytesIO(wav))), time.sleep(9))", "(AudioSegment.writer(io.BytesIO(), 'flac').write(seg), time.sleep(9))"])
def test_python_ends_while_daemon_threads_work(work):
    # up to Python 3.12 nearly every exit was an abort with "terminate called without an active exception", and one with a
    # stream or writer open printed that nanobind leaked
    code = """
import io, threading, time
from pydub2 import AudioSegment
seg = AudioSegment(bytes(range(256)) * 4000, sample_width=2, frame_rate=44100, channels=2)
wav = seg.export(io.BytesIO(), format="wav").read()
class Late:
    # runs when python is ending, in the thread that ends it
    def __del__(self, io=io, seg=seg):
        assert len(seg + 3) == len(seg)
late = Late()
late.itself = late
def loop():
    while True:
        %s
for _ in range(4):
    threading.Thread(target=loop, daemon=True).start()
time.sleep(0.2)
""" % work
    for _ in range(5):
        p = subprocess.run([sys.executable, "-W", "ignore", "-c", code], capture_output=True, text=True, timeout=120)
        assert (p.returncode, p.stderr) == (0, "")


@pytest.mark.skipif(sys.platform != "darwin", reason="AudioToolbox after a fork on macOS")
def test_a_forked_process_leaves_m4a_to_ffmpeg(tmp_path):
    # AudioToolbox crashed or hung there, now and then
    code = """if True:
        import os, sys, threading, time, warnings
        from pydub2 import AudioSegment
        warnings.simplefilter("ignore")
        AudioSegment.converter = "/nonexistent/ffmpeg"
        assert len(AudioSegment.from_file("a.m4a")) == 5000
        begun = AudioSegment.stream("a.m4a", 100)
        next(begun)
        def keep_reading():
            while True:
                AudioSegment.from_file("a.m4a")
        for _ in range(3):
            threading.Thread(target=keep_reading, daemon=True).start()
        for _ in range(40):
            pid = os.fork()
            if not pid:
                try:
                    AudioSegment.from_file("a.m4a")
                except FileNotFoundError:
                    try:
                        list(begun)
                    except Exception:
                        os._exit(0)
                os._exit(1)
            code = os.waitpid(pid, 0)[1]
            if code:
                os.write(2, b"a child ended with status %d" % code)
                os._exit(1)
        os._exit(0)
    """
    wav, m4a = str(tmp_path / "a.wav"), str(tmp_path / "a.m4a")
    (SEG[:1000] * 5).export(wav, format="wav")
    subprocess.run(["afconvert", "-f", "m4af", "-d", "aac", wav, m4a], check=True)
    p = subprocess.run([sys.executable, "-c", code], cwd=str(tmp_path), capture_output=True, text=True, timeout=120)
    assert p.returncode == 0, p.stderr


def test_first_use_in_threads_leaves_the_warnings_on():
    # two threads that both hid the deprecation of audioop left every warning of the program off, in about half the runs
    code = """
import sys, threading, warnings
import _pydub2, pydub2
sys.setswitchinterval(1e-6)
before = list(warnings.filters)
go = threading.Barrier(8)
def use(i):
    go.wait()
    try:
        _pydub2.rms(b"abc", 9 if i % 2 else 1)
    except ValueError:
        pass
ts = [threading.Thread(target=use, args=(i,)) for i in range(8)]
[t.start() for t in ts]
[t.join() for t in ts]
assert warnings.filters == before
"""
    for _ in range(10):
        subprocess.run([sys.executable, "-c", code], check=True, timeout=120)


needs_fork = pytest.mark.skipif(not hasattr(os, "register_at_fork"), reason="no fork here")


def ends(pid, seconds=20):
    # the exit status of a forked child, or None for one that hangs and is stopped here
    end = time.time() + seconds
    while time.time() < end:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            return status
        time.sleep(0.01)
    os.kill(pid, 9)
    os.waitpid(pid, 0)


@needs_fork
@pytest.mark.filterwarnings("ignore:.*multi-threaded:DeprecationWarning")
def test_mp3_in_a_process_forked_during_an_mp3_export():
    from pydub2 import _mp3
    if _mp3.lib() is None:
        pytest.skip("no lame")
    with _mp3.setup, _mp3.turns:
        pid = os.fork()
        if not pid:
            try:
                SEG[:100].export(io.BytesIO(), format="mp3")
                os._exit(0)
            finally:
                os._exit(1)
        assert ends(pid) == 0


@needs_fork
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
@pytest.mark.filterwarnings("ignore:.*multi-threaded:DeprecationWarning")
def test_ffmpeg_ends_while_a_process_forked_since_it_began_lives(tmp_path):
    # the child holds the input of ffmpeg too, and ffmpeg waited for it to end
    out = AudioSegment.writer(tmp_path / "a.ac3")
    out.write(SEG)
    pid = os.fork()
    if not pid:
        time.sleep(60)
        os._exit(0)
    t = threading.Thread(target=out.close, daemon=True)
    t.start()
    t.join(20)
    hangs = t.is_alive()
    os.kill(pid, 9)
    os.waitpid(pid, 0)
    t.join()
    assert not hangs


@needs_fork
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
@pytest.mark.filterwarnings("ignore:.*multi-threaded:DeprecationWarning")
def test_ffmpeg_ends_while_processes_forked_as_it_starts_live():
    # one of them could get the pipes before they were known, about one in fifty did
    blob, stop, kids = SEG.export(io.BytesIO(), format="ac3").read(), [], []

    def load():
        while not stop:
            AudioSegment.from_file(io.BytesIO(blob), format="ac3")

    ts = [threading.Thread(target=load, daemon=True) for _ in range(2)]
    for x in ts:
        x.start()
    for _ in range(100):
        pid = os.fork()
        if not pid:
            time.sleep(60)
            os._exit(0)
        kids.append(pid)
        time.sleep(0.02)
    stop.append(1)
    for x in ts:
        x.join(20)
    hangs = any(x.is_alive() for x in ts)
    for pid in kids:
        os.kill(pid, 9)
        os.waitpid(pid, 0)
    for x in ts:
        x.join()
    assert not hangs


@needs_fork
@pytest.mark.parametrize("ext", ["wav", "flac", "m4a"])
def test_a_forked_process_that_ends_leaves_the_writer_alone(tmp_path, ext):
    # it left the with block too and removed the file, so the audio of the first process was lost
    if ext == "m4a" and not shutil.which("ffmpeg"):
        pytest.skip("no ffmpeg")
    code = """if True:
        import os, sys
        from pydub2 import AudioSegment
        seg = AudioSegment(bytes(range(256)) * 40, sample_width=2, frame_rate=44100, channels=2)
        for leave in (sys.exit, lambda: None):
            with AudioSegment.writer(sys.argv[1]) as out:
                out.write(seg)
                pid = os.fork()
                if not pid:
                    try:
                        out.write(seg)
                    except ValueError:
                        leave()
                else:
                    assert os.waitpid(pid, 0)[1] == 0
                    out.write(seg)
            if not pid:
                sys.exit()
            assert os.listdir(".") == [sys.argv[1]]
            if not sys.argv[1].endswith("m4a"):
                assert AudioSegment.from_file(sys.argv[1]) == seg + seg
    """
    subprocess.run([sys.executable, "-c", code, "a." + ext], cwd=str(tmp_path), check=True, timeout=60)
