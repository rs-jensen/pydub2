import errno
import io
import os
import random
import shutil
import struct
import subprocess
import sys
import threading
import time
import warnings

import numpy as np
import pytest

import pydub2
from pydub2 import AudioSegment, _mp3, _writer
from pydub2.exceptions import CouldntEncodeError, InvalidTag

needs_mp3 = pytest.mark.skipif(not _mp3.available(), reason="needs pydub2-mp3")
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


def sound(ms=3000, rate=44100, channels=2, width=2):
    n = rate * ms // 1000
    t = np.arange(n) / rate
    x = np.stack([0.4 * np.sin(2 * np.pi * (220 + 110 * c) * t) * (0.6 + 0.4 * np.sin(5 * t)) for c in range(channels)], 1)
    seg = AudioSegment.from_numpy(np.rint(x * (2 ** 31 - 1)).astype(np.int32), rate)
    return seg.set_sample_width(width)


def cut(seg, seed=1):
    r, i = random.Random(seed), 0
    fw, data = seg.frame_width, seg.raw_data
    while i < len(data):
        k = r.choice((1, 63, 64, 1000, 5000, 70000, 100000)) * fw
        yield seg._spawn(data[i:i + k])
        i += k


def zeroed(data):
    # opus gets a random stream serial, and the crc of each page covers it
    out, i = bytearray(data), 0
    while out[i:i + 4] == b"OggS":
        out[i + 14:i + 18] = out[i + 22:i + 26] = bytes(4)
        i += 27 + out[i + 26] + sum(out[i + 27:i + 27 + out[i + 26]])
    return bytes(out)


@pytest.mark.parametrize("width", [1, 2, 4])
@pytest.mark.parametrize("channels", [1, 2])
@pytest.mark.parametrize("format", ["wav", "flac", "ogg", "opus", pytest.param("mp3", marks=needs_mp3)])
def test_the_file_is_the_one_export_writes(tmp_path, monkeypatch, format, channels, width):
    # export leaves mp3 tags to ffmpeg when there is one
    monkeypatch.setattr("pydub2._ffmpeg.find", lambda converter: None)
    seg = sound(4000, channels=channels, width=width)  # over two of the blocks lame gets
    kw = {} if format == "wav" else {"bitrate": "96k", "tags": {"title": "Bog \u00e6", "artist": "A"}}
    path = tmp_path / ("a." + format)
    with AudioSegment.writer(path, **kw) as out:
        for piece in cut(seg):
            out.write(piece)
    want = seg.export(format=format, **kw).read()
    assert zeroed(path.read_bytes()) == zeroed(want)
    assert os.listdir(tmp_path) == [path.name]


@pytest.mark.parametrize("format", ["wav", "raw", "flac", "ogg", "opus", pytest.param("mp3", marks=needs_mp3)])
@pytest.mark.parametrize("frames", [0, 1, 1151, 73728])
def test_short_files_are_the_ones_export_writes(format, frames):
    seg = AudioSegment(bytes(frames), frame_rate=8000, channels=1, sample_width=1)
    buf = io.BytesIO()
    with AudioSegment.writer(buf, format) as out:
        out.write(seg)
    assert zeroed(buf.getvalue()) == zeroed(seg.export(format=format).read())
    assert buf.tell() == 0


@needs_mp3
@pytest.mark.parametrize("rate", [96000, 44101, 7350, 192000])
def test_mp3_at_a_rate_lame_lacks(rate):
    seg = sound(20000, rate, 1)
    buf = io.BytesIO()
    with AudioSegment.writer(buf, "mp3", bitrate="128k") as out:
        for piece in cut(seg):
            out.write(piece)
    got = AudioSegment.from_file(buf).get_array_of_samples()
    want = AudioSegment.from_file(seg.export(format="mp3", bitrate="128k")).get_array_of_samples()
    assert len(got) == len(want)
    assert np.abs(np.array(got, int) - np.array(want, int)).max() <= 60


@pytest.mark.parametrize("rate,new", [(96000, 48000), (44101, 44100), (7350, 8000), (48000, 8000)])
def test_resampling_in_pieces_is_resampling_at_once(rate, new):
    from pydub2._writer import _Resampler
    import _pydub2
    seg = sound(15000, rate)
    r = _Resampler(rate, 2, 2, new)
    got = b"".join([r.write(p.raw_data) for p in cut(seg)] + [r.finish()])
    want = _pydub2.resample(seg.raw_data, rate, 2, 2, new)
    assert len(got) == len(want)
    assert np.abs(np.frombuffer(got, "<i2").astype(int) - np.frombuffer(want, "<i2")).max() <= 1


