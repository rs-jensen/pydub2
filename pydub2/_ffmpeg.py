import errno
import numbers
import os
import struct
import sys
from contextvars import ContextVar
from io import BytesIO

import pydub2
from ._lazy import Lazy
json, re, shutil, tempfile = (Lazy(n) for n in ("json", "re", "shutil", "tempfile"))
from .exceptions import CouldntDecodeError, CouldntEncodeError, tagged
from .logging_utils import log_conversion
from .utils import _using, both_demuxers, check_duration, extra_ffmpeg, get_prober_name, last_line, limits, mediainfo_json, source, timeout, which
from .utils import run as run_command


# a list here gets every ffmpeg command of this thread, doctor asks this way whether a load used ffmpeg
_seen = ContextVar("seen", default=None)


# the names ffmpeg has for the formats people write as an extension
MUXERS = {"m4a": "ipod", "m4b": "ipod", "aac": "adts", "wma": "asf", "mka": "matroska"}
# what a cover and chapters can go into
COVERS = ("mp3", "m4a", "m4b", "mp4")


def image_type(data):
    for magic, name in ((b"\xff\xd8\xff", "jpeg"), (b"\x89PNG\r\n\x1a\n", "png"), (b"GIF8", "gif"), (b"BM", "bmp"),
                        (b"II*\0", "tiff"), (b"MM\0*", "tiff"), (b"RIFF", "webp")):
        if data[:len(magic)] == magic:
            return name


def cover_args(cover, format, at=1):
    # at is which input of the command it is
    args = ["-protocol_whitelist", "file", "-i", "file:" + cover, "-map", "0", "-map", str(at), "-c:v", "mjpeg"]
    return args + ([] if format == "mp3" else ["-disposition:v", "attached_pic"])


def check_format(chapters, format):
    if chapters is not None and format not in COVERS:
        raise ValueError("chapters can go in %s, not in %s" % (", ".join(COVERS), format))


def chapter_list(chapters, length=float("inf")):
    # in whole ms and in order, each cut where the next one starts and at length. One with nothing left is left out
    out = []
    for start, end, title in chapters:
        if not isinstance(title, str):
            raise TypeError("a chapter is (start_ms, end_ms, title), the title is a str and not %r" % (title,))
        if not 0 <= start <= end < float("inf"):
            raise ValueError("a chapter cant go from %r to %r ms" % (start, end))
        if "\0" in title:
            raise ValueError("embedded null byte")
        # a byte that came in as a lone surrogate, like Python does for a file name
        title = title.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
        out.append((int(round(start)), int(round(end)), title))
    out.sort(key=lambda x: x[0])
    ends = [min(end, then, length) for (_, end, _), then in zip(out, [x[0] for x in out[1:]] + [length])]
    return [(start, end, title) for (start, _, title), end in zip(out, ends) if start < end]


def chapter_args(folder, chapters):
    # as an input file, the command line has no room for hundreds of titles
    if chapters[0][0]:
        # an mp4 chapter lasts until the next and the first starts at 0, so what is before it is a chapter without a title
        chapters = [(0, chapters[0][0], "")] + chapters
    name = os.path.join(folder, "chapters")
    with open(name, "w", encoding="utf-8", newline="") as f:
        f.write(";FFMETADATA1\n")
        # after a backslash, also an escaped one, ffmpeg takes a newline as text. A null byte ends the title there too
        for start, end, title in chapters:
            f.write("[CHAPTER]\nTIMEBASE=1/1000\nSTART=%d\nEND=%d\ntitle=%s\0\n" % (start, end, re.sub(r"([=;#\\\n\r])", r"\\\1", title)))
    return ["-f", "ffmetadata", "-i", name]


def name_of(converter):
    # None is what which("ffmpeg") gives when there is none, it means the usual lookup
    return "ffmpeg" if converter is None else os.fspath(converter)


def find(converter):
    converter = name_of(converter)
    for name in (converter, "avconv"):
        path = which(name)
        if path:
            return path
    if converter == "ffmpeg":
        return extra_ffmpeg()


def missing(converter, what):
    # the text and the hint for an ffmpeg that is not there
    name = name_of(converter)
    return (("ffmpeg not found" if name == "ffmpeg" else "no ffmpeg at " + (name or "''")) +
            ", pydub2 needs it for " + what + (". strict mode needs ffmpeg" if pydub2.strict else "") +
            ('. install ffmpeg or pip install "pydub2[ffmpeg]"' if name == "ffmpeg" else ""),
            'pip install "pydub2[ffmpeg]"' if name == "ffmpeg" else None)


def run(converter, args, data, what):
    exe = find(converter)
    if exe is None:
        text, hint = missing(converter, what)
        raise tagged(FileNotFoundError(text), None if what == "this file" else what, "needs_ffmpeg", hint)
    cmd = [exe, "-y", "-nostdin"] + args
    log_conversion(cmd)
    seen = _seen.get()
    if seen is not None:
        seen.append(cmd)
    return run_command(cmd, data)


