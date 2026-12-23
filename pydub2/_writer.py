"""What AudioSegment.writer gives: a file written a piece at a time, so a long one is never held in memory."""
from __future__ import annotations

import contextlib
import functools
import os
import signal
import threading
import time
import warnings
import weakref
from math import ceil, gcd
from typing import IO, TYPE_CHECKING, Any, Callable, Dict, Iterable, Optional, Tuple, TypeVar, Union

import _pydub2
from ._lazy import Lazy
shutil, subprocess, tempfile = (Lazy(n) for n in ("shutil", "subprocess", "tempfile"))

from . import _ffmpeg, _mp3
from .exceptions import CouldntEncodeError, InvalidTag, tagged
from .logging_utils import log_conversion
from .utils import NOWINDOW, _own_files, _start, fsdecode, timeout

if TYPE_CHECKING:
    from .audio_segment import AudioSegment


FULL = "%s file holds 4 GB at most, flac has room for more"


class _Wav:
    def __init__(self, rate, channels, width):
        from .audio_segment import _encode
        self.head = _encode(b"", rate, channels, width, "wav")
        self.width, self.size = width, 0

    def write(self, f, data):
        if not self.size:
            f.write(self.head)
        self.size += len(data)
        # the same limit as in export, the sizes in the header are 32 bit
        if self.size + self.size % 2 + len(self.head) - 8 >= 2 ** 32:
            raise CouldntEncodeError(FULL % "a wav")
        f.write(_pydub2.bias(data, 1, 128) if self.width == 1 else data)

    def finish(self, f):
        from .audio_segment import wave_pads_odd_data
        if not self.size:
            f.write(self.head)
        pad = self.size % 2 if wave_pads_odd_data() else 0
        f.write(bytes(pad))
        f.seek(0)
        f.write(self.head[:4] + (len(self.head) - 8 + self.size + pad).to_bytes(4, "little") + self.head[8:-4] +
                self.size.to_bytes(4, "little"))


class _Raw:
    def write(self, f, data):
        f.write(data)

    def finish(self, f):
        pass


class _Core:
    # flac, ogg and opus
    def __init__(self, rate, channels, width, format, bitrate, tags):
        self.enc = _pydub2.Encoder(rate, channels, 3 if format == "flac" and width == 4 else width, format, bitrate, tags)
        self.narrow = format == "flac" and width == 4

    def write(self, f, data):
        # ffmpeg writes 32 bit audio as 24 bit flac, and so does export
        f.write(self.enc.write(_pydub2.lin2lin(data, 4, 3) if self.narrow else data))

    def finish(self, f):
        data, head = self.enc.finish()
        f.write(data)
        if head:
            f.seek(0)
            f.write(head)