def test_other_formats_are_converted_to_the_first():
    a, b = sound(500), sound(700, 22050, 1, 4)
    buf = io.BytesIO()
    with AudioSegment.writer(buf, "wav") as out:
        out.write(AudioSegment.empty())
        out.write(a)
        out.write(b)
    got = AudioSegment.from_file(buf)
    assert (got.frame_rate, got.channels, got.sample_width) == (44100, 2, 2)
    assert got == a + b.set_channels(2).set_frame_rate(44100).set_sample_width(2)


@pytest.mark.parametrize("format", ["flac", "xyz"])
def test_an_error_leaves_the_old_file(tmp_path, format):
    path = tmp_path / ("a." + format)
    path.write_bytes(b"old")
    with pytest.raises(ZeroDivisionError):
        with AudioSegment.writer(path) as out:
            if format == "flac":
                out.write(sound())
            1 / 0
    assert path.read_bytes() == b"old" and os.listdir(tmp_path) == [path.name]


def test_the_file_can_be_written_over_while_it_is_read(tmp_path):
    path = tmp_path / "a.wav"
    seg = sound()
    seg.export(path, format="wav")
    if os.name == "posix":
        path.chmod(0o640)
    chunks = AudioSegment.stream(path, chunk_ms=500)
    with AudioSegment.writer(path) as out:
        for chunk in chunks:
            out.write(chunk - 6)
        del chunks, chunk
    assert AudioSegment.from_file(path) == seg - 6
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o640


@pytest.mark.skipif(os.name != "posix", reason="symlinks and named pipes")
def test_links_and_pipes(tmp_path):
    (tmp_path / "real.ogg").write_bytes(b"old")
    (tmp_path / "link.ogg").symlink_to("real.ogg")
    with AudioSegment.writer(tmp_path / "link.ogg") as out:
        out.write(sound(100))
    assert (tmp_path / "link.ogg").is_symlink() and (tmp_path / "real.ogg").read_bytes()[:4] == b"OggS"

    os.mkfifo(tmp_path / "p.ogg")
    got = []
    t = threading.Thread(target=lambda: got.append((tmp_path / "p.ogg").read_bytes()))
    t.start()
    with AudioSegment.writer(tmp_path / "p.ogg") as out:
        out.write(sound(100))
    t.join()
    assert got[0][:4] == b"OggS"


def test_an_object_with_only_write_gets_it_as_it_comes():
    class Response:
        def __init__(self):
            self.parts = []

        def write(self, data):
            if data:
                self.parts.append(bytes(data))

    for format in ("ogg", "opus"):
        r = Response()
        with AudioSegment.writer(r, format) as out:
            out.write(sound(5000))
            assert sum(map(len, r.parts)) > 10000
            out.write(sound(5000))
        assert len(AudioSegment.from_file(io.BytesIO(b"".join(r.parts)))) == 10000
    with pytest.raises(ValueError, match="seek"):
        AudioSegment.writer(Response(), "mp3")


def test_wrong_use(tmp_path):
    class Pipe(io.BytesIO):
        def seekable(self):
            return False

    for format in ("wav", "flac", "mp3"):
        with pytest.raises(ValueError, match="seek"):
            AudioSegment.writer(Pipe(), format)
    with pytest.raises(ValueError, match="extension"):
        AudioSegment.writer(tmp_path / "book")
    with pytest.raises(ValueError, match="cover"):
        AudioSegment.writer(tmp_path / "a.ogg", cover=b"x")
    with pytest.raises(InvalidTag):
        AudioSegment.writer(tmp_path / "a.ogg", tags="x")
    with pytest.raises(ValueError, match="no audio"):
        with AudioSegment.writer(tmp_path / "a.ogg"):
            pass
    out = AudioSegment.writer(tmp_path / "a.ogg")
    with pytest.raises(TypeError):
        out.write(b"x")
    out.write(sound(50))
    out.close()
    out.close()
    with pytest.raises(ValueError, match="closed"):
        out.write(sound(50))
    out = AudioSegment.writer(tmp_path / "b.ogg")
    with pytest.warns(ResourceWarning):
        del out
    with pytest.raises(CouldntEncodeError):
        with AudioSegment.writer(tmp_path / "b.flac") as out:
            out.write(AudioSegment(bytes(18), channels=9, sample_width=2, frame_rate=8000))
    assert os.listdir(tmp_path) == ["a.ogg"]


def test_a_dropped_writer_is_cleaned_up_when_warnings_are_errors(tmp_path, monkeypatch):
    raised = []
    monkeypatch.setattr(sys, "unraisablehook", lambda u: raised.append(u.exc_type))
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        out = AudioSegment.writer(tmp_path / "a.wav")
        out.write(sound(50))
        del out
    assert raised == [ResourceWarning]
    assert os.listdir(tmp_path) == []


