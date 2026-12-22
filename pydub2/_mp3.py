import contextlib
import functools
import operator
import os
import struct
import threading

import _pydub2

from ._lazy import Lazy

re = Lazy("re")

from . import _ffmpeg
from .exceptions import CouldntEncodeError
from .utils import _syncsafe, syncsafe

RATES = [44100, 48000, 32000, 22050, 24000, 16000, 11025, 12000, 8000]

# ffmpeg names for id3 frames, everything else goes to TXXX like ffmpeg does
FRAMES = {"album": "TALB", "composer": "TCOM", "genre": "TCON", "copyright": "TCOP",
          "encoded_by": "TENC", "title": "TIT2", "language": "TLAN", "artist": "TPE1",
          "album_artist": "TPE2", "performer": "TPE3", "disc": "TPOS", "publisher": "TPUB",
          "track": "TRCK", "encoder": "TSSE", "date": "TYER"}

# version bits, rates by header index, kbps by header index
MPEG = [(3, [44100, 48000, 32000], [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320]),
        (2, [22050, 24000, 16000], [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160]),
        (0, [11025, 12000, 8000], [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160])]


def new_locks():
    # setup because lame fills static tables the first time it is set up, turns is for serial
    global setup, turns
    setup, turns = threading.Lock(), threading.Lock()


new_locks()
if hasattr(os, "register_at_fork"):
    # a process forked while another thread held one would wait for it for good
    os.register_at_fork(after_in_child=new_locks)


@functools.lru_cache(None)
def lib():
    try:
        import pydub2_mp3
    except ImportError:
        return None
    import ctypes
    lame = ctypes.CDLL(pydub2_mp3.path())
    lame.lame_init.restype = ctypes.c_void_p
    return lame


def available():
    return lib() is not None


def serial():
    # a system LAME refills its shared tables in every setup while other encoders read them, so those take turns
    import pydub2_mp3
    return contextlib.nullcontext() if getattr(pydub2_mp3, "patched", True) else turns


# the suffixes of ffmpeg's number parser, as powers of ten
UNITS = dict(zip("yzafpnumcdhkKMGTPEZY", (-24, -21, -18, -15, -12, -9, -6, -3, -2, -1, 2, 3, 3, 6, 9, 12, 15, 18, 21, 24)))
NUMBER = (r"([+-]*)(0[xX][0-9a-fA-F]+|\d+\.?\d*(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?)"
                    r"(?:([yzafpnumcdhkKMGTPEZY])(i)?)?(B)?")