class _Resampler:
    """
    Gives what resampling the whole audio would. Each block is resampled with the audio around it, and all the blocks
    start where a frame of the old rate and one of the new fall together.
    """

    def __init__(self, rate, channels, width, new):
        self.args, self.new, self.rate, self.fw = (rate, channels, width, new), new, rate, channels * width
        unit = rate // gcd(rate, new)
        # libsamplerate looks at 46 frames on each side at the lower of the two rates
        self.margin = ceil(100 * max(1, rate / new) / unit) * unit
        self.block = ceil(max(65536, 4 * self.margin) / unit) * unit
        self.buf, self.lead = b"", 0

    def _cut(self, data, count=None):
        a = self.lead * self.new // self.rate * self.fw
        out = _pydub2.resample(data, *self.args)
        return out[a:] if count is None else out[a:a + count * self.new // self.rate * self.fw]

    def write(self, data):
        buf, at, out = self.buf + data, 0, []
        while len(buf) >= at + (self.lead + self.block + self.margin) * self.fw:
            out.append(self._cut(buf[at:at + (self.lead + self.block + self.margin) * self.fw], self.block))
            done = self.lead + self.block
            self.lead = min(self.margin, done)
            at += (done - self.lead) * self.fw
        self.buf = buf[at:]
        return b"".join(out)

    def finish(self):
        return self._cut(self.buf)


class _Mp3:
    def __init__(self, rate, channels, width, bitrate, tags, art):
        new = _mp3.nearest(rate)
        self.lame = _mp3.Lame(new, channels, width, bitrate, tags, None, art)
        self.resampler = None if new == rate else _Resampler(rate, channels, width, new)

    def write(self, f, data):
        f.write(self.lame.write(self.resampler.write(data) if self.resampler else data))

    def finish(self, f):
        if self.resampler:
            f.write(self.lame.write(self.resampler.finish()))
        data, head = self.lame.finish()
        f.write(data)
        f.seek(0)
        f.write(head)


class _Pipe:
    # every other format, ffmpeg gets the pcm as it comes
    def __init__(self, converter, rate, channels, width, format, bitrate, tags, cover):
        why = None if format != "mp3" or _mp3.available() else "mp3 without pydub2-mp3"
        exe = _ffmpeg.find(converter)
        if exe is None:
            text, hint = _ffmpeg.missing(converter, why or format)
            raise tagged(FileNotFoundError(text), format, "needs_ffmpeg", hint)
        self.format, self.converter, self.chapters = format, converter, None
        self.width, self.size = width, 0
        self.dir = tempfile.mkdtemp()
        # a writer still open at exit is dropped when nothing can be imported anymore
        self.rmtree, self.proc, self.err = shutil.rmtree, None, None
        try:
            self.name = os.path.join(self.dir, "out")
            if isinstance(cover, bytes):
                image, cover = cover, os.path.join(self.dir, "cover")
                with open(cover, "wb") as f:
                    f.write(image)
            cmd = [exe, "-y", "-v", "error", "-f", {1: "s8", 2: "s16le", 3: "s24le", 4: "s32le"}[width],
                   "-ar", str(rate), "-ac", str(channels), "-i", "pipe:0"]
            cmd += _ffmpeg.cover_args(cover, format) if cover is not None else []
            cmd += ["-b:a", os.fsdecode(bitrate) if isinstance(bitrate, bytes) else str(bitrate)] if bitrate is not None else []
            for k, v in (tags or {}).items():
                cmd += ["-metadata", "%s=%s" % (k, v)]
            cmd += ["-f", _ffmpeg.MUXERS.get(format, format), self.name]
            log_conversion(cmd)
            # into a file, a pipe nobody reads fills up and stops ffmpeg
            self.err = open(os.path.join(self.dir, "err"), "w+b")
            # a group of its own, so a kill also stops what a wrapper script around ffmpeg started, as in utils.run
            try:
                self.proc = _start(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=self.err,
                                   creationflags=NOWINDOW, start_new_session=os.name == "posix")
            except OSError as e:
                raise tagged(CouldntEncodeError(_ffmpeg.cant_start(e)), format, "cant_start")
        except BaseException:
            self.abort()
            raise

    def fail(self):
        self.proc.wait()
        self.err.seek(0)
        text = self.err.read().decode(errors="ignore").strip()
        code = self.proc.returncode
        if not text:
            # its words are in the same folder, so there are none when the disk is full. A code near 256 is a negative errno
            text = "code %d" % code + (" (%s)" % os.strerror(256 - code) if 200 < code < 256 else "")
        raise tagged(CouldntEncodeError("ffmpeg cant write this: " + text + _ffmpeg.unseen(text, self.dir)),
                     self.format, "cant_encode")

    def write(self, f, data):
        if self.format == "aiff":
            # 16 bit samples and sizes of 32 bit, which ffmpeg lets wrap round. Some room is left for the tags
            self.size += len(data) // self.width * 2
            if self.size > 2 ** 32 - 2 ** 20:
                raise CouldntEncodeError(FULL % "an aiff")
        # an ffmpeg that stops reading would block here for good, with ffmpeg_timeout a timer stops it
        t, fired, timer = timeout(), [], None
        if t is not None:
            timer = threading.Timer(t, lambda: fired.append(1) or self.kill())
            timer.daemon = True
            timer.start()
        try:
            self.proc.stdin.write(data)
            # what stays in the buffer would be written by close, where no timer watches
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            if not fired:
                self.fail()
        finally:
            if timer is not None:
                timer.cancel()
        if fired:
            raise tagged(CouldntEncodeError("cant encode this file: ffmpeg took longer than ffmpeg_timeout"), self.format, "timeout")

    def finish(self, f):
        try:
            self.proc.stdin.close()
        except (BrokenPipeError, OSError):
            self.fail()
        try:
            code = self.proc.wait(timeout())
        except subprocess.TimeoutExpired:
            raise tagged(CouldntEncodeError("cant encode this file: ffmpeg took longer than ffmpeg_timeout"), self.format, "timeout")
        if code:
            self.fail()
        if self.chapters:
            self.add_chapters()
        with open(self.name, "rb") as done:
            shutil.copyfileobj(done, f, 1 << 20)
        self.abort()

    def add_chapters(self):
        # ffmpeg reads the chapters before the audio, when they are not known yet, so they go in with a copy of the file
        name = os.path.join(self.dir, "whole")
        try:
            p = _ffmpeg.run(self.converter, ["-v", "error", "-i", self.name] + _ffmpeg.chapter_args(self.dir, self.chapters) +
                            ["-map", "0", "-map_chapters", "1", "-c", "copy", "-f", _ffmpeg.MUXERS.get(self.format, self.format), name],
                            None, self.format)
        except TimeoutError as e:
            raise tagged(CouldntEncodeError("cant encode this file: " + str(e)), self.format, "timeout")
        if p.returncode:
            raise tagged(CouldntEncodeError("ffmpeg cant write the chapters: " + p.stderr.decode(errors="ignore").strip()),
                         self.format, "cant_encode")
        self.name = name

    def kill(self):
        if os.name != "posix":
            self.proc.kill()
            return
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass  # macOS says PermissionError for a group where all have ended and are not waited for yet

    def abort(self):
        if self.proc is not None:
            if self.proc.poll() is None:
                self.kill()
            self.proc.wait()
            try:
                self.proc.stdin.close()
            except OSError:
                pass
        if self.err is not None:
            self.err.close()
        self.rmtree(self.dir, ignore_errors=True)
        for _ in range(20):
            if os.name == "posix" or not os.path.exists(self.dir):
                break
            # ffmpeg from Chocolatey is a small program that starts the real one, which holds the file a moment longer
            time.sleep(0.05)
            self.rmtree(self.dir, ignore_errors=True)


_F = TypeVar("_F", bound=Callable[..., Any])


def _locked(method: _F) -> _F:
    # one call at a time: the encoders cant take two, and close must not pull one out from under a write
    @functools.wraps(method)
    def run(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return run  # type: ignore[return-value]


def _alone(method: _F) -> _F:
    # the lock lets its own thread in again, which is a signal handler in the middle of a write or close. The encoder
    # would wait for itself for good
    @functools.wraps(method)
    def run(self, *args, **kwargs):
        if self._busy:
            raise ValueError("cant %s a writer in the middle of its own write or close, a signal handler has to leave "
                             "that to the code that writes" % method.__name__)
        self._busy = True
        try:
            return method(self, *args, **kwargs)
        finally:
            self._busy = False
    return _locked(run)  # type: ignore[arg-type,return-value]


_writers: weakref.WeakSet[Writer] = weakref.WeakSet()


def _forked():
    # the writers of the process it was forked from are closed here, else the end of this one would take their files away
    for w in list(_writers):
        w._lock, w._busy, w._f, w._part = threading.RLock(), False, None, None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forked)


class Writer:
    """
    Writes a file a piece at a time, made by AudioSegment.writer. Leaving the with block finishes the file. An error
    inside it throws the new file away, and one that was there before stays as it was.
    """

    def __init__(self, out_f: Any, format: Optional[str] = None, bitrate: Any = None, tags: Optional[Dict[str, Any]] = None,
                 cover: Any = None, converter: Any = "ffmpeg",
                 chapters: Optional[Iterable[Tuple[float, float, str]]] = None) -> None:
        self._lock = threading.RLock()
        self._busy = False
        _writers.add(self)
        self._f: Optional[IO[bytes]] = None
        self._part: Optional[str] = None
        self._sink: Any = None
        self._body: Any = None
        self._frames = 0
        self._like: Optional[AudioSegment] = None
        self._converter = converter
        path = None if hasattr(out_f, "write") else fsdecode(out_f)
        if format is None:
            format = os.path.splitext(path or "")[1][1:].lower()
            if not format:
                raise ValueError("no extension to take the format from, give writer a format")
        if tags is not None and not isinstance(tags, dict):
            raise InvalidTag("Tags must be a dictionary.")
        self._format = {"aif": "aiff", "wave": "wav"}.get(format, format)
        if cover is not None and self._format not in _ffmpeg.COVERS:
            raise ValueError("a cover can go in %s, not in %s" % (", ".join(_ffmpeg.COVERS), self._format))
        # an empty list is refused too when the format has no room for chapters, it can be filled while the file is written
        _ffmpeg.check_format(chapters, self._format)
        if chapters is not None and not hasattr(chapters, "__getitem__"):
            chapters = list(chapters)  # a generator can only be read once
        _ffmpeg.chapter_list(chapters or ())
        self._chapters = chapters
        if cover is not None and not isinstance(cover, bytes):
            with open(cover, "rb") as image:
                cover = image.read()
        self._bitrate, self._tags, self._cover = bitrate, tags, cover
        if path is None:
            self._f = out_f
        elif os.path.exists(path) and not os.path.isfile(path):
            self._f = open(path, "wb")  # a device or a named pipe, there is nothing to put in its place
        else:
            # next to the target, so it can take its place at the end. A link stays a link
            self._path = os.path.realpath(path)
            if os.path.exists(self._path):
                open(self._path, "r+b").close()  # a read only file is refused, like in export
            folder, name = os.path.split(self._path)
            # cut, a name near the longest there can be has no room for the ending
            part = os.path.join(folder, "%s.%s.part" % (name[:50], os.urandom(4).hex()))
            self._f = open(part, "xb")
            self._part = part
        self._own = path is not None
        if self._own:
            _own_files.add(self._f)
        # an http response or a socket file may have no more than write
        self._seeks = bool(getattr(self._f, "seekable", lambda: hasattr(self._f, "seek"))())
        # in append mode every write goes to the end, also the header that is written last
        if not self._own and "a" in str(getattr(self._f, "mode", "")):
            self._seeks = False
        if self._format in ("wav", "flac", "mp3") and not self._seeks:
            self._drop()
            raise ValueError("%s needs a file that can seek, its header is written last" % self._format)
        if not self._own and self._seeks:
            self._f.seek(0)  # written from the start, like export
        if chapters is not None and self._format == "mp3":
            # the chapters go before the audio and are known after it
            self._body = tempfile.TemporaryFile()
            _own_files.add(self._body)

    def _open_sink(self, seg):
        from .audio_segment import _bits_per_second, _vorbis_tags
        rate, channels, width, format = round(seg.frame_rate), seg.channels, seg.sample_width, self._format
        if format == "wav":
            return _Wav(rate, channels, width)
        if format in ("raw", "pcm"):
            return _Raw()
        if not 0 < rate < 2 ** 31:
            raise CouldntEncodeError("cant write audio at a frame rate of %d" % rate)
        bits = 0
        if format in ("flac", "ogg", "opus", "mp3") and self._bitrate is not None:
            bits = _bits_per_second(self._bitrate, format, channels, self._converter)
        if format == "flac" or format == "ogg" and bits is not None or \
                format == "opus" and bits is not None and 100 <= rate <= 768000:
            tags = [] if self._tags is None else _vorbis_tags(self._tags, format)
            return _Core(rate, channels, width, format, 0 if format == "flac" else bits, tags)
        if format == "mp3" and bits is not None and _mp3.available() and channels <= 2 and \
                rate <= 256 * _mp3.nearest(rate) and _mp3.nearest(rate) <= 256 * rate:
            try:
                return _Mp3(rate, channels, width, self._bitrate, self._tags, self._cover)
            except _mp3.BadCover:
                pass
        return _Pipe(self._converter, rate, channels, width, format, self._bitrate, self._tags, self._cover)

    @_alone
    def write(self, seg: AudioSegment) -> None:
        """
        seg after what is written so far. The first one decides the frame rate, the channels and the sample width of
        the file, the others are converted to it.
        """
        from .audio_segment import AudioSegment
        if self._f is None:
            raise ValueError("this writer is closed")
        if not isinstance(seg, AudioSegment):
            raise TypeError("write takes an AudioSegment, not %s" % type(seg).__name__)
        if self._chapters:
            # a bad one is better found now than when all is written
            _ffmpeg.chapter_list(self._chapters)
        fw = seg.channels * seg.sample_width
        data = seg._data[:len(seg._data) // fw * fw]
        if not data:
            # AudioSegment.empty() is what loops start with, so it only decides when there is nothing else
            if self._sink is None:
                self._like = seg
            return
        try:
            if self._sink is None:
                self._sink, self._like = self._open_sink(seg), seg[:0]
            like: Any = self._like
            if (seg.channels, seg.frame_rate, seg.sample_width) != (like.channels, like.frame_rate, like.sample_width):
                seg = seg._spawn(data).set_channels(like.channels).set_frame_rate(like.frame_rate).set_sample_width(like.sample_width)
                data = seg._data
            self._sink.write(self._body or self._f, data)
            self._frames += len(data) // (like.channels * like.sample_width)
        except BaseException as e:
            self._drop()
            if type(e) is RuntimeError:
                raise tagged(CouldntEncodeError(str(e)), self._format, "cant_encode")
            raise

    @_alone
    def close(self) -> None:
        """Finishes the file and puts it in place. Nothing happens the second time."""
        if self._f is None:
            return
        try:
            if self._sink is None:
                if self._like is None:
                    raise ValueError("no audio was written")
                self._sink = self._open_sink(self._like)
            chapters = []
            if self._chapters is not None and self._like is not None:
                chapters = _ffmpeg.chapter_list(self._chapters, round(1000 * self._frames / self._like.frame_rate))
                if self._body is None:
                    self._sink.chapters = chapters
            self._sink.finish(self._body or self._f)
            if self._body is not None:
                self._body.seek(0)
                if chapters:
                    self._f.write(_mp3.chapter_tag(self._body, chapters))
                shutil.copyfileobj(self._body, self._f, 1 << 20)
                self._body.close()
            if self._own:
                self._f.close()
            elif self._seeks:
                self._f.seek(0)  # ready to read, like export leaves it
            if self._part is not None:
                # some drives have no chmod, that is no reason to lose the audio
                with contextlib.suppress(OSError):
                    shutil.copymode(self._path, self._part)
                try:
                    os.replace(self._part, self._path)
                except OSError:
                    # Windows, while another program has the old file open, or a file mounted by itself in a container.
                    # Writing into it works then, as export does. All the audio is in part, so that stays when it does not
                    if not os.path.exists(self._part):
                        raise
                    part, self._part = self._part, None
                    try:
                        shutil.copyfile(part, self._path)
                    except OSError as e:
                        raise OSError(e.errno, "%s, the finished file is kept as %s" % (e.strerror, part), self._path)
                    os.unlink(part)
                self._part = None
            self._f = None
        except BaseException as e:
            self._drop()
            if type(e) is RuntimeError:
                raise tagged(CouldntEncodeError(str(e)), self._format, "cant_encode")
            raise

    @_locked
    def _drop(self):
        f, self._f = self._f, None
        try:
            if isinstance(self._sink, _Pipe):
                self._sink.abort()
            if self._body is not None:
                self._body.close()
            if self._own and f is not None:
                f.close()
        finally:
            if self._part is not None:
                os.unlink(self._part)
                self._part = None

    def __enter__(self) -> Writer:
        return self

    def __exit__(self, kind: Any, value: Any, trace: Any) -> None:
        if kind is None:
            self.close()
        elif self._f is not None:
            self._drop()

    def __del__(self) -> None:
        if getattr(self, "_f", None) is not None:
            # the warning last, it raises when warnings are errors
            try:
                self._drop()
            finally:
                warnings.warn("a writer was dropped before close(), its file is thrown away", ResourceWarning, source=self)
