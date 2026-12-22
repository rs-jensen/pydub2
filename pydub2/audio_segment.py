from __future__ import annotations, division

import array
import functools
import numbers
import operator
import os
import sys
import struct
from .utils import behind_id3, native_format, FLOAT_TAGS, dict_set, fsdecode, get_encoder_name, mediainfo_json, needs_ffmpeg, sniff, aifc_tag
from .logging_utils import log_conversion, log_subprocess_output
from collections import namedtuple

try:
    from StringIO import StringIO
except:
    from io import StringIO

from io import BytesIO
from typing import IO, TYPE_CHECKING, Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple, Type, TypeVar, Union, cast, overload

if TYPE_CHECKING:
    import numpy

try:
    from itertools import izip  # type: ignore[attr-defined]
except:
    izip = zip

from .utils import (
    _audioop_for,
    check_rate,
    _fd_or_path_or_tempfile,
    db_to_float,
    ratio_to_db,
    get_array_type,
    check_duration,
    check_size,
    file_size,
    frame_cap,
    limits,
    read_capped,
    read_file,
    read_upto,
)
from .exceptions import (
    TooManyMissingFrames,
    InvalidDuration,
    InvalidID3TagVersion,
    InvalidTag,
    CouldntDecodeError,
    CouldntEncodeError,
    FFmpegNeeded,
    MissingAudioParameter,
    tagged,
)
from . import _ffmpeg
from . import _mp3
from ._writer import Writer
import _pydub2
import pydub2
from ._lazy import Lazy

# imported on first use, pydub has them here
base64, subprocess, tempfile, wave = (Lazy(n) for n in ("base64", "subprocess", "tempfile", "wave"))


if sys.version_info >= (3, 0):
    basestring = str
    xrange = range
    StringIO = BytesIO


# the formats AudioToolbox reads on macOS, by what native_format says, and the format names that fit each
APPLE_FORMATS = {"m4a": ("m4a", "mp4", "m4b", "m4v", "mov", "3gp", "3g2", "ipod", "alac"), "caf": ("caf",), "aac": ("aac", "adts")}


# a subclass that has its own version of one of these builds its sums like pydub, through _spawn
_SPAWN_HOOKS = ("__new__", "__init__", "__setattr__", "_data", "_spawn")
# and with its own version of one of these it is sliced through __getitem__
_SLICE_HOOKS = ("__getitem__", "_parse_position", "frame_count", "__len__", "_piece")


def _hooked(cls, names=_SPAWN_HOOKS):
    # a subclass with its own version of one of these, so the shortcuts past it are off
    return cls is not AudioSegment and any(getattr(cls, n) is not getattr(AudioSegment, n) for n in names)


def _as_bytes(data):
    # a numpy array or an mmap, the core takes bytes only
    if isinstance(data, (basestring, bytes)):
        return data
    try:
        return bytes(memoryview(data))
    except TypeError:
        return data


# what from_file, stream and export take: a path or a binary file object
AudioFile = Union[str, bytes, "os.PathLike[str]", "os.PathLike[bytes]", IO[bytes]]
# a subclass gets its own type back from the constructors and the methods that make a new segment
_S = TypeVar("_S", bound="AudioSegment")


def _encode(data, rate, *args, **kwargs):
    # the wave module in pydub rounds the rate
    rate = round(rate)
    if rate >= 2 ** 31:
        raise tagged(CouldntEncodeError("cant write audio at a frame rate of %d, the most is %d" % (rate, 2 ** 31 - 1)),
                     args[2], "cant_encode")
    try:
        return _pydub2.encode(data, rate, *args, **kwargs)
    except RuntimeError as e:
        raise tagged(CouldntEncodeError(str(e)), args[2], "cant_encode")