@needs_ffmpeg
def test_a_command_that_cannot_start_leaves_no_open_file(tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr(_writer, "open", lambda *a: opened.append(open(*a)) or opened[-1], raising=False)
    with pytest.raises(ValueError):
        with AudioSegment.writer(tmp_path / "a.mka", tags={"title": "x\0y"}) as out:
            out.write(sound(50))
    assert opened and all(f.closed for f in opened)
    assert os.listdir(tmp_path) == []


def test_a_wav_over_4_gb_is_refused(tmp_path):
    with pytest.raises(CouldntEncodeError, match="4 GB"):
        with AudioSegment.writer(tmp_path / "a.wav") as out:
            out.write(sound(10))
            out._sink.size = 2 ** 32 - 100
            out.write(sound(10))
    assert os.listdir(tmp_path) == []


@needs_ffmpeg
def test_an_aiff_over_4_gb_is_refused(tmp_path):
    # ffmpeg writes one with the sizes wrapped round, so most of the audio was gone when it was read
    with pytest.raises(CouldntEncodeError, match="4 GB"):
        with AudioSegment.writer(tmp_path / "a.aiff") as out:
            out.write(sound(10))
            out._sink.size = 2 ** 32 - 2 ** 20
            out.write(sound(10))
    assert os.listdir(tmp_path) == []


@needs_ffmpeg
@pytest.mark.parametrize("name", ["a.m4b", "a.m4a", "a.mka", "a.wma"])
def test_ffmpeg_formats(tmp_path, monkeypatch, name):
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "tmp"))
    seg = sound(channels=1)
    with AudioSegment.writer(tmp_path / name, bitrate="64k", tags={"title": "Bog"}) as out:
        for piece in cut(seg):
            out.write(piece)
    assert abs(len(AudioSegment.from_file(tmp_path / name)) - len(seg)) < 100
    assert {k.lower(): v for k, v in pydub2.read_tags(tmp_path / name).items()}["title"] == "Bog"
    assert sorted(os.listdir(tmp_path)) == [name, "tmp"] and os.listdir(tmp_path / "tmp") == []


@needs_ffmpeg
@pytest.mark.parametrize("ms", [50000, 10])  # a short one fits in the pipe, so close finds the error
def test_ffmpeg_errors(tmp_path, ms):
    with pytest.raises(CouldntEncodeError, match="nosuch"):
        with AudioSegment.writer(tmp_path / "a.nosuch") as out:
            for _ in range(0, ms, 1000):
                out.write(sound(min(ms, 1000)))
    assert os.listdir(tmp_path) == []


def test_no_ffmpeg(tmp_path, monkeypatch):
    monkeypatch.setattr("pydub2._ffmpeg.find", lambda converter: None)
    with pytest.raises(FileNotFoundError, match="m4b"):
        with AudioSegment.writer(tmp_path / "a.m4b") as out:
            out.write(sound(100))
    monkeypatch.setattr(_mp3, "available", lambda: False)
    with pytest.raises(FileNotFoundError, match="needs it for mp3 without pydub2-mp3. install ffmpeg"):
        with AudioSegment.writer(tmp_path / "a.mp3") as out:
            out.write(sound(100))
    assert os.listdir(tmp_path) == []


