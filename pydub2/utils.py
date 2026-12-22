from __future__ import annotations, division

import numbers
import importlib
import os
import signal
import struct
import sys
import threading
import weakref
from math import log, ceil, inf
from io import BytesIO
from warnings import warn
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache, wraps
from bisect import bisect_right
from itertools import islice
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Set, Tuple, TypeVar, Union, overload

import _pydub2
import pydub2
from ._lazy import Lazy
base64, datetime, json, re, subprocess, tempfile, zlib = (
    Lazy(n) for n in ("base64", "datetime", "json", "re", "subprocess", "tempfile", "zlib"))
from .exceptions import CouldntDecodeError, tagged

if TYPE_CHECKING:
    from .audio_segment import AudioSegment


def _audioop_for(module, lazy=()):
    # pydub's modules have an audioop name and some projects import it from there. it needs audioop-lts from Python 3.13.
    # lazy names the attributes of slow modules that pydub has in this module, they are imported when asked for
    def get(name):
        if name == "audioop":
            import audioop
            return audioop
        for where, names in lazy:
            if name in names:
                return getattr(importlib.import_module(where), name)
        raise AttributeError("module %r has no attribute %r" % (module, name))
    return get


if not TYPE_CHECKING:
    __getattr__ = _audioop_for(__name__, [("subprocess", ("Popen", "PIPE")), ("tempfile", ("TemporaryFile",))])

# a subclass of AudioSegment gets its own type back
_S = TypeVar("_S", bound="AudioSegment")

_F = TypeVar("_F", bound=Callable[..., Any])

if sys.version_info >= (3, 0):
    basestring = str

# with a console the child shares it and gets Ctrl-C, without one it would open its own window
NOWINDOW = 0
if sys.platform == "win32":
    import ctypes
    if not ctypes.windll.kernel32.GetConsoleWindow():
        NOWINDOW = 0x08000000  # subprocess.CREATE_NO_WINDOW, without importing subprocess yet

FRAME_WIDTHS = {
    8: 1,
    16: 2,
    32: 4,
}
ARRAY_TYPES = {
    8: "b",
    16: "h",
    32: "i",
}
ARRAY_RANGES = {
    8: (-0x80, 0x7f),
    16: (-0x8000, 0x7fff),
    32: (-0x80000000, 0x7fffffff),
}


def get_frame_width(bit_depth: int) -> int:
    return FRAME_WIDTHS[bit_depth]


def get_array_type(bit_depth: int, signed: bool = True) -> str:
    t = ARRAY_TYPES[bit_depth]
    if not signed:
        t = t.upper()
    return t


def get_min_max_value(bit_depth: int) -> Tuple[int, int]:
    return ARRAY_RANGES[bit_depth]


def _fd_or_path_or_tempfile(fd, mode='w+b', tempfile=True):
    close_fd = False
    if fd is None and tempfile:
        from tempfile import TemporaryFile  # the argument tempfile hides the module
        fd = TemporaryFile(mode=mode)
        close_fd = True

    if isinstance(fd, basestring):
        fd = open(fd, mode=mode)
        close_fd = True

    try:
        if isinstance(fd, os.PathLike):
            fd = open(fd, mode=mode)
            close_fd = True
    except AttributeError:
        # module os has no attribute PathLike, so we're on python < 3.6.
        # The protocol we're trying to support doesn't exist, so just pass.
        pass

    return fd, close_fd


def db_to_float(db: float, using_amplitude: bool = True) -> float:
    """
    Converts the input db to a float, which represents the equivalent
    ratio in power.
    """
    db = float(db)
    if using_amplitude:
        return 10 ** (db / 20)
    else:  # using power
        return 10 ** (db / 10)


def ratio_to_db(ratio: float, val2: Optional[float] = None, using_amplitude: bool = True) -> float:
    """
    Converts the input float to db, which represents the equivalent
    to the ratio in power represented by the multiplier passed in.
    """
    ratio = float(ratio)

    # accept 2 values and use the ratio of val1 to val2
    if val2 is not None:
        ratio = ratio / val2

    # special case for multiply-by-zero (convert to silence)
    if ratio == 0:
        return -float('inf')

    if using_amplitude:
        return 20 * log(ratio, 10)
    else:  # using power
        return 10 * log(ratio, 10)


@overload
def register_pydub_effect(fn: str, name: None = None) -> Callable[[_F], _F]: ...


@overload
def register_pydub_effect(fn: _F, name: Optional[str] = None) -> _F: ...


def register_pydub_effect(fn: Any, name: Optional[str] = None) -> Any:
    """
    decorator for adding pydub effects to the AudioSegment objects.
    example use:
        @register_pydub_effect
        def normalize(audio_segment):
            ...
    or you can specify a name:
        @register_pydub_effect("normalize")
        def normalize_audio_segment(audio_segment):
            ...
    """
    if isinstance(fn, basestring):
        name = fn
        return lambda fn: register_pydub_effect(fn, name)

    if name is None:
        name = fn.__name__

    from .audio_segment import AudioSegment
    setattr(AudioSegment, name, fn)
    return fn


def overrides(seg, *names):
    """True when seg is not a plain pydub2 AudioSegment as far as these names go, so pydub's own calls have to be made"""
    from .audio_segment import AudioSegment
    cls = type(seg)
    return not isinstance(seg, AudioSegment) or any(getattr(cls, n) is not getattr(AudioSegment, n) for n in names)


def make_chunks(audio_segment: _S, chunk_length: float) -> List[_S]:
    """
    Breaks an AudioSegment into chunks that are <chunk_length> milliseconds
    long.
    if chunk_length is 50 then you'll get a list of 50 millisecond long audio
    segments back (except the last one, which can be shorter)
    """
    number_of_chunks = ceil(len(audio_segment) / float(chunk_length))
    return [audio_segment[i * chunk_length:(i + 1) * chunk_length]
            for i in range(int(number_of_chunks))]


def which(program: str) -> Optional[str]:
    """
    Mimics behavior of UNIX which command. The current directory is not searched.
    """
    program = os.fspath(program)
    # Add .exe program extension for windows support, a batch file that starts ffmpeg has its own
    if os.name == "nt" and not program.lower().endswith((".exe", ".cmd", ".bat")):
        program += ".exe"

    # a name with a directory in it is an explicit choice
    if os.path.dirname(program):
        envdir_list = [""]
    else:
        envdir_list = [d for d in os.environ.get("PATH", os.defpath).split(os.pathsep) if d]

    for envdir in envdir_list:
        program_path = os.path.join(envdir, program)
        if os.path.isfile(program_path) and os.access(program_path, os.X_OK):
            return program_path
    return None


def extra_ffmpeg():
    # the binary of pip install "pydub2[ffmpeg]", looked at only when nothing is on PATH
    # imageio_ffmpeg.get_ffmpeg_exe would run a bare ffmpeg from the current folder on windows
    try:
        import imageio_ffmpeg
    except ImportError:
        return None
    exe = os.environ.get("IMAGEIO_FFMPEG_EXE")
    if not exe:
        import glob
        found = glob.glob(os.path.join(os.path.dirname(imageio_ffmpeg.__file__), "binaries", "ffmpeg-*"))
        exe = found[0] if found else None
    return which(exe) if exe and os.path.isabs(exe) else None


def check_rate(rate, what):
    # the core takes a 32 bit signed frame rate
    if isinstance(rate, numbers.Real):
        if rate >= 2 ** 31:
            raise RuntimeError("cant %s: the frame rate %s is too high" % (what, rate))
        # a rate like 44100.0 is fine for the core
        if float(rate).is_integer():
            return int(rate)
    return rate


def limits():
    # read once per load, so another thread that changes them cant cut a load short
    out = []
    for name, top in (("max_duration", 2 ** 31), ("max_bytes", 2 ** 62), ("max_file_size", 2 ** 62)):
        v = getattr(pydub2, name)
        if v is not None and not (isinstance(v, numbers.Real) and v >= 0):
            raise ValueError("pydub2.%s has to be None or a number, 0 or more, not %r" % (name, v))
        # more than ffmpeg or an index can take, like inf, is no limit
        out.append(None if v is None or v >= top else v)
    return tuple(out)


def check_duration(frames, rate, fw=None, lim=None):
    max_duration, max_bytes = (lim or limits())[:2]
    if max_duration is not None and frames > max_duration * rate:
        raise tagged(CouldntDecodeError("this file is longer than max_duration"), reason="too_long")
    if max_bytes is not None and fw is not None and frames * fw > max_bytes:
        raise tagged(CouldntDecodeError("this file is larger than max_bytes"), reason="too_big")