def seconds(v):
    # pydub gives ffmpeg str(v), which it reads for 1e+30 but not 1e-05, 1/2 or True (a negative 1e-05 stays an error, as in pydub)
    if isinstance(v, bool):
        return str(int(v))
    text = str(v)
    if not isinstance(v, numbers.Real):
        return text
    if "/" in text:
        try:
            text = str(float(v))
        except OverflowError:
            return text
    from decimal import Decimal
    return format(Decimal(text), "f") if "e-" in text and text[0] != "-" else text


def to_wav(converter, path=None, data=None, format=None, codec=None, parameters=None,
           start_second=None, duration=None, lim=None, probe=True, bits=None):
    lim = lim or limits()
    timeout()
    try:
        return _to_wav(converter, path, data, format, codec, parameters, start_second, duration, lim, probe, bits)
    except json.JSONDecodeError:
        raise tagged(CouldntDecodeError("cant decode this file: ffprobe gave no usable answer"), format, "cant_decode")
    except (KeyError, TypeError, ValueError, TimeoutError, struct.error) as e:
        raise tagged(CouldntDecodeError("cant decode this file: " + str(e)), format,
                     "timeout" if isinstance(e, TimeoutError) else "cant_decode")


def _to_wav(converter, path, data, format, codec, parameters, start_second, duration, lim, probe, bits):
    format = {"m4a": "mp4", "wave": "wav", "wma": "asf"}.get(format, format)
    opts = (["-f", format] if format else []) + (["-acodec", codec] if codec else [])
    exe = find(converter)
    if exe and not codec and probe and not bits:
        with _using(converter):
            prober = which(get_prober_name())
        if prober:
            both_demuxers(exe, prober)
    inp = source(path if path is not None else BytesIO(data), exe=exe)[0]
    out = ["-vn", "-f", "wav"]
    # the caller knows what ffprobe would say
    if not codec and probe and bits:
        out = ["-acodec", "pcm_s%dle" % bits] + out
    elif not codec and probe:
        with _using(converter):
            info = mediainfo_json(path if path is not None else BytesIO(data))
        streams = [x for x in info.get("streams", []) if x.get("codec_type") == "audio"]
        if streams:
            stream = streams[0]
            bits = stream.get("bits_per_sample")
            # ffprobe says fltp for these even when they are not
            if stream.get("sample_fmt") == "fltp" and stream.get("codec_name") in ["mp3", "mp4", "aac", "webm", "ogg"]:
                bits = 16
            if bits not in (8, 16, 24, 32) and not pydub2.strict:
                # 0 for 24 bit flac and alac in mka and m4a, when ffmpeg marks the track as default
                bits = 32 if str(stream.get("sample_fmt")).startswith("s32") else 16
            out = ["-acodec", "pcm_u8" if bits == 8 else "pcm_s%dle" % bits] + out
    if start_second is not None:
        out += ["-ss", seconds(start_second)]
    limit, max_bytes = lim[:2]
    if limit is not None:
        # one second over, so a file past the limit is seen and not just cut
        # inf and nan stay as they are, ffmpeg refuses them with and without a limit like in pydub
        if duration is None:
            duration = limit + 1
        elif -float("inf") < duration < float("inf"):
            duration = min(duration, limit + 1)
    if duration is not None:
        out += ["-t", seconds(duration)]
    # room for the wav header, output that reaches it was cut and is over max_bytes
    fs = None if max_bytes is None else int(max_bytes) + 65536
    if fs is not None:
        out += ["-fs", str(fs)]
    # pydub puts them after the output, where ffmpeg ignores them
    out += ["-"] + (parameters or []) if pydub2.strict else (parameters or []) + ["-"]
    p = run(converter, opts + inp + out, None if path is not None else data, format or "this file")
    if p.returncode != 0 or not p.stdout:
        err = p.stderr.decode(errors="ignore")
        # pydub's text, then the last line alone, which doctor shows
        last = last_line(p.stderr) + (unseen(err, path) if path is not None else "")
        raise tagged(CouldntDecodeError("Decoding failed. ffmpeg returned error code: %d\n\nOutput from ffmpeg/avlib:\n\n%s"
                                        "\nffmpeg said: %s" % (p.returncode, err, last)), format, "cant_decode")
    wav = bytearray(p.stdout)
    # the output is copied again on return, so the first copy goes now
    del p
    i = 12
    while wav[i:i + 4] != b"data":
        size = struct.unpack_from("<I", wav, i + 4)[0]
        i += 8 + size + size % 2
    # ffmpeg cant seek back on a pipe so the sizes in the header are 0xffffffff
    # and stay so past 4 GB, about 7 hours of 44.1 kHz stereo, which reads as all there is
    wav[4:8] = struct.pack("<I", min(len(wav) - 8, 0xffffffff))
    wav[i + 4:i + 8] = struct.pack("<I", min(len(wav) - i - 8, 0xffffffff))
    if fs is not None and len(wav) >= fs:
        raise tagged(CouldntDecodeError("this file is larger than max_bytes"), reason="too_big")
    if limit is not None or fs is not None:
        channels, rate, _, align, bits = struct.unpack_from("<HIIHH", wav, 22)
        check_duration((len(wav) - i - 8) // align, rate, channels * (4 if bits == 24 else bits // 8), lim)
    return bytes(wav)


def unseen(err, path):
    # what to add to the error of an ffmpeg that does not find a file that is there
    name = re.escape(path)
    if not re.search(name + r"[^\n]*: No such file|input file (file:)?" + name, err) or "No such file" not in err or not os.path.exists(path):
        return ""
    return (". this ffmpeg cant see %s, one from snap or flatpak has a /tmp of its own. use a folder in your home, with TMPDIR "
            "for an export, or another ffmpeg" % path)


def cant_start(e):
    long = e.errno == errno.E2BIG or getattr(e, "winerror", None) == 206
    return "cant start ffmpeg (%s)" % e + (", the tags are too long for the command line" if long else "")


def from_wav(converter, wav, format, codec=None, bitrate=None, parameters=None, tags=None,
             id3v2_version="4", cover=None, why=None, image=False, chapters=None):
    if isinstance(cover, bytes) and not pydub2.strict and image_type(cover):
        with tempfile.TemporaryDirectory() as d:
            # with no extension ffmpeg looks at the bytes
            name = os.path.join(d, "cover")
            with open(name, "wb") as f:
                f.write(cover)
            return from_wav(converter, wav, format, codec, bitrate, parameters, tags, id3v2_version, name, why, True, chapters)
    codec = codec or {"ogg": "libvorbis"}.get(format)
    muxer = format if pydub2.strict else MUXERS.get(format, format)
    args = ["-f", "wav", "-i", "pipe:0"]
    if cover is not None:
        if isinstance(cover, os.PathLike):
            cover = os.fspath(cover)
        if not (image or cover.lower().endswith((".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff"))) or \
                format not in (("mp3",) if pydub2.strict else COVERS):
            raise AttributeError("Currently cover images are only supported by MP3 files. "
                                 "The allowed image formats are: .tif, .jpg, .bmp, .jpeg and .png.")
        args += cover_args(cover, format, 2 if chapters else 1)
    if codec:
        args += ["-acodec", codec]
    if bitrate is not None:
        args += ["-b:a", os.fsdecode(bitrate) if isinstance(bitrate, bytes) else str(bitrate)]
    args += parameters or []
    for k, v in (tags or {}).items():
        args += ["-metadata", "%s=%s" % (k, v)]
    if tags is not None and format == "mp3":
        args += ["-id3v2_version", id3v2_version]
    if codec == "mp3" and sys.platform == "darwin":
        args += ["-write_xing", "0"]
    if why and find(converter) is None:
        text, hint = missing(converter, why)
        raise tagged(FileNotFoundError(text), format, "needs_ffmpeg", hint)
    # a virus scanner can still hold the file when it is removed, that must not fail the export
    d = tempfile.mkdtemp()
    try:
        name = os.path.join(d, "out")
        # ffmpeg starts about 2 ms sooner on a small file than on a pipe, a big one it reads while it encodes.
        # head and samples apart always go in a file, as one bytes they would be a copy of the audio
        if isinstance(wav, tuple) or len(wav) < 1 << 20:
            with open(os.path.join(d, "in.wav"), "wb") as f:
                for part in wav if isinstance(wav, tuple) else (wav,):
                    f.write(part)
            args[args.index("pipe:0")], wav = os.path.join(d, "in.wav"), None
        if chapters:
            # the second input, the one after it is the cover
            args[4:4] = chapter_args(d, chapters)
            args += ["-map_chapters", "1"]
        try:
            p = run(converter, args + ["-f", muxer, name], wav, format)
        except TimeoutError as e:
            raise tagged(CouldntEncodeError("cant encode this file: " + str(e)), format, "timeout")
        except OSError as e:
            if find(converter) is None:
                raise
            raise tagged(CouldntEncodeError(cant_start(e)), format, "cant_start")
        if p.returncode != 0:
            raise tagged(CouldntEncodeError(
                "Encoding failed. ffmpeg/avlib returned error code: {0}\n\nCommand:{1}\n\nOutput from ffmpeg/avlib:\n\n{2}"
                .format(p.returncode, p.args, p.stderr.decode(errors="ignore")) + unseen(p.stderr.decode(errors="ignore"), d)[2:]), format, "cant_encode")
        # pydub makes the file before ffmpeg runs, so no output at all is an empty export there
        if not os.path.exists(name):
            return b""
        with open(name, "rb") as f:
            return f.read()
    finally:
        shutil.rmtree(d, ignore_errors=True)