@pytest.mark.skipif(sys.platform == "win32", reason="needs resource")
@pytest.mark.parametrize("format", ["flac", "ogg", pytest.param("mp3", marks=needs_mp3)])
def test_memory_does_not_follow_the_length(tmp_path, format):
    code = """if 1:
        import resource, sys
        from pydub2 import AudioSegment
        seg = AudioSegment(b"".join(int(8000 * (i * 37 % 200 / 100 - 1)).to_bytes(2, "little", signed=True) for i in range(80000)),
                           frame_rate=8000, channels=1, sample_width=2)
        def run(n):
            with AudioSegment.writer(sys.argv[1]) as out:
                for _ in range(n):
                    out.write(seg)
            return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // (1024 if sys.platform == "linux" else 1 << 20)
        a = run(20)
        print(run(400) - a)
    """
    # 400 pieces are 61 MB of pcm
    out = subprocess.run([sys.executable, "-c", code, str(tmp_path / ("a." + format))], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert int(out.stdout) < 16


def test_an_empty_segment_in_the_middle_changes_nothing():
    seg = sound(100)
    buf = io.BytesIO()
    with AudioSegment.writer(buf, "wav") as out:
        out.write(seg)
        out.write(AudioSegment.empty())
        out.write(seg)
    assert AudioSegment.from_file(buf) == seg + seg


@needs_ffmpeg
def test_ffmpeg_that_cannot_start_or_is_stopped_leaves_nothing(tmp_path, monkeypatch):
    # tags too long for the command line gave the OSError of Popen and on Windows left a folder in temp
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    seg = AudioSegment.silent(500)
    with pytest.raises(CouldntEncodeError, match="too long for the command line"):
        with AudioSegment.writer(tmp_path / "a.m4a", tags={"comment": "x" * 3_000_000}) as out:
            out.write(seg)
    with pytest.raises(KeyError):
        with AudioSegment.writer(tmp_path / "a.m4a") as out:
            out.write(seg)
            raise KeyError
    assert os.listdir(tmp_path) == ["tmp"] and os.listdir(tmp_path / "tmp") == []


@pytest.mark.skipif(os.name == "nt", reason="runs a shell script")
def test_a_full_disk_is_named_when_ffmpeg_says_nothing(tmp_path, monkeypatch):
    fake = tmp_path / "ffmpeg"
    fake.write_text("#!/bin/sh\ncat > /dev/null\nexit $((256 - %d))\n" % errno.ENOSPC)
    fake.chmod(0o755)
    monkeypatch.setattr(AudioSegment, "converter", str(fake))
    with pytest.raises(CouldntEncodeError, match="No space left on device"):
        with AudioSegment.writer(tmp_path / "a.m4a") as out:
            out.write(sound(100))


def test_a_partial_frame_is_left_out_also_when_converting():
    a, b = sound(100), sound(100, channels=1)
    buf = io.BytesIO()
    with AudioSegment.writer(buf, "wav") as out:
        out.write(a)
        out.write(b._spawn(b.raw_data + b"x"))
    assert AudioSegment.from_file(buf) == a + b.set_channels(2)


def test_a_file_object_is_written_from_the_start(tmp_path):
    seg = sound(100)
    buf = io.BytesIO(bytes(100))
    buf.seek(100)
    with AudioSegment.writer(buf, "wav") as out:
        out.write(seg)
    assert AudioSegment.from_file(buf) == seg

    with open(tmp_path / "a.wav", "ab") as f:
        with pytest.raises(ValueError, match="seek"):
            AudioSegment.writer(f, "wav")


def test_a_name_as_long_as_it_can_be(tmp_path):
    path = tmp_path / ("n" * (251 if os.name == "posix" else 100) + ".wav")
    with AudioSegment.writer(path) as out:
        out.write(sound(100))
    assert os.listdir(tmp_path) == [path.name]


@pytest.mark.skipif(os.name != "posix", reason="a shell script for ffmpeg")
@pytest.mark.parametrize("sizes", [(32768, 500), (500,)])
def test_ffmpeg_timeout_also_holds_for_what_is_still_in_the_buffer(tmp_path, monkeypatch, sizes):
    fake = tmp_path / "fake"
    fake.write_text("#!/bin/sh\nsleep 30\n")
    fake.chmod(0o755)
    monkeypatch.setattr(AudioSegment, "converter", str(fake))
    monkeypatch.setattr(pydub2, "ffmpeg_timeout", 0.5)
    start = time.monotonic()
    with pytest.raises(CouldntEncodeError, match="ffmpeg_timeout"):
        with AudioSegment.writer(tmp_path / "a.xyz") as out:
            # 64 KiB fills the pipe, the rest stays in the buffer of stdin. 500 alone fit, then close waits
            for n in sizes:
                out.write(AudioSegment(bytes(2 * n), sample_width=2, channels=1, frame_rate=8000))
    assert time.monotonic() - start < 20


@needs_ffmpeg
def test_ffmpeg_timeout_counts_the_writes_and_not_the_time_between(tmp_path, monkeypatch):
    monkeypatch.setattr(pydub2, "ffmpeg_timeout", 0.2)
    seg = AudioSegment.silent(100, 8000)
    with AudioSegment.writer(tmp_path / "a.mka") as out:
        out.write(seg)
        time.sleep(0.4)
        monkeypatch.setattr(pydub2, "ffmpeg_timeout", None)
        out.write(seg)
    assert len(AudioSegment.from_file(tmp_path / "a.mka")) >= 200


@pytest.mark.parametrize("format", ["flac", "ogg", pytest.param("mp3", marks=needs_mp3)])
def test_threads_that_share_a_writer(format):
    seg = sound(1000)
    out = AudioSegment.writer(io.BytesIO(), format)
    errors = []

    def run():
        try:
            for i in range(20):
                out.write(seg[:50 + i])
        except BaseException as e:
            errors.append(e)

    out.write(seg)
    threads = [threading.Thread(target=run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    out.close()
    assert not errors


@needs_ffmpeg
@pytest.mark.skipif(os.name != "posix", reason="process groups")
def test_stopping_an_ffmpeg_that_has_just_ended(tmp_path, monkeypatch):
    def ended(pid, sig):
        raise PermissionError(1, "Operation not permitted")

    with pytest.raises(ZeroDivisionError):
        with AudioSegment.writer(tmp_path / "a.mka") as out:
            out.write(sound(100))
            monkeypatch.setattr("os.killpg", ended)
            monkeypatch.setattr(out._sink.proc, "poll", lambda: None)
            out._sink.proc.stdin.close()
            1 / 0
    assert os.listdir(tmp_path) == []


@needs_ffmpeg
def test_a_bitrate_in_bytes_for_ffmpeg(tmp_path):
    with AudioSegment.writer(tmp_path / "a.m4a", bitrate=b"64k") as out:
        out.write(sound(100))
    assert os.path.getsize(tmp_path / "a.m4a")


@pytest.mark.skipif(os.name == "posix" and os.getuid() == 0, reason="root writes everything")
def test_a_read_only_file_is_refused(tmp_path):
    path = tmp_path / "a.wav"
    path.write_bytes(b"old")
    path.chmod(0o444)
    with pytest.raises(PermissionError):
        AudioSegment.writer(path)
    assert path.read_bytes() == b"old" and os.listdir(tmp_path) == ["a.wav"]
    path.chmod(0o644)


# EBUSY is what a file mounted by itself in a container gives
@pytest.mark.parametrize("code", [errno.EACCES, errno.EBUSY])
def test_an_old_file_that_is_open_elsewhere(tmp_path, monkeypatch, code):
    def refuse(a, b):
        raise OSError(code, "refused")

    path = tmp_path / "a.wav"
    path.write_bytes(b"old")
    monkeypatch.setattr("os.replace", refuse)
    with AudioSegment.writer(path) as out:
        out.write(sound(100))
    assert AudioSegment.from_file(path) == sound(100) and os.listdir(tmp_path) == ["a.wav"]


def test_a_disk_without_chmod(tmp_path, monkeypatch):
    # a Windows drive in WSL and some network drives refuse it, that threw the finished file away
    def refuse(*a, **kw):
        raise PermissionError(1, "Operation not permitted")

    path = tmp_path / "a.wav"
    path.write_bytes(b"old")
    monkeypatch.setattr("os.chmod", refuse)
    with AudioSegment.writer(path) as out:
        out.write(sound(100))
    assert AudioSegment.from_file(path) == sound(100)


def test_a_finished_file_that_cannot_be_put_in_place_is_kept(tmp_path, monkeypatch):
    def refuse(a, b):
        raise PermissionError(13, "Access is denied")

    path = tmp_path / "a.wav"
    path.write_bytes(b"old")
    monkeypatch.setattr("os.replace", refuse)
    monkeypatch.setattr("shutil.copyfile", refuse)
    out = AudioSegment.writer(path)
    out.write(sound(100))
    with pytest.raises(PermissionError, match="kept as .*part"):
        out.close()
    part, = tmp_path.glob("*.part")
    assert AudioSegment.from_file(part) == sound(100) and path.read_bytes() == b"old"


def test_close_from_inside_a_write_is_refused():
    # a signal handler that closed the writer ran in the middle of the encoder, which then waited for itself for good
    class Out(io.BytesIO):
        def write(self, data):
            w.close()

    w = AudioSegment.writer(Out(), "flac")
    with pytest.raises(ValueError, match="in the middle of its own write"):
        w.write(sound(100))


@needs_ffmpeg
def test_a_writer_still_open_at_exit_leaves_nothing(tmp_path):
    code = """if True:
        import pydub2
        w = pydub2.AudioSegment.writer("out.aac")
        w.write(pydub2.AudioSegment.silent(100))
        keep = [w]
        keep.append(keep)  # a cycle is collected after sys.modules is gone
    """
    temp = tmp_path / "temp"
    temp.mkdir()
    env = dict(os.environ, TMPDIR=str(temp), TEMP=str(temp), TMP=str(temp))
    env["PYTHONPATH"] = os.path.dirname(os.path.dirname(pydub2.__file__))
    p = subprocess.run([sys.executable, "-c", code], cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=120)
    assert p.returncode == 0 and "ImportError" not in p.stderr, p.stderr
    assert os.listdir(temp) == [] and os.listdir(tmp_path) == ["temp"]