def frame_cap(rate, fw, lim):
    # one frame past the limits, so a file over them is seen and not just cut, -1 for no limit
    max_duration, max_bytes = lim[:2]
    n = inf
    if max_duration is not None:
        n = max_duration * rate
    if max_bytes is not None:
        n = min(n, max_bytes // fw)
    return -1 if n >= 2 ** 62 else int(n) + 1


def check_size(size, lim):
    if lim[2] is not None and size > lim[2]:
        raise tagged(CouldntDecodeError("this file is larger than max_file_size"), reason="too_big")


def file_size(f, start=None):
    # what is left to read from start, from the current position when it is None, and None for a pipe or a socket
    try:
        at = f.tell()
        try:
            return f.seek(0, 2) - (at if start is None else start)
        finally:
            f.seek(at)
    except (AttributeError, OSError, ValueError):
        return None


def read_file(f, lim, none_error=False):
    # a file can grow after its size was read, so with a limit the read stops one byte past it either way
    if lim[2] is None:
        # a non-blocking file gives None for no data, pydub then hands ffmpeg nothing
        return bytes(f.read() or b"")
    check_size(file_size(f) or 0, lim)
    return read_upto(f, lim, none_error=none_error)


def read_upto(f, lim, n=-1, none_error=False, keep_none=False):
    # read(n) sets aside n bytes first, so a cap far past the file is read in pieces
    if lim[2] is not None:
        top = int(lim[2]) + 1
        n = top if n < 0 else min(n, top)
    parts = []
    while n > 0:
        part = f.read(min(n, 1 << 24))
        if part is None and keep_none and not parts:
            # pydub keeps a None from its single read, and fails only when it is used
            return None
        if part is None and none_error and not parts:
            # what len() says of it in pydub
            raise TypeError("object of type 'NoneType' has no len()")
        if not part:
            break
        parts.append(part)
        n -= len(part)
    data = b"".join(parts)
    check_size(len(data), lim)
    return data


def read_capped(d, n, lim=None):
    # a header can lie about the length, so read one frame past the limits and look
    lim = lim or limits()
    fw = d.channels * d.width
    if n < 0 and d.exact:
        check_duration(d.frames, d.rate, fw, lim)
    cap = frame_cap(d.rate, fw, lim)
    if cap >= 0:
        n = cap if n < 0 else min(n, cap)
    try:
        pcm = d.read(n)
    except MemoryError:
        raise MemoryError("not enough memory for the whole file, AudioSegment.stream reads it a piece at a time") from None
    check_duration(len(pcm) // fw, d.rate, fw, lim)
    return pcm


def timeout():
    t = pydub2.ffmpeg_timeout
    if t is not None and not (isinstance(t, numbers.Real) and t > 0):
        raise ValueError("pydub2.ffmpeg_timeout has to be None or a number more than 0, not %r" % (t,))
    return t


# what only the process that opened it may write to, like the input of an ffmpeg that runs
_own_files: weakref.WeakSet[Any] = weakref.WeakSet()
# held while an ffmpeg starts, a process forked in the middle of that would have pipes that nothing knows of yet
_starting = threading.RLock()


def _start(command, **kwargs):
    with _starting:
        p = subprocess.Popen(command, **kwargs)
        if getattr(p, "stdin", None):  # the Popen of a test may have none
            _own_files.add(p.stdin)
    return p


def _forked():
    _starting.release()
    # a forked process has them too, and ffmpeg waits for the end of its input until that process has let go of it as well
    null = os.open(os.devnull, os.O_RDWR)
    for f in list(_own_files):
        if not f.closed:
            os.dup2(null, f.fileno(), False)
    os.close(null)


if hasattr(os, "register_at_fork"):
    os.register_at_fork(before=_starting.acquire, after_in_parent=_starting.release, after_in_child=_forked)


def run(command, data=None, **kwargs):
    t = timeout()
    try:
        if os.name != "posix":
            return subprocess.run(command, input=data, capture_output=True, creationflags=NOWINDOW,
                                  timeout=t, **kwargs)
        # a group of its own, so a timeout or Ctrl-C also stops what a wrapper script around ffmpeg started
        with _start(command, stdin=None if data is None else subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                   **kwargs) as p:
            try:
                out, err = p.communicate(data, timeout=t)
            except BaseException:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass  # macOS says PermissionError when all in the group have ended
                raise
        return subprocess.CompletedProcess(command, p.returncode, out, err)
    except subprocess.TimeoutExpired:
        raise TimeoutError("ffmpeg took longer than ffmpeg_timeout")


# demuxers that open other files or hosts named inside the file
PLAYLISTS = {"hls", "applehttp", "dash", "concat", "imf", "sdp", "rtsp", "rtp", "lavfi", "avisynth", "vapoursynth"}


def last_line(err):
    # the last thing ffmpeg says without the [mp3 @ 0x...] in front, the address changes every run. The statistics of cache:
    # and the "Error opening output files" a newer one ends with say less than the line before them
    lines = [re.sub(r"^(\[[^\]]*\] )+", "", x.strip()) for x in err.decode("utf-8", "ignore").splitlines() if x.strip()]
    return ([x for x in lines if not re.match(r"Statistics, cache |Error opening (in|out)put files?\b", x)] or lines or ["no output"])[-1]


@lru_cache(None)
def allowed_demuxers(exe):
    # a timeout or an empty list raises and is not remembered
    p = run([exe, "-hide_banner", "-demuxers"])
    out = p.stdout.decode("utf-8", "ignore")
    # the third flag column is d for a device, those are left out
    rows = re.findall(r"^ D[ E]([ d]) *(\S+)", out.partition("\n --")[2], re.M)
    names = ",".join(n for flag, n in rows if flag != "d" and PLAYLISTS.isdisjoint(n.split(",")))
    if not names:
        # also one that does not start, like when a library it needs is missing
        raise CouldntDecodeError("cant list the demuxers of %s, pydub2 needs ffmpeg 3.3 or newer. it said: %s" % (exe, last_line(p.stderr)))
    return names


def both_demuxers(exe, prober):
    # the first load of a process needs both lists, side by side they take about 40 ms less
    def quiet():
        try:
            allowed_demuxers(prober)
        except Exception:
            pass  # the call that needs the list raises it again

    t = threading.Thread(target=quiet, daemon=True)
    t.start()
    try:
        allowed_demuxers(exe)
    finally:
        t.join()


def sniff(head):
    # from the first bytes only, None when nothing is recognised
    h = head.lstrip(b"\xef\xbb\xbf \t\r\n")
    if h.startswith((b"ffconcat", b"#EXTM3U", b"<MPD", b"<?xml")):
        return "playlist"
    if head[:4] in (b"RIFF", b"RF64") and head[8:12] == b"WAVE":
        return "wav"
    if head[:4] == b"fLaC":
        return "flac"
    if head[:4] == b"OggS":
        return "opus" if b"OpusHead" in head[:200] else "ogg"
    if head[4:8] == b"ftyp":
        return "m4a" if head[8:12] == b"M4A " else "mp4"
    if head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
        return "aiff"
    if head[:4] == b"\x30\x26\xb2\x75":
        return "wma"
    if head[:4] == b"\x1aE\xdf\xa3":
        return "webm"
    if head[:3] == b"ID3":
        return "mp3"
    if head[:1] == b"\xff" and len(head) > 1:
        if head[1] & 0xe0 == 0xe0 and head[1] & 6:
            return "mp3"
        if head[1] & 0xf6 == 0xf0:
            return "aac"


# starts that sniff does not know, only ffmpeg reads these
MAGIC = [(b"\x0b\x77", "ac3"), (b".snd", "au"), (b"caff", "caf"), (b"riff\x2e\x91\xcf\x11", "w64"), (b"wvpk", "wv"),
         (b"#!AMR", "amr"), (b"MAC ", "ape"), (b"TTA1", "tta"), (b"MPCK", "mpc"), (b"\x7f\xfe\x80\x01", "dts"),
         (b"FLV", "flv"), (b"Creative Voice File", "voc"), (b"MThd", "midi")]


def behind_id3(f, head):
    # an id3 tag can sit in front of any format
    at = 0
    while head[:3] == b"ID3" and len(head) >= 10:
        at += 10 + (head[6] << 21 | head[7] << 14 | head[8] << 7 | head[9]) + (10 if head[5] & 0x10 else 0)
        f.seek(at)
        head = f.read(4096)
    return at, head


def what(f, head):
    # the format by its first bytes, None when not known
    h = behind_id3(f, head)[1]
    if h[:4] == b"RIFF" and h[8:12] == b"AVI ":
        return "avi"
    fmt = sniff(h) or next((name for magic, name in MAGIC if h.startswith(magic)), None)
    if fmt == "mp3" and h[:1] == b"\xff":
        return {2: "mp3", 4: "mp2", 6: "mp1"}[h[1] & 6]
    if fmt == "webm" and b"webm" not in h[:64]:
        return "matroska"
    return fmt


def native_format(head):
    # the choice detect() in src/decode.cpp makes, all else goes to the mp3 decoder
    if head[:4] in (b"RIFF", b"RF64") and head[8:12] == b"WAVE":
        return "wav"
    if head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
        return "aiff"
    if head[:4] == b"fLaC":
        return "flac"
    if head[:4] == b"OggS" and len(head) > 27:
        packet = head[27 + head[26]:]
        if packet.startswith(b"OpusHead"):
            return "opus"
        if packet.startswith(b"\x01vorbis"):
            return "ogg"
    if head[:4] == b"\x1aE\xdf\xa3":
        return "webm"
    if sys.platform in ("darwin", "win32"):
        # AudioToolbox on macOS, Media Foundation on Windows
        if head[4:8] == b"ftyp":
            return "m4a"
        if head[:4] == b"caff" and sys.platform == "darwin":
            return "caf"
        if head[:1] == b"\xff" and len(head) > 1 and head[1] & 0xf6 == 0xf0:
            return "aac"
    return "mp3"


def seek_to(f, at):
    # a size from a header can point past 2 GB, where a BytesIO on 32 bit Python cannot seek. Its data ends before that
    try:
        f.seek(at)
    except OverflowError:
        f.seek(0, 2)


def chunks(f):
    # the chunks of a riff file with the start of each, a thousand at most like the decoder
    at = 12
    for _ in range(1000):
        seek_to(f, at)
        h = f.read(34)
        if len(h) < 8:
            return
        n = struct.unpack("<I", h[4:8])[0]
        yield at, h[:4], n, h[8:]
        at += 8 + n + (n & 1)


def damaged(f, head, fmt):
    # the built in decoder takes this file by its start and still failed, ffmpeg is no fix for that
    # only opus in webm is built in, ffmpeg reads the rest
    # what AudioToolbox refuses, like more than two channels, ffmpeg can still read
    if fmt is None or fmt in ("webm", "m4a", "caf", "aac") or native_format(head) != fmt:
        return False
    if fmt in ("ogg", "opus"):
        return not ogg_chained(f)
    if fmt == "aiff":
        return not aifc_for_ffmpeg(f)
    f.seek(0)
    if fmt == "mp3":
        try:
            _pydub2.Decoder(f.read())
        except RuntimeError as e:
            return "rate changes" not in str(e)
    if fmt != "wav":
        return True
    try:
        # 1 MB holds what the reader looks at
        _pydub2.Decoder(f.read(1 << 20))
    except RuntimeError as e:
        if "compressed audio" in str(e):
            return False
    for _, cid, n, data in chunks(f):
        if cid == b"fmt ":
            # an extensible wav keeps its real tag further in
            tag = data[24:26] if data[:2] == b"\xfe\xff" else data[:2]
            # pcm and float are what pydub2 reads itself
            return len(tag) < 2 or struct.unpack("<H", tag)[0] in (1, 3)
    return True


def aiff_chunks(at):
    # (id, start of the body, size) the way the built in reader and ffmpeg walk them: a pad byte after
    # every chunk but COMM, and 4 bytes in FVER whatever its size says. at(i, n) reads n bytes from i
    i = 12
    for _ in range(1000000):  # as many as the built in reader takes
        h = at(i, 8)
        if len(h) < 8:
            return
        size = struct.unpack(">I", h[4:])[0]
        yield h[:4], i + 8, size
        i += 12 if h[:4] == b"FVER" else 8 + size + (size & 1 if h[:4] != b"COMM" else 0)


def aiff_comm(at):
    # (channels, frames, bits, codec tag) of the last COMM chunk, the tag is b"" when there is none
    comm = None
    for cid, i, size in aiff_chunks(at):
        if cid == b"COMM":
            comm = at(i, 26).ljust(26, b"\0"), size
    if comm is None:
        return None
    body, size = comm
    channels, frames, bits = struct.unpack_from(">HIH", body)
    return channels, frames, bits, body[18:22] if at(8, 4) == b"AIFC" and size >= 22 else b""


def aifc_tag(f):
    # the codec tag of an aiff file object, b"" when there is none
    comm = aiff_comm(lambda i, n: (seek_to(f, i), f.read(n))[1])
    return comm[3] if comm else b""


def aifc_for_ffmpeg(f):
    # True for a file with a codec ffmpeg reads and the built in reader leaves to it, like ulaw
    tag = aifc_tag(f)
    return len(tag) == 4 and tag not in AIFF_NATIVE


FLOAT_TAGS = (b"fl32", b"FL32", b"fl64", b"FL64")
AIFF_NATIVE = (b"NONE", b"twos", b"sowt", b"fl32", b"FL32", b"fl64", b"FL64")


def ogg_chained(f):
    # a second start page means chained streams, which the built in decoder leaves to ffmpeg
    at, first = 0, True
    size = f.seek(0, 2)
    while at + 27 <= size:
        f.seek(at)
        h = f.read(27)
        if h[:4] != b"OggS":
            return False
        if h[5] & 2 and not first:
            return True
        first = False
        at += 27 + h[26] + sum(f.read(h[26]))
    return False


def needs_ffmpeg(f, head):
    # what doctor says of a file the built in decoders refused: ffmpeg reads it, and it is not just damaged
    fmt = what(f, head)
    return fmt is not None and not damaged(f, head, fmt)


def source(filepath, read_ahead_limit=-1, exe=None):
    # sniffing the start of a file is not enough, so ffmpeg is also told which demuxers it may use
    allow = ["-format_whitelist", allowed_demuxers(exe)] if exe else []
    try:
        path = fsdecode(filepath)
    except TypeError:
        filepath.seek(0)
        return ["-protocol_whitelist", "cache,pipe"] + allow + ["-read_ahead_limit", str(read_ahead_limit),
                "-i", "cache:pipe:0"], read_file(filepath, limits())
    try:
        with open(path, "rb") as f:
            head = f.read(64)
    except OSError:
        head = b""
    if sniff(head) == "playlist":
        raise tagged(CouldntDecodeError("cant decode this file: a playlist (hls, dash or concat) is refused"), "playlist", "playlist_refused")
    return ["-protocol_whitelist", "file"] + allow + ["-i", path if pydub2.strict else "file:" + path], None


# the converter of the class a call was made on, the public lookups take no arguments like pydub's
_converter = ContextVar("converter", default=None)


@contextmanager
def _using(converter):
    token = _converter.set(converter)
    try:
        yield
    finally:
        _converter.reset(token)


def _current():
    from .audio_segment import AudioSegment
    from ._ffmpeg import name_of
    return name_of(_converter.get() or AudioSegment.converter)


def _first(names):
    for name in names:
        path = which(name)
        if path:
            return path
    # a private ffmpeg usually has its ffprobe and ffplay beside it
    folder = os.path.dirname(_current())
    for name in names:
        path = folder and which(os.path.join(folder, name))
        if path:
            return path


def get_encoder_name() -> str:
    """
    Return enconder default application for system, either avconv or ffmpeg
    """
    path = _first(("ffmpeg", "avconv")) or extra_ffmpeg()
    if path:
        return path
    else:
        # should raise exception
        warn("Couldn't find ffmpeg or avconv - defaulting to ffmpeg, but may not work", RuntimeWarning)
        return "ffmpeg"


def get_player_name() -> str:
    """
    Return player default application for system, either avplay or ffplay
    """
    path = _first(("ffplay", "avplay"))
    if path:
        return path
    else:
        # should raise exception
        warn("Couldn't find ffplay or avplay - defaulting to ffplay, but may not work", RuntimeWarning)
        return "ffplay"


def get_prober_name() -> str:
    """
    Return probe application, either avprobe or ffprobe
    """
    return _first(("ffprobe", "avprobe")) or "ffprobe"


def fsdecode(filename: Union[str, bytes, "os.PathLike[str]", "os.PathLike[bytes]"]) -> str:
    """Wrapper for os.fsdecode which was introduced in python 3.2 ."""

    if sys.version_info >= (3, 2):
        PathLikeTypes: Tuple[type, ...] = (basestring, bytes)
        if sys.version_info >= (3, 6):
            PathLikeTypes += (os.PathLike,)
        if isinstance(filename, PathLikeTypes):
            return os.fsdecode(filename)
    else:
        if isinstance(filename, bytes):
            return filename.decode(sys.getfilesystemencoding())
        if isinstance(filename, basestring):
            return filename

    raise TypeError("type {0} not accepted by fsdecode".format(type(filename)))


def get_extra_info(stderr: str) -> Dict[int, List[str]]:
    """
    avprobe sometimes gives more information on stderr than
    on the json output. The information has to be extracted
    from stderr of the format of:
    '    Stream #0:0: Audio: flac, 88200 Hz, stereo, s32 (24 bit)'
    or (macOS version):
    '    Stream #0:0: Audio: vorbis'
    '      44100 Hz, stereo, fltp, 320 kb/s'

    :type stderr: str
    :rtype: list of dict
    """
    extra_info = {}

    re_stream = r'^(?P<space_start> +)Stream #0[:\.](?P<stream_id>([0-9]+))(?P<content_0>.+)\n?(?! *Stream)((?P<space_end> +)(?P<content_1>.+))?'
    for i in re.finditer(re_stream, stderr, re.M):
        if i.group('space_end') is not None and len(i.group('space_start')) <= len(
                i.group('space_end')):
            content_line = ','.join([i.group('content_0'), i.group('content_1')])
        else:
            content_line = i.group('content_0')
        tokens = [x.strip() for x in re.split('[:,]', content_line) if x]
        extra_info[int(i.group('stream_id'))] = tokens
    return extra_info


def _run_prober(filepath, read_ahead_limit):
    prober = _has_prober()
    command_args = ["-v", "info", "-show_format", "-show_streams"]
    args, data = source(filepath, read_ahead_limit, prober)
    if data is not None and not os.path.basename(prober).lower().startswith("ffprobe"):
        args = ["-"]
    command = [prober, '-of', 'json'] + command_args + args
    res = run(command, data)
    output = res.stdout.decode("utf-8", 'ignore')
    stderr = res.stderr.decode("utf-8", 'ignore')

    info = json.loads(output)
    if "filename" in info.get("format", {}) and not pydub2.strict:
        # the file: prefix is ours, see source
        info["format"]["filename"] = info["format"]["filename"].removeprefix("file:")
    return info, stderr


# real files stay far under these, only a cover picture is big and that is skipped
LIMIT = 16 << 20
MAX_TAGS = 1 << 16
MAX_COVER = 64 << 20
MAX_STEPS = 1 << 14
MAX_FRAMES = 4096


def dict_set(items, idx, k, v, join=False, keep=False):
    # av_dict_set: keys match without case, the old entry is swapped out for the last one and the new goes
    # at the end, an empty value deletes. idx finds an entry by its lowercase key
    i = idx.pop(k.lower(), None)
    if i is not None:
        was = items[i]
        last = items.pop()
        if i < len(items):
            items[i] = last
            idx[last[0].lower()] = i
        if join:
            # a bytearray grows in place, v2 + b";" + v would copy it every time
            old = was[1] if isinstance(was[1], bytearray) else bytearray(was[1])
            old += b";"
            old += v
            v = old
    if v or keep:
        idx[k.lower()] = len(items)
        items.append((k, v))


def _vorbis_comments(at, end, pictures=False):
    # pictures are no tags for ffprobe, values that do not fit in LIMIT are skipped
    out, idx, room = [], {}, MAX_COVER if pictures else LIMIT
    try:
        i = 4 + struct.unpack("<I", at(0, 4))[0]
        n, = struct.unpack("<I", at(i, 4))
        i += 4
        for _ in range(min(n, MAX_TAGS)):
            size, = struct.unpack("<I", at(i, 4))
            if i + 4 + size > end:
                break
            if size <= room:
                k, eq, v = at(i + 4, size).partition(b"=")
                if pictures:
                    if k.upper() == b"METADATA_BLOCK_PICTURE":
                        room -= size
                        out.append((k, v))
                elif eq and k and v and k.upper() != b"METADATA_BLOCK_PICTURE":
                    room -= size
                    dict_set(out, idx, k, v, True)
            i += 4 + size
    except struct.error:
        pass
    return out


def _convert(items, names):
    out, idx = [], {}
    for k, v in items:
        dict_set(out, idx, names.get(k.lower(), k), v)
    return {k.decode(errors="replace"): v.decode(errors="replace") for k, v in out}


_vorbis_names = {b"albumartist": b"album_artist", b"tracknumber": b"track", b"discnumber": b"disc",
                 b"description": b"comment"}


def _flac_tags(at):
    i = 4
    for _ in range(MAX_STEPS):
        h = at(i, 4)
        if len(h) < 4:
            break
        size = int.from_bytes(h[1:], "big")
        if h[0] & 127 == 4:
            return _vorbis_comments(lambda a, n: at(i + 4 + a, n), size)
        if h[0] & 128:
            break
        i += 4 + size
    return []


def _ogg_tags(at, skip, pictures=False):
    # the second packet is the comment header, read page by page so a big cover is never held
    packet, spans, i, size = 0, [], 0, 0
    for _ in range(MAX_STEPS):
        h = at(i, 27)
        if h[:4] != b"OggS" or len(h) < 27:
            return []
        lacing = at(i + 27, h[26])
        body = i + 27 + h[26]
        i = body + sum(lacing)
        j = take = 0
        for v in lacing:
            if packet == 0:
                j += v
            elif packet == 1:
                take += v
            packet += v < 255
            if packet == 2:
                break
        if take:
            spans.append((size, body + j, take))
            size += take
        if packet == 2:
            starts = [x[0] for x in spans]

            def read(a, n):
                out, k, n = [], bisect_right(starts, a) - 1, min(n, size - a)
                while n > 0 and k < len(spans):
                    off, pos, length = spans[k]
                    part = at(pos + a - off, min(n, off + length - a))
                    if len(part) < min(n, off + length - a):
                        out.append(part)
                        break
                    out.append(part)
                    a, n, k = a + len(part), n - len(part), k + 1
                return b"".join(out)

            return _vorbis_comments(lambda a, n: read(skip + a, n), size - skip, pictures)
    return []


def _wav_chunks(at):
    i = 12
    for _ in range(MAX_STEPS):
        h = at(i, 8)
        if len(h) < 8:
            return
        size, = struct.unpack_from("<I", h, 4)
        yield h[:4], i + 8, size
        i += 8 + size + size % 2


class _Span:
    # a reader for the bytes of a file from i, up to size of them when there is a size
    def __init__(self, at, i, size=None):
        self.at, self.i, self.size, self.pos = at, i, size, 0

    def seek(self, pos):
        self.pos = pos

    def read(self, n):
        if self.size is not None:
            n = min(n, self.size - self.pos)
        b = self.at(self.i + self.pos, max(n, 0))
        self.pos += len(b)
        return b


def _id3_chunk(at, i, size, out, idx, budget, priv=True):
    # the id3 tag in a wav or aiff chunk, added to the tags found so far like ffmpeg does. wav has no size (ffmpeg
    # reads on past the chunk end), aiff reads up to the end of the chunk. budget is [bytes, frames, text] left for
    # the whole file. Gives the offset where the reading stopped
    return i + _id3_items(_Span(at, i, size), 0, out, idx, budget, priv)[0]


def _id3_fits(at, i, size):
    # ffmpeg refuses an aiff whose id3 tag is longer than its chunk, here the audio still loads and the chunk gives no tags
    h = at(i, 10)
    return h[:3] != b"ID3" or 10 + _syncsafe(h[6:10]) <= size


def _wav_tags(at, spans):
    out, idx, n, budget, upto = [], {}, 0, [LIMIT, MAX_FRAMES, LIMIT], 0
    for i, end, id3 in spans:
        if id3:
            # a tag that ran into the chunks after it has read them already
            if i >= upto:
                budget[1] = min(budget[1], MAX_TAGS - n)
                was = budget[1]
                upto = _id3_chunk(at, i, None, out, idx, budget)
                n += was - budget[1]
            continue
        body = at(i, max(min(end - i, budget[0]), 0))
        budget[0] -= len(body)
        j = 0
        while j + 8 <= len(body) and n < MAX_TAGS:
            n += 1
            size, = struct.unpack_from("<I", body, j + 4)
            dict_set(out, idx, body[j:j + 4], body[j + 8:j + 8 + size].split(b"\0")[0])
            j += 8 + size + size % 2
    return out


GENRES = (
    "Blues,Classic Rock,Country,Dance,Disco,Funk,Grunge,Hip-Hop,Jazz,Metal,New Age,Oldies,Other,Pop,R&B,"
    "Rap,Reggae,Rock,Techno,Industrial,Alternative,Ska,Death Metal,Pranks,Soundtrack,Euro-Techno,Ambient,"
    "Trip-Hop,Vocal,Jazz+Funk,Fusion,Trance,Classical,Instrumental,Acid,House,Game,Sound Clip,Gospel,"
    "Noise,AlternRock,Bass,Soul,Punk,Space,Meditative,Instrumental Pop,Instrumental Rock,Ethnic,Gothic,"
    "Darkwave,Techno-Industrial,Electronic,Pop-Folk,Eurodance,Dream,Southern Rock,Comedy,Cult,Gangsta,"
    "Top 40,Christian Rap,Pop/Funk,Jungle,Native American,Cabaret,New Wave,Psychedelic,Rave,Showtunes,"
    "Trailer,Lo-Fi,Tribal,Acid Punk,Acid Jazz,Polka,Retro,Musical,Rock & Roll,Hard Rock,Folk,Folk-Rock,"
    "National Folk,Swing,Fast Fusion,Bebop,Latin,Revival,Celtic,Bluegrass,Avantgarde,Gothic Rock,"
    "Progressive Rock,Psychedelic Rock,Symphonic Rock,Slow Rock,Big Band,Chorus,Easy Listening,Acoustic,"
    "Humour,Speech,Chanson,Opera,Chamber Music,Sonata,Symphony,Booty Bass,Primus,Porn Groove,Satire,"
    "Slow Jam,Club,Tango,Samba,Folklore,Ballad,Power Ballad,Rhythmic Soul,Freestyle,Duet,Punk Rock,"
    "Drum Solo,A Cappella,Euro-House,Dance Hall,Goa,Drum & Bass,Club-House,Hardcore Techno,Terror,Indie,"
    "BritPop,Negerpunk,Polsk Punk,Beat,Christian Gangsta Rap,Heavy Metal,Black Metal,Crossover,"
    "Contemporary Christian,Christian Rock,Merengue,Salsa,Thrash Metal,Anime,Jpop,Synthpop,Abstract,"
    "Art Rock,Baroque,Bhangra,Big Beat,Breakbeat,Chillout,Downtempo,Dub,EBM,Eclectic,Electro,"
    "Electroclash,Emo,Experimental,Garage,Global,IDM,Illbient,Industro-Goth,Jam Band,Krautrock,Leftfield,"
    "Lounge,Math Rock,New Romantic,Nu-Breakz,Post-Punk,Post-Rock,Psytrance,Shoegaze,Space Rock,Trop Rock,"
    "World Music,Neoclassical,Audiobook,Audio Theatre,Neue Deutsche Welle,Podcast,Indie Rock,G-Funk,"
    "Dubstep,Garage Rock,Psybient"
).split(",")

_id3_names = [dict(x.split(b"=") for x in t.split()) for t in (
    b"talb=album tcom=composer tcon=genre tcop=copyright tenc=encoded_by tit2=title tlan=language tpe1=artist "
    b"tpe2=album_artist tpe3=performer tpos=disc tpub=publisher trck=track tsse=encoder uslt=lyrics",
    b"tal=album tco=genre tcp=compilation tt2=title ten=encoded_by tp1=artist tp2=album_artist tp3=performer "
    b"trk=track",
    b"tcmp=compilation tdrc=date tdrl=date tden=creation_time tsoa=album-sort tsop=artist-sort tsot=title-sort "
    b"tit1=grouping")]


def _syncsafe(b):
    return sum((x & 127) << 7 * (3 - i) for i, x in enumerate(b))


def syncsafe(n):
    return bytes(n >> k & 127 for k in (21, 14, 7, 0))


def _put(items, idx, k, v):
    # like av_dict_set with DONT_OVERWRITE, the first one stays
    if k.lower() not in idx:
        idx[k.lower()] = len(items)
        items.append((k, v))


def _id3_str(d, i, enc):
    # like decode_str in ffmpeg: utf-8 bytes and the index after the end, None when ffmpeg gives up
    if enc in (0, 3):
        j = d.find(b"\0", i)
        e = len(d) if j < 0 else j
        s = d[i:e]
        return (s.decode("latin-1").encode() if enc == 0 else s), min(e + 1, len(d))
    if enc not in (1, 2):
        return b"", i
    codec = "utf-16-be"
    if enc == 1:
        # ffmpeg 8.1 takes an empty string with no bom, 7 and 8.0 give up
        if d[i:i + 2] == b"\0\0":
            return b"", min(i + 2, len(d))
        if d[i:i + 2] not in (b"\xff\xfe", b"\xfe\xff"):
            return None, i + 2
        codec = "utf-16-le" if d[i] == 255 else codec
        i += 2
    j = d.find(b"\0\0", i)
    while j >= 0 and (j - i) % 2:
        j = d.find(b"\0\0", j + 1)
    e = len(d) if j < 0 else j
    s = d[i:e - (e - i) % 2]
    try:
        s.decode(codec)
    except UnicodeDecodeError as x:
        s = s[:x.start]
    return s.decode(codec).encode(), min(e + 2, len(d))


def _id3_skip(d, i, enc):
    # the index after the text at i, two bytes a letter in utf-16
    while enc in (1, 2):
        if i + 1 >= len(d):
            return len(d)
        if d[i:i + 2] == b"\0\0":
            return i + 2
        i += 2
    j = d.find(b"\0", i)
    return len(d) if j < 0 else j + 1


def _charge(budget, *texts):
    # the text that comes out of the frames counts against the budget, a value that does not fit is skipped
    n = sum(map(len, texts))
    if n > budget[2]:
        return False
    budget[2] -= n
    return True


def _id3_frame(tag, d, items, idx, priv, budget):
    # decoding can double the size of a text, so a frame over half of what is left is skipped before it is decoded
    if tag != b"PRIV" and len(d) * 2 > budget[2]:
        return
    if tag[:1] == b"T":
        s, i = _id3_str(d, 1, d[0])
        if s is None:
            return
        key = tag.split(b"\0")[0]
        g = re.match(rb"\(?\s*\+?0*(\d{1,6})", s)
        if key in (b"TCON", b"TCO") and g and int(g[1]) < 192:
            s = GENRES[int(g[1])].encode()
        elif key in (b"TXXX", b"TXX"):
            key = s
            s, i = _id3_str(d, i, d[0])
            if s is None:
                return
        elif not s:
            return
        if _charge(budget, key, s):
            _put(items, idx, key, s)
    elif tag in (b"COM", b"COMM", b"USLT") and len(d) > 3:
        k, i = _id3_str(d, 4, d[0])
        v, i = _id3_str(d, i, d[0]) if k is not None else (None, i)
        if v is None or not _charge(budget, k, v):
            return
        if tag == b"USLT":
            dict_set(items, idx, b"lyrics-" + (k + b"-" if k else b"") + d[1:4].split(b"\0")[0], v, keep=True)
        else:
            _put(items, idx, k or b"comment", v)
    elif tag == b"PRIV":
        k, i = _id3_str(d, 0, 0)
        # unicode_escape writes \n, \t and \\ where ffmpeg writes \x0a, \x09 and \x5c. It can make the text four
        # times as long, so it goes a piece at a time and stops when the text does not fit
        parts, room = [], budget[2] - len(k) - 12
        for j in range(i, len(d), 65536):
            v = d[j:j + 65536].decode("latin-1").encode("unicode_escape")
            for a, b in ((b"\\\\", b"\\x5c"), (b"\\n", b"\\x0a"), (b"\\r", b"\\x0d"), (b"\\t", b"\\x09")):
                v = v.replace(a, b)
            room -= len(v)
            if room < 0:
                return
            parts.append(v)
        v = b"".join(parts)
        if _charge(budget, k, v):
            priv.append((b"id3v2_priv." + k, v))


def _is_tag(b):
    return re.fullmatch(rb"[A-Z0-9]{4}|\0{4}", b) is not None


def _inflate(d, dlen):
    # the data and what it cost, a stream that fails or stops short still costs what it inflated (all of dlen on an error)
    if not d or dlen <= 0 or dlen // 32768 > len(d):
        return b"", 0
    z = zlib.decompressobj()
    try:
        out = z.decompress(d, dlen)
    except zlib.error:
        return b"", dlen
    return (out if z.eof else b""), len(out)


def _id3v2_frames(f, end, budget, whole=False):
    # (frame id, data) of the frames of all id3v2 tags at the start, one tag after the other like ffmpeg does
    # a frame it cant use gets empty data, so it still counts for the cap
    # whole undoes the unsynchronisation of 2.2 and 2.3 before the frames are cut, as the standard has it and ffmpeg does not
    pos = 0
    for _ in range(MAX_STEPS):
        end[0] = pos
        f.seek(pos)
        h = f.read(10)
        if len(h) < 10 or h[:3] != b"ID3" or 255 in h[3:5] or any(x & 128 for x in h[6:10]):
            return
        ver, flags = h[3], h[5]
        size = _syncsafe(h[6:10])
        pos += 10 + size
        b = f.read(min(size, budget[0]))
        budget[0] -= len(b)
        if whole and ver < 4 and flags & 128:
            b, flags = b.replace(b"\xff\x00", b"\xff"), flags & 127
        w, i = (6, 0) if ver == 2 else (10, 0)
        if ver not in (2, 3, 4) or ver == 2 and flags & 64:
            continue
        if ver > 2 and flags & 64:
            i = _syncsafe(b[:4]) + (4 if ver == 3 else 0)
            if i > len(b) or ver == 4 and i < 4:
                continue
        if ver == 4 and flags & 16:
            pos += 10
        while len(b) - i >= w:
            if ver == 2:
                tag, n, fl = b[i:i + 3], int.from_bytes(b[i + 3:i + 6], "big"), 0
            else:
                tag, n, fl = b[i:i + 4], int.from_bytes(b[i + 4:i + 8], "big"), int.from_bytes(b[i + 8:i + 10], "big")
                if ver == 4 and n > 127:
                    s = _syncsafe(b[i + 4:i + 8])
                    if n >= len(b) - i or _is_tag(b[i + 10 + s:i + 14 + s]):
                        n = s
                    elif not _is_tag(b[i + 10 + n:i + 14 + n]):
                        break
            if n > 1 << 28 or i + w + n > len(b):
                break
            d = b[i + w:i + w + n]
            i += w + n
            dlen = n
            if n and fl & 1:
                if n < 4:
                    break
                dlen, d = int.from_bytes(d[:4], "big"), d[4:]
            if fl & 4:
                d = b""
            elif n and not tag[0]:
                break
            else:
                if fl & 2 or flags & 128:
                    d = d.replace(b"\xff\x00", b"\xff")
                if fl & 8:
                    d, cost = _inflate(d, min(dlen, budget[0]))
                    budget[0] -= cost
            yield tag, d


def _id3v1(f, size):
    if size <= 128:
        return []
    f.seek(size - 128)
    b = f.read(128)
    if b[:3] != b"TAG":
        return []
    out = []
    for k, i, n in ((b"title", 3, 30), (b"artist", 33, 30), (b"album", 63, 30), (b"date", 93, 4), (b"comment", 97, 30)):
        s = b[i:i + n].split(b"\0")[0].rstrip(b" ")
        if s:
            out.append((k, s))
    if b[125] == 0 and b[126]:
        out.append((b"track", b"%d" % b[126]))
    if b[127] < 192:
        out.append((b"genre", GENRES[b[127]].encode()))
    return out


def _date_part(items, idx, *keys):
    for k in keys:
        i = idx.get(k.lower())
        if i is not None and items[i][0] == k and len(items[i][1]) == 4 and items[i][1].isdigit():
            v = items[i][1]
            for k in keys:
                dict_set(items, idx, k, b"")
            return v


def _xing_encoder(f, start):
    # ffmpeg only trusts the encoder name in the Xing or Info frame when the crc at its end is right
    f.seek(start)
    b = f.read(200)
    if len(b) < 4 or b[0] != 255 or b[1] & 0xe0 != 0xe0:
        return None
    version, layer, bitrate, rate = b[1] >> 3 & 3, b[1] >> 1 & 3, b[2] >> 4, b[2] >> 2 & 3
    if version == 1 or layer != 1 or bitrate == 15 or rate == 3:
        return None
    off = 4 + (32, 17, 17, 9)[2 * (version != 3) + (b[3] >> 6 == 3)]
    if b[off:off + 4] not in (b"Xing", b"Info"):
        return None
    flags = int.from_bytes(b[off + 4:off + 8], "big")
    p = off + 8 + 4 * (flags & 1) + 4 * (flags >> 1 & 1) + 100 * (flags >> 2 & 1) + 4 * (flags >> 3 & 1)
    crc = 0
    for x in b[:p + 34]:
        crc ^= x
        for _ in range(8):
            crc = (crc >> 1) ^ (0xA001 if crc & 1 else 0)
    if len(b) >= p + 36 and crc == int.from_bytes(b[p + 34:p + 36], "big"):
        return b[p:p + 9].split(b"\0")[0].decode(errors="replace")


def _mp3_tags(f, size):
    items, idx = [], {}
    end = _id3_items(f, size, items, idx)
    return {k.decode(errors="replace"): v.decode(errors="replace") for k, v in items}, _xing_encoder(f, end[0])


def _id3_items(f, size, out, idx, budget=None, keep_priv=True):
    # adds the tags of f to out and idx. Where there is a key already a new tag leaves it, only the renamed ones
    # (TIT2 and so on) replace it. budget is [bytes, frames, text] and is used up by what is read. Gives [end]
    budget = budget or [LIMIT, MAX_FRAMES, LIMIT]
    items, nidx, priv, end, renamed = [], {}, [], [0], set()
    frames = _id3v2_frames(f, end, budget)
    while budget[1] > 0:
        got = next(frames, None)
        if got is None:
            break
        budget[1] -= 1
        if got[1]:
            _id3_frame(got[0], got[1], items, nidx, priv, budget)
    for names in _id3_names:
        new, nidx = [], {}
        for k, v in items:
            name = names.get(k.lower())
            if name:
                renamed.add(name)
            dict_set(new, nidx, name or k, v, keep=True)
        items = new
    date = _date_part(items, nidx, b"TYER", b"TYE")
    if date:
        day = _date_part(items, nidx, b"TDAT", b"TDA")
        if day:
            date += b"-" + day[2:] + b"-" + day[:2]
            hm = _date_part(items, nidx, b"TIME", b"TIM")
            if hm:
                date += b" " + hm[:2] + b":" + hm[2:]
        dict_set(items, nidx, b"date", date)
        renamed.add(b"date")
    if not items:
        for k, v in _id3v1(f, size):
            _put(items, nidx, k, v)
    if not out:
        out[:], items = items, []
        idx.clear()
        idx.update(nidx)
    for k, v in items:
        if k.lower() in renamed:
            dict_set(out, idx, k, v, keep=True)
        else:
            _put(out, idx, k, v)
    for k, v in priv if keep_priv else ():
        _put(out, idx, k, v)
    return end


AIFF_TAGS = {b"NAME": "title", b"AUTH": "author", b"(c) ": "copyright", b"ANNO": "comment"}


def _aiff_info(at):
    # codec, sample format, bits, raw bits, codec tag, frames in COMM and text chunks of a file the built in reader took
    comm = aiff_comm(at)
    out, idx, budget = [], {}, [LIMIT, MAX_FRAMES, LIMIT]
    for cid, i, size in aiff_chunks(at):
        if cid in AIFF_TAGS:
            dict_set(out, idx, AIFF_TAGS[cid].encode(), at(i, min(size, 65536)).split(b"\0")[0], keep=True)
        elif cid == b"ID3 " and _id3_fits(at, i, size):
            _id3_chunk(at, i, size, out, idx, budget, False)
    tags = {k.decode(errors="replace"): v.decode(errors="replace") for k, v in out}
    _, frames, bits, sub = comm
    tag = sub.decode("latin-1") if sub in AIFF_NATIVE else None
    if sub == b"sowt":
        return "pcm_s16le", "s16", "16", "N/A", tag, frames, tags
    if sub in (b"fl32", b"FL32"):
        return "pcm_f32be", "flt", "32", "N/A", tag, frames, tags
    if sub in (b"fl64", b"FL64"):
        return "pcm_f64be", "dbl", "64", "N/A", tag, frames, tags
    if bits <= 8:
        return "pcm_s8", "u8", "8", "N/A", tag, frames, tags
    if bits <= 16:
        return "pcm_s16be", "s16", "16", "N/A", tag, frames, tags
    n = 24 if bits <= 24 else 32
    return "pcm_s%dbe" % n, "s32", str(n), str(n), tag, frames, tags


def _native_info(f, source):
    f.seek(0)
    head = f.read(12)
    if head[4:8] == b"ftyp":
        info = _mp4_info(*_reader(f))
        # ffmpeg can name a codec that is not told apart here
        if info and "codec_name" not in info[0]:
            from . import _ffmpeg
            if _ffmpeg.find(_current()) is not None:
                return None
        return info
    if native_format(behind_id3(f, head)[1]) in ("caf", "aac"):
        # shortcut: no codec or tags from caf and aac files, ffprobe gives them
        return None
    try:
        d = _pydub2.Decoder(source)
        frames = d.frames or len(read_capped(d, -1)) // (d.channels * d.width)
    except RuntimeError:
        return None
    rate, channels = d.rate, d.channels
    f.seek(0, 2)
    size = f.tell()

    def at(i, n):
        seek_to(f, start + i)
        return f.read(n)

    start = 0
    if at(0, 3) == b"ID3":
        start = 10 + sum((x & 127) << 7 * (3 - i) for i, x in enumerate(at(6, 4)))
    raw = "N/A"
    bits = "0"
    tag = 0
    tag_name = None
    tags, in_stream, enc = {}, False, None
    head = at(0, 22)
    if head[:4] == b"FORM":
        name, fmt, bits, raw, tag_name, frames, tags = _aiff_info(at)
        tag = int.from_bytes((tag_name or "").encode(), "little")
        format_name = "aiff"
    elif head[:4] in (b"RIFF", b"RF64"):
        # an id3 tag in front of the RIFF counts too
        chunk, lists = None, [(-start, 0, True)] if start else []
        for cid, i, n in _wav_chunks(at):
            if cid == b"fmt " and chunk is None:
                chunk = at(i, 40).ljust(40, b"\0")
            elif cid == b"LIST" and at(i, 4) == b"INFO":
                lists.append((i + 4, i + n, False))
            elif cid in (b"id3 ", b"ID3 "):
                lists.append((i, i + n, True))
        if chunk is None:
            return None
        tag, _, _, _, _, bits = struct.unpack_from("<HHIIHH", chunk)
        if tag == 0xFFFE:
            tag = struct.unpack_from("<H", chunk, 24)[0]
        if tag == 3:
            name, fmt = "pcm_f%dle" % bits, "flt" if bits == 32 else "dbl"
        elif bits == 8:
            name, fmt = "pcm_u8", "u8"
        else:
            name, fmt = "pcm_s%dle" % bits, "s16" if bits == 16 else "s32"
        format_name = "wav"
        if tag == 1 and bits in (24, 32):
            raw = str(bits)
        bits = str(bits)
        tags = _convert(_wav_tags(at, lists), {
            b"iart": b"artist", b"icmt": b"comment", b"icop": b"copyright", b"icrd": b"date", b"ignr": b"genre",
            b"ilng": b"language", b"inam": b"title", b"iprd": b"album", b"iprt": b"track", b"isft": b"encoder",
            b"ismp": b"timecode", b"itch": b"encoded_by"})
    elif head[:4] == b"fLaC":
        raw = str((((head[20] & 1) << 4) | (head[21] >> 4)) + 1)
        name, fmt, format_name = "flac", "s16" if int(raw) <= 16 else "s32", "flac"
        tags = _convert(_flac_tags(at), _vorbis_names)
    elif head[:4] == b"OggS":
        name = "opus" if b"OpusHead" in at(0, 200) else "vorbis"
        fmt, format_name = "fltp", "ogg"
        tags = _convert(_ogg_tags(at, 8 if name == "opus" else 7), _vorbis_names)
        in_stream = True
    elif head[:4] == b"\x1aE\xdf\xa3":
        # shortcut: the matroska tags are not read, ffprobe gives them
        name, fmt, format_name = "opus", "fltp", "matroska,webm"
    else:
        name, fmt, format_name = "mp3", "fltp", "mp3"
        tags, enc = _mp3_tags(f, size)
    stream = {
        "index": "0", "codec_name": name, "codec_type": "audio",
        "codec_tag_string": tag_name or "[%d][0][0][0]" % tag, "codec_tag": "0x%04x" % tag,
        "sample_fmt": fmt, "sample_rate": str(rate), "channels": str(channels),
        "bits_per_sample": bits, "bits_per_raw_sample": raw,
        "duration": "%.6f" % (frames / rate),
    }
    if enc is not None:
        stream["tags"] = {"encoder": enc}
    fmt = {"nb_streams": "1", "format_name": format_name, "size": str(size)}
    if tags:
        (stream if in_stream else fmt)["tags"] = tags
    return stream, fmt


def _open(filepath):
    try:
        path = fsdecode(filepath)
    except TypeError:
        filepath.seek(0)
        data = read_file(filepath, limits())
        return BytesIO(data), data
    try:
        return open(path, "rb"), path
    except OSError:
        return None, None


def _has_prober():
    path = which(get_prober_name())
    if path is None and pydub2.strict:
        raise tagged(FileNotFoundError("%s not found, pydub2 needs it for this. strict mode needs ffmpeg" % get_prober_name()),
                     reason="needs_ffmpeg", hint="install ffmpeg and ffprobe")
    return path


def _pcm_bits(name):
    m = re.match(r"pcm_[suf](\d+)", name)
    return int(m[1]) if m else 8 if name in ("pcm_mulaw", "pcm_alaw") else 4 if name.startswith("adpcm_") else 0


def mediainfo_json(filepath: Any, read_ahead_limit: int = -1) -> Dict[str, Any]:
    """Return json dictionary with media info(codec, duration, size, bitrate...) from filepath
    """
    if _has_prober():
        info, stderr = _run_prober(filepath, read_ahead_limit)
        if not info:
            return info
        extra_info = get_extra_info(stderr)
    else:
        f, src = _open(filepath)
        if f is None:
            return {}
        with f:
            head = f.read(4096)
            native = _native_info(f, src)
        from . import _ffmpeg
        exe = _current()
        if native:
            stream, fmt = native
            fmt.pop("all_tags", None)
            for k in ("index", "channels", "bits_per_sample"):
                if k in stream:
                    stream[k] = int(stream[k])
            raw = stream.get("bits_per_raw_sample", "N/A")
            if "nb_streams" in fmt:
                fmt["nb_streams"] = 1
            info = {"streams": [{k: v for k, v in stream.items() if v != "N/A"}], "format": fmt}
            extra_info = {}
            if "sample_fmt" in stream:
                extra_info[stream["index"]] = [stream["sample_fmt"] + (" (%s bit)" % raw if raw != "N/A" else "")]
        # refused by the reader means damaged, ffprobe gives {} too, but an ID3 tag can sit in front of anything
        elif _ffmpeg.find(exe) is None and (sniff(head) in ("wav", "flac", "mp3", "ogg", "opus", "aiff") and head[:3] != b"ID3"
                                             or isinstance(src, str)
                                             and src.lower().endswith((".wav", ".flac", ".mp3", ".ogg", ".opus", ".aiff", ".aif", ".aifc"))):
            return {}
        else:
            args, data = source(filepath, exe=_ffmpeg.find(exe))
            extra_info = get_extra_info(_ffmpeg.run(exe, args, data, "this file").stderr.decode("utf-8", "ignore"))
            info = {"streams": []}
            for i, t in extra_info.items():
                if "Audio" in t[:2]:
                    name = t[t.index("Audio") + 1].split()[0]
                    info["streams"].append({"index": i, "codec_type": "audio", "codec_name": name,
                                            "bits_per_sample": _pcm_bits(name)})

    audio_streams = [x for x in info.get('streams', []) if x.get('codec_type') == 'audio']
    if len(audio_streams) == 0:
        return info

    # We just operate on the first audio stream in case there are more
    stream = audio_streams[0]

    def set_property(stream, prop, value):
        if prop not in stream or stream[prop] == 0:
            stream[prop] = value

    for token in extra_info.get(stream['index'], []):
        m = re.match(r'([su]([0-9]{1,2})p?) \(([0-9]{1,2}) bit\)$', token)
        m2 = re.match(r'([su]([0-9]{1,2})p?)( \(default\))?$', token)
        if m:
            set_property(stream, 'sample_fmt', m.group(1))
            set_property(stream, 'bits_per_sample', int(m.group(2)))
            set_property(stream, 'bits_per_raw_sample', int(m.group(3)))
        elif m2:
            set_property(stream, 'sample_fmt', m2.group(1))
            set_property(stream, 'bits_per_sample', int(m2.group(2)))
            set_property(stream, 'bits_per_raw_sample', int(m2.group(2)))
        elif re.match(r'(flt)p?( \(default\))?$', token):
            set_property(stream, 'sample_fmt', token)
            set_property(stream, 'bits_per_sample', 32)
            set_property(stream, 'bits_per_raw_sample', 32)
        elif re.match(r'(dbl)p?( \(default\))?$', token):
            set_property(stream, 'sample_fmt', token)
            set_property(stream, 'bits_per_sample', 64)
            set_property(stream, 'bits_per_raw_sample', 64)
    return info


def mediainfo(filepath: Any) -> Dict[str, Any]:
    """Return dictionary with media info(codec, duration, size, bitrate...) from filepath
    """
    if not hasattr(filepath, "read"):
        os.fsdecode(filepath)
    if not _has_prober():
        f, src = _open(filepath)
        native = None
        if f is not None:
            with f:
                native = _native_info(f, src)
        if native:
            stream, fmt = native
            tags = {**stream.pop("tags", {}), **fmt.pop("tags", {})}
            # an mp4 has tags in tracks that are not the audio one too
            tags = fmt.pop("all_tags", tags)
            return {**stream, **fmt, **({"TAG": tags} if tags else {})}
        streams = mediainfo_json(filepath).get("streams", [])
        return {k: str(v) for k, v in streams[0].items()} if streams else {}

    prober = _has_prober()
    source_args, data = source(filepath, exe=prober)
    command_args = ["-v", "quiet", "-show_format", "-show_streams"] + source_args

    command = [prober, '-of', 'old'] + command_args
    res = run(command, data)
    output = res.stdout.decode("utf-8", "ignore")

    if res.returncode != 0:
        command = [prober] + command_args
        output = run(command, data).stdout.decode("utf-8", "ignore")

    rgx = re.compile(r"(?:(?P<inner_dict>.*?):)?(?P<key>.*?)\=(?P<value>.*?)$")
    info: Dict[str, Any] = {}

    if sys.platform == 'win32':
        output = output.replace("\r", "")

    if not pydub2.strict:
        # the file: prefix is ours, see source
        output = output.replace("\nfilename=file:", "\nfilename=")

    for line in output.split("\n"):
        mobj = rgx.match(line)

        if mobj:
            inner_dict, key, value = mobj.groups()

            if inner_dict:
                try:
                    info[inner_dict]
                except KeyError:
                    info[inner_dict] = {}
                info[inner_dict][key] = value
            else:
                info[key] = value

    return info


def read_tags(filepath: Any) -> Dict[str, str]:
    """Return the tags of a file as a dict, like the "TAG" entry of mediainfo. A file without tags gives {}."""
    if not hasattr(filepath, "read"):
        os.stat(filepath)  # a missing file raises here, mediainfo would give {}
    if not _has_prober():
        # an mp4 gives its tags whatever codec it has, also with no audio in it
        f, _ = _open(filepath)
        if f is not None:
            with f:
                if f.read(8)[4:] == b"ftyp":
                    return _mp4_merged(*_mp4_tags(*_reader(f)))
    return mediainfo(filepath).get("TAG", {})


def _mp4_boxes(at, i, end):
    for _ in range(MAX_STEPS):
        # a size can send i past what a file offset holds
        h = at(i, 16) if i + 8 <= end else b""
        if len(h) < 8:
            return
        size, skip = int.from_bytes(h[:4], "big"), 8
        if size == 1:
            size, skip = int.from_bytes(h[8:16], "big"), 16
        size = size or end - i
        if size < skip:
            return
        yield h[4:8], i + skip, min(i + size, end)
        i += size


def _flac_picture(d):
    try:
        i = 8 + struct.unpack(">I", d[4:8])[0]
        i += 20 + struct.unpack(">I", d[i:i + 4])[0]
        n, = struct.unpack(">I", d[i:i + 4])
        return struct.unpack(">I", d[:4])[0], d[i + 4:i + 4 + n]
    except struct.error:
        return 0, b""


def _pictures(f, at, size):
    # (type, image) of the pictures in a file, type 3 is the front cover
    head, start = at(0, 12), 0
    if head[:3] == b"ID3" or head[:4] in (b"RIFF", b"RF64", b"FORM") or head[:1] == b"\xff":
        spans = []
        if head[:4] in (b"RIFF", b"RF64"):
            spans = [_Span(at, i, n) for cid, i, n in _wav_chunks(at) if cid in (b"id3 ", b"ID3 ")]
        elif head[:4] == b"FORM":
            spans = [_Span(at, i, n) for cid, i, n in aiff_chunks(at) if cid == b"ID3 "]
        end = [0]
        for tag in spans or [f]:
            for name, d in islice(_id3v2_frames(tag, end, [MAX_COVER], True), MAX_FRAMES):
                if name in (b"APIC", b"PIC") and len(d) > 5:
                    i = 4 if name == b"PIC" else d.find(b"\0", 1) + 1
                    if i and i < len(d):
                        yield d[i], d[_id3_skip(d, i + 1, d[0]):]
        # a flac can have an id3 tag in front
        start = end[0] if at(end[0], 4) == b"fLaC" else 0
    if at(start, 4) == b"fLaC":
        i = start + 4
        for _ in range(MAX_STEPS):
            h = at(i, 4)
            n = int.from_bytes(h[1:], "big")
            if len(h) < 4:
                return
            if h[0] & 127 == 6:
                yield _flac_picture(at(i + 4, n))
            if h[0] & 128:
                return
            i += 4 + n
    elif head[:4] == b"OggS":
        for k, v in _ogg_tags(at, 8 if b"OpusHead" in at(0, 200) else 7, True):
            try:
                yield _flac_picture(base64.b64decode(v))
            except ValueError:
                pass
    elif head[4:8] == b"ftyp":
        def find(names, i, end):
            for name, a, b in _mp4_boxes(at, i, end):
                if name == names[0]:
                    if len(names) == 1:
                        yield a, b
                    else:
                        yield from find(names[1:], a + 4 * (name == b"meta"), b)
        for a, b in find([b"moov", b"udta", b"meta", b"ilst", b"covr", b"data"], 0, size):
            yield 3, at(a + 8, min(b - a - 8, MAX_COVER) if b > a + 8 else 0)


def read_cover(filepath: Any) -> Optional[bytes]:
    """
    The cover picture of an mp3, m4a, m4b, mp4, flac, ogg, opus, wav or aiff file as the bytes of an image, or None.
    export and writer take it as cover.
    """
    if not hasattr(filepath, "read"):
        os.stat(filepath)
    f, _ = _open(filepath)
    if f is None:
        return None
    with f:
        at, size = _reader(f)
        found = [(kind, bytes(image)) for kind, image in _pictures(f, at, size) if image]
    return min(found, key=lambda x: x[0] != 3)[1] if found else None


def _reader(f):
    # at(i, n) reads n bytes from i, and the size of the file
    size = f.seek(0, 2)

    def at(i, n):
        seek_to(f, i)
        return f.read(min(n, MAX_COVER))

    return at, size


def _id3_chapters(f):
    end = [0]
    for name, d in islice(_id3v2_frames(f, end, [MAX_COVER], True), MAX_FRAMES):
        i = d.find(b"\0") + 1
        if name != b"CHAP" or not i or len(d) < i + 16:
            continue
        start, stop = struct.unpack_from(">II", d, i)
        # the frames in a chapter are laid out like those of the tag it is in, so they are read as a tag of that version
        f.seek(end[0] + 3)
        inner = b"ID3" + f.read(1) + bytes(2) + syncsafe(len(d) - i - 16) + d[i + 16:]
        texts = (_id3_str(x, 1, x[0])[0] for k, x in islice(_id3v2_frames(BytesIO(inner), [0], [len(inner)]), 100) if k == b"TIT2" and x)
        yield start, stop, (next(texts, None) or b"").decode(errors="replace")


def _mp4_box(at, names, i, end):
    # where the first box at a path of names starts and ends, (0, 0) when there is none
    for name in names:
        i, end = next(((a, b) for n, a, b in _mp4_boxes(at, i, end) if n == name), (0, 0))
    return i, end


def _mp4_clock(at, box):
    # units a second and the duration of an mvhd or mdhd box
    d = at(box[0], 32).ljust(32, b"\0")
    return struct.unpack_from(">IQ", d, 20) if d[0] else struct.unpack_from(">II", d, 12)


def _chapter_track(at, size, trak):
    # a text track, each sample is the title of a chapter and lasts as long as it
    mdia = _mp4_box(at, [b"mdia"], *trak)
    if at(_mp4_box(at, [b"hdlr"], *mdia)[0] + 8, 4) not in (b"text", b"sbtl"):
        return
    scale = _mp4_clock(at, _mp4_box(at, [b"mdhd"], *mdia))[0]
    stbl = _mp4_box(at, [b"minf", b"stbl"], *mdia)

    def rows(name, fmt, skip=8):
        a, b = _mp4_box(at, [name], *stbl)
        w = struct.calcsize(fmt)
        d = at(a + skip, min(max(b - a - skip, 0), MAX_FRAMES * w))
        return list(struct.iter_unpack(fmt, d[:len(d) // w * w]))

    def places(sizes, chunks, runs):
        i = 0
        for n, (pos,) in enumerate(chunks, 1):
            while len(runs) > 1 and runs[1][0] <= n:
                del runs[0]
            for n in sizes[i:i + runs[0][1]] if runs else ():
                yield pos, n
                pos += n
                i += 1

    one = rows(b"stsz", ">II", 4)[:1]
    sizes = [one[0][0]] * min(one[0][1], MAX_FRAMES) if one and one[0][0] else [n for n, in rows(b"stsz", ">I", 12)]
    lengths = (delta for count, delta in rows(b"stts", ">II") for _ in range(count))
    t, budget = 0, LIMIT
    for (pos, n), delta in zip(places(sizes, rows(b"stco", ">I") or rows(b"co64", ">Q"), rows(b"stsc", ">III")), lengths):
        d = at(pos, min(n, 65537)) if pos < size else b""
        d = d[2:2 + int.from_bytes(d[:2], "big")]
        budget -= len(d)
        if not scale or budget < 0:
            return
        title = d.decode("utf-16" if d[:2] in (b"\xfe\xff", b"\xff\xfe") else "utf-8", "replace").split("\0")[0]
        yield (t * 1000 + scale // 2) // scale, ((t + delta) * 1000 + scale // 2) // scale, title
        t += delta


def _mp4_chapters(at, size):
    moov = _mp4_box(at, [b"moov"], 0, size)
    traks, refs = {}, []
    for name, a, b in islice(_mp4_boxes(at, *moov), 256):
        if name == b"trak":
            d = at(_mp4_box(at, [b"tkhd"], a, b)[0], 24)
            traks[d[20:24] if d[:1] == b"\1" else d[12:16]] = a, b
            i, end = _mp4_box(at, [b"tref", b"chap"], a, b)
            d = at(i, min(end - i, 256))
            refs += [d[k:k + 4] for k in range(0, len(d), 4)]
    for ref in dict.fromkeys(refs):
        found = list(_chapter_track(at, size, traks[ref])) if ref in traks else []
        if found:
            return found
    # the list of Nero has only starts, and ffmpeg puts no more than 255 chapters in it
    i, end = _mp4_box(at, [b"udta", b"chpl"], *moov)
    d = at(i, min(end - i, LIMIT))
    count, i = (int.from_bytes(d[5:9], "big"), 9) if d[:1] > b"\0" else (int.from_bytes(d[4:5], "big"), 5)
    starts = []
    while len(starts) < min(count, MAX_FRAMES) and i + 9 <= len(d):
        title = d[i + 9:i + 9 + d[i + 8]].split(b"\0")[0].decode(errors="replace")
        starts.append(((int.from_bytes(d[i:i + 8], "big") + 5000) // 10000, title))
        i += 9 + d[i + 8]
    starts.sort(key=lambda x: x[0])
    scale, length = _mp4_clock(at, _mp4_box(at, [b"mvhd"], *moov))
    ends = [start for start, _ in starts[1:]] + [(length * 1000 + scale // 2) // scale if scale else 0]
    return [(start, max(start, end), title) for (start, title), end in zip(starts, ends)]


def read_chapters(filepath: Any) -> List[Tuple[int, int, str]]:
    """
    The chapters of an mp3, m4a, m4b or mp4 file as a list of (start_ms, end_ms, title) in order of start, [] when there
    are none. A chapter without a title has "". export and writer take the list as chapters.
    """
    if not hasattr(filepath, "read"):
        os.stat(filepath)
    f, _ = _open(filepath)
    if f is None:
        return []
    with f:
        at, size = _reader(f)
        found = _mp4_chapters(at, size) if at(4, 4) == b"ftyp" else _id3_chapters(f)
        return sorted((x for x in found if x[0] <= x[1]), key=lambda x: x[0])


# the names ffprobe gives the atoms of an mp4 file
_MP4_NAMES = {k.encode("latin-1"): v.encode() for k, v in (x.split("=") for x in (
    "©nam=title ©ART=artist ©aut=artist aART=album_artist ©alb=album ©wrt=composer ©com=composer ©gen=genre gnre=genre "
    "©day=date trkn=track disk=disc ©cmt=comment ©inf=comment desc=description ldes=synopsis cprt=copyright ©cpy=copyright "
    "©too=encoder ©enc=encoder ©swr=encoder cpil=compilation ©lyr=lyrics ©grp=grouping sonm=sort_name soar=sort_artist "
    "soal=sort_album soaa=sort_album_artist soco=sort_composer sosn=sort_show tvsh=show tven=episode_id tvnn=network "
    "tvsn=season_number tves=episode_sort stik=media_type pgap=gapless_playback pcst=podcast hdvd=hd_video keyw=keywords "
    "catg=category egid=episode_uid rtng=rating akID=account_type apID=account_id purd=purchase_date ©xyz=location "
    "name=name ©PRD=producer ©prd=producer ©prf=performers ©dir=director ©dis=disclaimer ©ed1=edit_date ©fmt=original_format "
    "©hst=host_computer ©mak=make manu=make ©mod=model modl=model ©ope=original_artist ©req=playback_requirements "
    "©src=original_source ©st3=subtitle ©trk=track ©url=URL ©wrn=warning ©chp=chapter FIRM=firmware HMMT=hilights "
    "@PRM=premiere_version @PRQ=quicktime_version XMP_=xmp").split())}

def _mp4_lang(code):
    # shortcut: of the numbers QuickTime had before the iso codes only English, which Apple still writes. Old mov files
    # can have the others
    if not code:
        return "eng"
    return "".join(chr(0x60 + (code >> n & 31)) for n in (10, 5, 0)) if code >= 0x400 and code != 0x7fff else ""


def _mp4_value(atom, kind, d):
    # the text ffprobe shows for the data of an atom, None when it shows nothing
    if atom in (b"trkn", b"disk"):
        # a number that is cut off counts as none
        n, total = struct.unpack(">2xhh", (d[:4] if len(d) < 6 else d[:6]).ljust(6, b"\0"))
        return b"%d/%d" % (n, total) if total else b"%d" % n
    if atom == b"gnre":
        return GENRES[d[1] - 1].encode() if len(d) > 1 and 0 < d[1] < 192 else None
    if atom in (b"cpil", b"stik", b"pgap", b"pcst", b"hdvd", b"rtng", b"akID", b"egid"):
        return b"%d" % (d[0] if d else 0)
    if atom in (b"tves", b"tvsn"):
        return b"%d" % (d[3] if len(d) > 3 else 0)
    if kind in (0, 3):
        # ffmpeg writes some of these characters as broken utf-8, here they come out right
        return d.split(b"\0")[0].decode("mac_roman").encode()
    if kind in (1, 4):
        return d.split(b"\0")[0]
    if kind in (21, 22) and 0 < len(d) < 5:
        return b"%d" % int.from_bytes(d, "big", signed=kind == 21)
    if kind == 23 and len(d) >= 4:
        return b"%f" % struct.unpack(">f", d[:4])


def _mp4_meta(at, take, i, end, tags):
    keys, mdta = [], False
    # QuickTime has no version and flags here
    for name, a, b in _mp4_boxes(at, i if at(i + 4, 4) == b"hdlr" else i + 4, end):
        if name == b"hdlr":
            mdta = at(a + 8, 4) == b"mdta"
        elif name == b"keys" and mdta:
            # short, a name is looked at again for every item that uses it
            keys = [take(x, min(y - x, 1024)) for _, x, y in _mp4_boxes(at, a + 8, b)]
        elif name == b"ilst":
            for atom, x, y in _mp4_boxes(at, a, b):
                n = int.from_bytes(atom, "big")
                key = keys[n - 1] if 0 < n <= len(keys) else _MP4_NAMES.get(atom)
                if atom == b"----":
                    # a free form atom of iTunes, a later one with the same name replaces it
                    part = {}
                    for kind, p, q in _mp4_boxes(at, x, y):
                        skip = 8 if kind == b"data" else 4
                        if kind in (b"mean", b"name", b"data") and kind not in part and q - p >= skip:
                            part[kind] = take(p + skip, q - p - skip).split(b"\0")[0]
                    if len(part) == 3:
                        dict_set(*tags, part[b"name"], part[b"data"], keep=True)
                elif key is not None:
                    for kind, p, q in _mp4_boxes(at, x, y):
                        if kind == b"data" and q - p >= 8:
                            value = _mp4_value(atom, int.from_bytes(at(p, 4), "big"), take(p + 8, q - p - 8))
                            if value is not None:
                                # ffmpeg joins the values of one name
                                dict_set(*tags, key, value, join=True, keep=True)


def _mp4_udta(at, take, i, end, tags):
    for atom, a, b in _mp4_boxes(at, i, end):
        if atom == b"meta":
            _mp4_meta(at, take, a, b, tags)
        elif atom in _MP4_NAMES:
            # QuickTime: length, language and text, or the text alone
            n, code = struct.unpack(">HH", at(a, 4).ljust(4, b"\0"))
            headed = b - a > 4 and n <= b - a - 4
            if not headed:
                n, code = b - a, 0
            value = _mp4_value(atom, 0 if code < 0x400 or code == 0x7fff else 1, take(a + 4 * headed, n))
            if value is None:
                continue
            dict_set(*tags, _MP4_NAMES[atom], value, join=True, keep=True)
            lang = _mp4_lang(code)
            if headed and lang and lang != "und":
                dict_set(*tags, _MP4_NAMES[atom] + b"-" + lang.encode(), value, join=True, keep=True)


def _mp4_time(d, tags):
    # the creation time of an mvhd or mdhd box, from 1904 or, in some files, from 1970
    t = int.from_bytes(d[4:12] if d[:1] == b"\1" else d[4:8], "big")
    if t:
        t -= 2082844800 if t >= 2082844800 else 0
        if t < 253402300800:
            days, t = divmod(t, 86400)
            date = datetime.date(1970, 1, 1) + datetime.timedelta(days)
            text = "%sT%02d:%02d:%02d.000000Z" % (date.isoformat(), t // 3600, t // 60 % 60, t % 60)
            dict_set(*tags, b"creation_time", text.encode())


def _mp4_trak(at, take, i, end, qt):
    # the tags ffprobe shows for one stream
    tags: Tuple[list, dict] = ([], {})

    def handler(a, b):
        name = take(a + 24, min(b - a - 24, 1024)) if b - a > 24 else b""
        if name[:1] > b"\0" and b"handler_name" not in tags[1]:
            # a QuickTime name can have its length in front
            name = name[1 if qt and name[0] == len(name) - 1 else 0:]
            dict_set(*tags, b"handler_name", name.split(b"\0")[0], keep=True)

    for name, a, b in _mp4_boxes(at, i, end):
        if name == b"udta":
            _mp4_udta(at, take, a, b, tags)
        if name != b"mdia":
            continue
        for name, x, y in _mp4_boxes(at, a, b):
            if name == b"mdhd":
                d = at(x, 34)
                _mp4_time(d, tags)
                lang = _mp4_lang(int.from_bytes(d[32:34] if d[:1] == b"\1" else d[20:22], "big"))
                if lang:
                    dict_set(*tags, b"language", lang.encode())
            elif name == b"hdlr":
                handler(x, y)
            elif name == b"minf":
                for name, p, q in _mp4_boxes(at, x, y):
                    if name == b"hdlr":
                        handler(p, q)
    return tags[0]


def _mp4_tags(at, size):
    # the tags of the file and of each track as ffprobe has them, and where the tracks are
    budget = [LIMIT]

    def take(i, n):
        # all text read comes out of one budget
        d = at(i, max(min(n, budget[0]), 0))
        budget[0] -= len(d)
        return d

    tags: Tuple[list, dict] = ([], {})
    traks, qt, movie = [], False, False
    for name, a, b in _mp4_boxes(at, 0, size):
        if name == b"ftyp" and b - a >= 8:
            d = take(a, min(b - a, 4096))
            qt = d[:4] == b"qt  "
            dict_set(*tags, b"major_brand", d[:4].split(b"\0")[0], keep=True)
            dict_set(*tags, b"minor_version", b"%d" % int.from_bytes(d[4:8], "big"))
            dict_set(*tags, b"compatible_brands", d[8:].split(b"\0")[0], keep=True)
        elif name == b"moov":
            movie = True
            for name, x, y in _mp4_boxes(at, a, b):
                if name == b"mvhd":
                    _mp4_time(at(x, 12), tags)
                elif name == b"udta":
                    _mp4_udta(at, take, x, y, tags)
                elif name == b"meta":
                    _mp4_meta(at, take, x, y, tags)
                elif name == b"trak" and len(traks) < 256:
                    traks.append(((x, y), _mp4_trak(at, take, x, y, qt)))
    # without a moov box ffprobe cant open the file and shows nothing
    return (tags[0], traks) if movie else ([], [])


def _mp4_text(items):
    return {k.decode(errors="replace"): v.decode(errors="replace") for k, v in items}


def _mp4_merged(tags, traks):
    # like the TAG entry of mediainfo: the streams one after another, then the file
    out: Dict[str, str] = {}
    for items in [t for _, t in traks] + [tags]:
        out.update(_mp4_text(items))
    return out


def _mp4_esds(d):
    # object type and AudioSpecificConfig
    i = 4
    while i + 2 <= len(d):
        tag, i = d[i], i + 1
        n = 0
        for _ in range(4):
            byte = d[i] if i < len(d) else 0
            n, i = n << 7 | byte & 127, i + 1
            if not byte & 128:
                break
        if tag == 3:
            flags = d[i + 2] if i + 2 < len(d) else 0
            i += 3 + (2 if flags & 128 else 0) + (2 if flags & 32 else 0)
            if flags & 64 and i < len(d):
                i += 1 + d[i]
        elif tag == 4 and i < len(d):
            kind = d[i]
            j = d.find(b"\x05", i + 13)
            if j != i + 13:
                return kind, b""
            j += 1
            while j < len(d) - 1 and d[j] & 128:
                j += 1
            return kind, d[j + 1:j + 1 + (d[j] if j < len(d) else 0)]
        else:
            break
    return None, b""


def _aac_fields(asc):
    # profile, rate and channels of AAC, only what SBR and PS cant change
    bits = bin(int.from_bytes(b"\1" + asc[:32], "big"))[3:]

    def get(i, n):
        return int(bits[i:i + n], 2) if i + n <= len(bits) else -1

    rates = (96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350)
    index, config = get(5, 4), get(9, 4)
    if get(0, 5) != 2 or not 0 <= index < len(rates):
        return {}
    rate, ext = rates[index], bits.find("01010110111", 16)
    # a low rate can have SBR unsaid, unless the file says it has none
    if rate <= 24000 and not (ext >= 0 and get(ext + 11, 5) == 5 and get(ext + 16, 1) == 0):
        return {}
    out = {"profile": "LC", "sample_rate": str(rate)}
    if 0 < config < 8:
        out["channels"] = str(config if config < 7 else 8)
    return out


def _mp4_stream(at, size, trak):
    # the fields of an audio track that can be told from the boxes, named as ffprobe does
    mdia = _mp4_box(at, [b"mdia"], *trak)
    stbl = _mp4_box(at, [b"minf", b"stbl"], *mdia)
    a, b = _mp4_box(at, [b"stsd"], *stbl)
    a, b = a + 8, min(b, a + 8 + int.from_bytes(at(a + 8, 4), "big"))
    e = at(a, 36).ljust(36, b"\0")
    tag = e[4:8]
    out = {"codec_type": "audio"}
    if b - a >= 36:
        out["codec_tag_string"] = tag.decode("latin-1")
        out["codec_tag"] = "0x%08x" % int.from_bytes(tag, "little")
    # the boxes in the entry come after 36, 52 or 72 bytes, QuickTime puts them in a wave box
    inner = a + {1: 52, 2: 72}.get(e[17], 36)
    wave = _mp4_box(at, [b"wave"], inner, b)
    start, stop = wave if wave[1] else (inner, b)
    if tag == b"mp4a":
        x, y = _mp4_box(at, [b"esds"], start, stop)
        kind, asc = _mp4_esds(at(x, min(y - x, 1024)))
        if kind in (0x40, 0x66, 0x67, 0x68):
            out.update(codec_name="aac", sample_fmt="fltp", bits_per_sample="0", **_aac_fields(asc))
        elif kind in (0x69, 0x6b):
            out.update(codec_name="mp3", sample_fmt="fltp", bits_per_sample="0")
    elif tag == b"alac":
        x, y = _mp4_box(at, [b"alac"], start, stop)
        d = at(x, min(y - x, 28))
        if len(d) == 28 and d[9] in (16, 20, 24, 32):
            out.update(codec_name="alac", sample_fmt="s16p" if d[9] == 16 else "s32p", bits_per_sample="0",
                       bits_per_raw_sample=str(d[9]), channels=str(d[13]), sample_rate=str(int.from_bytes(d[24:28], "big")))
    if "channels" in out and int(out["channels"]) < 3:
        out["channel_layout"] = "mono" if out["channels"] == "1" else "stereo"

    moov = _mp4_box(at, [b"moov"], 0, size)
    mdhd = _mp4_box(at, [b"mdhd"], *mdia)
    scale, length = _mp4_clock(at, mdhd)
    # the fragments of a fragmented file have the length, it is not looked for. A box that is not there is (0, 0)
    if not mdhd[1] or not scale or not length or _mp4_box(at, [b"mvex"], *moov)[1]:
        return out
    x, y = _mp4_box(at, [b"stsz"], *stbl)
    d = at(x, 12).ljust(12, b"\0")
    one, count = struct.unpack_from(">II", d, 4)
    if one:
        total = one * count
    else:
        d = at(x + 12, min(max(y - x - 12, 0), count * 4, LIMIT))
        total = sum(n for n, in struct.iter_unpack(">I", d)) if len(d) == count * 4 else 0
    if x and total:
        out["bit_rate"] = str(total * 8 * scale // length)
    x, y = _mp4_box(at, [b"edts", b"elst"], *trak)
    d = at(x, min(y - x, 32))
    if d:
        # one edit that starts in the audio is followed, what else there can be is not guessed at
        v1 = d[:1] == b"\1"
        if int.from_bytes(d[4:8], "big") != 1 or len(d) < (28 if v1 else 20):
            return out
        part, first = struct.unpack_from(">Qq" if v1 else ">Ii", d, 8)
        mvhd = _mp4_box(at, [b"mvhd"], *moov)
        movie = mvhd[1] and _mp4_clock(at, mvhd)[0]
        if not movie or not 0 <= first < length:
            return out
        length = min((part * scale + movie // 2) // movie, length - first)
    out["duration"] = "%.6f" % (length / scale)
    return out


def _mp4_info(at, size):
    # (stream, format) like _native_info gives them, None for a file without an audio track
    tags, traks = _mp4_tags(at, size)
    for index, (trak, own) in enumerate(traks):
        if at(_mp4_box(at, [b"mdia", b"hdlr"], *trak)[0] + 8, 4) != b"soun":
            continue
        stream = {"index": str(index), **_mp4_stream(at, size, trak)}
        fmt: Dict[str, Any] = {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "size": str(size)}
        seconds = float(stream.get("duration", 0)) if len(traks) == 1 else 0
        if not seconds:
            moov = _mp4_box(at, [b"moov"], 0, size)
            mvhd = _mp4_box(at, [b"mvhd"], *moov)
            scale, length = _mp4_clock(at, mvhd)
            seconds = length / scale if mvhd[1] and scale and not _mp4_box(at, [b"mvex"], *moov)[1] else 0
        if seconds:
            fmt.update(duration="%.6f" % seconds, bit_rate=str(size * 8000000 // max(round(seconds * 1000000), 1)))
        if own:
            stream["tags"] = _mp4_text(own)
        if tags:
            fmt["tags"] = _mp4_text(tags)
        merged = _mp4_merged(tags, traks)
        if merged:
            fmt["all_tags"] = merged
        return stream, fmt


def cache_codecs(function: Callable[[], Any]) -> Callable[[], Any]:
    cache: Dict[int, Any] = {}

    @wraps(function)
    def wrapper():
        try:
            return cache[0]
        except:
            cache[0] = function()
            return cache[0]

    return wrapper


def get_supported_codecs() -> Tuple[Set[str], Set[str]]:
    return _codecs(_current())


@lru_cache(None)
def _codecs(converter):
    from . import _ffmpeg
    encoder = _ffmpeg.find(converter) or which(get_encoder_name())
    if not encoder:
        return set(), set()
    command = [encoder, "-codecs"]
    try:
        res = run(command)
    except OSError:
        return set(), set()
    output = res.stdout.decode("utf-8", "ignore")
    if res.returncode != 0:
        return set(), set()

    if sys.platform == 'win32':
        output = output.replace("\r", "")


    rgx = re.compile(r"^([D.][E.][AVS.][I.][L.][S.]) (\w*) +(.*)")
    decoders = set()
    encoders = set()
    for line in output.split('\n'):
        match = rgx.match(line.strip())
        if not match:
            continue
        flags, codec, name = match.groups()

        if flags[0] == 'D':
            decoders.add(codec)

        if flags[1] == 'E':
            encoders.add(codec)

    return (decoders, encoders)


def get_supported_decoders() -> Set[str]:
    return get_supported_codecs()[0]


def get_supported_encoders() -> Set[str]:
    return get_supported_codecs()[1]


def _stereo(seg, channel):
    # through _spawn, so it works for a subclass whose __init__ only takes data and metadata
    from .audio_segment import AudioSegment
    both = AudioSegment.from_mono_audiosegments(channel[0], channel[1])
    return seg._spawn(both._data, {"channels": 2, "frame_width": both.frame_width})


def stereo_to_ms(audio_segment: _S) -> _S:
    '''
    Left-Right -> Mid-Side
    '''
    channel = audio_segment.split_to_mono()
    channel = [channel[0].overlay(channel[1]), channel[0].overlay(channel[1].invert_phase())]
    return _stereo(audio_segment, channel)


def ms_to_stereo(audio_segment: _S) -> _S:
    '''
    Mid-Side -> Left-Right
    '''
    channel = audio_segment.split_to_mono()
    channel = [channel[0].overlay(channel[1]) - 3, channel[0].overlay(channel[1].invert_phase()) - 3]
    return _stereo(audio_segment, channel)


# import * gives the names __getattr__ makes too, as in pydub
__all__ = [n for n in dir() if not n.startswith("_")] + ["Popen", "PIPE", "TemporaryFile"]