def rate_of(text):
    """A number like ffmpeg reads an int option, from 0 to 2**63. Raises ValueError for the rest, also what only its expressions give."""
    if isinstance(text, bytes):
        text = os.fsdecode(text)
    m = re.fullmatch(NUMBER, re.sub("[ \t\n\v\f\r]", "", str(text)), re.ASCII)
    if not m or m[4] and UNITS[m[3]] < 3:
        raise ValueError("bad number %r" % (text,))
    num = int(m[2], 16) if m[2][:2] in ("0x", "0X") else float(m[2])
    if m[3]:
        num *= 2.0 ** (10 * UNITS[m[3]] // 3) if m[4] else float("1e%d" % UNITS[m[3]])
    num *= 8 if m[5] else 1
    if m[1].count("-") % 2:
        num = -num
    if not 0 <= num <= 2.0 ** 63:
        raise ValueError("bitrate out of range %r" % (text,))
    return round(num)


def nearest(rate):
    # ffmpeg picks the nearest rate lame can do
    return min(RATES, key=lambda r: abs(r - rate))


def info_frame(rate, channels, frames, music, delay, padding):
    # lame skips its tag when the cbr frame is too small for it, so make one in a frame that fits
    ver, rates, kbps = next(m for m in MPEG if rate in m[1])
    side = (21 if channels == 1 else 36) if ver == 3 else (13 if channels == 1 else 21)
    unit = 144000 if ver == 3 else 72000
    i = next(i for i in range(1, 15) if unit * kbps[i] // rate >= side + 156)
    size = unit * kbps[i] // rate
    head = bytes([0xFF, 0xE3 | ver << 3, i << 4 | rates.index(rate) << 2, 0xC0 if channels == 1 else 0x40])
    toc = bytes(255 * k // 100 for k in range(100))
    gapless = bytes([delay >> 4, delay << 4 & 255 | padding >> 8, padding & 255])
    # crcs stay 0, no reader checks them
    tag = struct.pack(">4sIII100sI9sBB8xBB3sBBHIHH", b"Info", 15, frames, music + size, toc, 0, b"LAME3.100",
                      1, 0, 0, 0, gapless, 0, 0, 0, music + size, 0, 0)
    return (head + bytes(side - 4) + tag).ljust(size, b"\0")


def encode(data, rate, channels, width, bitrate=None, tags=None, id3v2_version="4", parameters=None,
           converter="ffmpeg", cover=None):
    # lame takes plain ints, the rate is rounded like the wave module of pydub does
    rate, channels, width = int(round(rate)), operator.index(channels), operator.index(width)
    out_rate, out_channels, quality = rate, channels, None
    params = list(parameters or [])
    if len(params) % 2 or channels > 2 or width not in (1, 2, 3, 4):
        return None
    try:
        for k, v in zip(params[::2], params[1::2]):
            if k in ("-q:a", "-qscale:a"):
                quality = float(v)
            elif k == "-b:a":
                bitrate = v
            elif k == "-ar":
                out_rate = rate_of(v)
            elif k == "-ac" and int(v) in (1, 2):
                out_channels = int(v)
            else:
                return None
        if bitrate is not None:
            rate_of(bitrate)
    except (ValueError, IndexError, OverflowError):
        return None
    if quality is not None and not 0 <= quality <= 9.999:
        return None
    # lame writes id3v2.3, ffmpeg does the default 2.4
    if tags and id3v2_version == "4" and _ffmpeg.find(converter):
        return None
    art = None
    if cover is not None:
        # lame takes jpeg, png and gif. The other image types pydub allows go to ffmpeg, which says what is missing
        if isinstance(cover, bytes) and _ffmpeg.image_type(cover) in ("jpeg", "png", "gif"):
            art = cover
        elif not isinstance(cover, (str, os.PathLike)) or not os.fspath(cover).lower().endswith((".jpg", ".jpeg", ".png")):
            return None
        else:
            try:
                with open(cover, "rb") as f:
                    art = f.read()
            except OSError:
                # a cover that cannot be read goes the ffmpeg way too, as before
                return None
    out_rate = nearest(out_rate)
    # the resampler here stops at a ratio of 256
    if out_rate > 256 * rate or rate > 256 * out_rate:
        return None

    # ffmpeg mixes and resamples before lame too, so do the same here
    if out_channels == 1 and channels == 2:
        data = _pydub2.tomono(data, width, 0.5, 0.5)
    elif out_channels == 2 and channels == 1:
        data = _pydub2.tostereo(data, width, 0.7071067811865476, 0.7071067811865476)
    channels = out_channels
    if out_rate != rate:
        data = _pydub2.resample(data, rate, channels, width, out_rate)
        rate = out_rate

    try:
        lame = Lame(rate, channels, width, bitrate, tags, quality, art)
    except BadCover:
        return None
    mp3 = lame.write(data)
    end, head = lame.finish()
    mp3 += end
    return head + memoryview(mp3)[len(head):]


def chapter_tag(f, chapters):
    """The id3 tag at the start of the mp3 f with the chapters in it. f is then at what comes after the tag."""
    head = f.read(10)
    if head[:3] != b"ID3":
        f.seek(0)
        head = b"ID3\3" + bytes(6)
    old = f.read(_syncsafe(head[6:10]))

    def frame(name, data):
        # 2.4 has 7 bits of the size in a byte, 2.3 all 8
        return name + (syncsafe(len(data)) if head[3] == 4 else len(data).to_bytes(4, "big")) + bytes(2) + data

    def toc(name, flags, names):
        return frame(b"CTOC", name + bytes([0, flags, len(names)]) + b"".join(n + b"\0" for n in names))

    def text(title):
        # 2.3 has all letters only in utf-16. 2.4 has utf-8 too, which is shorter: ffprobe 8.0 and older lose a chapter
        # there when its title is over 126 bytes
        return b"\3" + title.encode() if head[3] == 4 else b"\1" + ("\ufeff" + title + "\0").encode("utf-16-le")

    # both the size of the tag and the times have a limit
    if len(chapters) > 255 * 255 or chapters[-1][1] >= 2 ** 32 or \
            len(old) + sum(100 + 2 * len(title.encode("utf-16-le")) for _, _, title in chapters) >= 1 << 28:
        raise CouldntEncodeError("the chapters are too many or too long for mp3")
    names = [b"chp%d" % i for i in range(len(chapters))]
    # a table of contents holds 255 at most, more chapters get one for each 255 and one with those in it
    parts = [names[i:i + 255] for i in range(0, len(names), 255)]
    if len(parts) == 1:
        new = toc(b"toc", 3, names)
    else:
        tocs = [b"toc%d" % i for i in range(len(parts))]
        new = toc(b"toc", 3, tocs) + b"".join(toc(name, 1, part) for name, part in zip(tocs, parts))
    new += b"".join(frame(b"CHAP", name + struct.pack(">xIIII", start, end, 2 ** 32 - 1, 2 ** 32 - 1) +
                          frame(b"TIT2", text(title)))
                    for name, (start, end, title) in zip(names, chapters))
    return head[:6] + syncsafe(len(new) + len(old)) + new + old


class BadCover(Exception):
    pass


class Lame:
    """An mp3 a piece at a time. The head from finish replaces as many bytes at the start of the file."""

    def __init__(self, rate, channels, width, bitrate, tags, quality, art):
        import ctypes
        self.lame, self.rate, self.channels, self.width = lib(), rate, channels, width
        self.gfp, self.rest, self.music, self.started = None, b"", 0, False
        self.step = 1152 * 64
        self.buf = ctypes.create_string_buffer(self.step * 5 // 4 + 7200)
        with serial():
            with setup:
                gfp = ctypes.c_void_p(self.lame.lame_init())
            if not gfp:
                raise MemoryError("cant start lame")
            self.gfp = gfp
            try:
                self.start(bitrate, tags, quality, art)
            except BaseException:
                self.close()
                raise

    def __del__(self):
        self.close()

    def close(self):
        gfp, self.gfp = getattr(self, "gfp", None), None
        if gfp:
            self.lame.lame_close(gfp)

    def start(self, bitrate, tags, quality, art):
        import ctypes
        lame, gfp = self.lame, self.gfp
        lame.lame_set_num_channels(gfp, self.channels)
        lame.lame_set_in_samplerate(gfp, self.rate)
        lame.lame_set_out_samplerate(gfp, self.rate)
        lame.lame_set_mode(gfp, 1 if self.channels == 2 else 3)
        if quality is not None:
            lame.lame_set_VBR(gfp, 4)
            lame.lame_set_VBR_quality(gfp, ctypes.c_float(quality))
        elif bitrate:
            lame.lame_set_brate(gfp, min(rate_of(bitrate) // 1000, 2 ** 31 - 1))
        lame.lame_set_write_id3tag_automatic(gfp, 0)
        # also without tags, like ffmpeg: lame then names itself in it, and readers like mutagen fail on an mp3 with no tag
        lame.id3tag_init(gfp)
        lame.id3tag_add_v2(gfp)
        lame.id3tag_v2_only(gfp)
        # lame checks the first bytes, a file that is no jpeg, png or gif goes to ffmpeg
        if art is not None and lame.id3tag_set_albumart(gfp, art, ctypes.c_size_t(len(art))) != 0:
            raise BadCover
        for k, v in (tags or {}).items():
            k = str(k)
            if "\0" in k or "\0" in str(v):
                raise ValueError("embedded null byte")
            frame = FRAMES.get(k.lower(), "TXXX")
            text = str(v) if frame != "TXXX" else "%s=%s" % (k, v)
            # a byte that came in as a lone surrogate, like Python does for a file name
            text = text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
            if text.isascii():
                lame.id3tag_set_textinfo_latin1(gfp, frame.encode(), text.encode())
            else:
                lame.id3tag_set_textinfo_utf16(gfp, frame.encode(), ("\ufeff" + text + "\0").encode("utf-16-le"))
        with setup:
            failed = lame.lame_init_params(gfp) < 0
        if failed:
            raise CouldntEncodeError("lame cant encode with these settings")

        n = lame.lame_get_id3v2_tag(gfp, None, ctypes.c_size_t(0))
        id3 = ctypes.create_string_buffer(n)
        lame.lame_get_id3v2_tag(gfp, id3, ctypes.c_size_t(n))
        self.id3 = id3.raw

    def encode(self, data, at, k):
        import ctypes
        lame, fw = self.lame, self.width * self.channels
        if self.width == 4:
            p = ctypes.c_void_p(ctypes.cast(ctypes.c_char_p(data), ctypes.c_void_p).value + at * fw)
        else:
            # 32 bit a block at a time, the whole audio would take twice its size again
            pcm = _pydub2.lin2lin(data[at * fw:(at + k) * fw], self.width, 4)
            p = ctypes.c_char_p(pcm)
        if self.channels == 2:
            got = lame.lame_encode_buffer_interleaved_int(self.gfp, p, k, self.buf, len(self.buf))
        else:
            got = lame.lame_encode_buffer_int(self.gfp, p, None, k, self.buf, len(self.buf))
        return self.took(got)

    def took(self, got):
        if got < 0:
            raise CouldntEncodeError("lame failed with code %d" % got)
        self.music += got
        return self.buf.raw[:got]

    def tag(self):
        # lame's own info frame, or one made here when its cbr frame is too small for it
        import ctypes
        n = self.lame.lame_get_lametag_frame(self.gfp, self.buf, ctypes.c_size_t(len(self.buf)))
        if n:
            return self.buf.raw[:n], n
        lame, gfp = self.lame, self.gfp
        return info_frame(self.rate, self.channels, lame.lame_get_frameNum(gfp), self.music,
                          lame.lame_get_encoder_delay(gfp), lame.lame_get_encoder_padding(gfp)), 0

    def top(self):
        # the first frame is a placeholder for the lame tag, it only knows the gapless info at the end
        if self.started:
            return b""
        self.started = True
        first, held = self.tag()
        return self.id3 + bytes(0 if held else len(first))

    def write(self, data):
        step = self.step * self.width * self.channels
        out = []
        with serial():
            at = 0
            if self.rest:
                at = min(step - len(self.rest), len(data))
                self.rest += data[:at]
                if len(self.rest) < step:
                    return b""
                out.append(self.encode(self.rest, 0, self.step))
                self.rest = b""
            fw = self.width * self.channels
            while len(data) - at >= step:
                out.append(self.encode(data, at // fw, self.step))
                at += step
            self.rest = data[at:]
            return b"".join([self.top()] + out) if out else b""

    def finish(self):
        with serial():
            out = [self.encode(self.rest, 0, len(self.rest) // self.width // self.channels)] if self.rest else []
            out.append(self.took(self.lame.lame_encode_flush(self.gfp, self.buf, len(self.buf))))
            out.insert(0, self.top())
            head = self.id3 + self.tag()[0]
            self.close()
        return b"".join(out), head
