import array
import hashlib
import io
import math
import os
import platform
import random
import re
import shutil
import struct
import subprocess
import sys
import time

import pytest

import _pydub2
import pydub2

ff = shutil.which("ffmpeg") or "ffmpeg"
try:
    subprocess.run([ff, "-version"], capture_output=True, check=True)
except (OSError, subprocess.CalledProcessError):
    pytest.skip("no ffmpeg", allow_module_level=True)

AudioSegment = pytest.importorskip("pydub").AudioSegment
_v = re.search(rb"version n?(\d+)\.", subprocess.run([ff, "-version"], capture_output=True).stdout)
FF_MAJOR = int(_v.group(1)) if _v else 0

# the only ffmpeg for windows arm is x64, and its stereo mp3 comes out half a step higher than on arm, mac arm ffmpeg agrees with us
X64_FF_ON_ARM = sys.platform == "win32" and platform.machine() == "ARM64"
STEREO = "x64 ffmpeg on arm rounds stereo mp3 differently"

RATE = 44100
random.seed(1)
SAMPLES = [0.5 * math.sin(i * 0.06) + 0.1 * random.uniform(-1, 1) for i in range(RATE // 2)]


CLICKS = [0.4 * math.sin(i * 0.05) * (i % 4410 > 200) + (random.uniform(-0.6, 0.6) if i % 4410 < 30 else 0)
          for i in range(RATE * 2)]


def make(tmp_path, name, channels, *args, samples=SAMPLES):
    raw = b"".join(struct.pack("<f", x * (1 if c == 0 else 0.7)) for x in samples for c in range(2))
    path = str(tmp_path / name)
    cmd = [ff, "-y", "-loglevel", "error", "-f", "f32le", "-ar", str(RATE), "-ac", "2", "-i", "-",
           "-ac", str(channels), *args, path]
    p = subprocess.run(cmd, input=raw, capture_output=True)
    if b"Encoder not found" in p.stderr:
        pytest.skip("this ffmpeg lacks the encoder")
    assert p.returncode == 0, p.stderr
    return path


def both(path):
    with open(path, "rb") as f:
        data, rate, channels, width = _pydub2.decode(f.read())
    a = AudioSegment.from_file(path)
    assert (rate, channels, width) == (a.frame_rate, a.channels, a.sample_width)
    return data, a.raw_data, width


@pytest.mark.parametrize("channels", [1, 2])
@pytest.mark.parametrize("codec", ["pcm_u8", "pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le"])
def test_wav(tmp_path, codec, channels):
    path = make(tmp_path, "a.wav", channels, "-c:a", codec)
    mine, theirs, width = both(path)
    m = open(path, "rb").read()
    at = m.find(b"fmt ") + 8
    if m[at:at + 2] == b"\xfe\xff" and m[at + 24:at + 26] == b"\x03\x00":
        # ffmpeg 6 writes float wav as WAVE_FORMAT_EXTENSIBLE, which pydub reads as integers, ffmpeg's own decode is the reference
        theirs = subprocess.run([ff, "-v", "error", "-i", path, "-f", "s32le", "-"], capture_output=True, check=True).stdout
    assert mine == theirs


@pytest.mark.parametrize("channels", [1, 2])
@pytest.mark.parametrize("fmt", ["s16", "s32"])
def test_flac(tmp_path, fmt, channels):
    mine, theirs, width = both(make(tmp_path, "a.flac", channels, "-c:a", "flac", "-sample_fmt", fmt))
    assert mine == theirs


def close(mine, theirs, width, limit):
    assert len(mine) == len(theirs)
    code = "h" if width == 2 else "i"
    d = [abs(x - y) for x, y in zip(array.array(code, mine), array.array(code, theirs))]
    assert max(d) <= limit
    return sum(1 for x in d if x) / len(d)


def lossy(tmp_path, name, channels, limit, *args):
    return close(*both(make(tmp_path, name, channels, *args)), limit)


# same float to s16 as ffmpeg, what is left is minimp3 vs ffmpegs synthesis, 1 LSB on up to 1 sample in 100 (the ubuntu runner)
@pytest.mark.parametrize("channels", [1, 2])
@pytest.mark.parametrize("args", [["-b:a", "128k"], ["-q:a", "4"], ["-b:a", "128k", "-write_xing", "0"],
                                  ["-ar", "22050", "-b:a", "64k"], ["-ar", "8000", "-q:a", "6"]])
def test_mp3(tmp_path, args, channels):
    if channels == 2 and X64_FF_ON_ARM:
        pytest.skip(STEREO)
    assert lossy(tmp_path, "a.mp3", channels, 1, "-c:a", "libmp3lame", *args) < 0.015  # ffmpeg x86 SIMD rounds differently


# ffmpeg 1.x wrote an Info frame with 8 bytes too few for the whole lame block, dr_mp3 then keeps it as audio
@pytest.mark.parametrize("tag", [b"Info", b"Xing"])
def test_mp3_info_frame(tmp_path, tag):
    if X64_FF_ON_ARM:
        pytest.skip(STEREO)
    m = open(make(tmp_path, "a.mp3", 2, "-c:a", "libmp3lame", "-b:a", "40k", "-ar", "32000", "-write_xing", "0",
                  "-id3v2_version", "0"), "rb").read()
    assert m[:3] == bytes.fromhex("fffb28") and len(m) % 180 == 0
    info = bytearray(180)
    info[:4] = m[:4]
    info[36:40] = tag
    info[40:56] = struct.pack(">IIII", 7, len(m) // 180, len(m) + 180, 0x00010203)
    info[152:165] = b"Lavf55.12.100"
    assert close(*both(save(tmp_path, "info.mp3", bytes(info) + m)), 1) < 0.015


# ffmpeg looks for the Info tag where it is without a crc (lame -p puts it there), and drops a VBRI frame too.
# A tag that counts neither frames nor bytes stays audio, but its delay is still skipped
def test_mp3_vbr_tags_like_ffmpeg(tmp_path):
    if X64_FF_ON_ARM:
        pytest.skip(STEREO)
    m = open(make(tmp_path, "a.mp3", 2, "-c:a", "libmp3lame", "-b:a", "40k", "-ar", "32000", "-write_xing", "0",
                  "-id3v2_version", "0"), "rb").read()
    n = len(m) // 180

    def frame(head, body):
        f = bytearray(180)
        f[:4] = head
        f[36:36 + len(body)] = body
        return bytes(f)
    lame = b"LAME3.100" + bytes(12) + b"\x24\x01\x20"
    crc = frame(b"\xff\xfa" + m[2:4], b"Info" + struct.pack(">III", 3, n, len(m) + 180) + lame)
    vbri = frame(m[:4], b"VBRI" + struct.pack(">HHHII", 1, 1105, 75, len(m) + 180, n))
    empty = frame(m[:4], b"Info" + bytes(4) + lame)
    for first in (crc, vbri, empty):
        assert close(*both(save(tmp_path, "tag.mp3", first + m)), 1) < 0.015


def save(tmp_path, name, data):
    path = str(tmp_path / name)
    with open(path, "wb") as f:
        f.write(data)
    return path


@pytest.mark.parametrize("channels", [1, 2])
def test_vorbis(tmp_path, channels):
    lossy(tmp_path, "a.ogg", channels, 1280, "-c:a", "libvorbis")  # msvc float math, 1152 seen


# ffmpeg keeps or cuts the end padding by its own rule, short files are one page and come out odd
@pytest.mark.parametrize("n", [1, 1000, 1024, 1025, 4096, 12345, 44100, 65535])
@pytest.mark.parametrize("rate, args", [(44100, ["-ac", "2"]), (48000, ["-ac", "1", "-q:a", "8"])])
def test_vorbis_length(tmp_path, n, rate, args):
    path = str(tmp_path / "a.ogg")
    subprocess.run([ff, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anoisesrc=a=0.3:r=%d:seed=%d" % (rate, n),
                    "-af", "atrim=end_sample=%d" % n, *args, "-c:a", "libvorbis", path], check=True)
    close(*both(path), 1024)


# a sine starts on a short block, one page
def test_vorbis_short_first_block(tmp_path):
    path = str(tmp_path / "a.ogg")
    subprocess.run([ff, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "aevalsrc=0.3*sin(700*t):s=48000:d=0.5",
                    "-c:a", "libvorbis", path], check=True)
    close(*both(path), 1024)


# a download cut off in the middle of a page
def test_vorbis_cut_off(tmp_path):
    path = str(tmp_path / "a.ogg")
    subprocess.run([ff, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anoisesrc=a=0.3:d=5", "-c:a", "libvorbis",
                    path], check=True)
    with open(path, "rb") as f:
        whole = f.read()
    for cut in (len(whole) // 2, len(whole) - 100):
        same_as_ffmpeg(tmp_path, "cut.ogg", whole[:cut], 1024)


# a broken page header in the middle: ffmpeg finds the next page and decodes on, the built in decoder would stop
# there and drop the rest, so the file goes to ffmpeg
@pytest.mark.parametrize("how", ["missing", "zeros"])
def test_vorbis_broken_page_in_the_middle(tmp_path, monkeypatch, how):
    path = str(tmp_path / "a.ogg")
    subprocess.run([ff, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anoisesrc=a=0.3:d=8", "-ac", "2", "-c:a", "libvorbis",
                    path], check=True)
    with open(path, "rb") as f:
        whole = f.read()
    pages = [i for i in range(len(whole)) if whole.startswith(b"OggS", i)]
    at = pages[len(pages) // 2] - 100
    path = save(tmp_path, "b.ogg", whole[:at] + (b"" if how == "missing" else bytes(300)) + whole[at + 300:])
    with pytest.raises(RuntimeError):
        _pydub2.decode(open(path, "rb").read())
    mine, theirs = pydub2.AudioSegment.from_file(path), AudioSegment.from_file(path)
    assert mine.raw_data == theirs.raw_data and mine.frame_count() > 8 * 48000 * 0.6
    monkeypatch.setattr(pydub2.AudioSegment, "converter", "no-such-ffmpeg")
    with pytest.raises(pydub2.exceptions.CouldntDecodeError):
        pydub2.AudioSegment.from_file(path)
    # junk after the last page, like an id3v1 tag, is no damage
    assert _pydub2.decode(whole + b"TAG" + bytes(125)) == _pydub2.decode(whole)


# ffmpeg cannot open a vorbis file cut before the first audio page ends, so pydub raises
def test_vorbis_cut_in_first_page(tmp_path):
    path = str(tmp_path / "a.ogg")
    subprocess.run([ff, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anoisesrc=a=0.3:d=5", "-c:a", "libvorbis",
                    path], check=True)
    with open(path, "rb") as f:
        whole = f.read()
    pages = [i for i in range(len(whole)) if whole.startswith(b"OggS", i)]
    first = next(p for p in pages if struct.unpack("<q", whole[p + 6:p + 14])[0] > 0)
    for cut in (first, first + 30, pages[pages.index(first) + 1] - 10):
        path = str(tmp_path / "cut.ogg")
        with open(path, "wb") as f:
            f.write(whole[:cut])
        with pytest.raises(Exception, match="Decoding failed"):
            AudioSegment.from_file(path)
        with pytest.raises(pydub2.exceptions.CouldntDecodeError):
            pydub2.AudioSegment.from_file(path)


# ffmpeg uses its own opus decoder, not libopus, so this is only close
@pytest.mark.parametrize("channels", [1, 2])
def test_opus(tmp_path, channels):
    lossy(tmp_path, "a.opus", channels, 1 << 16, "-c:a", "libopus")


def test_opus_rate(tmp_path):
    with open(make(tmp_path, "a.opus", 2, "-c:a", "libopus"), "rb") as f:
        assert _pydub2.decode(f.read())[1] == 48000


@pytest.mark.parametrize("junk", [b"", b"abc", bytes(range(256)) * 40, b"RIFF\0\0\0\0WAVE" + b"x" * 100,
                                  b"OggS" + b"\0" * 100, b"fLaC" + b"\0" * 100,
                                  b"OggS" + b"\xff" * 36])
def test_garbage(junk):
    with pytest.raises(RuntimeError):
        _pydub2.decode(junk)


def wav_file(fmt, *chunks):
    body = b"WAVEfmt " + struct.pack("<I", len(fmt)) + fmt + b"".join(chunks)
    return b"RIFF" + struct.pack("<I", len(body)) + body


def data_chunk(pcm, size=None):
    return b"data" + struct.pack("<I", len(pcm) if size is None else size) + pcm + b"\0" * (len(pcm) % 2)


# pydub reads these wavs itself from a path and through ffmpeg from a file object, each its own way
def test_wav_odd_headers_like_pydub(tmp_path):
    pcm = struct.pack("<%dh" % len(SAMPLES), *(int(x * 30000) for x in SAMPLES))
    f16 = struct.pack("<HHIIHH", 1, 2, RATE, RATE * 4, 4, 16)
    files = [wav_file(f16, data_chunk(pcm, 0)), wav_file(f16, data_chunk(pcm[:4000]), data_chunk(pcm[4000:8000])),
             wav_file(f16, data_chunk(pcm))[:-3], wav_file(f16, data_chunk(pcm + b"\1", len(pcm) + 1)),
             wav_file(struct.pack("<HHIIHH", 3, 1, RATE, RATE * 8, 8, 64), data_chunk(struct.pack("<%dd" % len(SAMPLES), *SAMPLES)))]
    for i, raw in enumerate(files):
        path = str(tmp_path / ("%d.wav" % i))
        with open(path, "wb") as f:
            f.write(raw)
        for src in (lambda: path, lambda: io.BytesIO(raw)):
            for kw in ({}, {"start_second": 0.1}):
                try:
                    want = AudioSegment.from_file(src(), **kw)
                except Exception:
                    continue
                got = pydub2.AudioSegment.from_file(src(), **kw)
                assert (got.sample_width, got.raw_data) == (want.sample_width, want.raw_data)


# up to 64 KB is read once and decoded from memory
@pytest.mark.parametrize("size", [48, 1001, 65535, 65536, 65537, 70000])
@pytest.mark.parametrize("bits", [16, 24])
def test_short_wav_by_name_like_pydub(tmp_path, size, bits):
    path = str(tmp_path / "a.wav")
    with open(path, "wb") as f:
        f.write(wav_file(struct.pack("<HHIIHH", 1, 1, RATE, RATE * bits // 8, bits // 8, bits),
                         data_chunk(random.Random(1).randbytes(size)))[:size])
    for kw in ({}, {"start_second": 0.01, "duration": 0.02}):
        want, got = AudioSegment.from_file(path, **kw), pydub2.AudioSegment.from_file(path, **kw)
        assert (got.sample_width, got.raw_data) == (want.sample_width, want.raw_data)


def test_wav_lies_about_size():
    head = b"RIFF" + struct.pack("<I", 0xfffffff0) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, 8000, 16000, 2, 16)
    data, rate, channels, width = _pydub2.decode(head + b"data" + struct.pack("<I", 0xffffff00) + b"\1\0" * 10)
    assert data == b"\1\0" * 10


# a chunk size near 4 GB must not wrap round and send the chunk walk into the chunk, to the fake data chunk in it
def test_wav_huge_chunk_after_data():
    head = b"RIFF" + struct.pack("<I", 0) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, 8000, 16000, 2, 16)
    wav = head + b"data" + struct.pack("<I", 4) + b"\1\0\2\0" + b"junk\xff\xff\xff\xff" + b"data\2\0\0\0\x09\0"
    assert _pydub2.decode(wav)[0] == b"\1\0\2\0"


def test_empty_wav():
    head = b"RIFF" + struct.pack("<I", 36) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 2, 8000, 32000, 4, 16)
    assert _pydub2.decode(head + b"data" + struct.pack("<I", 0)) == (b"", 8000, 2, 2)


def test_truncated(tmp_path):
    for name, args in [("a.wav", []), ("a.flac", []), ("a.mp3", []), ("a.ogg", ["-c:a", "libvorbis"]), ("a.opus", [])]:
        with open(make(tmp_path, name, 2, *args), "rb") as f:
            whole = f.read()
        for cut in [1, 30, 60, 300, len(whole) // 2, len(whole) - 1]:
            try:
                _pydub2.decode(whole[:cut])
            except RuntimeError:
                pass


def lame3100(name):
    # SAMPLES or CLICKS at 128k from LAME 3.100. How ffmpeg takes damage depends on the bytes, and LAME 4.1 makes others
    with open(os.path.join(os.path.dirname(__file__), "data", "lame3100_%s.mp3" % name), "rb") as f:
        return f.read()


def mp3_frames(m):
    i = 10 + ((m[6] & 127) << 21 | (m[7] & 127) << 14 | (m[8] & 127) << 7 | (m[9] & 127)) if m[:3] == b"ID3" else 0
    out = []
    while i + 4 <= len(m) and m[i] == 0xff:
        out.append(i)
        # mpeg 1 at 44100 or mpeg 2 at 22050
        if m[i + 1] & 8:
            kbps = [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320][m[i + 2] >> 4]
            i += 144000 * kbps // 44100 + (m[i + 2] >> 1 & 1)
        else:
            kbps = [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160][m[i + 2] >> 4]
            i += 72000 * kbps // 22050 + (m[i + 2] >> 1 & 1)
    return out


# big_values of the first granule of a stereo frame to 511, ffmpeg drops the frame
def big_values(m, at):
    p = (at + 4) * 8 + 32
    m[p // 8:p // 8 + 3] = (int.from_bytes(m[p // 8:p // 8 + 3], "big") | 0x1ff << (15 - p % 8)).to_bytes(3, "big")


def bits(m, p, n):
    v = 0
    for k in range(p, p + n):
        v = v << 1 | m[k // 8] >> (7 - k % 8) & 1
    return v


def same_as_ffmpeg(tmp_path, name, data, limit=1):
    path = str(tmp_path / name)
    with open(path, "wb") as f:
        f.write(data)
    close(*both(path), limit)


# what pydub users get: decoded here where it can be, by ffmpeg where not
def same_as_pydub(tmp_path, name, data, limit=1):
    path = save(tmp_path, name, data)
    mine = pydub2.AudioSegment.from_file(path)
    theirs = AudioSegment.from_file(path)
    assert (mine.frame_rate, mine.channels, mine.sample_width) == (theirs.frame_rate, theirs.channels, theirs.sample_width)
    close(mine.raw_data, theirs.raw_data, mine.sample_width, limit)


def test_mp3_padding_where_the_tag_says(tmp_path):
    m = open(make(tmp_path, "a.mp3", 2, "-c:a", "libmp3lame", "-b:a", "128k"), "rb").read()
    starts = mp3_frames(m)
    for k in (10, len(starts) - 3):
        same_as_ffmpeg(tmp_path, "cut.mp3", m[:starts[k]])


def test_mp3_second_tag_and_junk(tmp_path):
    m = open(make(tmp_path, "a.mp3", 2, "-c:a", "libmp3lame", "-b:a", "128k"), "rb").read()
    tag = b"ID3\4\0\0\0\0\0\x0a" + b"\0" * 10
    same_as_ffmpeg(tmp_path, "tag.mp3", tag + m)
    i = 10 + ((m[6] & 127) << 21 | (m[7] & 127) << 14 | (m[8] & 127) << 7 | (m[9] & 127))
    same_as_ffmpeg(tmp_path, "pad.mp3", m[:i] + b"\0" * 64 + m[i:])


def test_mp3_end(tmp_path):
    m = open(make(tmp_path, "a.mp3", 2, "-c:a", "libmp3lame", "-b:a", "128k"), "rb").read()
    starts = mp3_frames(m)
    ape = b"APETAGEX" + struct.pack("<IIII", 2000, 32 + 10, 1, 1 << 31) + bytes(8)
    tags = [b"TAG" + bytes(125), ape[:32] + b"\0" * 10 + ape, b"\1" * 3000]
    for k in (len(starts) - 1, len(starts) - 5):
        for tail in tags:
            same_as_ffmpeg(tmp_path, "tag.mp3", m[:starts[k]] + tail)
        for cut in (4, 40, 200):
            same_as_ffmpeg(tmp_path, "cut.mp3", m[:starts[k] + cut])


# ffmpeg stops the huffman data at the cut, past it a granule that starts in the bit reservoir reads zeros
def test_mp3_cut_inside_a_granule(tmp_path):
    m = open(make(tmp_path, "a.mp3", 2, "-c:a", "libmp3lame", "-b:a", "128k", samples=CLICKS), "rb").read()
    starts = mp3_frames(m)
    for cut in (40, 60, 100, 150):
        same_as_ffmpeg(tmp_path, "cut.mp3", m[:starts[10] + cut])


# some encoders set scfsi on a long granule after a short one, ffmpeg copies the scalefactors then
def test_mp3_scfsi_after_a_short_granule(tmp_path):
    m = bytearray(open(make(tmp_path, "a.mp3", 1, "-c:a", "libmp3lame", "-b:a", "64k", samples=CLICKS), "rb").read())
    hit = 0
    for at in mp3_frames(m):
        # mono side info: 9 bits main_data_begin, 5 private, 4 scfsi, then 59 per granule
        q = (at + 4) * 8 + 18
        if bits(m, q + 33, 3) == 6 and bits(m, q + 59 + 33, 3) != 6 and bits(m, q + 59 + 29, 4) == 0:
            m[at + 5] |= 3
            m[at + 6] |= 0xc0
            hit += 1
    assert hit
    same_as_ffmpeg(tmp_path, "scfsi.mp3", bytes(m))


# mpeg 2 intensity stereo, the right channel is all zero so every band takes the left one at the position in its
# scalefactors. ffmpeg only calls 16 and up illegal, not the highest value the scalefactor size allows
def test_mp3_lsf_intensity_positions(tmp_path):
    def b(v, n):
        return format(v, "0%db" % n)

    def granule(part, gain, sfc):
        return b(part, 12) + b(0, 9) + b(gain, 8) + b(sfc, 9) + "0" + b(0, 22) + "01"
    # 42 count1 quads of four ones on the left, then the right scalefactors: 7 of 3 bits and 7 of 5 bits
    data = b(0, 10) + granule(42 * 8, 170, 0) + granule(56, 0, 276) + "0" * 8 * 42 + b(7, 3) * 7 + b(20, 5) * 7
    frame = b"\xff\xf3\x40\x50" + int(data, 2).to_bytes(len(data) // 8, "big")
    same_as_ffmpeg(tmp_path, "is.mp3", (frame + bytes(104 - len(frame))) * 4)


# ffmpeg drops the frame after junk unless the junk is all zeros, and a frame with big_values over 288
def test_mp3_junk_between_frames(tmp_path):
    m = bytearray(lame3100("sine"))
    starts = mp3_frames(m)
    big_values(m, starts[16])
    out = m[:starts[3]] + b"\1\2" + m[starts[3]:starts[5]] + bytes(3) + m[starts[5]:starts[8] - 2]
    out += m[starts[8]:starts[12]] + b"\7" * 416 + m[starts[12]:]
    same_as_ffmpeg(tmp_path, "junk.mp3", bytes(out))
    assert len(_pydub2.decode(bytes(out))[0]) < len(_pydub2.decode(bytes(m))[0])


def junk_of(kind, n, rng):
    if kind == "nul":
        return bytes(n)
    if kind == "random":
        return rng.randbytes(n)
    return (b"\xff\xfb\x90\x00" + rng.randbytes(n))[:n]


# ffmpeg looks for two headers in a row in the first 64k, junk in front of the first frame or the id3 tag is skipped
@pytest.mark.parametrize("kind", ["nul", "random", "sync"])
@pytest.mark.parametrize("n", [1, 2, 100, 4096, 70000])
def test_mp3_junk_in_front(tmp_path, kind, n):
    rng = random.Random(n)
    m = open(make(tmp_path, "a.mp3", 2, "-c:a", "libmp3lame", "-b:a", "128k", samples=CLICKS), "rb").read()
    i = 10 + ((m[6] & 127) << 21 | (m[7] & 127) << 14 | (m[8] & 127) << 7 | (m[9] & 127))
    junk = junk_of(kind, n, rng)
    same_as_ffmpeg(tmp_path, "front.mp3", junk + m)
    same_as_ffmpeg(tmp_path, "after.mp3", m[:i] + junk + m[i:])
    same_as_ffmpeg(tmp_path, "twice.mp3", m[:i] + junk + m)
    same_as_ffmpeg(tmp_path, "bare.mp3", junk + m[i:])


def test_mp3_id3_that_is_not_one(tmp_path):
    m = open(make(tmp_path, "a.mp3", 2, "-c:a", "libmp3lame", "-b:a", "128k", samples=CLICKS), "rb").read()
    i = 10 + ((m[6] & 127) << 21 | (m[7] & 127) << 14 | (m[8] & 127) << 7 | (m[9] & 127))
    for size in (i - 11, i - 9, i - 30, i + 90, 0):
        same_as_ffmpeg(tmp_path, "size.mp3", m[:6] + bytes([size >> 21 & 127, size >> 14 & 127, size >> 7 & 127, size & 127]) + m[10:])
    same_as_ffmpeg(tmp_path, "ff.mp3", b"ID3\xff" + m[4:])
    same_as_ffmpeg(tmp_path, "high.mp3", m[:6] + b"\x80" + m[7:])


def test_other_formats_are_not_taken_for_mp3(tmp_path):
    m = open(make(tmp_path, "a.mp3", 2, "-c:a", "libmp3lame", "-b:a", "128k"), "rb").read()
    for data in (bytes(5000), os.urandom(20000), b"\0\0\0\x1cftypM4A " + bytes(3000), b"\0\0\0\x1cftypisom" + m):
        with pytest.raises(RuntimeError):
            _pydub2.decode(data)


def test_mp3_inside_a_container_goes_to_ffmpeg(tmp_path):
    import tarfile
    import zipfile
    pydub2_seg = pydub2.AudioSegment
    mp3 = make(tmp_path, "a.mp3", 2, "-c:a", "libmp3lame", "-b:a", "128k", samples=CLICKS)
    for fmt, ext in [("mpegts", "ts"), ("mpeg", "mpg"), ("vob", "vob"), ("avi", "avi"), ("flv", "flv"), ("matroska", "mkv"),
                     ("mp4", "mp4")]:
        path = str(tmp_path / ("a." + ext))
        if subprocess.run([ff, "-v", "error", "-y", "-i", mp3, "-c:a", "copy", "-f", fmt, path]).returncode:
            continue
        with pytest.raises(RuntimeError):
            _pydub2.decode(open(path, "rb").read())
        assert pydub2_seg.from_file(path).raw_data == AudioSegment.from_file(path).raw_data
    path = str(tmp_path / "frag.mp4")
    if subprocess.run([ff, "-v", "error", "-y", "-i", mp3, "-c:a", "copy", "-movflags", "frag_keyframe+empty_moov", path]).returncode:
        pytest.skip("this ffmpeg cant write fragmented mp4")
    d = open(path, "rb").read()
    segment = d[d.index(b"moof") - 4:]
    with pytest.raises(RuntimeError):
        _pydub2.decode(segment)
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as z:
        z.write(mp3, "a.mp3")
    with tarfile.open(tmp_path / "a.tar", "w") as t:
        t.add(mp3, "a.mp3")
    for name in ("a.zip", "a.tar"):
        with pytest.raises(RuntimeError):
            _pydub2.decode(open(tmp_path / name, "rb").read())


def patch_streaminfo(m, at, value, size):
    return m[:8 + at] + value.to_bytes(size, "big") + m[8 + at + size:]


# a header that understates the length, or a max block size bigger than the frames, does not change what ffmpeg reads
def test_flac_header_that_lies(tmp_path):
    m = open(make(tmp_path, "a.flac", 2, "-c:a", "flac", samples=CLICKS), "rb").read()
    total = (m[21] & 15) << 32 | int.from_bytes(m[22:26], "big")
    assert total == len(CLICKS)
    short = m[:21] + bytes([m[21] & 0xf0]) + (total // 2).to_bytes(4, "big") + m[26:]
    same_as_ffmpeg(tmp_path, "short.flac", short)
    assert len(_pydub2.decode(short)[0]) == len(_pydub2.decode(m)[0])
    same_as_ffmpeg(tmp_path, "block.flac", patch_streaminfo(m, 2, 8192, 2))
    assert len(_pydub2.decode(patch_streaminfo(m, 2, 8192, 2))[0]) == len(_pydub2.decode(m)[0])


def crc8(d):
    c = 0
    for b in d:
        c ^= b
        for _ in range(8):
            c = (c << 1 ^ 7 if c & 128 else c << 1) & 255
    return c


def flac_frames(m):
    out = []
    for i in range(len(m) - 8):
        if m[i] == 0xff and m[i + 1] == 0xf8 and m[i + 4] < 0x80 and crc8(m[i:i + 5]) == m[i + 5]:
            out.append(i)
    return out


# a bad crc frame is silence here and ffmpeg keeps its samples, the length is the same and nothing after it is lost
def test_flac_damaged_keeps_the_length(tmp_path):
    m = open(make(tmp_path, "a.flac", 2, "-c:a", "flac", "-frame_size", "4608", samples=CLICKS), "rb").read()
    blk = int.from_bytes(m[10:12], "big")
    starts = flac_frames(m) + [len(m)]
    assert len(starts) > 15
    clean = _pydub2.decode(m)[0]
    one = blk * 8
    # ffmpeg 6 drops the damaged frame and the two after it, later ffmpeg at most the damaged one
    ff_lost = 3 * one if FF_MAJOR == 6 else one
    p = str(tmp_path / "bad.flac")
    for k in (3, 9):
        a, b = starts[k], starts[k + 1]
        for at in (a + (b - a) // 2, b - 1, b - 2):
            d = bytearray(m)
            d[at] ^= 0x55
            open(p, "wb").write(d)
            mine = _pydub2.decode(bytes(d))[0]
            assert len(mine) == len(clean)
            assert mine[:(k * blk - 1) * 8] == clean[:(k * blk - 1) * 8]
            assert mine[(k + 2) * blk * 8:] == clean[(k + 2) * blk * 8:]
            assert len(AudioSegment.from_file(p).raw_data) in (len(clean), len(clean) - ff_lost)
    rng = random.Random(3)
    for _ in range(40):
        d = bytearray(m)
        d[rng.randrange(starts[0], len(m))] ^= 1 << rng.randrange(8)
        open(p, "wb").write(d)
        # never stops early, at most the damaged frame and the next one are gone
        assert len(_pydub2.decode(bytes(d))[0]) >= len(clean) - 2 * one
        assert abs(len(_pydub2.decode(bytes(d))[0]) - len(AudioSegment.from_file(p).raw_data)) <= ff_lost + one


# dr_flac steps over a frame it cannot decode without counting it, and a seek behind one landed a frame late
@pytest.mark.parametrize("length", [True, False])
def test_flac_seek_behind_a_damaged_frame(length):
    pcm = array.array("h", random.Random(5).choices(range(-9000, 9000), k=120000)).tobytes()
    m = bytearray(_pydub2.encode(pcm, RATE, 1, 2, "flac"))
    if not length:
        m[21] &= 0xf0
        m[22:26] = bytes(4)
    starts = flac_frames(m)
    for k in range(2, len(starts) - 2):
        d = bytearray(m)
        d[(starts[k] + starts[k + 1]) // 2] ^= 0x55
        whole = _pydub2.decode(bytes(d))[0]
        assert len(whole) == len(pcm)
        for at in [k * 4608, *range(5000, 120000, 7001)]:
            s = _pydub2.Decoder(bytes(d))
            s.seek(at)
            # a read from the start can lose the frame after the damaged one too, a seek finds it
            assert s.read(500) in (whole[at * 2:at * 2 + 1000], pcm[at * 2:at * 2 + 1000]), (k, at)



# a flac cut inside its first frame: ffmpeg fails as no frame decodes, and it skips a piece under 10 bytes
def test_flac_cut_in_the_first_frame(tmp_path):
    m = open(make(tmp_path, "a.flac", 2, "-c:a", "flac", "-frame_size", "4608"), "rb").read()
    s0, s1 = flac_frames(m)[:2]
    bad = bytearray(m[s0:s0 + 40])
    bad[5] ^= 1
    cases = {"header only": m[:s0], "9 bytes": m[:s0 + 9], "10 bytes": m[:s0 + 10], "half": m[:(s0 + s1) // 2],
             "one short": m[:s1 - 1], "one frame and a bit": m[:s1 + 40], "junk": m[:s0] + bytes(range(1, 41)),
             "zeros": m[:s0] + bytes(40), "bad header crc": m[:s0] + bytes(bad)}
    for name, data in cases.items():
        path = save(tmp_path, "cut.flac", data)
        try:
            want = len(AudioSegment.from_file(path).raw_data)
        except Exception:
            with pytest.raises(pydub2.exceptions.CouldntDecodeError):
                pydub2.AudioSegment.from_file(path)
            with pytest.raises(pydub2.exceptions.CouldntDecodeError):
                pydub2.AudioSegment.from_file(path, start_second=1)
            with pytest.raises(RuntimeError):
                _pydub2.decode(data)
            assert name in ("10 bytes", "half", "one short"), name
        else:
            assert len(pydub2.AudioSegment.from_file(path).raw_data) == want, name


# a max block size of 0 puts every frame at sample 0, so the seek guessed an infinite byte offset (undefined in C)
def test_flac_seek_with_zero_max_block_size():
    rng = random.Random(5)
    pcm = struct.pack("<5000h", *[rng.randint(-30000, 30000) for _ in range(5000)])
    m = bytearray(_pydub2.encode(pcm, 8000, 1, 2, "flac", 0, []))
    m[10:12] = b"\0\0"
    d = _pydub2.Decoder(bytes(m))
    d.seek(4096)
    d.read(10)


# ffmpeg keeps the channels of the first frame and mixes the rest. A new rate it resamples and another layer it decodes
# with its own synthesis, so those go to ffmpeg
def test_mp3_channels_change(tmp_path):
    args = ["-c:a", "libmp3lame", "-write_xing", "0", "-id3v2_version", "0"]
    st = open(make(tmp_path, "st.mp3", 2, *args), "rb").read()
    mo = open(make(tmp_path, "mo.mp3", 1, *args), "rb").read()
    same_as_ffmpeg(tmp_path, "stmo.mp3", st + mo)
    same_as_ffmpeg(tmp_path, "most.mp3", mo + st)
    low = open(make(tmp_path, "low.mp3", 2, "-ar", "22050", *args), "rb").read()
    mp2 = open(make(tmp_path, "a.mp2", 2, "-c:a", "mp2"), "rb").read()
    for data in (st + low, st + mp2):
        with pytest.raises(RuntimeError):
            _pydub2.decode(data)
        same_as_pydub(tmp_path, "mixed.mp3", data, 0)


# ffmpeg wants two frames in a row to start, a single frame after the Info frame is not an mp3 to it
def test_mp3_one_frame(tmp_path):
    m = open(make(tmp_path, "a.mp3", 2, "-c:a", "libmp3lame", "-b:a", "128k"), "rb").read()
    path = save(tmp_path, "one.mp3", m[:mp3_frames(m)[2]])
    with pytest.raises(Exception):
        AudioSegment.from_file(path)
    with pytest.raises(pydub2.exceptions.CouldntDecodeError):
        pydub2.AudioSegment.from_file(path)


# a seek right after a frame ffmpeg drops gives the same samples as a read from the start
def test_mp3_seek_after_a_dropped_frame(tmp_path):
    m = bytearray(open(make(tmp_path, "a.mp3", 2, "-c:a", "libmp3lame", "-b:a", "320k", samples=CLICKS), "rb").read())
    for k in (20, 21):
        big_values(m, mp3_frames(m)[k])
    d = _pydub2.Decoder(bytes(m))
    whole = d.read()
    for at in range(18 * 1152, 26 * 1152, 300):
        d.seek(at)
        assert d.read(1500) == whole[at * 4:(at + 1500) * 4]


# a frame of MPEG-2 is one granule. where one frame was enough for the reservoir the first 25 ms after a seek were off
def test_mp3_seek_in_large_mpeg2_frames(tmp_path):
    d = _pydub2.Decoder(make(tmp_path, "a.mp3", 1, "-ar", "8000", "-c:a", "libmp3lame", "-b:a", "64k", samples=CLICKS))
    whole = d.read()
    for at in range(0, len(whole) // 2 - 700, 191):
        d.seek(at)
        assert d.read(700) == whole[at * 2:(at + 700) * 2], at


# the last n bytes of main data in the frames before frame i, which is the bit reservoir frame i can reach back into
def main_data_before(m, starts, i, n):
    out = b""
    for at, end in zip(starts[1:i], starts[2:i + 1]):
        mono = m[at + 3] >> 6 == 3
        side = (17 if mono else 32) if m[at + 1] & 8 else (9 if mono else 17)
        out += m[at + 4 + (0 if m[at + 1] & 1 else 2) + side:end]
    return out[-n:]


# block type of a granule, 0 without window switching
def block_type(m, at, gr, ch=0):
    v1, mono = m[at + 1] & 8, m[at + 3] >> 6 == 3
    p = (at + 4 + (0 if m[at + 1] & 1 else 2)) * 8 + ((18 if mono else 20) if v1 else (9 if mono else 10))
    p += (gr * (1 if mono else 2) + ch) * (59 if v1 else 63) + (33 if v1 else 38)
    return bits(m, p + 1, 2) if bits(m, p, 1) else 0


# an MPEG 2 frame at 16 kHz that ffmpeg and the decoder here drop for its big_values. ffmpeg keeps its last 512 bytes as
# the bit reservoir, so with the right data there the next frame decodes as if nothing was in between
def dropped_frame(mode, data):
    f = bytearray(b"\xff\xf3\xe8" + bytes([mode]) + bytes(716))
    p = 32 + (9 if mode >> 6 == 3 else 10) + 12
    for q in range(p, p + 9):
        f[q // 8] |= 128 >> q % 8
    f[-len(data):] = data
    return bytes(f)


def damage(m, kind, k):
    starts = mp3_frames(m)
    if kind == "gap":
        return m[:starts[k]] + m[starts[k + 1]:]
    if kind == "gap2":
        return m[:starts[k]] + m[starts[k + 2]:]
    if kind == "cut4":
        return m[:starts[k] + 4] + m[starts[k + 1]:]
    if kind == "cut40":
        return m[:starts[k] + 40] + m[starts[k + 1]:]
    if kind == "dup":
        return m[:starts[k + 1]] + m[starts[k]:]
    d = bytearray(m)
    d[starts[k] + 2] = d[starts[k] + 2] & 15 | int(kind[4:]) << 4
    return bytes(d)


# garbage in a damaged stream decodes like in ffmpeg: no quad of small values starts past value 572, an escaped value
# too big for its fixed point unscale is 0, and a granule without its bit reservoir is silent
@pytest.mark.parametrize("channels, args, cases", [
    (2, ["-b:a", "128k"], [("rate3", 43), ("rate1", 9)]),
    (1, ["-b:a", "64k"], [("dup", 49), ("rate1", 40), ("gap", 37), ("gap", 48), ("gap2", 47), ("dup", 5), ("cut4", 6)]),
    (2, ["-ar", "22050", "-b:a", "64k"], [("cut4", 41), ("rate1", 28), ("cut40", 14), ("cut40", 18), ("gap2", 7)])])
def test_mp3_garbage_like_ffmpeg(tmp_path, channels, args, cases):
    m = open(make(tmp_path, "a.mp3", channels, "-c:a", "libmp3lame", *args, samples=CLICKS), "rb").read()
    for kind, k in cases:
        same_as_pydub(tmp_path, "bad.mp3", damage(m, kind, k))


# count1 quads of four ones up to the end of an mpeg 2 granule after one pair of big values. ffmpeg starts the last
# quad at value 570, the quad at 574 would only fit half
def test_mp3_no_quad_past_572(tmp_path):
    def b(v, n):
        return format(v, "0%db" % n)
    granule = b(145 * 8, 12) + b(1, 9) + b(180, 8) + b(0, 9) + "0" + b(0, 22) + "01"
    data = b(0, 9) + granule + "0" * 8 * 145
    frame = b"\xff\xf3\xe0\xc0" + int(data, 2).to_bytes(len(data) // 8, "big")
    same_as_ffmpeg(tmp_path, "quads.mp3", (frame + bytes(522 - len(frame))) * 4)


# ffmpeg on x86 turns a sample past the int32 range into -32768 when it converts to 16 bit with sse, and wraps it
# from a long to an int in the C code for the end of a frame
def test_mp3_far_too_loud(tmp_path):
    m = bytearray(open(make(tmp_path, "a.mp3", 1, "-c:a", "libmp3lame", "-b:a", "64k", samples=CLICKS), "rb").read())
    # global gain 255 in both granules, mono side info has it at bit 39 and 98
    for at in mp3_frames(m)[10:20]:
        for p in [(at + 4) * 8 + g + i for g in (39, 98) for i in range(8)]:
            m[p // 8] |= 128 >> p % 8
    p = save(tmp_path, "loud.mp3", bytes(m))
    # a fake frame in front of the third last one decodes far too loud into the last frame, which the padding cuts
    s = open(make(tmp_path, "b.mp3", 2, "-c:a", "libmp3lame", "-b:a", "128k", samples=CLICKS), "rb").read()
    k = mp3_frames(s)[-3]
    end = s[:k] + s[k:k + 4] + b"\xff" + s[k:]
    if platform.machine().lower() in ("x86_64", "amd64") and sys.maxsize > 2 ** 32:
        close(*both(p), 1)
        # one sample is 2 off there, float noise in a frame far past full scale. A wrong conversion is 65535 off. The
        # fake frame ends in the encoder's data, which can send the file to ffmpeg
        same_as_pydub(tmp_path, "end.mp3", end, 2)
    else:
        assert len(_pydub2.decode(bytes(m))[0]) == len(AudioSegment.from_file(p).raw_data)


# ffmpeg lowers the gain for the ms bit of the mode extension in any mode, and does stereo only in joint stereo
@pytest.mark.parametrize("channels", [1, 2])
def test_mp3_mode_extension_outside_joint_stereo(tmp_path, channels):
    m = open(make(tmp_path, "a.mp3", channels, "-c:a", "libmp3lame", "-b:a", "128k", samples=CLICKS), "rb").read()
    starts = mp3_frames(m)
    for ext in (0x10, 0x20, 0x30):
        d = bytearray(m)
        for at in starts[10:30]:
            d[at + 3] = d[at + 3] & 0xcf | ext if channels == 1 else d[at + 3] & 0x0f | ext
        same_as_ffmpeg(tmp_path, "ext.mp3", bytes(d))


# the private bits in the side info are no scfsi, set them in every frame
@pytest.mark.parametrize("channels", [1, 2])
def test_mp3_private_bits(tmp_path, channels):
    m = bytearray(open(make(tmp_path, "a.mp3", channels, "-c:a", "libmp3lame", "-b:a", "128k"), "rb").read())
    for at in mp3_frames(m)[1:]:
        m[at + 5] |= 0x7c if channels == 1 else 0x70
    same_as_ffmpeg(tmp_path, "priv.mp3", bytes(m))


def test_mp3_starts_inside_the_bit_reservoir(tmp_path):
    m = open(make(tmp_path, "a.mp3", 2, "-c:a", "libmp3lame", "-b:a", "128k", "-write_xing", "0"), "rb").read()
    starts = mp3_frames(m)
    for k in (3, 5, 11, 12):
        same_as_ffmpeg(tmp_path, "cut.mp3", m[starts[k]:])


# frames gone from the middle join blocks that never follow each other, ffmpeg windows the overlap with the block
# it came from
def test_mp3_frames_missing_in_the_middle(tmp_path):
    m = lame3100("clicks")
    starts = mp3_frames(m)
    # the frame after the gap gets its own bit reservoir from a dropped frame, so only the blocks that meet differ
    hits = 0
    for k in range(5, len(starts) - 6):
        for gone in (1, 2):
            at = starts[k + gone]
            if (block_type(m, starts[k - 1], 1) in (1, 2)) == (block_type(m, at, 0) in (2, 3)):
                continue
            hits += 1
            carry = dropped_frame(m[at + 3], main_data_before(m, starts, k + gone, 512))
            same_as_ffmpeg(tmp_path, "gap.mp3", m[:starts[k]] + carry + m[at:])
    assert hits > 3
    if X64_FF_ON_ARM:
        pytest.skip(STEREO)
    # the same without the help, where junk from the reservoir decodes in the frame after the gap and a cut frame
    # can make the next frames start in data that sends the file to ffmpeg
    for k in (8, 10, 11, 12, 14, 15):
        same_as_pydub(tmp_path, "gap.mp3", m[:starts[k]] + m[starts[k + 1]:])
        same_as_pydub(tmp_path, "gap.mp3", m[:starts[k]] + m[starts[k + 2]:])
        same_as_pydub(tmp_path, "cut.mp3", m[:starts[k] + 4] + m[starts[k + 1]:])


# a wrong bitrate makes a frame too short for its granules, ffmpeg then keeps the end of the frame as the bit reservoir
def test_mp3_granules_past_the_frame(tmp_path):
    m = open(make(tmp_path, "a.mp3", 2, "-c:a", "libmp3lame", "-b:a", "128k", samples=CLICKS), "rb").read()
    starts = mp3_frames(m)
    # 104 bytes at 32 kbps, silent and with zeros for main data. The next frame reaches back further than its last 100
    # bytes, so ffmpeg has too little reservoir for it and it is silent too. The frame after that is 2 off in 2 samples
    # in 2 of 71 places with this encoder, where a wrong reservoir decodes junk that is off by hundreds
    hits = 0
    for k in range(5, len(starts) - 2):
        at, end = starts[k], starts[k + 1]
        if bits(m, (end + 4) * 8, 9) <= 100:
            continue
        hits += 1
        f = bytearray(m[at:at + 36] + bytes(68))
        f[2] = f[2] & 13 | 1 << 4
        for g in range(4):
            for q in range((at + 4) * 8 + 20 + 59 * g + 21 - at * 8, (at + 4) * 8 + 20 + 59 * g + 29 - at * 8):
                f[q // 8] &= ~(128 >> q % 8)
        same_as_ffmpeg(tmp_path, "short.mp3", m[:at] + bytes(f) + m[end:], 2)
    assert hits > 3
    # with the encoder's own data after it, which decodes as junk and can send the file to ffmpeg
    for k, bitrate in ((5, 1), (6, 3), (9, 5), (17, 1), (24, 3), (28, 1)):
        d = bytearray(m)
        d[starts[k] + 2] = d[starts[k] + 2] & 15 | bitrate << 4
        same_as_pydub(tmp_path, "short.mp3", bytes(d))


# more frames than the Info tag counts put the padding in the middle, where ffmpeg drops it. Its parser keeps the old
# frame duration for a while after junk or a header of another mpeg version, which moves the padding
def test_mp3_padding_in_the_middle(tmp_path):
    m = open(make(tmp_path, "a.mp3", 2, "-c:a", "libmp3lame", "-b:a", "128k", samples=CLICKS), "rb").read()
    starts = mp3_frames(m)
    for k in (10, 20, 30):
        same_as_ffmpeg(tmp_path, "dup.mp3", m[:starts[k + 1]] + m[starts[k]:])
    d = _pydub2.Decoder(m[:starts[11]] + m[starts[10]:])
    whole = d.read()
    for at in range(len(CLICKS) - 3000, len(whole) // 4, 211):
        d.seek(at)
        assert d.read(1500) == whole[at * 4:(at + 1500) * 4]
    # a dropped frame of another version, built here so it does not depend on the encoder
    for k in (10, 30, 60):
        at = starts[k]
        same_as_ffmpeg(tmp_path, "drop.mp3", m[:at] + dropped_frame(m[at + 3], main_data_before(m, starts, k, 512)) + m[at:])
    # a wrong bitrate makes the next frames start inside other frames, where a sync word of another layer or rate
    # sends the file to ffmpeg. Which one depends on the encoder, so go the way pydub users do
    for k, bitrate in ((13, 1), (14, 5), (16, 1), (16, 5), (18, 3), (27, 1), (36, 1)):
        d = bytearray(m)
        d[starts[k] + 2] = d[starts[k] + 2] & 15 | bitrate << 4
        same_as_pydub(tmp_path, "rate.mp3", bytes(d))


@pytest.mark.parametrize("channels", [2, 3, 4, 5, 6, 7, 8])
@pytest.mark.parametrize("name, codec", [("a.ogg", "libvorbis"), ("a.opus", "libopus")])
def test_channel_order(tmp_path, channels, name, codec):
    expr = "|".join("0.3*sin(%d*t)" % (700 * (c + 1)) for c in range(channels))
    path = str(tmp_path / name)
    p = subprocess.run([ff, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "aevalsrc=%s:s=48000:d=0.5" % expr,
                        "-c:a", codec, path], capture_output=True)
    if p.returncode:
        # ffmpeg writes no opus for these two layouts
        assert name == "a.opus" and channels in (3, 4), p.stderr
        pytest.skip("this ffmpeg cant write it")
    # libopus and ffmpeg's own opus decoder are up to 628272 apart on 6 channels (windows arm64), vorbis is under
    # 1024 (1152 with msvc). a swapped channel is off by about 6e8, the tones are at 0.3 of full scale
    close(*both(path), 1280 if name == "a.ogg" else 1 << 21)


def test_mp2_goes_to_ffmpeg(tmp_path):
    with open(make(tmp_path, "a.mp2", 2, "-c:a", "mp2"), "rb") as f:
        with pytest.raises(RuntimeError):
            _pydub2.decode(f.read())


# a cover picture of several MB in the comments must not make opening quadratic
def test_vorbis_big_comment_opens_fast(tmp_path):
    times, outs = [], []
    for mb in (1, 10):
        meta = tmp_path / "meta.txt"
        meta.write_text(";FFMETADATA1\ncomment=" + "A" * (mb << 20) + "\n")
        with open(make(tmp_path, "%d.ogg" % mb, 2, "-i", str(meta), "-map_metadata", "1", "-c:a", "libvorbis"), "rb") as f:
            data = f.read()
        best = 1e9
        for _ in range(3):
            t = time.perf_counter()
            outs.append(_pydub2.decode(data))
            best = min(best, time.perf_counter() - t)
        times.append(best)
    assert all(o == outs[0] for o in outs)
    # linear is about 10 times the 1 MB file, quadratic about 100 times
    assert times[1] < 50 * times[0]


def test_chained_vorbis_goes_to_ffmpeg(tmp_path):
    with open(make(tmp_path, "a.ogg", 2, "-c:a", "libvorbis"), "rb") as f:
        one = f.read()
    with pytest.raises(RuntimeError):
        _pydub2.decode(one + one)


def test_chained_opus_decodes_natively(tmp_path):
    with open(make(tmp_path, "a.opus", 2), "rb") as f:
        one = f.read()
    with open(make(tmp_path, "b.opus", 2), "rb") as f:
        two = f.read()
    assert one[14:18] != two[14:18]
    d = _pydub2.Decoder(one + two)
    assert d.chained
    assert not _pydub2.Decoder(one).chained
    assert len(d.read()) == len(_pydub2.decode(one)[0]) + len(_pydub2.decode(two)[0])


def test_chained_opus_with_another_channel_count_fails(tmp_path):
    with open(make(tmp_path, "a.opus", 2), "rb") as f:
        one = f.read()
    with open(make(tmp_path, "b.opus", 1), "rb") as f:
        two = f.read()
    with pytest.raises(RuntimeError):
        _pydub2.Decoder(one + two).read()


def test_vorbis_part_goes_to_ffmpeg(tmp_path):
    path = make(tmp_path, "a.ogg", 2, "-c:a", "libvorbis")
    for kw in ({"start_second": 0.1}, {"start_second": 0.05, "duration": 0.2}):
        assert pydub2.AudioSegment.from_file(path, **kw).raw_data == AudioSegment.from_file(path, **kw).raw_data


def test_vorbis_and_webm_part_without_ffprobe(tmp_path, monkeypatch):
    # ffprobe only tells pydub to ask for 32 bit here, so it is not run
    files = [make(tmp_path, "a.ogg", 2, "-c:a", "libvorbis"), make(tmp_path, "a.webm", 2, "-c:a", "libopus")]
    want = [AudioSegment.from_file(path, start_second=0.05, duration=0.2).raw_data for path in files]
    monkeypatch.setattr(pydub2.utils, "_run_prober", lambda *a: pytest.fail("ffprobe ran"))
    for path, raw in zip(files, want):
        assert pydub2.AudioSegment.from_file(path, start_second=0.05, duration=0.2).raw_data == raw
        with open(path, "rb") as f:
            assert pydub2.AudioSegment.from_file(f, start_second=0.05).raw_data == AudioSegment.from_file(path, start_second=0.05).raw_data


def test_seek_back_after_the_end(tmp_path):
    for name, args in [("a.ogg", ["-c:a", "libvorbis"]), ("a.mp3", []), ("a.opus", []), ("a.flac", []), ("a.wav", [])]:
        d = _pydub2.Decoder(make(tmp_path, name, 2, *args))
        whole = d.read()
        d.seek(0)
        assert d.read() == whole
        at = len(whole) // (2 * d.width) // 2
        d.seek(at)
        assert d.read(1000) == whole[at * 2 * d.width:(at + 1000) * 2 * d.width]
        d.seek(2 ** 64 - 1)
        assert d.read(10) == b""


def test_read_size_is_not_trusted(tmp_path):
    d = _pydub2.Decoder(make(tmp_path, "a.wav", 2, "-c:a", "pcm_s16le"))
    assert len(d.read(2 ** 62)) == d.frames * 4
    d.seek(0)
    assert len(d.read(2 ** 40)) == d.frames * 4


@pytest.mark.parametrize("channels, bits", [(8, 24), (2, 16)])
def test_flac_header_claims_too_much(channels, bits):
    import tracemalloc
    head = (44100 << 44 | (channels - 1) << 41 | (bits - 1) << 36 | (1 << 36) - 1).to_bytes(8, "big")
    flac = b"fLaC\x80\0\0\x22" + struct.pack(">HH", 4096, 4096) + b"\0" * 6 + head + b"\0" * 16
    tracemalloc.start()
    try:
        _pydub2.decode(flac)
    except RuntimeError:
        pass
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert peak < 100 << 20


@pytest.mark.parametrize("rate", [1, 3, 20, 85])
def test_opus_encode_tiny_rate(rate):
    with pytest.raises(RuntimeError):
        _pydub2.encode(bytes(2000), rate, 1, 2, "opus")


# an rf64 header that says less data than the file holds, fuzzer find. the extra byte after the last frame was handed out
RF64_HEAD = bytes.fromhex(
    "52463634ffffffff57415645647336341c0000005445000000000000e84400000000000011a300000000000000000000666d742028000000"
    "feff010044ac000010b102000400200016002000000000000100000000001000800000aa00389b7166616374040000003a11000064617461e8440000")


def test_wav_stray_byte_after_the_last_frame():
    d = _pydub2.Decoder(RF64_HEAD + bytes(34933))
    d.seek(d.frames - 1)
    assert len(d.read(7)) == 4
    d.seek(d.frames)
    assert d.read(1) == b""
    assert len(_pydub2.decode(RF64_HEAD + bytes(34933))[0]) % 4 == 0


# a 221 byte vorbis file whose setup header asks stb for gigabytes
SETUP_BOMB = bytes.fromhex(
    "4f676753000200000000fffffffffe4d9d0cffffffff04504b34011e01766f726269730000000001401f000000000000408300000000000099"
    "014f67675300000000000000000000fe4d9d0c010000006a5953040b3fffffffffffffffffffb503766f726269730c3b656e636f6465723d4c"
    "61766336312e31392e313031206c6962766f726269730105766f726269731242435601000001000c5214210001a194d64a2ab195925a6cadd5"
    "d85a8c3594d2622929b5904a6cadb5585b6c35a696626cb1d558528b")


def test_vorbis_setup_bomb():
    from test_untrusted import grows_mb
    # the Windows working set grew 32 MB there (0.5 MB on Linux) for what stb frees again, the real bomb is gigabytes
    assert grows_mb("try:\n    _pydub2.decode(bytes.fromhex(%r))\nexcept RuntimeError:\n    pass" % SETUP_BOMB.hex()) < 60



def test_ogg_same_samples_on_every_platform():
    # arm64 compilers fuse multiply and add in stb_vorbis unless told not to, and msvc needs _USE_MATH_DEFINES for a double M_PI
    seg = pydub2.AudioSegment.from_file(os.path.join(os.path.dirname(__file__), "data", "noise.ogg"))
    assert hashlib.md5(seg.raw_data).hexdigest() == "a2c849bb853529c2e047469014df0fb9"


def smpb_tag(version, priming, remainder, samples):
    text = b" 00000000 %08X %08X %016X 00000000" % (priming, remainder, samples)
    if version == 2:
        body = b"\x00engiTunSMPB\x00" + text
        frame = b"COM" + len(body).to_bytes(3, "big") + body
    else:
        body = b"\x01eng" + "iTunSMPB\0".encode("utf-16") + text.decode().encode("utf-16")
        frame = b"COMM" + len(body).to_bytes(4, "big") + b"\x00\x00" + body
    n = len(frame)
    return b"ID3" + bytes([version, 0, 0, n >> 21 & 127, n >> 14 & 127, n >> 7 & 127, n & 127]) + frame


@pytest.mark.parametrize("version", [2, 3])
def test_mp3_itunsmpb(tmp_path, version):
    # iTunes writes no LAME tag, the padding is in an id3 comment. ffmpeg 9 cuts it off
    p = str(tmp_path / "a.mp3")
    subprocess.run([ff, "-v", "error", "-f", "lavfi", "-i", "sine=d=1", "-write_xing", "0", "-id3v2_version", "0", p],
                   check=True)
    plain = pydub2.AudioSegment.from_file(p)
    total = int(plain.frame_count())
    priming, samples = 528, total - 528 - 2000
    with open(p, "rb") as f:
        data = f.read()
    with open(p, "wb") as f:
        f.write(smpb_tag(version, priming, 2000, samples) + data)
    got = pydub2.AudioSegment.from_file(p)
    assert got.raw_data == plain.raw_data[priming * 2:(priming + samples) * 2]
    if FF_MAJOR >= 9:
        assert int(AudioSegment.from_file(p).frame_count()) == samples


@pytest.mark.parametrize("args", [["-ac", "1"], ["-ar", "22050", "-ac", "2"]], ids=["channels", "rate"])
def test_flac_that_changes_on_the_way(tmp_path, args):
    # ffmpeg converts the later frames to the first format, the built in decoder stopped or played them as they were
    def make(name, *a):
        p = str(tmp_path / name)
        subprocess.run([ff, "-v", "error", "-f", "lavfi", "-i", "sine=d=1", *a, "-sample_fmt", "s16", p], check=True)
        with open(p, "rb") as f:
            return p, f.read()

    def audio(data):
        at = 4
        while not data[at] & 128:
            at += 4 + int.from_bytes(data[at + 1:at + 4], "big")
        return at + 4 + int.from_bytes(data[at + 1:at + 4], "big")

    p, first = make("a.flac", "-ac", "2", "-ar", "44100")
    _, second = make("b.flac", *(["-ar", "44100"] + args))
    data = bytearray(first + second[audio(second):])
    data[21] &= 0xf0
    data[22:26] = bytes(4)  # total samples unknown
    with open(p, "wb") as f:
        f.write(data)
    want = AudioSegment.from_file(p)
    got = pydub2.AudioSegment.from_file(p)
    assert len(want) > 1500
    assert (got.channels, got.frame_rate, got.raw_data) == (want.channels, want.frame_rate, want.raw_data)


def test_flac_behind_an_id3_tag(tmp_path, monkeypatch):
    p = str(tmp_path / "a.flac")
    subprocess.run([ff, "-v", "error", "-f", "lavfi", "-i", "sine=d=1", p], check=True)
    want = pydub2.AudioSegment.from_file(p)
    with open(p, "rb") as f:
        data = f.read()
    with open(p, "wb") as f:
        f.write(b"ID3\x04\x00\x00\x00\x00\x00\x10" + bytes(16) + data)
    monkeypatch.setattr(pydub2.AudioSegment, "converter", str(tmp_path / "no-ffmpeg"))
    assert pydub2.AudioSegment.from_file(p).raw_data == want.raw_data
    assert b"".join(s.raw_data for s in pydub2.AudioSegment.stream(p)) == want.raw_data


def test_flac_behind_a_tag_of_any_length():
    # with some lengths dr_flac found its first frame far into the file, and what was before it was gone
    r = random.Random(1)
    pcm = array.array("h", [r.randrange(-9000, 9000) for _ in range(120000)])
    data = pydub2.AudioSegment(pcm, sample_width=2, frame_rate=RATE, channels=1).export(format="flac").read()
    for n in range(100):
        assert _pydub2.decode(b"ID3\3" + bytes(5) + bytes([n]) + bytes(n) + data)[0] == pcm.tobytes(), n


def test_flac_with_another_kind_joined_on_goes_to_ffmpeg():
    # another rate and another channel count at once, only the first part came out
    first = pydub2.AudioSegment.silent(500, 48000).export(format="flac").read()
    noise = pydub2.AudioSegment(random.Random(1).randbytes(4 * RATE * 8), sample_width=2, frame_rate=RATE, channels=2)
    with pytest.raises(RuntimeError):
        _pydub2.decode(first + noise.export(format="flac").read())


def test_flac_with_a_short_other_kind_joined_on():
    # under 64 frames of another rate and channel count were left out, and another depth came out as noise
    pcm = random.Random(1).randbytes(RATE * 4)
    first = _pydub2.encode(pcm, RATE, 2, 2, "flac")
    for other in (_pydub2.encode(pcm, 22050, 1, 2, "flac"), _pydub2.encode(pcm, RATE, 2, 4, "flac")):
        with pytest.raises(RuntimeError):
            _pydub2.decode(first + other)


def ogg_pages(m):
    return [x.start() for x in re.finditer(b"OggS\0", m)] + [len(m)]


def test_opus_seek_over_damage():
    # the seek failed on the broken page and the part came out empty
    m = _pydub2.encode(random.Random(1).randbytes(48000 * 2 * 8), 48000, 1, 2, "opus")
    p = ogg_pages(m)
    failed = 0
    for page in range(3, len(p) - 2):
        d = _pydub2.Decoder(m[:p[page] + 500] + bytes(9) + m[p[page] + 509:])
        for sec in range(7):
            try:
                d.seek(sec * 48000 + 24000)
                assert len(d.read(4800)) == 4800 * 4, (page, sec)
            except RuntimeError:
                failed += 1
    assert failed


def test_vorbis_seek_over_two_damaged_pages():
    # it landed behind both, half a second or more too late
    m = bytearray(_pydub2.encode(random.Random(1).randbytes(RATE * 2 * 8), RATE, 1, 2, "ogg"))
    p = ogg_pages(m)
    for k in (4, 5):
        m[p[k] + 22] ^= 1
    whole = _pydub2.decode(bytes(m))[0]
    d = _pydub2.Decoder(bytes(m))
    for at in range(0, len(whole) // 4 - 1000, RATE // 5):
        d.seek(at)
        assert d.read(1000) == whole[at * 4:(at + 1000) * 4], at


def test_vorbis_page_that_runs_over_the_last_one():
    # a piece missing near the end: the page before it took in the pages behind it, and they were left out
    m = _pydub2.encode(random.Random(1).randbytes(RATE * 2 * 3), RATE, 1, 2, "ogg")
    p = ogg_pages(m)
    k = max(range(2, len(p) - 2), key=lambda i: p[i + 1] - p[i])
    last = len(m) - (p[k + 1] - p[k]) // 2
    end = m[p[-2]:] if p[-2] >= last else m[p[-2]:p[-2] + 200]
    with pytest.raises(RuntimeError):
        _pydub2.decode(m[:p[k] + 300] + end)


def pcm_wav(data, rate=48000, channels=2, bits=16, fmt_tag=1):
    align = channels * bits // 8
    return (b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt " +
            struct.pack("<IHHIIHH", 16, fmt_tag, channels, rate, rate * align, align, bits) +
            b"data" + struct.pack("<I", len(data)) + data)


def test_24_bit_wav_that_never_got_its_size(tmp_path):
    # a recorder that crashed leaves 0 there. pydub fails on it and hands it to ffmpeg, here it was empty
    m = bytearray(pcm_wav(random.Random(1).randbytes(6000), bits=24))
    m[40:44] = bytes(4)
    p = save(tmp_path, "a.wav", bytes(m))
    want = AudioSegment.from_file(p)
    assert len(want.raw_data) == 8000
    assert pydub2.AudioSegment.from_file(p).raw_data == want.raw_data
    assert pydub2.AudioSegment.from_wav(p).raw_data == want.raw_data


def coded_wav(tmp_path, kind):
    """compressed audio behind a wav header that says pcm"""
    codec, extra = {"ac3": ("ac3", []), "dts": ("dca", ["-strict", "-2", "-b:a", "1536k"]), "ac3-spdif": ("ac3", [])}[kind]
    p = str(tmp_path / ("c." + codec.replace("dca", "dts")))
    subprocess.run([ff, "-v", "error", "-y", "-f", "lavfi", "-i", "anoisesrc=d=2:a=0.3:r=48000", "-ac", "2", "-c:a", codec,
                    *extra, p], check=True)
    if kind == "ac3-spdif":
        subprocess.run([ff, "-v", "error", "-y", "-i", p, "-c", "copy", "-f", "spdif", p + ".spdif"], check=True)
        p += ".spdif"
    with open(p, "rb") as f:
        data = f.read()
    return pcm_wav(data[:len(data) // 4 * 4])


@pytest.mark.parametrize("kind", ["ac3", "dts", "ac3-spdif"])
def test_compressed_audio_in_a_pcm_wav(tmp_path, monkeypatch, kind):
    data = coded_wav(tmp_path, kind)
    p = str(tmp_path / "noext")
    with open(p, "wb") as f:
        f.write(data)
    with pytest.raises(RuntimeError, match="compressed audio"):
        _pydub2.decode(data)
    want = AudioSegment.from_file(p)
    got = pydub2.AudioSegment.from_file(p)
    assert (got.channels, got.frame_rate, got.raw_data) == (want.channels, want.frame_rate, want.raw_data)
    assert pydub2.AudioSegment.from_file(io.BytesIO(data)).raw_data == want.raw_data
    # by the name .wav pydub reads it as pcm itself, and so does stream
    named = str(tmp_path / "a.wav")
    shutil.copy(p, named)
    pcm = AudioSegment.from_file(named).raw_data
    assert pydub2.AudioSegment.from_file(named).raw_data == pcm
    assert b"".join(s.raw_data for s in pydub2.AudioSegment.stream(named, chunk_ms=100)) == pcm
    assert b"".join(s.raw_data for s in pydub2.AudioSegment.stream(p, chunk_ms=100)) == want.raw_data
    assert b"".join(s.raw_data for s in pydub2.AudioSegment.stream(io.BytesIO(data))) == want.raw_data
    monkeypatch.setattr(pydub2.AudioSegment, "converter", str(tmp_path / "no-ffmpeg"))
    with pytest.raises(FileNotFoundError, match="needs it"):
        pydub2.AudioSegment.from_file(p)


@pytest.mark.parametrize("bits", [16, 24])
def test_loud_and_random_pcm_stays_pcm(bits):
    n = 48000 * bits // 8 * 4
    rng = random.Random(1)
    for data in (bytes(n), bytes(rng.getrandbits(8) for _ in range(n)), b"\x00\x80\xff\x7f" * (n // 4), b"\x7f\xfe\x80\x01" * (n // 4)):
        assert len(_pydub2.decode(pcm_wav(data, bits=bits))[0]) > 0


@pytest.mark.parametrize("codec", ["pcm_s16le", "pcm_f32le"])
@pytest.mark.parametrize("kind", ["rf64 with a riff size", "id3 in front"])
def test_wav_read_without_ffmpeg(tmp_path, monkeypatch, codec, kind):
    p = str(tmp_path / "a.wav")
    subprocess.run([ff, "-v", "error", "-f", "lavfi", "-i", "sine=d=1", "-c:a", codec,
                    *(["-rf64", "always"] if kind.startswith("rf64") else []), p], check=True)
    with open(p, "rb") as f:
        data = f.read()
    if kind.startswith("rf64"):
        assert data[:8] == b"RF64\xff\xff\xff\xff"
        data = data[:4] + struct.pack("<I", len(data) - 8) + data[8:]
    else:
        data = b"ID3\x04\x00\x00\x00\x00\x00\x10" + bytes(16) + data
    p = str(tmp_path / "noext")
    with open(p, "wb") as f:
        f.write(data)
    want = AudioSegment.from_file(p)
    narrow = AudioSegment.from_file_using_temporary_files(p)
    monkeypatch.setattr(pydub2.AudioSegment, "converter", str(tmp_path / "no-ffmpeg"))
    for got in (pydub2.AudioSegment.from_file(p), pydub2.AudioSegment.from_file(io.BytesIO(data))):
        assert (got.sample_width, got.raw_data) == (want.sample_width, want.raw_data)
    assert b"".join(s.raw_data for s in pydub2.AudioSegment.stream(p)) == want.raw_data
    assert pydub2.AudioSegment.from_file_using_temporary_files(p).raw_data == narrow.raw_data


def test_rf64_whose_sizes_were_never_filled_in(tmp_path):
    # what a recorder leaves when it is cut off, it loaded as empty audio
    pcm = bytes(range(256)) * 40
    fmt = b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, 8000, 16000, 2, 16)
    path = save(tmp_path, "a.wav", b"RF64\xff\xff\xff\xffWAVEds64" + struct.pack("<I", 28) + bytes(28) + fmt + b"data\xff\xff\xff\xff" + pcm)
    assert pydub2.AudioSegment.from_file(path).raw_data == pcm == AudioSegment.from_file(path).raw_data
    assert b"".join(c.raw_data for c in pydub2.AudioSegment.stream(path)) == pcm


@pytest.mark.parametrize("bits", [16, 32])
def test_rf64_with_a_wrong_sample_count(tmp_path, bits):
    # the length came from the number of samples in ds64 and the sound from the size of the data. A start past the size gave
    # other samples, and float ended at the number
    pcm = array.array("h" if bits == 16 else "f", [x / 4 if bits == 32 else int(x * 8000) for x in SAMPLES[:4000]]).tobytes()
    want = _pydub2.decode(pcm_wav(pcm, 8000, 1, bits, 1 if bits == 16 else 3))[0]
    for count in (0, 1000, 9000):
        data = (b"RF64\xff\xff\xff\xffWAVEds64" + struct.pack("<IQQQI", 28, 0, len(pcm), count, 0) +
                pcm_wav(pcm, 8000, 1, bits, 1 if bits == 16 else 3)[12:36] + b"data\xff\xff\xff\xff" + pcm + b"LIST\4\0\0\0INFO")
        d = _pydub2.Decoder(data)
        assert (d.frames, d.read()) == (4000, want)
        for at in (3999, 4000, 4500, 8000):
            d.seek(at)
            assert d.read(100) == want[at * bits // 8:]


def test_vorbis_never_ends_early_without_an_error():
    seg = pydub2.AudioSegment(b"".join(struct.pack("<h", int(x * 20000)) for x in SAMPLES * 10), sample_width=2, frame_rate=RATE, channels=1)
    data = seg.export(format="ogg").read()
    at = [m.start() for m in re.finditer(b"OggS\0", data)]
    whole = _pydub2.decode(data)[0]
    # a page with nothing in it is allowed, all after it was lost
    empty = data[at[3]:at[3] + 5] + b"\0" + b"\xff" * 8 + data[at[3] + 14:at[3] + 26] + b"\0"
    assert _pydub2.decode(data[:at[3]] + empty * 3 + data[at[3]:])[0] == whole
    # the same pages again, only ffmpeg goes on there
    with pytest.raises(RuntimeError):
        _pydub2.decode(data + data[at[2]:] * 2)