def _wav_high_rate(data, rate, channels, width):
    # the core takes a 32 bit signed rate and the wave module of pydub up to 32 bit unsigned, which only 8 bit mono can use
    rate = round(rate)
    if rate >= 2 ** 32 or rate * channels * width >= 2 ** 32:
        raise tagged(CouldntEncodeError("cant write a wav at a frame rate of %d with %d channel(s) of %d byte(s), "
                                        "the header holds 32 bit numbers" % (rate, channels, width)), "wav", "cant_encode")
    if width == 1:
        data = _pydub2.bias(data, 1, 128)
    buf = BytesIO()
    w = wave.open(buf, "wb")
    w.setnchannels(channels)
    w.setsampwidth(width)
    w.setframerate(rate)
    w.setnframes(len(data) // (channels * width))
    w.writeframesraw(data)
    w.close()
    return buf.getvalue()


# the encoders ffmpeg picks for these formats when no codec is given, which the built in ones stand in for
_OWN_CODECS = {"flac": "flac", "ogg": "libvorbis", "opus": "libopus", "mp3": "libmp3lame"}


def _nothing(filename):
    # what to add to the error for a file with no bytes in it
    return ". there is nothing in it" + ("" if filename else ", or the file object is at its end and needs seek(0) first")


def _bits_per_second(bitrate, format, channels, converter):
    # None leaves the bitrate to ffmpeg, which reads more than the built in encoders do and has the last word on a bad one
    try:
        rate = _mp3.rate_of(bitrate)
        if format in ("ogg", "opus") and rate >= 2 ** 31 or format == "opus" and rate and not 500 <= rate <= 256000 * channels:
            raise ValueError("bitrate out of range")
    except (ValueError, OverflowError):
        if _ffmpeg.find(converter) is None:
            raise tagged(CouldntEncodeError("bad bitrate %r" % (bitrate,)), format, "cant_encode")
        return None
    return rate


def _vorbis_takes(rate, channels, width, bits):
    # whether libvorbis can encode this audio at this bitrate
    try:
        _encode(b"", rate, channels, width, "ogg", bits)
    except CouldntEncodeError:
        return False
    return True


def _vorbis_bitrate_text(bitrate, bits, rate, channels, width):
    # the bitrate is only to blame when libvorbis has another one for this audio, 8k to 4M in steps of a quarter
    if not any(_vorbis_takes(rate, channels, width, round(8000 * 2 ** (i / 4))) for i in range(37)):
        return None
    hint = ", did you mean '%dk'" % bits if bits < 1000 and _vorbis_takes(rate, channels, width, bits * 1000) else ""
    return "bad bitrate %r, libvorbis cant encode %d Hz with %d channel(s) at %d bit/s%s" % (
        bitrate, round(rate), channels, bits, hint)


def _vorbis_tags(tags, format):
    # what ffmpeg makes of -metadata, the muxer renames four keys
    if not isinstance(tags, dict):
        raise InvalidTag("Tags must be a dictionary.")
    out, idx = [], {}
    for k, v in tags.items():
        arg = ("%s=%s" % (k, v)).encode("utf-8", "surrogateescape")
        if b"\0" in arg:
            raise ValueError("embedded null byte")
        k, _, v = arg.partition(b"=")
        if k:
            dict_set(out, idx, k, v)
    names = {b"album_artist": b"ALBUMARTIST", b"track": b"TRACKNUMBER", b"disc": b"DISCNUMBER",
             b"comment": b"DESCRIPTION"}
    renamed, out, idx = out, [], {}
    for k, v in renamed:
        dict_set(out, idx, names.get(k.lower(), k), v)
    dict_set(out, idx, b"encoder", b"")
    # flac has it last, ogg and opus first
    return out + [(b"encoder", b"pydub2")] if format == "flac" else [(b"encoder", b"pydub2")] + out


# the target is opened only once the audio is encoded, so a failed export leaves an existing file as it was
def _write_out(out_f, *parts):
    out_f, _ = _fd_or_path_or_tempfile(out_f, 'wb+')
    out_f.seek(0)
    for part in parts:
        out_f.write(part)
    out_f.seek(0)
    return out_f


def _write_mp3(out_f, mp3, chapters):
    if not chapters:
        return _write_out(out_f, mp3)
    f = BytesIO(mp3)
    return _write_out(out_f, _mp3.chapter_tag(f, chapters), f.read())


def _export_pcm(seg, format, codec, parameters):
    # only what ffmpeg gives back bit for bit, resampling and channel mixing stay with ffmpeg
    p = parameters or []
    if len(p) % 2:
        return None
    fmt = None
    for k, v in zip(p[::2], p[1::2]):
        if k == "-ar" and v == str(seg.frame_rate) or k == "-ac" and v == str(seg.channels):
            pass
        elif k == "-sample_fmt" and v in ("s16", "s32"):
            fmt = v
        else:
            return None
    if format == "flac":
        # flac keeps 16 bit or goes to 24, a pcm codec cant be put in it
        if codec not in (None, "flac") or seg.sample_width not in (2, 4):
            return None
        width = 2 if (fmt or {2: "s16", 4: "s32"}[seg.sample_width]) == "s16" else 3
    else:
        width = {None: 2, "pcm_s16le": 2, "pcm_s24le": 3, "pcm_s32le": 4}.get(codec, 0)
        if not width or fmt and fmt != {2: "s16", 3: "s32", 4: "s32"}[width]:
            return None
    # ffmpeg drops a partial last frame
    fw = seg.channels * seg.sample_width
    seg = seg._spawn(seg._data[:len(seg._data) // fw * fw]).set_sample_width(4 if width == 3 else width)
    if format == "flac" and width == 3:
        return _encode(_pydub2.lin2lin(seg._data, 4, 3), seg.frame_rate, seg.channels, 3, format, 0)
    if width != 3:
        return _encode(seg._data, seg.frame_rate, seg.channels, width, format, 0)
    n = len(seg._data) // 4 * 3
    pcm = bytearray(n)
    for i in range(3):
        pcm[i::3] = seg._data[i + 1::4]
    rate, channels = round(seg.frame_rate), seg.channels
    try:
        head = struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + n + n % 2, b"WAVE", b"fmt ", 16, 1, channels, rate,
                           rate * channels * 3, channels * 3, 24, b"data", n)
    except struct.error:
        raise tagged(CouldntEncodeError("cant encode this"), format, "cant_encode")
    return head + bytes(pcm) + b"\0" * (n % 2)


class ClassPropertyDescriptor(object):

    def __init__(self, fget, fset=None):
        self.fget = fget
        self.fset = fset

    def __get__(self, obj, klass=None):
        if klass is None:
            klass = type(obj)
        return self.fget.__get__(obj, klass)()

    def __set__(self, obj, value):
        if not self.fset:
            raise AttributeError("can't set attribute")
        type_ = type(obj)
        return self.fset.__get__(obj, type_)(value)

    def setter(self, func):
        if not isinstance(func, (classmethod, staticmethod)):
            func = classmethod(func)
        self.fset = func
        return self


def _audioop_int(n: Any) -> Any:
    # audioop on Python 3.9 takes a rate that is no float but has __int__, like numpy.float32, and cuts it to an int
    if sys.version_info < (3, 10) and not isinstance(n, (int, float)) and hasattr(type(n), "__int__"):
        try:
            operator.index(n)
        except TypeError:
            return int(n)
    return n


def _c_int(n):
    # audioop raises this for an int that does not fit, the core would raise TypeError
    if isinstance(n, int) and not -2 ** 31 <= n < 2 ** 31:
        raise OverflowError("Python int too large to convert to C int")


def classproperty(func):
    if not isinstance(func, (classmethod, staticmethod)):
        func = classmethod(func)

    return ClassPropertyDescriptor(func)


@functools.lru_cache(None)
def wave_pads_odd_data():
    buf = BytesIO()
    w = wave.open(buf, "wb")
    w.setnchannels(1)
    w.setsampwidth(1)
    w.setframerate(8000)
    w.writeframes(b"\0")
    w.close()
    return len(buf.getvalue()) % 2 == 0




def riff_without_pad(wav):
    return wav[:4] + (int.from_bytes(wav[4:8], "little") - 1).to_bytes(4, "little") + wav[8:]


def _el(eid, *body):
    # an ebml element, the size in as few bytes as it fits
    data = b"".join(body)
    n = len(data)
    k = next(k for k in range(1, 9) if n < (1 << 7 * k) - 1)
    return eid + (n | 1 << 7 * k).to_bytes(k, "big") + data


def _el_uint(eid, v):
    return _el(eid, v.to_bytes(8, "big").lstrip(b"\0") or b"\0")


def _opus_samples(packet):
    # at 48 kHz, from the toc byte (RFC 6716, 3.1)
    toc = packet[0]
    config = toc >> 3
    size = (480, 960, 1920, 2880)[config & 3] if config < 12 else (480 << (config & 1)) if config < 16 else (120 << (config & 3))
    return size * (1 if toc & 3 == 0 else 2 if toc & 3 < 3 else packet[1] & 63)


def _ogg_to_webm(ogg):
    # the opus packets of an ogg file in webm, laid out like ffmpeg does: the pre-skip as CodecDelay and the samples
    # after the last granule position as DiscardPadding on the last block. shortcut: no Cues, a player seeks without them
    packets, cur, at, granule = [], b"", 0, 0
    while at + 27 <= len(ogg):
        n = ogg[at + 26]
        lace = ogg[at + 27:at + 27 + n]
        granule = struct.unpack_from("<q", ogg, at + 6)[0]
        at += 27 + n
        for v in lace:
            cur += ogg[at:at + v]
            at += v
            if v < 255:
                packets.append(cur)
                cur = b""
    head, audio = packets[0], packets[2:]
    pre = struct.unpack_from("<H", head, 10)[0]
    total = max(0, granule - pre)
    info = _el(b"\x15\x49\xa9\x66", _el_uint(b"\x2a\xd7\xb1", 1000000), _el(b"\x4d\x80", b"pydub2"),
               _el(b"\x57\x41", b"pydub2"), _el(b"\x44\x89", struct.pack(">d", total / 48.0)))
    track = _el(b"\xae", _el_uint(b"\xd7", 1), _el_uint(b"\x73\xc5", 1), _el_uint(b"\x9c", 0), _el(b"\x86", b"A_OPUS"),
                _el_uint(b"\x56\xaa", pre * 1000000000 // 48000), _el_uint(b"\x56\xbb", 80000000), _el_uint(b"\x83", 2),
                _el(b"\xe1", _el_uint(b"\x9f", head[9]), _el(b"\xb5", struct.pack(">d", 48000.0))), _el(b"\x63\xa2", head))
    clusters, blocks, first, done = [], [], 0, 0
    for i, p in enumerate(audio):
        # with the pre-skip in it, a reader takes CodecDelay off
        ms = done * 1000 // 48000
        if not blocks or ms - first >= 5000:
            if blocks:
                clusters.append(_el(b"\x1f\x43\xb6\x75", _el_uint(b"\xe7", first), *blocks))
            blocks, first = [], ms
        n = _opus_samples(p)
        rel = (ms - first).to_bytes(2, "big", signed=True)
        cut = done + n - pre - total
        if i == len(audio) - 1 and cut > 0:
            blocks.append(_el(b"\xa0", _el(b"\xa1", b"\x81", rel, b"\x00", p),
                              _el(b"\x75\xa2", (cut * 1000000000 // 48000).to_bytes(4, "big"))))
        else:
            blocks.append(_el(b"\xa3", b"\x81", rel, b"\x80", p))
        done += n
    if blocks:
        clusters.append(_el(b"\x1f\x43\xb6\x75", _el_uint(b"\xe7", first), *blocks))
    ebml = _el(b"\x1a\x45\xdf\xa3", _el_uint(b"\x42\x86", 1), _el_uint(b"\x42\xf7", 1), _el_uint(b"\x42\xf2", 4),
               _el_uint(b"\x42\xf3", 8), _el(b"\x42\x82", b"webm"), _el_uint(b"\x42\x87", 4), _el_uint(b"\x42\x85", 2))
    return ebml + _el(b"\x18\x53\x80\x67", info, _el(b"\x16\x54\xae\x6b", track), *clusters)


def _aiff_head(pcm, rate, channels):
    # what ffmpegs aiff muxer writes for 16 bit audio, the rate is an 80 bit float
    e = rate.bit_length() - 1
    comm = struct.pack(">4sIhIhHQ", b"COMM", 18, channels, len(pcm) // (2 * channels), 16, 16383 + e, rate << (63 - e))
    return struct.pack(">4sI4s", b"FORM", 46 + len(pcm), b"AIFF") + comm + struct.pack(">4sIII", b"SSND", 8 + len(pcm), 0, 0)


def _aiff_big_endian(pcm):
    out = array.array("h", pcm)
    out.byteswap()
    return memoryview(out).cast("B")


AUDIO_FILE_EXT_ALIASES = {
    "m4a": "mp4",
    "wave": "wav",
}

WavSubChunk = namedtuple('WavSubChunk', ['id', 'position', 'size'])
WavData = namedtuple('WavData', ['audio_format', 'channels', 'sample_rate',
                                 'bits_per_sample', 'raw_data'])


def extract_wav_headers(data, padded=False):
    # def search_subchunk(data, subchunk_id):
    pos = 12  # The size of the RIFF chunk descriptor
    subchunks = []
    while pos + 8 <= len(data) and len(subchunks) < 10:
        subchunk_id = data[pos:pos + 4]
        subchunk_size = struct.unpack_from('<I', data[pos + 4:pos + 8])[0]
        subchunks.append(WavSubChunk(subchunk_id, pos, subchunk_size))
        if subchunk_id == b'data':
            # 'data' is the last subchunk
            break
        pos += subchunk_size + 8
        if padded and subchunk_size % 2 and data[pos:pos + 1] == b"\0":
            pos += 1

    return subchunks


def read_wav_audio(data, headers=None):
    if not headers:
        headers = extract_wav_headers(data)

    fmt = [x for x in headers if x.id == b'fmt ']
    if not fmt or fmt[0].size < 16:
        raise CouldntDecodeError("Couldn't find fmt header in wav data")
    fmt = fmt[0]
    pos = fmt.position + 8
    audio_format = struct.unpack_from('<H', data[pos:pos + 2])[0]
    if audio_format != 1 and audio_format != 0xFFFE:
        raise CouldntDecodeError("Unknown audio format 0x%X in wav data" %
                                 audio_format)

    channels = struct.unpack_from('<H', data[pos + 2:pos + 4])[0]
    sample_rate = struct.unpack_from('<I', data[pos + 4:pos + 8])[0]
    bits_per_sample = struct.unpack_from('<H', data[pos + 14:pos + 16])[0]

    data_hdr = headers[-1]
    if data_hdr.id != b'data':
        raise CouldntDecodeError("Couldn't find data header in wav data")

    pos = data_hdr.position + 8
    return WavData(audio_format, channels, sample_rate, bits_per_sample,
                   data[pos:pos + data_hdr.size])


def fix_wav_headers(data):
    headers = extract_wav_headers(data)
    if not headers or headers[-1].id != b'data':
        return

    # TODO: Handle huge files in some other way
    if len(data) > 2**32:
        raise CouldntDecodeError("Unable to process >4GB files")

    # Set the file size in the RIFF chunk descriptor
    data[4:8] = struct.pack('<I', len(data) - 8)

    # Set the data size in the data subchunk
    pos = headers[-1].position
    data[pos + 4:pos + 8] = struct.pack('<I', len(data) - pos - 8)


_PCM_GUID = b"\x01\x00\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71"


def _pydub_wav(head):
    try:
        return bool(read_wav_audio(head))
    except (CouldntDecodeError, struct.error):
        return False


def _pcm_wav(data):
    # (headers, format) of a wav that pydub reads right, which is integer pcm, also as the sub-format of WAVE_FORMAT_EXTENSIBLE
    try:
        h = extract_wav_headers(data)
        w = read_wav_audio(data, h)
        fmt = [x for x in h if x.id == b"fmt "][0]
        pos = fmt.position + 8
        tag = struct.unpack_from("<H", data, pos)[0]
        if tag == 0xFFFE and (fmt.size < 40 or data[pos + 24:pos + 40] != _PCM_GUID):
            return None
    except (CouldntDecodeError, struct.error):
        return None
    if w.bits_per_sample not in (8, 16, 24, 32) or w.channels < 1 or w.sample_rate < 1:
        return None
    return h, w


def _float_aiff(filename, data, head):
    # the COMM chunk can sit past the start of the file, so the whole file is looked at
    if sniff(head) != "aiff":
        return False
    with open(filename, "rb") if data is None else BytesIO(data) as f:
        return aifc_tag(f) in FLOAT_TAGS


def _float_wav(head):
    head = behind_id3(BytesIO(head), head)[1]
    try:
        fmt = [x for x in extract_wav_headers(head) if x.id == b"fmt "][0]
        tag = struct.unpack_from("<H", head, fmt.position + 8)[0]
        if tag == 0xFFFE:
            tag = struct.unpack_from("<H", head, fmt.position + 32)[0]
    except (CouldntDecodeError, struct.error, IndexError):
        return False
    return tag == 3


def _own_wav(head, flen, read_at):
    # pydub cuts at the stated data size and keeps a cut last frame, the decoder reads like ffmpeg
    h = extract_wav_headers(head)
    fmt = [x for x in h if x.id == b"fmt "][0]
    align, bits = struct.unpack_from("<HH", head, fmt.position + 20)
    pos, size = h[-1].position + 8, h[-1].size
    # pydub fails on 24 bit without data, so ffmpeg reads a recording that never got its size
    if size == 0xffffffff or head[:4] == b"RF64" or size == 0 and bits == 24:
        return None, b""
    n = max(0, min(size, flen - pos))
    cut = pos if size == 0 else None
    at = pos + size + size % 2
    # a thousand chunks at most, past that it is junk
    for _ in range(1000):
        if cut is not None or at + 8 > flen:
            break
        c = read_at(at, 8)
        if c[:4] == b"data":
            cut = pos + n
        at += 8 + struct.unpack("<I", c[4:])[0] + c[4] % 2
    stray = read_at(pos + n - n % align, n % align) if align and n % align and bits in (8, 16, 24, 32) else b""
    if bits == 8:
        stray = bytes(b ^ 128 for b in stray)
    if bits == 24:
        stray = b"".join((b"\xff" if stray[i + 2] > 127 else b"\0") + stray[i:i + 3] for i in range(0, len(stray) - 2, 3))
    return cut, stray


def _ffmpeg_frames(x, rate):
    # ffmpeg reads str(x) to the microsecond and rounds to the nearest frame
    try:
        from decimal import Decimal
        us = int(Decimal(_ffmpeg.seconds(x)) * 1000000)
    except (ArithmeticError, ValueError):
        return None
    return (us * rate + 500000) // 1000000


def _slice_frames(n, rate, start, end):
    # the frames AudioSegment[start:end] takes out of n frames
    ms = round(1000 * (n / rate))
    return int(min(start, ms) * (rate / 1000.0)), int(min(end, ms) * (rate / 1000.0))


class _Refused(Exception):
    pass


def _ffmpeg_time(v):
    # a position the decoder here cuts at, anything negative, not finite or too large is left to ffmpeg like pydub does
    if v is None:
        return True
    if not isinstance(v, numbers.Real):
        return False
    try:
        # float() first, a numpy float16 would cast 1e12 to its own type and warn about the overflow
        return 0 <= v and float(v) < 1e12
    except OverflowError:
        return False


def _span(d, wav, start_second, duration):
    # (first frame, frame count or -1, final length from the count read) of what pydub returns, None if odd
    if start_second is None and duration is None:
        return 0, -1, lambda m: m
    if (start_second is not None and start_second < 0) or (duration is not None and duration < 0):
        return None
    if wav:
        # pydub slices the whole wav from start_second * 1000 to (start_second + duration) * 1000
        ss = (start_second or 0) * 1000
        end = float("inf") if duration is None else duration * 1000 if start_second is None else (start_second + duration) * 1000
        a, b = _slice_frames(d.frames, d.rate, ss, end)
        return a, max(0, min(b, d.frames) - a), lambda m: max(0, b - a)
    # ffmpeg cuts with -ss and -t after -i, then pydub slices that
    a = _ffmpeg_frames(start_second or 0, d.rate)
    n = -1 if duration is None else _ffmpeg_frames(duration, d.rate)
    if a is None or n is None:
        return None
    end = float("inf") if duration is None else duration * 1000
    return a, n, lambda m: _slice_frames(m, d.rate, 0, end)[1]


def _to_16bit(data, width, rounding):
    # what ffmpeg makes of 8, 32 and 64 bit samples, a float source is rounded and an integer one is cut
    if width == 8 and not rounding:
        # the high 32 bits give the same 16 bit sample when it is cut
        high = bytearray(len(data) // 2)
        for i in range(4):
            high[i::4] = data[4 + i::8]
        data, width = bytes(high), 4
    return _pydub2.lin2lin(data, width, 2, bool(rounding))


def _fit(data, m, want, fw, rate):
    # m frames to want frames like pydub slicing: cut, or fill up to 2 ms with silence
    if want < m:
        return data[:len(data) - (m - want) * fw]
    if want > m and m:
        if want - m > 2 * (rate / 1000.0):
            raise TooManyMissingFrames("You should never be filling in "
                                       "   more than 2 ms with silence here, "
                                       "missing frames: %s" % (want - m))
        data += b"\0" * ((want - m) * fw)
    return data


class AudioSegment(object):
    """
    AudioSegments are *immutable* objects representing segments of audio
    that can be manipulated using python code.

    AudioSegments are slicable using milliseconds.
    for example:
        a = AudioSegment.from_mp3(mp3file)
        first_second = a[:1000] # get the first second of an mp3
        slice = a[5000:10000] # get a slice from 5 to 10 seconds of an mp3
    """
    converter = "ffmpeg"  # either ffmpeg or avconv
    sample_width: int
    frame_rate: int
    channels: int
    frame_width: int

    # TODO: remove in 1.0 release
    # maintain backwards compatibility for ffmpeg attr (now called converter)
    @classproperty
    def ffmpeg(cls):
        return cls.converter

    @ffmpeg.setter  # type: ignore[no-redef]
    def ffmpeg(cls, val):
        cls.converter = val

    DEFAULT_CODECS = {
        "ogg": "libvorbis"
    }

    def __init__(self, data: Any = None, *args: Any, **kwargs: Any) -> None:
        self.sample_width = kwargs.pop("sample_width", None)
        self.frame_rate = kwargs.pop("frame_rate", None)
        self.channels = kwargs.pop("channels", None)

        audio_params = (self.sample_width, self.frame_rate, self.channels)

        if type(data) is bytes:
            pass
        elif isinstance(data, array.array):
            data = data.tobytes()
        elif isinstance(data, (bytearray, memoryview)):
            data = bytes(data)
        elif not isinstance(data, (basestring, bytes)) and (any(audio_params) or not hasattr(data, "read")):
            data = _as_bytes(data)

        # prevent partial specification of arguments
        if any(audio_params) and None in audio_params:
            raise MissingAudioParameter("Either all audio parameters or no parameter must be specified")

        # all arguments are given
        elif self.sample_width is not None:
            if len(data) % (self.sample_width * self.channels) != 0:
                raise ValueError("data length must be a multiple of '(sample_width * channels)'")

            self.frame_width = self.channels * self.sample_width
            self._data = data

        # keep support for 'metadata' until audio params are used everywhere
        elif kwargs.get('metadata', False):
            # internal use only
            self._data = data
            for attr, val in kwargs.pop('metadata').items():
                setattr(self, attr, val)
        else:
            # normal construction
            lim = None if isinstance(data, (basestring, bytes)) else limits()
            if lim and lim[2] is not None:
                data = read_file(data, lim, none_error=True)
            try:
                data = data if isinstance(data, (basestring, bytes)) else data.read()
            except(OSError):
                d = b''
                reader = data.read(2 ** 31 - 1)
                while reader:
                    d += reader
                    reader = data.read(2 ** 31 - 1)
                data = d

            try:
                wav_data = read_wav_audio(data)
            except CouldntDecodeError:
                if pydub2.strict:
                    raise
                # a chunk of odd size has a pad byte after it, which pydub does not skip
                wav_data = read_wav_audio(data, extract_wav_headers(data, padded=True))
            if not wav_data:
                raise CouldntDecodeError("Couldn't read wav audio from data")

            self.channels = wav_data.channels
            self.sample_width = wav_data.bits_per_sample // 8
            self.frame_rate = wav_data.sample_rate
            self.frame_width = self.channels * self.sample_width
            self._data = wav_data.raw_data
            if self.sample_width == 1:
                # convert from unsigned integers in wav
                self._data = _pydub2.bias(self._data, 1, -128)

        # Convert 24-bit audio to 32-bit audio.
        # (stdlib audioop and array modules do not support 24-bit data)
        if self.sample_width == 3:
            # the low byte is padding, 0xff for negative samples like pydub does
            # stray bytes after the last whole sample are dropped
            self._data = _pydub2.widen24(self._data[:len(self._data) // 3 * 3], 3)
            self.sample_width = 4
            self.frame_width = self.channels * self.sample_width

        super(AudioSegment, self).__init__(*args, **kwargs)

    # the bytes, kept in the instance dict. A C descriptor, faster to read than a property
    _data: Any = getattr(_pydub2, "_data_slot")

    def _missing_data(self):
        # _data is not in the dict yet: the parts of an append, joined now
        d = self.__dict__
        # another thread can have joined since the descriptor looked
        if "_parts" in d or "_data" in d:
            return self._join()
        raise AttributeError("'%s' object has no attribute '_data'" % type(self).__name__)

    @staticmethod
    def _as_bytes(data):
        # code written for pydub puts numpy arrays here
        return _as_bytes(data)

    def _join(self):
        # no lock: a second thread or a signal handler may join too, and gets equal bytes
        d = self.__dict__
        parts = d.get("_parts")
        if parts is None:
            return d["_data"]
        datas = []
        while parts:
            parts, data, _ = parts
            if len(data):
                # join gives a lone bytes object back as it is, so audio added to an empty segment is not copied
                datas.append(data)
        # the first one stays, without the gil a pickle in another thread reads it from the dict and does not hold it
        data = d.setdefault("_data", b"".join(reversed(datas)))
        d.pop("_parts", None)
        return data

    def _size(self):
        """len(self._data), known without joining the parts of an append."""
        d = self.__dict__
        parts = None if "_data" in d else d.get("_parts")
        return parts[2] if parts else len(self._data)

    def _plus(self, parts, *more):
        """A segment like this one from parts and then more, joined when _data is first read."""
        for data in more:
            parts = (parts, data, len(data) + (parts[2] if parts else 0))
        cls = type(self)
        out = cls.__new__(cls)  # type: ignore[call-overload]
        out.__dict__.update(sample_width=self.sample_width, frame_rate=self.frame_rate, channels=self.channels,
                            _parts=parts, frame_width=self.frame_width)
        return out

    def _cut_end(self, ms):
        """(the parts of self[:-ms], self[-ms:]), or None when the parts have to be joined for it."""
        if self.frame_rate < 2000 or _hooked(type(self), _SLICE_HOOKS + _SPAWN_HOOKS):
            return None
        fw, size = self.frame_width, self._size()
        start, end = self._parse_position(-ms) * fw, self._parse_position(len(self)) * fw
        if size % fw or not 0 <= start < min(size, end):
            return None
        d = self.__dict__
        parts, tail = None if "_data" in d else d.get("_parts"), []
        parts = parts or (None, self._data, size)
        while parts and parts[2] > start:
            before, data, stop = parts
            keep = start - (stop - len(data))
            if keep > 0:
                before = (before, memoryview(data)[:keep], start)
                data = memoryview(data)[keep:]
            tail.append(data)
            parts = before
        # len is rounded to whole ms, a slice to the end is cut or filled up to that
        return parts, self._spawn(b"".join(reversed(tail))[:end - start] + bytes(max(0, end - size)))

    def __reduce_ex__(self, protocol):
        # a copy or a pickle holds the bytes like in pydub, not the parts
        self._data
        # a thread in the middle of joining may not have dropped them yet
        self.__dict__.pop("_parts", None)
        return super(AudioSegment, self).__reduce_ex__(protocol)

    @property
    def raw_data(self) -> bytes:
        """
        public access to the raw audio data as a bytestring
        """
        return self._data

    def get_array_of_samples(self, array_type_override: Optional[str] = None) -> array.array:
        """
        returns the raw_data as an array of samples
        """
        if array_type_override is None:
            array_type_override = self.array_type
        return array.array(array_type_override, self._data)

    @property
    def array_type(self) -> str:
        """The array typecode of get_array_of_samples for this sample width, like 'h' for 16 bit."""
        return get_array_type(self.sample_width * 8)

    def __len__(self) -> int:
        """
        returns the length of this audio segment in milliseconds
        """
        return round(1000 * (self.frame_count() / self.frame_rate))

    def __eq__(self, other: object) -> bool:
        try:
            return self._data == other._data  # type: ignore[attr-defined]
        except:
            return False

    def __hash__(self) -> int:
        return hash(AudioSegment) ^ hash((self.channels, self.frame_rate, self.sample_width, self._data))

    def __ne__(self, other: object) -> bool:
        return not (self == other)

    def __iter__(self: _S) -> Iterator[_S]:
        return (self[i] for i in xrange(len(self)))

    @overload
    def __getitem__(self: _S, millisecond: float) -> _S: ...

    @overload
    def __getitem__(self: _S, millisecond: slice[Any, Any, None]) -> _S: ...

    @overload  # a slice with a step gives an iterator of AudioSegments
    def __getitem__(self: _S, millisecond: slice[Any, Any, int]) -> Iterator[_S]: ...

    @overload
    def __getitem__(self, millisecond: slice) -> Any: ...

    def __getitem__(self, millisecond: Union[float, slice]) -> Any:
        if isinstance(millisecond, slice):
            if millisecond.step:
                return (
                    self[i:i + millisecond.step]
                    for i in xrange(*millisecond.indices(len(self)))
                )

            start = millisecond.start if millisecond.start is not None else 0
            end = millisecond.stop if millisecond.stop is not None \
                else len(self)

            start = min(start, len(self))
            end = min(end, len(self))
        else:
            start = millisecond
            end = millisecond + 1

        start = self._parse_position(start) * self.frame_width
        end = self._parse_position(end) * self.frame_width
        data = self._data[start:end]

        # ensure the output is as long as the requester is expecting
        expected_length = end - start
        missing_frames = (expected_length - len(data)) // self.frame_width
        if missing_frames:
            if missing_frames > self.frame_count(ms=2):
                raise TooManyMissingFrames(
                    "You should never be filling in "
                    "   more than 2 ms with silence here, "
                    "missing frames: %s" % missing_frames)
            silence = _pydub2.mul(data[:self.frame_width],
                                  self.sample_width, 0)
            data = bytes(data) + silence * missing_frames

        return self._spawn(data)

    def _piece(self, start, end):
        """The bytes of self[start:end], read in place when none have to be cut off or made up."""
        if type(self).__getitem__ is AudioSegment.__getitem__:
            n = len(self)
            first = self._parse_position(min(0 if start is None else start, n)) * self.frame_width
            last = self._parse_position(min(n if end is None else end, n)) * self.frame_width
            if 0 <= first <= last <= len(self._data):
                return memoryview(self._data)[first:last]
        return self[start:end]._data

    def _view(self, start, end):
        """self[start:end], sharing the samples with self when none have to be cut off or made up."""
        data = self._piece(start, end)
        cls = type(self)
        if not isinstance(data, memoryview) or _hooked(cls):
            return self._spawn(bytes(data))
        out = cls.__new__(cls)
        out.__dict__.update(sample_width=self.sample_width, frame_rate=self.frame_rate, channels=self.channels,
                            frame_width=self.frame_width, _data=data)
        return out

    def get_sample_slice(self: _S, start_sample: Optional[int] = None, end_sample: Optional[int] = None) -> _S:
        """
        Get a section of the audio segment by sample index.

        NOTE: Negative indices do *not* address samples backword
        from the end of the audio segment like a python list.
        This is intentional.
        """
        max_val = int(self.frame_count())

        def bounded(val, default):
            if val is None:
                return default
            if val < 0:
                return 0
            if val > max_val:
                return max_val
            return val

        start_i = bounded(start_sample, 0) * self.frame_width
        end_i = bounded(end_sample, max_val) * self.frame_width

        data = self._data[start_i:end_i]
        return self._spawn(data)

    def __add__(self: _S, arg: Union[AudioSegment, float]) -> _S:
        if isinstance(arg, AudioSegment):
            return self.append(arg, crossfade=0)
        else:
            return self.apply_gain(arg)

    def __radd__(self: _S, rarg: int) -> _S:
        """
        Permit use of sum() builtin with an iterable of AudioSegments
        """
        if rarg == 0:
            return self
        raise TypeError("Gains must be the second addend after the "
                        "AudioSegment")

    def __sub__(self: _S, arg: float) -> _S:
        if isinstance(arg, AudioSegment):
            raise TypeError("AudioSegment objects can't be subtracted from "
                            "each other")
        else:
            return self.apply_gain(-arg)

    def __mul__(self: _S, arg: Union[AudioSegment, int]) -> _S:
        """
        If the argument is an AudioSegment, overlay the multiplied audio
        segment.

        If it's a number, just use the string multiply operation to repeat the
        audio.

        The following would return an AudioSegment that contains the
        audio of audio_seg eight times

        `audio_seg * 8`
        """
        if isinstance(arg, AudioSegment):
            return self.overlay(arg, position=0, loop=True)
        else:
            return self._spawn(data=self._data * arg)

    def _spawn(self, data, overrides={}):
        """
        Creates a new audio segment using the metadata from the current one
        and the data passed in. Should be used whenever an AudioSegment is
        being returned by an operation that would alters the current one,
        since AudioSegment objects are immutable.
        """
        if type(self) is AudioSegment and type(data) is bytes and not overrides and self.sample_width != 3:
            # what the rest of this and __init__ come to, slicing in a loop spends most of its time there
            out = AudioSegment.__new__(AudioSegment)
            out.__dict__.update(sample_width=self.sample_width, frame_rate=self.frame_rate, channels=self.channels,
                                frame_width=self.frame_width, _data=data)
            return out

        # accept lists of data chunks
        if isinstance(data, list):
            data = b''.join(data)

        if isinstance(data, array.array):
            try:
                data = data.tobytes()
            except:
                data = data.tostring()

        # accept file-like objects
        if hasattr(data, 'read'):
            if hasattr(data, 'seek'):
                data.seek(0)
            data = read_file(data, limits())

        metadata = {
            'sample_width': self.sample_width,
            'frame_rate': self.frame_rate,
            'frame_width': self.frame_width,
            'channels': self.channels
        }
        metadata.update(overrides)
        return self.__class__(data=data, metadata=metadata)

    @classmethod
    def _sync(cls, *segs):
        channels = max(seg.channels for seg in segs)
        frame_rate = max(seg.frame_rate for seg in segs)
        sample_width = max(seg.sample_width for seg in segs)

        return tuple(
            seg.set_channels(channels).set_frame_rate(frame_rate).set_sample_width(sample_width)
            for seg in segs
        )

    def _parse_position(self, val):
        if val < 0:
            val = len(self) - abs(val)
        val = self.frame_count(ms=len(self)) if val == float("inf") else \
            self.frame_count(ms=val)
        return int(val)

    @classmethod
    def empty(cls: Type[_S]) -> _S:
        """An empty segment: 0 ms, mono, 8 bit, 1 Hz."""
        return cls(b'', metadata={
            "channels": 1,
            "sample_width": 1,
            "frame_rate": 1,
            "frame_width": 1
        })

    @classmethod
    def silent(cls: Type[_S], duration: float = 1000, frame_rate: int = 11025) -> _S:
        """
        Generate a silent audio segment.
        duration specified in milliseconds (default duration: 1000ms, default frame_rate: 11025).
        """
        frames = int(frame_rate * (duration / 1000.0))
        data = b"\0\0" * frames
        return cls(data, metadata={"channels": 1,
                                   "sample_width": 2,
                                   "frame_rate": frame_rate,
                                   "frame_width": 2})

    @classmethod
    def from_mono_audiosegments(cls: Type[_S], *mono_segments: AudioSegment, fill_up: bool = False) -> _S:
        """
        Puts mono segments together as the channels of one segment. They must have the same frame rate and sample
        width. With fill_up=True a shorter one is padded with silence, otherwise they must be the same length.
        """
        if not len(mono_segments):
            raise ValueError("At least one AudioSegment instance is required")

        segs = cls._sync(*mono_segments)

        if segs[0].channels != 1:
            raise ValueError(
                "AudioSegment.from_mono_audiosegments requires all arguments are mono AudioSegment instances")

        channels = len(segs)
        sample_width = segs[0].sample_width
        frame_rate = segs[0].frame_rate

        frame_count = max(int(seg.frame_count()) for seg in segs)
        parts = [seg._data for seg in segs]
        if channels > 1 and not fill_up and any(len(part) // sample_width != frame_count for part in parts):
            # pydub's slice assignment, it fails or, for an empty channel, takes samples out
            samples = array.array(segs[0].array_type, b'\0' * (frame_count * sample_width * channels))
            for i, seg in enumerate(segs):
                samples[i::channels] = seg.get_array_of_samples()
            data: Union[array.array, bytes] = samples
        else:
            data = _pydub2.interleave(parts, sample_width, frame_count)

        return cls(
            data,
            channels=channels,
            sample_width=sample_width,
            frame_rate=frame_rate,
        )

    @classmethod
    def from_file_using_temporary_files(cls: Type[_S], file: AudioFile, format: Optional[str] = None, codec: Optional[str] = None,
                                        parameters: Optional[List[str]] = None, start_second: Optional[float] = None,
                                        duration: Optional[float] = None, **kwargs: Any) -> _S:
        """
        Like from_file, but gives 16 bit for everything except a path to a pcm wav, as pydub's function of the same
        name does.
        """
        # pydub gives 16 bit for what it hands to ffmpeg here, as it does not ask ffprobe for the width
        return cls._load(True, file, format, codec, parameters, start_second, duration, **kwargs)

    @classmethod
    def from_file(cls: Type[_S], file: AudioFile, format: Optional[str] = None, codec: Optional[str] = None,
                  parameters: Optional[List[str]] = None, start_second: Optional[float] = None,
                  duration: Optional[float] = None, **kwargs: Any) -> _S:
        """
        Loads a path or a binary file object. wav, flac, ogg, opus, mp3, aiff and opus in webm load without ffmpeg,
        and on macOS and Windows most m4a and aac files. The other formats need it. start_second and duration load only
        that part. Raises CouldntDecodeError when the file cannot be read.
        """
        return cls._load(False, file, format, codec, parameters, start_second, duration, **kwargs)

    @classmethod
    def _load(cls, tmp, file, format, codec, parameters, start_second, duration, **kwargs):
        lim = limits()
        try:
            filename = fsdecode(file)
        except TypeError:
            filename = None
        # from_file_using_temporary_files in pydub only looks at the name of a str or bytes path
        named = filename if not tmp or isinstance(file, (str, bytes)) else None
        if isinstance(file, bytes):
            file = filename
        file, close_file = _fd_or_path_or_tempfile(file, 'rb', tempfile=False)
        if format:
            format = format.lower()
            format = AUDIO_FILE_EXT_ALIASES.get(format, format)

        def is_format(f):
            f = f.lower()
            if format == f:
                return True

            if named:
                return named.lower().endswith(".{0}".format(f))

            return False

        def decoded(data):
            if pydub2.strict:
                return cls(data=data)
            try:
                data, frame_rate, channels, sample_width = _pydub2.decode(data)
            except RuntimeError:
                # a header the decoder refuses, like a rate of a few GHz, that pydub reads
                if _pcm_wav(data) is None:
                    raise tagged(CouldntDecodeError("cant read this file"), "wav", "cant_decode")
                return cls(data=data)
            return cls(data=data, metadata={
                'sample_width': sample_width,
                'frame_rate': frame_rate,
                'channels': channels,
                'frame_width': channels * sample_width
            })

        wav = is_format("wav")
        if lim[2] is not None:
            # a name or a file that can seek says its size, so one over max_file_size is not read, a wav from 0
            size = file_size(file, 0 if wav else None) or 0
            if size > lim[2] and close_file:
                file.close()
            check_size(size, lim)
        if not wav and (is_format("raw") or is_format("pcm")):
            sample_width = kwargs['sample_width']
            frame_rate = kwargs['frame_rate']
            channels = kwargs['channels']
            metadata = {
                'sample_width': sample_width,
                'frame_rate': frame_rate,
                'channels': channels,
                'frame_width': channels * sample_width
            }
            fw = channels * sample_width
            n = frame_cap(frame_rate, fw, lim)
            if n < 0 and lim[2] is None:
                data = file.read(-1)
            else:
                data = read_upto(file, lim, n * fw, keep_none=True)
                if data is not None:
                    check_duration(len(data) // fw, frame_rate, fw, lim)
            if start_second is None and duration is None:
                return cls(data=data, metadata=metadata)
            elif start_second is not None and duration is None:
                return cls(data=data, metadata=metadata)[start_second*1000:]
            elif start_second is None and duration is not None:
                return cls(data=data, metadata=metadata)[:duration*1000]
            else:
                return cls(data=data, metadata=metadata)[start_second*1000:(start_second+duration)*1000]

        if pydub2.strict and wav:
            # what pydub does, it reads any wav it can parse itself
            obj = None
            try:
                file.seek(0)
                head = file.read(65536)
                h = extract_wav_headers(head)
                w = read_wav_audio(head, h)
                fw = w.channels * (4 if w.bits_per_sample == 24 else w.bits_per_sample // 8)
                size = min(h[-1].size, file.seek(0, 2) - h[-1].position - 8)
                claimed = size // fw, w.sample_rate, fw
            except Exception:
                claimed = None
            try:
                # the header gives the length, so a wav over the limits fails before it is read
                if claimed:
                    check_duration(*claimed, lim)
                try:
                    if claimed:
                        # pydub keeps only what the data chunk says, so the rest is not read
                        file.seek(0)
                        obj = cls(data=file.read(h[-1].position + 8 + size))
                    elif lim[:2] == (None, None):
                        obj = cls._from_safe_wav(file)
                except Exception:
                    pass
                if obj is not None:
                    check_duration(obj.frame_count(), obj.frame_rate, obj.frame_width, lim)
            except CouldntDecodeError:
                if close_file:
                    file.close()
                raise
            if obj is not None:
                try:
                    if start_second is not None or duration is not None:
                        obj = obj[None if start_second is None else start_second * 1000:
                                  None if duration is None else ((start_second or 0) + duration) * 1000]
                    if close_file:
                        file.close()
                    return obj
                except Exception:
                    pass
        if wav:
            # pydub rewinds a wav
            file.seek(0)
        # a name goes to the decoder as it is, so the file never sits in memory
        # a pipe gives its bytes once, so the decoder and ffmpeg get them from here and not by name
        piped = close_file and not os.path.isfile(filename)
        try:
            data = None if close_file and not piped else read_file(file, lim)
        except CouldntDecodeError:
            if close_file:
                file.close()
            raise
        # pydub reads pcm wav itself, without codec or parameters, and cuts it in python
        head = file.read(65536) if data is None else data[:65536]
        # aac can have an id3 tag in front too
        behind = behind_id3(BytesIO(data) if data is not None else file, head)[1] if head[:3] == b"ID3" else head
        own = wav and _pydub_wav(head)
        # the native decoders give 32 bit for what ffmpeg converts to 16 bit, rounded from float and cut from integers
        narrow = None if not tmp or own else "round" if sniff(head) in ("ogg", "opus", "webm") or _float_wav(head) or _float_aiff(filename, data, head) else "cut"
        if close_file:
            file.close()
        # ffmpeg cuts vorbis by packet times that drift from the sample count, and webm by block times in whole ms,
        # only ffmpeg lands on the same sample
        cut = (start_second is not None or duration is not None) and (head[:4] == b"OggS" and len(head) > 27 and
                                                                     head[27 + head[26]:][:7] == b"\x01vorbis" or
                                                                     head[:4] == b"\x1aE\xdf\xa3") and _ffmpeg.find(cls.converter)

        # pydub hands anything else to ffmpeg
        plain = all(v is None or isinstance(v, numbers.Real) for v in (start_second, duration)) if own else \
            _ffmpeg_time(start_second) and _ffmpeg_time(duration)
        tried = False
        # what macOS reads goes to ffmpeg when there is one: its AAC decoder gives the same bytes on every load, Apple's
        # can differ by 1 in a few samples from one load to the next. Given as another format it goes there too, and
        # ffmpeg refuses it like in pydub
        kind = native_format(behind)
        apple = kind in APPLE_FORMATS and (format is not None and format not in APPLE_FORMATS[kind] or
                                           _ffmpeg.find(cls.converter) is not None)
        if not pydub2.strict and (own or (codec is None and parameters is None)) and not cut and plain and not apple:
            tried = True
            try:
                # a short wav is all in head, opening the file twice more takes longer than the rest
                src = head if own and data is None and len(head) < 65536 else data
                d = _pydub2.Decoder(filename if src is None else src)
                if d.chained and _ffmpeg.find(cls.converter):
                    raise RuntimeError("ffmpeg joins the links")
                stray = b""
                if own:
                    fh = open(filename, "rb") if src is None else None

                    def read_at(at, n):
                        if fh is None:
                            return src[at:at + n]
                        fh.seek(at)
                        return fh.read(n)
                    try:
                        cut_at, stray = _own_wav(head, len(src) if src is not None else os.path.getsize(filename), read_at)
                        if cut_at is not None:
                            d = _pydub2.Decoder(read_at(0, cut_at))
                    finally:
                        if fh is not None:
                            fh.close()
                try:
                    span = None if stray else _span(d, own, start_second, duration)
                except (ArithmeticError, ValueError):
                    # pydub slices the wav and hands it to ffmpeg when that fails
                    raise _Refused()
                if span:
                    start, n, final = span
                    if start:
                        d.seek(start)
                    pcm = read_capped(d, n, lim)
                    fw = d.channels * d.width
                    try:
                        return cls._segment(d, _fit(pcm, len(pcm) // fw, final(len(pcm) // fw), fw, d.rate), narrow)
                    except TooManyMissingFrames:
                        raise _Refused()
                obj = cls._segment(d, read_capped(d, -1, lim) + stray, narrow)
                try:
                    if start_second is None and duration is None:
                        return obj
                    elif start_second is not None and duration is None:
                        return obj[start_second*1000:]
                    elif start_second is None and duration is not None:
                        return obj[:duration*1000]
                    else:
                        return obj[start_second*1000:(start_second+duration)*1000]
                except Exception:
                    raise _Refused()
            except _Refused:
                tried = False
            except RuntimeError:
                if own:
                    obj = cls._pydub_wav_segment(filename, data, head, lim)
                    if obj is not None:
                        try:
                            if start_second is None and duration is None:
                                return obj
                            return obj[None if start_second is None else start_second * 1000:
                                       None if duration is None else ((start_second or 0) + duration) * 1000]
                        except Exception:
                            pass

        own_formats = ("wav", "flac", "mp3", "ogg", "opus", "aiff", "aif", "aifc")
        if tried and _ffmpeg.find(cls.converter) is None and (not head or sniff(head) in own_formats or any(is_format(f) for f in own_formats)):
            with open(filename, "rb") if data is None else BytesIO(data) as f:
                if not needs_ffmpeg(f, head):
                    raise tagged(CouldntDecodeError("cant read this file" + ("" if head else _nothing(filename))), sniff(head), "cant_decode")
            text, hint = _ffmpeg.missing(cls.converter, "this file")
            raise tagged(FFmpegNeeded("cant read this file: " + text), sniff(head), "needs_ffmpeg", hint)
        bits = None
        if cut and not pydub2.strict:
            # ffprobe says fltp for vorbis and opus, which pydub turns into 32 bit, so it need not run for a file the decoder opens
            try:
                _pydub2.Decoder(filename if data is None else data)
                bits = 32
            except RuntimeError:
                pass
        try:
            wav = _ffmpeg.to_wav(cls.converter, None if piped else filename, data, format, codec, parameters, start_second, duration, lim,
                                 not tmp, bits)
        except (CouldntDecodeError, FileNotFoundError) as e:
            e.format = sniff(head) or getattr(e, "format", None)
            if not head and isinstance(e, CouldntDecodeError):
                e.args = (str(e) + _nothing(filename),)
            raise
        obj = decoded(wav)

        if start_second is None and duration is None:
            return obj
        elif start_second is not None and duration is None:
            return obj[0:]
        elif start_second is None and duration is not None:
            return obj[:duration * 1000]
        else:
            return obj[0:duration * 1000]

    @classmethod
    def _pydub_wav_segment(cls, filename, data, head, lim):
        # a wav the decoder refuses and pydub reads on its own, like an odd chunk without its pad byte
        pcm = _pcm_wav(head)
        if pcm is None:
            return None
        h, w = pcm
        fw = w.channels * (4 if w.bits_per_sample == 24 else w.bits_per_sample // 8)
        size = os.path.getsize(filename) if data is None else len(data)
        # the header gives the length, so a wav over the limits fails before it is read
        check_duration(max(0, min(h[-1].size, size - h[-1].position - 8)) // fw, w.sample_rate, fw, lim)
        if data is None:
            with open(filename, "rb") as f:
                data = read_file(f, lim)
        obj = cls(data=data)
        # 24 bit data grows to 32 bit, so the header check above can be short
        check_duration(obj.frame_count(), obj.frame_rate, obj.frame_width, lim)
        return obj

    @classmethod
    def _segment(cls, d, data, narrow=None):
        width = d.width
        if narrow and width != 2:
            data, width = _to_16bit(data, width, narrow == "round"), 2
        return cls(data=data, metadata={
            'sample_width': width,
            'frame_rate': d.rate,
            'channels': d.channels,
            'frame_width': d.channels * width
        })

    @classmethod
    def stream(cls: Type[_S], file: AudioFile, chunk_ms: float = 10000, start_second: Optional[float] = None,
               duration: Optional[float] = None) -> Iterator[_S]:
        """Yields the file in chunk_ms pieces. It reads wav, flac, mp3, ogg, opus, aiff and opus in webm, and m4a and aac
        on macOS and Windows, caf on macOS. A path is not loaded whole, a file object or a fifo is."""
        lim = limits()
        filename = None if hasattr(file, "read") else fsdecode(file)
        data = read_file(file, lim) if filename is None else None
        named = filename
        if filename is not None and os.path.exists(filename) and not os.path.isfile(filename) and not os.path.isdir(filename):
            # a fifo or a device gives its bytes once, so they are read here and not by name
            with open(filename, "rb") as f:
                data, filename = read_file(f, lim), None
        if filename is not None and lim[2] is not None and os.path.isfile(filename):
            check_size(os.path.getsize(filename), lim)
        try:
            d = _pydub2.Decoder(cast(bytes, data) if filename is None else filename)
        except RuntimeError as e:
            if "compressed audio" in str(e):
                # only ffmpeg reads it, so this one is loaded whole
                seg = cls.from_file(BytesIO(cast(bytes, data)) if filename is None else filename,
                                    start_second=start_second, duration=duration)
                step = int(chunk_ms * (seg.frame_rate / 1000.0)) * seg.frame_width
                if step < 1:
                    raise ValueError("chunk_ms is too small")
                return (seg._spawn(seg.raw_data[i:i + step]) for i in range(0, len(seg.raw_data), step))
            if filename is not None:
                # a missing file or a folder raises its own OSError here
                with open(filename, "rb") as f:
                    data = f.read(4096)
            if not data:
                raise CouldntDecodeError("cant read this file" + _nothing(named))
            if (sniff(data[:4096]) in ("wav", "flac", "mp3", "ogg", "opus", "aiff")  # type: ignore[index]
                    or (named or "").lower().endswith((".wav", ".flac", ".mp3", ".ogg", ".opus", ".aiff", ".aif", ".aifc"))):
                with open(filename, "rb") if filename is not None else BytesIO(cast(bytes, data)) as whole:
                    more = needs_ffmpeg(whole, data[:4096])  # type: ignore[index]
                raise CouldntDecodeError("cant read this file" + (", from_file can with ffmpeg" if more else ""))
            raise CouldntDecodeError("stream only reads wav, flac, mp3, ogg, opus, aiff, opus in webm, "
                                     "and most mono or stereo m4a and aac on macOS and Windows. from_file reads the rest with ffmpeg")

        def run(f, *args):
            try:
                return f(*args)
            except RuntimeError:
                raise CouldntDecodeError("cant read this file")
        own = False
        if named is not None and named.lower().endswith(".wav"):
            if filename is None:
                own = _pydub_wav(data[:65536])  # type: ignore[index]
            else:
                with open(filename, "rb") as f:
                    own = _pydub_wav(f.read(65536))
        # a Decimal can only exist once decimal is imported, so it is not imported here
        dec = sys.modules.get("decimal")
        start_second, duration = [float(v) if dec and isinstance(v, dec.Decimal) else v for v in (start_second, duration)]
        span = _span(d, own, start_second, duration) if _ffmpeg_time(start_second) and _ffmpeg_time(duration) else None
        if not span:
            raise ValueError("start_second and duration have to be plain numbers, 0 or more and under 1e12")
        start, n, final = span
        fw = d.channels * d.width
        step = int(chunk_ms * (d.rate / 1000.0))
        if step < 1:
            raise ValueError("chunk_ms is too small")
        # read in whole chunks of over a ms, because the end can change by almost that much
        block = step * -(-(d.rate // 1000 + 1) // step)
        if start:
            run(d.seek, start)
        cap = frame_cap(d.rate, fw, lim)

        def split(d, data):
            for i in range(0, len(data), step * fw):
                yield cls._segment(d, data[i:i + step * fw])

        def chunks(d):
            try:
                yield  # primed by next(gen) below
                k = block if n < 0 else min(block, n)
                # one frame past the limits at most, like read_capped
                prev = run(d.read, k if cap < 0 else min(k, cap))
                got = len(prev) // fw
                check_duration(got, d.rate, fw, lim)
                while True:
                    k = block if n < 0 else min(block, n - got)
                    if cap >= 0:
                        k = min(k, cap - got)
                    cur = run(d.read, k) if k > 0 else b""
                    got += len(cur) // fw
                    try:
                        check_duration(got, d.rate, fw, lim)
                    except CouldntDecodeError:
                        yield from split(d, prev)
                        raise
                    # at the end of duration too, what comes last can be shorter than the cut below
                    if k <= 0 or len(cur) < k * fw or got == n:
                        break
                    yield from split(d, prev)
                    prev = cur
                # only the end can change, by under a ms, so it stays inside the last two blocks
                yield from split(d, _fit(prev + cur, got, final(got), fw, d.rate))
            finally:
                # early python 3.12 releases close a generator outside a try without clearing its locals
                del d

        # a generator closed before it starts never runs the finally, and python 3.12 then keeps the file open
        gen = chunks(d)
        next(gen)
        return gen

    @classmethod
    def from_mp3(cls: Type[_S], file: AudioFile, parameters: Optional[List[str]] = None) -> _S:
        """from_file with format='mp3'."""
        return cls.from_file(file, 'mp3', parameters=parameters)

    @classmethod
    def from_flv(cls: Type[_S], file: AudioFile, parameters: Optional[List[str]] = None) -> _S:
        """from_file with format='flv'. Needs ffmpeg."""
        return cls.from_file(file, 'flv', parameters=parameters)

    @classmethod
    def from_ogg(cls: Type[_S], file: AudioFile, parameters: Optional[List[str]] = None) -> _S:
        """from_file with format='ogg'."""
        return cls.from_file(file, 'ogg', parameters=parameters)

    @classmethod
    def from_wav(cls: Type[_S], file: AudioFile, parameters: Optional[List[str]] = None) -> _S:
        """from_file with format='wav'."""
        return cls.from_file(file, 'wav', parameters=parameters)

    @classmethod
    def from_raw(cls: Type[_S], file: AudioFile, **kwargs: Any) -> _S:
        """Loads raw pcm. Needs sample_width, frame_rate and channels as keyword arguments."""
        return cls.from_file(file, 'raw', sample_width=kwargs['sample_width'], frame_rate=kwargs['frame_rate'],
                             channels=kwargs['channels'])

    @classmethod
    def _from_safe_wav(cls, file):
        file, close_file = _fd_or_path_or_tempfile(file, 'rb', tempfile=False)
        file.seek(0)
        obj = cls(data=file)
        if close_file:
            file.close()
        return obj

    def export(self, out_f: Optional[AudioFile] = None, format: Optional[str] = None, codec: Optional[str] = None,
               bitrate: Union[str, int, None] = None, parameters: Optional[List[str]] = None,
               tags: Optional[Dict[str, Any]] = None, id3v2_version: str = '4',
               cover: Union[str, "os.PathLike[str]", bytes, None] = None,
               chapters: Optional[Iterable[Tuple[float, float, str]]] = None) -> IO[bytes]:
        """
        Export an AudioSegment to a file with given options

        out_f (string):
            Path to destination audio file. Also accepts os.PathLike objects on
            python >= 3.6

        format (string)
            Format for destination audio file, taken from the extension of out_f when left out (mp3 if unknown).
            ('mp3', 'wav', 'raw', 'ogg' or other ffmpeg/avconv supported files)

        codec (string)
            Codec used to encode the destination file.

        bitrate (string)
            Bitrate used when encoding destination file. (64, 92, 128, 256, 312k...)
            Each codec accepts different bitrate arguments so take a look at the
            ffmpeg documentation for details (bitrate usually shown as -b, -ba or
            -a:b).

        parameters (list of strings)
            Aditional ffmpeg/avconv parameters

        tags (dict)
            Set metadata information to destination files
            usually used as tags. ({title='Song Title', artist='Song Artist'})

        id3v2_version (string)
            Set ID3v2 version for tags. (default: '4')

        cover (file)
            Set cover for audio file from image file. (png or jpg) Also takes the bytes read_cover gives.

        chapters (list of (start_ms, end_ms, title))
            Set the chapters of an mp3, m4a, m4b or mp4 file, like the list read_chapters gives. Other formats
            only take an empty one.
        """
        id3v2_allowed_versions = ['3', '4']

        if format is None:
            ext = ""
            if isinstance(out_f, (basestring, os.PathLike)):
                ext = os.path.splitext(fsdecode(out_f))[1][1:].lower()
            ext = "aiff" if ext == "aif" else ext
            format = ext if ext in ("wav", "flac", "ogg", "opus", "mp3", "m4a", "m4b", "mp4", "aac", "webm", "aiff") and not pydub2.strict else "mp3"

        if chapters is not None:
            # what read_chapters gives for a file without chapters is fine for every format
            chapters = list(chapters)
            _ffmpeg.check_format(chapters or None, format)
            chapters = _ffmpeg.chapter_list(chapters, len(self))

        if format in ("raw", "pcm") and (codec is not None or parameters is not None):
            raise AttributeError(
                    'Can not invoke ffmpeg when export format is "raw"; '
                    'specify an ffmpeg raw format like format="s16le" instead '
                    'or call export(format="raw") with no codec or parameters')

        if format in ("raw", "pcm"):
            return _write_out(out_f, self._data)

        int(self.frame_count())  # pydub calls it for the wav header and a subclass can override it

        # a program or a subclass can put its own codec here
        if codec is None and (format != "wav" or parameters is not None):
            codec = self.DEFAULT_CODECS.get(format)

        if codec is not None or parameters is not None or format != "wav":
            args = [] if parameters is None else list(parameters)
            if codec is not None:
                args.append(codec)
            if bitrate is not None and not isinstance(bitrate, int):
                args.append(bitrate)
            for arg in args:
                if b"\0" in os.fsencode(arg):
                    raise ValueError("embedded null byte")

        # a partial last frame is dropped, the encoders take whole frames only
        fw = self.channels * self.sample_width
        pcm = self._data[:len(self._data) // fw * fw]

        if format == "ogg" and codec == "libopus" and parameters is None and cover is None and not pydub2.strict:
            format = "opus"  # the same file, what voice messages in Telegram and Discord want
        own = codec is None or codec == _OWN_CODECS.get(format)
        # wav ignores tags and bitrate in pydub too
        native = own and parameters is None and (
                format == "wav" or (format in ("flac", "ogg", "opus") and cover is None and not pydub2.strict)) and \
                not (format == "opus" and not 100 <= self.frame_rate <= 768000)
        rate = 0
        if native and bitrate is not None and format != "wav":
            rate = _bits_per_second(bitrate, format, self.channels, self.converter)
            native = rate is not None
        if format == "aiff" and own and parameters is None and tags is None and cover is None and not pydub2.strict and \
                bitrate is None and self.sample_width == 2 and 0 < self.frame_rate < 2 ** 31 and self.channels <= 2 and len(pcm) < 2 ** 31 - 64:
            # 8, 24 and 32 bit audio is turned into 16 bit by ffmpeg, and it adds a channel layout chunk for more than two channels
            return _write_out(out_f, _aiff_head(pcm, round(self.frame_rate), self.channels), _aiff_big_endian(pcm))
        # webm takes what the opus encoder gives. shortcut: tags go to ffmpeg, the matroska tags are not written here
        if format == "webm" and codec in (None, "libopus") and parameters is None and tags is None and cover is None and \
                not pydub2.strict and 100 <= self.frame_rate <= 768000:
            rate = 0 if bitrate is None else _bits_per_second(bitrate, "opus", self.channels, self.converter)
            if rate is not None:
                ogg = _encode(pcm, self.frame_rate, self.channels, self.sample_width, "opus", rate, [])
                return _write_out(out_f, _ogg_to_webm(ogg))
        if native:
            if format not in ("ogg", "opus"):
                rate = 0
            data, width = pcm, self.sample_width
            if format == "flac" and width == 4:
                # ffmpeg writes 32 bit audio as 24 bit flac
                data, width = _pydub2.lin2lin(data, 4, 3), 3
            if format == "wav" and self.frame_rate >= 2 ** 31:
                return _write_out(out_f, _wav_high_rate(data, self.frame_rate, self.channels, width))
            if format == "wav" and width in (2, 4):
                # 8 bit is unsigned in a wav, 16 and 32 bit go out as they are
                try:
                    head = _pydub2.wav_head(data, round(self.frame_rate), self.channels, width)
                except RuntimeError as e:
                    raise tagged(CouldntEncodeError(str(e)), "wav", "cant_encode")
                return _write_out(out_f, head, data)
            # a file opened here takes flac a block at a time, so the file is not held whole next to the blocks
            parts = format == "flac" and (out_f is None or isinstance(out_f, (basestring, os.PathLike)))
            try:
                out = _encode(data, self.frame_rate, self.channels, width, format, rate,
                              [] if tags is None or format == "wav" else _vorbis_tags(tags, format), parts=parts)
            except CouldntEncodeError:
                text = format == "ogg" and rate and _vorbis_bitrate_text(bitrate, rate, self.frame_rate, self.channels, width)
                if text:
                    raise tagged(CouldntEncodeError(text), format, "cant_encode")
                raise
            if parts:
                return _write_out(out_f, *out)
            if format == "wav" and out[40] & 1 and not wave_pads_odd_data():
                out = riff_without_pad(out[:-1])
            return _write_out(out_f, out)

        if tags is not None:
            if not isinstance(tags, dict):
                raise InvalidTag("Tags must be a dictionary.")
            if format == 'mp3' and id3v2_version not in id3v2_allowed_versions:
                raise InvalidID3TagVersion(
                    "id3v2_version not allowed, allowed versions: %s" % id3v2_allowed_versions)

        if format in ("wav", "flac") and (codec or parameters) and cover is None and tags is None and not pydub2.strict:
            out = _export_pcm(self, format, codec, parameters)
            if out is not None:
                return _write_out(out_f, out)

        # with ffmpeg the cover goes through it as mjpeg like in pydub, without it lame writes the image as it is
        if format == "mp3" and own and (cover is None or _ffmpeg.find(self.converter) is None) and not pydub2.strict:
            if bitrate is not None:
                _bits_per_second(bitrate, format, self.channels, self.converter)
            if _mp3.available():
                mp3 = _mp3.encode(pcm, self.frame_rate, self.channels, self.sample_width,
                                  bitrate, tags, id3v2_version, parameters, self.converter, cover)
                if mp3 is not None:
                    return _write_mp3(out_f, mp3, chapters)
            elif _ffmpeg.find(self.converter) is None and cover is None:
                # with a cover, below raises pydub's error for a bad one or says ffmpeg is needed for it
                raise tagged(FileNotFoundError("ffmpeg not found, pip install pydub2-mp3 to write mp3 without it"),
                             "mp3", "needs_ffmpeg", 'pip install "pydub2[mp3]"')

        why = None
        if format in ("wav", "flac", "ogg", "opus", "mp3") and not pydub2.strict:
            if cover is not None:
                why = "the cover"
            elif not own and not (format == "wav" and codec in ("pcm_s16le", "pcm_s24le", "pcm_s32le")):
                # the built in wav writer has these, so they are not why ffmpeg is needed
                why = "the %s codec" % codec
            elif parameters is not None:
                why = format + " with these parameters"
            elif format == "opus" and self.frame_rate < 100:
                why = "opus below 100 Hz"
            elif format == "opus" and self.frame_rate > 768000:
                why = "opus above 768 kHz"
        if self.sample_width in (2, 4) and round(self.frame_rate) < 2 ** 31:
            # head and samples go to ffmpeg in a file as they are, without a copy of the samples in a wav
            try:
                wav = (_pydub2.wav_head(pcm, round(self.frame_rate), self.channels, self.sample_width), pcm)
            except RuntimeError as e:
                text = "ffmpeg gets the audio as a wav, which holds 4 GB at most. AudioSegment.writer writes longer audio" \
                    if len(pcm) >= 2 ** 32 - 36 else str(e)
                raise tagged(CouldntEncodeError(text), "wav", "cant_encode")
        else:
            wav = _encode(pcm, self.frame_rate, self.channels, self.sample_width, "wav")
        if format == "mp3":
            return _write_mp3(out_f, _ffmpeg.from_wav(self.converter, wav, format, codec, bitrate, parameters, tags,
                                                      id3v2_version, cover, why), chapters)
        return _write_out(out_f, _ffmpeg.from_wav(self.converter, wav, format, codec, bitrate, parameters, tags,
                                                  id3v2_version, cover, why, chapters=chapters))

    @classmethod
    def writer(cls, out_f: AudioFile, format: Optional[str] = None, bitrate: Union[str, int, None] = None,
               tags: Optional[Dict[str, Any]] = None, cover: Union[str, "os.PathLike[str]", bytes, None] = None,
               chapters: Optional[Iterable[Tuple[float, float, str]]] = None) -> Writer:
        """
        A file to write a segment at a time, for audio too long to hold in memory. Use it in a with block:

            with AudioSegment.writer("book.mp3") as out:
                for chunk in AudioSegment.stream("book.wav"):
                    out.write(chunk + 3)

        format is taken from the extension when left out. wav, flac, ogg, opus and mp3 are built in like in export,
        the rest goes to ffmpeg. bitrate and tags are those of export. cover is an image for mp3, m4a, m4b and mp4, a
        path or the bytes read_cover gives. chapters is a list of (start_ms, end_ms, title) for the same formats. It is
        read when the file is closed, so give an empty list and append to it while you write.

        The first segment sets the rate, channels and sample width, later ones are converted to it one at a time. A lower
        rate loses up to a few frames for each segment, so with very short ones join them before you write.
        """
        return Writer(out_f, format, bitrate, tags, cover, cls.converter, chapters)

    @classmethod
    def from_numpy(cls: Type[_S], array: numpy.ndarray, frame_rate: int) -> _S:
        """array is (n,) or (n, channels), int8/16/32 as is, float32/64 in -1..1 becomes 16 bit"""
        import numpy as np
        array = np.asarray(array)
        if array.dtype.kind == "f" and array.ndim in (1, 2):
            # float16 has no 32767, it rounds it to 32768 and that wraps around
            kind = np.promote_types(array.dtype, np.float32)
            # a block at a time, the steps on a long array would each hold a copy of it
            out = np.empty(array.shape, np.int16)
            for i in range(0, len(array), 65536):
                out[i:i + 65536] = np.rint(np.clip(array[i:i + 65536].astype(kind, copy=False), -1, 1) * 32767)
            array = out
        if array.dtype not in (np.int8, np.int16, np.int32) or array.ndim not in (1, 2):
            raise ValueError("need a 1d or 2d array of int8, int16, int32, float32 or float64")
        return cls(np.ascontiguousarray(array).tobytes(), sample_width=array.dtype.itemsize,
                   frame_rate=frame_rate, channels=array.shape[1] if array.ndim == 2 else 1)

    def to_numpy(self) -> numpy.ndarray:
        """
        The samples as an array of shape (frames, channels) in the segment's integer type, int8, int16 or int32.
        Needs numpy.
        """
        import numpy as np
        return np.frombuffer(self._data, dtype="int%d" % (self.sample_width * 8)).reshape(-1, self.channels).copy()

    def get_frame(self, index: int) -> bytes:
        """The bytes of frame number index, one sample per channel."""
        frame_start = index * self.frame_width
        frame_end = frame_start + self.frame_width
        return self._data[frame_start:frame_end]

    def frame_count(self, ms: Optional[float] = None) -> float:
        """
        returns the number of frames for the given number of milliseconds, or
            if not specified, the number of frames in the whole AudioSegment
        """
        if ms is not None:
            return ms * (self.frame_rate / 1000.0)
        else:
            try:
                size = len(self.__dict__["_data"])
            except KeyError:
                size = self._size()
            return float(size // self.frame_width)

    def set_sample_width(self: _S, sample_width: int) -> _S:
        """The same audio with 1, 2, 3 or 4 bytes per sample. 3 is kept as 4, as in pydub."""
        if sample_width == self.sample_width:
            return self

        _c_int(sample_width)
        if sample_width == 3:
            # kept in 4 bytes like 24 bit audio is on load
            return self._spawn(
                _pydub2.widen24(self._data, self.sample_width),
                overrides={'sample_width': 4, 'frame_width': self.channels * 4}
            )

        frame_width = self.channels * sample_width

        return self._spawn(
            _pydub2.lin2lin(self._data, self.sample_width, sample_width),
            overrides={'sample_width': sample_width, 'frame_width': frame_width}
        )

    def set_frame_rate(self: _S, frame_rate: int, resample_quality: Optional[str] = None) -> _S:
        """resample_quality="high" uses a proper resampler instead of pydub's ratecv"""
        if resample_quality not in (None, "high"):
            raise ValueError("resample_quality must be None or 'high'")

        if frame_rate == self.frame_rate:
            return self

        try:
            if self._data and resample_quality == "high":
                converted = _pydub2.resample(self._data, self.frame_rate, self.channels,
                                             self.sample_width, frame_rate)
            elif self._data:
                converted = _pydub2.ratecv(self._data, self.sample_width,
                                           self.channels, _audioop_int(self.frame_rate),
                                           _audioop_int(frame_rate))
            else:
                converted = self._data
        except TypeError:
            # audioop's text for a rate that is no int, like 22050.0, the core would show its signature
            operator.index(_audioop_int(self.frame_rate))
            _c_int(operator.index(_audioop_int(frame_rate)))
            raise

        return self._spawn(data=converted,
                           overrides={'frame_rate': frame_rate})

    def set_channels(self: _S, channels: int) -> _S:
        """
        The same audio with this many channels. Stereo to mono averages the two, mono to stereo copies it, and mono
        to more channels copies it to each. Other changes raise ValueError.
        """
        if channels == self.channels:
            return self

        if channels == 2 and self.channels == 1:
            fn = _pydub2.tostereo
            frame_width = self.frame_width * 2
            fac = 1
            converted = fn(self._data, self.sample_width, fac, fac)
        elif channels == 1 and self.channels == 2:
            fn = _pydub2.tomono
            frame_width = self.frame_width // 2
            fac = 0.5  # type: ignore[assignment]
            converted = fn(self._data, self.sample_width, fac, fac)
        elif channels == 1:
            converted = _pydub2.downmix(self._data, self.sample_width, self.channels)
            frame_width = self.frame_width // self.channels
        elif self.channels == 1:
            converted = AudioSegment.from_mono_audiosegments(*[self] * channels)._data
            frame_width = self.frame_width * channels
        else:
            raise ValueError(
                "AudioSegment.set_channels only supports mono-to-multi channel and multi-to-mono channel conversion")

        return self._spawn(data=converted,
                           overrides={
                               'channels': channels,
                               'frame_width': frame_width})

    def split_to_mono(self: _S) -> List[_S]:
        """One mono segment per channel."""
        if self.channels == 1:
            return [self]

        # pydub puts the samples in an array first, which fails for a width with no array type or a part of a sample
        if len(self._data) % array.array(self.array_type).itemsize:
            raise ValueError("bytes length not a multiple of item size")
        return [
            self._spawn(_pydub2.channel(self._data, self.sample_width, self.channels, i),
                        overrides={"channels": 1, "frame_width": self.sample_width})
            for i in range(self.channels)
        ]

    @property
    def rms(self) -> int:
        """The root mean square of all samples."""
        return _pydub2.rms(self._data, self.sample_width)

    @property
    def dBFS(self) -> float:
        """The rms in dB relative to full scale, -inf for silence."""
        rms = self.rms
        if not rms:
            return -float("infinity")
        return ratio_to_db(rms / self.max_possible_amplitude)

    @property
    def max(self) -> int:
        """The largest absolute sample value."""
        return _pydub2.max(self._data, self.sample_width)

    @property
    def max_possible_amplitude(self) -> float:
        """Half of 2 ** bits per sample, 32768.0 for 16 bit."""
        bits = self.sample_width * 8
        max_possible_val = (2 ** bits)

        # since half is above 0 and half is below the max amplitude is divided
        return max_possible_val / 2

    @property
    def max_dBFS(self) -> float:
        """The peak in dB relative to full scale."""
        return ratio_to_db(self.max, self.max_possible_amplitude)

    def loudness(self) -> float:
        """integrated loudness in LUFS (EBU R128), -inf for silence"""
        if not self._data:
            return -float("inf")
        rate = check_rate(self.frame_rate, "measure loudness")
        return _pydub2.loudness(self._data, rate, self.channels, self.sample_width)

    @property
    def duration_seconds(self) -> float:
        """The length in seconds."""
        return self.frame_rate and self.frame_count() / self.frame_rate or 0.0

    def get_dc_offset(self, channel: int = 1) -> float:
        """
        Returns a value between -1.0 and 1.0 representing the DC offset of a
        channel (1 for left, 2 for right).
        """
        if not 1 <= channel <= 2:
            raise ValueError("channel value must be 1 (left) or 2 (right)")

        if self.channels == 1:
            data = self._data
        elif channel == 1:
            data = _pydub2.tomono(self._data, self.sample_width, 1, 0)
        else:
            data = _pydub2.tomono(self._data, self.sample_width, 0, 1)

        return float(_pydub2.avg(data, self.sample_width)) / self.max_possible_amplitude

    def remove_dc_offset(self: _S, channel: Optional[int] = None, offset: Optional[float] = None) -> _S:
        """
        Removes DC offset of given channel. Calculates offset if it's not given.
        Offset values must be in range -1.0 to 1.0. If channel is None, removes
        DC offset from all available channels.
        """
        if channel and not 1 <= channel <= 2:
            raise ValueError("channel value must be None, 1 (left) or 2 (right)")

        if offset and not -1.0 <= offset <= 1.0:
            raise ValueError("offset value must be in range -1.0 to 1.0")

        if offset:
            offset = int(round(offset * self.max_possible_amplitude))

        def remove_data_dc(data, off):
            if not off:
                off = _pydub2.avg(data, self.sample_width)
            try:
                return _pydub2.bias(data, self.sample_width, -off)
            except TypeError:
                raise ValueError("offset does not fit in the sample width")

        if self.channels == 1:
            return self._spawn(data=remove_data_dc(self._data, offset))

        if len(self._data) % (self.sample_width * 2):
            raise ValueError("not a whole number of samples")
        # left and right are the even and the odd samples, each gets its own offset
        offsets = [0, 0]
        for i in (0, 1):
            if not channel or channel == i + 1:
                offsets[i] = offset or _pydub2.avg(self._data, self.sample_width, 2, i)  # type: ignore[assignment]
        try:
            data = _pydub2.bias_pairs(self._data, self.sample_width, -offsets[0], -offsets[1])
        except TypeError:
            raise ValueError("offset does not fit in the sample width")
        return self._spawn(data=data)

    def apply_gain(self: _S, volume_change: float) -> _S:
        """
        The audio volume_change dB louder, or quieter when it is negative. Samples past full scale are clipped. seg
        + 6 does the same.
        """
        return self._spawn(data=_pydub2.mul(self._data, self.sample_width,
                                            db_to_float(float(volume_change))))

    def overlay(self: _S, seg: AudioSegment, position: float = 0, loop: bool = False, times: Optional[int] = None,
                gain_during_overlay: Optional[float] = None) -> _S:
        """
        Overlay the provided segment on to this segment starting at the
        specificed position and using the specfied looping beahvior.

        seg (AudioSegment):
            The audio segment to overlay on to this one.

        position (optional int):
            The position to start overlaying the provided segment in to this
            one.

        loop (optional bool):
            Loop seg as many times as necessary to match this segment's length.
            Overrides times.

        times (optional int):
            Loop seg the specified number of times or until it matches this
            segment's length. 1 means once, 2 means twice, ... 0 would make the
            call a no-op
        gain_during_overlay (optional int):
            Changes this segment's volume by the specified amount during the
            duration of time that seg is overlaid on top of it. When negative,
            this has the effect of 'ducking' the audio under the overlay.
        """

        if loop:
            # match loop=True's behavior with new times (count) mechinism.
            times = -1
        elif times is None:
            # no times specified, just once through
            times = 1
        elif times == 0:
            # it's a no-op, make a copy since we never mutate
            return self._spawn(self._data)

        seg1, seg2 = AudioSegment._sync(self, seg)
        sample_width = seg1.sample_width
        spawn = seg1._spawn

        head = seg1._piece(None, position)

        # drop down to the raw data
        seg1 = seg1._piece(position, None)
        seg2 = seg2._data
        remaining = len(seg1)
        n = -(-remaining // len(seg2)) if seg2 else 0
        if not times:
            n = 0
        elif remaining > len(seg2):
            # a times that never counts down to 0 loops to the end, like negative
            try:
                if times > 0 and times % 1 == 0:
                    n = min(n, int(times))
            except TypeError:
                pass
            # pydub counts times down as it loops, so what cannot be counted fails
            times -= 1
        pos = min(remaining, len(seg2) * n)
        gain = db_to_float(float(gain_during_overlay)) if gain_during_overlay else None
        if gain is not None and self.sample_width != sample_width:
            # pydub scales with the width of self, whatever the sync made of the data
            seg1 = b"".join([_pydub2.mul(seg1[:pos], self.sample_width, gain), seg1[pos:]])
            gain = None

        return spawn(data=_pydub2.mix(head, seg1, seg2, sample_width, pos, gain))

    def append(self: _S, seg: AudioSegment, crossfade: float = 100, equal_power: bool = False) -> _S:
        """
        seg after this segment, with crossfade ms (100 by default) where the end of this one fades into the start of
        seg. seg + other appends without a crossfade. The middle of the crossfade is quieter than the rest, also in
        pydub. equal_power=True keeps the loudness even, for two different sounds like two songs.
        """
        seg1, seg2 = AudioSegment._sync(self, seg)

        if not crossfade:
            cls = type(seg1)
            if _hooked(cls):
                return seg1._spawn(seg1._data + seg2._data)
            # joined on first read of _data, so seg += chunk in a loop stays linear. _parts is (the parts before, the last
            # one, the size of it all)
            d = seg1.__dict__
            parts = None if "_data" in d else d.get("_parts")
            return seg1._plus(parts, seg2._data) if parts else seg1._plus(None, seg1._data, seg2._data)
        elif crossfade > len(self):
            raise ValueError("Crossfade is longer than the original AudioSegment ({}ms > {}ms)".format(
                crossfade, len(self)
            ))
        elif crossfade > len(seg):
            raise ValueError("Crossfade is longer than the appended AudioSegment ({}ms > {}ms)".format(
                crossfade, len(seg)
            ))

        cut = seg1._cut_end(crossfade)
        if equal_power:
            a, b = bytes(cut[1]._data if cut else seg1._piece(-crossfade, None)), bytes(seg2._piece(None, crossfade))
            # the two can differ by a frame, and the last one of a raw segment can be cut short
            n = min(len(a), len(b)) // seg1.frame_width * seg1.frame_width
            mix = a[:len(a) - n] + _pydub2.crossfade(a[len(a) - n:], b[:n], seg1.sample_width, seg1.channels) + b[n:]
        else:
            xf = (cut[1] if cut else seg1[-crossfade:]).fade(to_gain=-120, start=0, end=float('inf'))
            xf *= seg2[:crossfade].fade(from_gain=-120, start=0, end=float('inf'))
            mix = xf._data

        rest = seg2._piece(crossfade, None)
        # max_file_size held the result when it was read back from a temporary file, so it still does
        if cut:
            check_size((cut[0][2] if cut[0] else 0) + len(mix) + len(rest), limits())
            return seg1._plus(cut[0], mix, rest)
        parts = [seg1._piece(None, -crossfade), mix, rest]
        check_size(sum(map(len, parts)), limits())
        return seg1._spawn(data=parts)

    def _coarse_fade(self, from_gain, to_gain, start, end, duration, from_power):
        """The bytes of a fade with one gain step per ms, or None when the loop in fade has to run."""
        cls = type(self)
        if (type(start) is not int or type(duration) is not int or start < 0 or self.frame_rate < 500
                or type(self.sample_width) is not int or type(self.channels) is not int
                or self.frame_width != self.sample_width * self.channels or len(self._data) % self.frame_width
                or _hooked(cls, _SLICE_HOOKS + _SPAWN_HOOKS)):
            return None
        try:
            to_power = db_to_float(to_gain)
        except Exception:
            return None
        # chunks past the end are empty
        count = min(duration, max(0, int(len(self) - start) + 2))
        return _pydub2.fade(self._piece(None, start), from_power if from_gain != 0 else None, self._data,
                            self.sample_width, self.channels, self.frame_rate / 1000.0, start, count, from_power,
                            (to_power - from_power) / duration, self._piece(end, None),
                            to_power if to_gain != 0 else None)

    def fade(self: _S, to_gain: float = 0, from_gain: float = 0, start: Optional[float] = None, end: Optional[float] = None,
             duration: Optional[float] = None) -> _S:
        """
        Fade the volume of this audio segment.

        to_gain (float):
            resulting volume_change in db

        start (int):
            default = beginning of the segment
            when in this segment to start fading in milliseconds

        end (int):
            default = end of the segment
            when in this segment to stop fading in milliseconds

        duration (int):
            default = until the end of the audio segment
            the duration of the fade
        """
        if None not in [duration, end, start]:
            raise TypeError('Only two of the three arguments, "start", '
                            '"end", and "duration" may be specified')

        # no fade == the same audio
        if to_gain == 0 and from_gain == 0:
            return self

        start = min(len(self), start) if start is not None else None
        end = min(len(self), end) if end is not None else None

        if start is not None and start < 0:
            start += len(self)
        if end is not None and end < 0:
            end += len(self)

        if duration is not None and duration < 0:
            raise InvalidDuration("duration must be a positive integer")

        if duration is None and (start is None or end is None):
            # the documented defaults, pydub raises TypeError when one of the two is left out. the one that is given stays
            # inside the audio, or start=-10**9 is a fade of 10**9 ms
            start = 0 if start is None else max(start, 0)
            end = len(self) if end is None else max(end, 0)

        if duration:
            if start is not None:
                end = start + duration
            elif end is not None:
                start = end - duration
            elif not duration > 100:
                # with no position pydub divides by zero frames here, and above 100 ms adds to None
                raise ZeroDivisionError("float division by zero")
        else:
            duration = end - start  # type: ignore[operator]

        from_power = db_to_float(from_gain)

        if not duration and not len(self):
            return self  # under half a ms, pydub divides by zero frames here

        if duration > 100:
            data = self._coarse_fade(from_gain, to_gain, start, end, duration, from_power)
            if data is not None:
                return self._spawn(data=data)

        output = []

        # original data - up until the crossfade portion, as is
        before_fade = self._piece(None, start)
        if from_gain != 0:
            before_fade = _pydub2.mul(before_fade,
                                      self.sample_width,
                                      from_power)
        output.append(before_fade)

        gain_delta = db_to_float(to_gain) - from_power

        # fades longer than 100ms can use coarse fading (one gain step per ms),
        # shorter fades will have audible clicks so they use precise fading
        # (one gain step per sample)
        if duration > 100:
            scale_step = gain_delta / duration

            # chunks past the end are empty, below 500 hz they raise at the first one
            last = duration if self.frame_rate < 500 else max(0, int(len(self) - start) + 2)  # type: ignore[operator]
            for i in range(duration)[:last]:  # type: ignore[arg-type, index]
                volume_change = from_power + (scale_step * i)
                chunk = self[start + i]  # type: ignore[operator]
                output.append(_pydub2.mul(chunk._data,
                                          self.sample_width,
                                          volume_change))
        else:
            start_frame = self.frame_count(ms=start)
            end_frame = self.frame_count(ms=end)
            fade_frames = end_frame - start_frame
            scale_step = gain_delta / (fade_frames or 1)

            frames = int(fade_frames)
            # a numpy.float32 position is counted in its own precision, which only the loop below does like pydub
            fast = isinstance(start_frame, float) and isinstance(scale_step, float) and \
                not _hooked(type(self), ("get_frame", "frame_count") + _SPAWN_HOOKS) and 0 <= start_frame < 2 ** 53 and \
                frames < 2 ** 53 and type(self.sample_width) is type(self.channels) is int and \
                self.frame_width == self.sample_width * self.channels and not len(self._data) % self.frame_width
            if fast:
                output.append(_pydub2.fade_frames(self._data, self.sample_width, self.channels, start_frame, frames,
                                                  from_power, scale_step))
            for i in range(0 if fast else frames):
                volume_change = from_power + (scale_step * i)
                sample = self.get_frame(int(start_frame + i))
                sample = _pydub2.mul(sample, self.sample_width, volume_change)

                output.append(sample)

        # original data after the crossfade portion, at the new volume
        after_fade = self._piece(end, None)
        if to_gain != 0:
            after_fade = _pydub2.mul(after_fade,
                                     self.sample_width,
                                     db_to_float(to_gain))
        output.append(after_fade)

        return self._spawn(data=output)

    def fade_out(self: _S, duration: float) -> _S:
        """Fades the last duration ms out to silence."""
        return self.fade(to_gain=-120, duration=duration, end=float('inf'))

    def fade_in(self: _S, duration: float) -> _S:
        """Fades the first duration ms in from silence."""
        return self.fade(from_gain=-120, duration=duration, start=0)

    def reverse(self: _S) -> _S:
        """The audio played backwards."""
        return self._spawn(
            data=_pydub2.reverse(self._data, self.sample_width)
        )

    if TYPE_CHECKING:
        # the effects are put on the class when pydub2.effects is imported, these tell a type checker about them.
        # tests/test_typing.py keeps them the same as in effects.py
        def apply_gain_stereo(self: _S, left_gain: float = 0.0, right_gain: float = 0.0) -> _S: ...
        def apply_mono_filter_to_each_channel(self: _S, filter_fn: Callable[[AudioSegment], AudioSegment]
                                              ) -> _S: ...
        def bass(self: _S, gain_db: float, freq: float = 100) -> _S: ...
        def treble(self: _S, gain_db: float, freq: float = 3000) -> _S: ...
        def compress_dynamic_range(self: _S, threshold: float = -20.0, ratio: float = 4.0, attack: float = 5.0,
                                   release: float = 50.0) -> _S: ...
        def invert_phase(self: _S, channels: Tuple[int, int] = (1, 1)) -> _S: ...
        def normalize(self: _S, headroom: float = 0.1, target_lufs: Optional[float] = None) -> _S: ...
        def pan(self: _S, pan_amount: float) -> _S: ...
        def pitch_shift(self: _S, semitones: float) -> _S: ...
        def speedup(self: _S, playback_speed: float = 1.5, chunk_size: int = 150, crossfade: int = 25) -> _S: ...
        def strip_silence(self: _S, silence_len: int = 1000, silence_thresh: float = -16,
                          padding: int = 100) -> _S: ...
        def time_stretch(self: _S, rate: float) -> _S: ...
        # pydub2.scipy_effects swaps these two for its own and adds the other two
        def high_pass_filter(self: _S, *args: Any, **kwargs: Any) -> _S: ...
        def low_pass_filter(self: _S, *args: Any, **kwargs: Any) -> _S: ...
        def band_pass_filter(self: _S, *args: Any, **kwargs: Any) -> _S: ...
        def eq(self: _S, *args: Any, **kwargs: Any) -> _S: ...

    def _repr_html_(self):
        src = """
                    <audio controls>
                        <source src="data:audio/mpeg;base64,{base64}" type="audio/mpeg"/>
                        Your browser does not support the audio element.
                    </audio>
                  """
        fh = self.export()
        data = base64.b64encode(fh.read()).decode('ascii')
        return src.format(base64=data)


from . import effects


if not TYPE_CHECKING:
    _audioop = _audioop_for(__name__, [("tempfile", ("TemporaryFile", "NamedTemporaryFile"))])

    def __getattr__(name):
        if name == "WAVE_PADS":
            # the wave module pydub writes with counts the pad byte of odd data from python 3.15 on, the core always does
            return wave_pads_odd_data()
        return _audioop(name)


# import * gives the names __getattr__ makes too, as in pydub
__all__ = [n for n in dir() if not n.startswith("_")] + ["TemporaryFile", "NamedTemporaryFile"]
